"""Private maintenance: bounded health probes and the existing Actions deployment.

No shell commands, model calls, credentials in SQLite, or automatic deployments.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

import requests

TZ = timezone(timedelta(hours=8))
DAILY_TIME = "06:30"
WORKFLOW = "deploy.yml"
ACTIVE = {"dispatching", "uncertain", "queued", "in_progress", "waiting", "pending", "requested", "verifying"}
KEYS = {"health": "maintenance_health", "schedule": "maintenance_schedule", "update": "maintenance_update"}


class MaintenanceError(Exception):
    def __init__(self, message, *, uncertain=False):
        super().__init__(message)
        self.uncertain = uncertain


def connect(path):
    # mode=rw is deliberate: a missing production database must never be created.
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=rw", uri=True, timeout=3)
    db.row_factory = sqlite3.Row
    return db


def read(db, key, default=None):
    row = db.execute("SELECT value FROM settings WHERE key=?", (KEYS[key],)).fetchone()
    try:
        value = json.loads(row[0]) if row else (default or {})
        return value if isinstance(value, dict) else (default or {})
    except (ValueError, TypeError):
        return default or {}


def write(db, key, value):
    db.execute("INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (KEYS[key], json.dumps(value, ensure_ascii=False)))


def stamp():
    return datetime.now(TZ).isoformat(timespec="seconds")


def schedule(db):
    saved = read(db, "schedule")
    return {"enabled": saved.get("enabled") is True, "time": DAILY_TIME, "timezone": "Asia/Shanghai"}


def save_schedule(db, data):
    if not isinstance(data, dict) or "enabled" not in data or set(data) - {"enabled", "time"} or not isinstance(data["enabled"], bool):
        raise MaintenanceError("请提供自动体检开关。")
    if "time" in data and data["time"] != DAILY_TIME:
        raise MaintenanceError("自动体检固定在每天早上 6:30（北京时间）。")
    write(db, "schedule", {"enabled": data["enabled"], "time": DAILY_TIME})
    db.commit()
    return schedule(db)


def claim_health(db, *, daily=False, now=None):
    now = now or datetime.now(TZ)
    db.execute("BEGIN IMMEDIATE")
    previous = read(db, "health")
    config = schedule(db)
    if previous.get("running_until", 0) > time.time():
        db.rollback()
        return None
    if daily and (not config["enabled"] or now.strftime("%H:%M") < config["time"] or previous.get("daily_date") == now.date().isoformat()):
        db.rollback()
        return None
    token = uuid.uuid4().hex
    state = dict(previous, running_until=time.time() + 180, run_token=token)
    if daily:
        state["pending_daily_date"] = now.date().isoformat()
    write(db, "health", state)
    db.commit()
    return token


def public_health_url():
    value = os.environ.get("MORROW_PUBLIC_URL", "").strip().rstrip("/")
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment or parsed.path):
            return ""
        return value + "/api/health/live"
    except ValueError:
        return ""


def health_report(db_path, upload_dir, *, public_check=True):
    items = []

    def add(key, title, status, detail):
        items.append({"key": key, "title": title, "status": status, "detail": detail})

    try:
        disk = shutil.disk_usage(Path(db_path).resolve().parent)
        gb, percent = disk.free / 1024**3, disk.free / disk.total * 100
        status = "error" if gb < .5 or percent < 3 else "warning" if gb < 2 or percent < 10 else "healthy"
        add("disk", "磁盘余量", status, f"剩余 {gb:.1f} GB · {percent:.0f}%")
    except OSError:
        add("disk", "磁盘余量", "error", "无法读取数据盘状态。")

    for key, title, directory in (("data_dir", "数据目录", Path(db_path).resolve().parent), ("uploads", "附件目录", Path(upload_dir))):
        try:
            # An actual write/read/unlink, not os.access (which can mislead under ACLs).
            with tempfile.NamedTemporaryFile(prefix=".morrow-health-", dir=directory, delete=True) as probe:
                probe.write(b"morrow-health"); probe.flush(); probe.seek(0)
                if probe.read() != b"morrow-health":
                    raise OSError("readback")
            add(key, title, "healthy", "可以写入、读回并清理临时文件。")
        except OSError:
            add(key, title, "error", "目录不存在，或无法正常读写／清理文件。")

    try:
        with closing(connect(db_path)) as db:
            # Bound large/corrupt databases so a daily check cannot stall indefinitely.
            deadline = time.monotonic() + 20
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
            result = db.execute("PRAGMA quick_check(20)").fetchall()
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            missing = {"settings", "sessions", "messages", "memory_entries", "notes", "todos"} - tables
            foreign = db.execute("PRAGMA foreign_key_check").fetchmany(20)
            if result != [("ok",)] and not (len(result) == 1 and result[0][0] == "ok"):
                add("integrity", "数据库完整性", "error", "SQLite 检查发现结构异常，请先保存备份再排查。")
            elif missing or foreign:
                add("integrity", "数据库完整性", "error", "发现缺失的数据表或失去关联的记录。")
            else:
                add("integrity", "数据库完整性", "healthy", "SQLite 快速检查、核心表与外键关联检查通过。")
            db.execute("BEGIN IMMEDIATE")
            key = "maintenance_write_probe_" + uuid.uuid4().hex
            db.execute("INSERT INTO settings(key,value) VALUES (?,?)", (key, "probe"))
            if db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()[0] != "probe":
                raise sqlite3.DatabaseError("readback")
            db.rollback()
            add("database", "数据库读写", "healthy", "事务内写入、读回并回滚成功，没有修改生活数据。")
            backup_at = db.execute("SELECT value FROM settings WHERE key='github_backup_last_at'").fetchone()
            try:
                date = datetime.fromisoformat(backup_at[0].replace("Z", "+00:00"))
                if not date.tzinfo:
                    date = date.replace(tzinfo=TZ)
                age = (datetime.now(TZ) - date).total_seconds() / 86400
                add("backup", "云端备份记录", "healthy" if 0 <= age < 3 else "warning", f"最近成功记录：{date.strftime('%m/%d %H:%M')}；未下载验证备份包。")
            except (TypeError, ValueError):
                add("backup", "云端备份记录", "warning", "还没有成功备份记录；建议先做一次云端备份。")
    except (OSError, sqlite3.Error):
        add("database", "数据库读写与检查", "error", "数据库缺失、被锁住、检查超时或无法读写；未创建替代数据库。")

    public_url = public_health_url()
    if public_check and public_url:
        try:
            response = requests.get(public_url, timeout=(4, 8), allow_redirects=False,
                                    headers={"Cache-Control": "no-cache"})
            payload = response.json() if response.status_code == 200 else {}
            good = payload.get("service") == "morrow" and payload.get("ok") is True
            add("public", "公网入口", "healthy" if good else "error",
                "HTTPS、域名入口与 Morrow 就绪响应正常。" if good else "公网入口没有返回正常的 Morrow 就绪响应。")
        except (requests.RequestException, ValueError, AttributeError):
            add("public", "公网入口", "error", "从服务器访问公网入口失败，请检查 DNS、TLS、代理或 Cloudflare。")
    else:
        add("public", "公网入口", "unknown", "当前环境或公网地址尚未配置，已跳过公网检查。")
    severity = "error" if any(i["status"] == "error" for i in items) else "warning" if any(i["status"] == "warning" for i in items) else "healthy"
    return {"checked_at": stamp(), "status": severity, "items": items}


def finish_health(db, token, report):
    db.execute("BEGIN IMMEDIATE")
    previous = read(db, "health")
    if previous.get("run_token") != token:
        db.rollback()
        return False
    previous_issues = {(i["key"], i["status"]) for i in previous.get("items", []) if i["status"] in {"error", "warning"}}
    issues = {(i["key"], i["status"]) for i in report["items"] if i["status"] in {"error", "warning"}}
    report = dict(report, daily_date=previous.get("pending_daily_date") or previous.get("daily_date"), running_until=0)
    write(db, "health", report)
    db.commit()
    return bool(issues != previous_issues and (issues or previous.get("checked_at")))


class Updater:
    def __init__(self, db, release, *, root=None):
        self.db, self.release = db, release
        self.root = Path(root or __file__).resolve().parent
        self.repo = os.environ.get("MORROW_UPDATE_REPO", "").strip()
        self.branch = os.environ.get("MORROW_UPDATE_BRANCH", "main").strip() or "main"
        self.token = os.environ.get("MORROW_UPDATE_TOKEN", "").strip()
        self.enabled = os.environ.get("MORROW_UPDATE_ENABLED", "").strip() == "1"

    def config(self):
        repository = bool(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", self.repo))
        branch = len(self.branch) <= 255 and not any(ord(c) < 32 for c in self.branch)
        configured = repository and branch
        deployed = bool(re.fullmatch(r"[0-9a-f]{40}", self.release.get("commit", "")))
        production = os.name == "posix" and str(self.root).startswith("/opt/morrow/releases/") and deployed
        reason = ("请在服务器配置代码仓库 MORROW_UPDATE_REPO。" if not configured else
                  "当前是本地开发环境，只检查版本，不执行部署。" if not production else
                  "服务器尚未启用网页更新。" if not self.enabled else
                  "版本检查已配置；网页更新还需要独立的 GitHub 凭据。" if not self.token else "")
        return {"configured": configured, "production": production,
                "can_update": bool(configured and self.token and self.enabled and production),
                "reason": reason, "repository": self.repo if repository else "",
                "branch": self.branch, "current": self.release}

    def github(self, method, path, **kwargs):
        if not self.config()["configured"]:
            raise MaintenanceError("请先在服务器配置有效的更新仓库和主分支。")
        if method != "GET" and not self.token:
            raise MaintenanceError("服务器尚未配置独立更新凭据（MORROW_UPDATE_TOKEN）。")
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2026-03-10"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        try:
            response = requests.request(method, f"https://api.github.com/repos/{self.repo}/{path}",
                headers=headers, timeout=(5, 15), allow_redirects=False, **kwargs)
            if response.status_code not in {200, 201, 204}:
                raise MaintenanceError(f"GitHub 返回 HTTP {response.status_code}；请检查更新凭据、仓库权限或访问限额。",
                                       uncertain=response.status_code >= 500)
            result = response.json() if response.content else {}
            if not isinstance(result, dict):
                raise MaintenanceError("GitHub 返回了无法识别的响应。")
            return result
        except (requests.RequestException, ValueError):
            raise MaintenanceError("未能确认 GitHub 的响应，请稍后检查状态。", uncertain=True) from None

    def check(self):
        latest = self.github("GET", "commits/" + quote(self.branch, safe=""))
        sha = latest.get("sha", "")
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise MaintenanceError("GitHub 返回了无法识别的版本。")
        current = self.release.get("commit", "")
        relation = "identical" if sha == current else "unknown"
        if re.fullmatch(r"[0-9a-f]{40}", current) and sha != current:
            relation = self.github("GET", f"compare/{current}...{sha}").get("status", "unknown")
        result = {"sha": sha, "message": str(latest.get("commit", {}).get("message", "")).split("\n")[0][:180],
                  "checked_at": stamp(), "relation": relation, "available": relation == "ahead"}
        return dict(self.config(), latest=result)

    def start(self, target):
        if not self.config()["can_update"]:
            raise MaintenanceError("只允许在已配置并启用更新的服务器执行部署。")
        if not isinstance(target, str) or not re.fullmatch(r"[0-9a-f]{40}", target):
            raise MaintenanceError("请先检查并选择完整的新版本。")
        self.db.execute("BEGIN IMMEDIATE")
        existing = read(self.db, "update")
        self.db.rollback()
        if existing.get("status") in ACTIVE:
            return existing
        checked = self.check()
        if not checked["latest"]["available"] or checked["latest"]["sha"] != target:
            raise MaintenanceError("主分支版本已变化或不能直接更新，请重新检查。")
        runs = self.github("GET", f"actions/workflows/{WORKFLOW}/runs",
                           params={"branch": self.branch, "per_page": 20}).get("workflow_runs", [])
        if any(r.get("status") != "completed" for r in runs):
            raise MaintenanceError("已有部署正在运行或等待批准，请等它完成。")
        self.db.execute("BEGIN IMMEDIATE")
        existing = read(self.db, "update")
        if existing.get("status") in ACTIVE:
            self.db.rollback()
            return existing
        state = {"request_id": uuid.uuid4().hex, "target": target,
                 "status": "dispatching", "requested_at": stamp()}
        write(self.db, "update", state)
        self.db.commit()
        try:
            self.github("POST", f"actions/workflows/{WORKFLOW}/dispatches", json={"ref": self.branch,
                        "inputs": {"expected_sha": target, "request_id": state["request_id"]}})
            state["status"] = "queued"
        except MaintenanceError as exc:
            state["status"] = "uncertain" if exc.uncertain else "failed"
            state["detail"] = str(exc)
        # A simultaneous poll may already have found the run. Preserve that progress.
        self.db.execute("BEGIN IMMEDIATE")
        current = read(self.db, "update")
        if current.get("request_id") == state["request_id"] and current.get("status") == "dispatching":
            write(self.db, "update", state)
        else:
            state = current
        self.db.commit()
        return state

    def poll(self):
        state = read(self.db, "update")
        if state.get("status") not in ACTIVE:
            return state
        if (not re.fullmatch(r"[0-9a-f]{32}", str(state.get("request_id", "")))
                or not re.fullmatch(r"[0-9a-f]{40}", str(state.get("target", "")))):
            raise MaintenanceError("部署记录不完整，请先核实服务器状态。")
        def matches(run):
            return (run.get("display_title") == "Morrow update " + state["request_id"]
                    and run.get("head_sha") == state["target"])
        if not state.get("run_id"):
            runs = self.github("GET", f"actions/workflows/{WORKFLOW}/runs", params={
                "event": "workflow_dispatch", "branch": self.branch, "per_page": 50}).get("workflow_runs", [])
            match = next((r for r in runs if matches(r)), None)
        else:
            if not re.fullmatch(r"[0-9]{1,20}", str(state["run_id"])):
                raise MaintenanceError("部署编号无效，请先核实服务器状态。")
            match = self.github("GET", "actions/runs/" + str(state["run_id"]))
            if not matches(match):
                raise MaintenanceError("部署记录与本次更新不符，请到 GitHub 核实。")
        if match:
            state["run_id"] = int(match["id"])
            state["run_url"] = f"https://github.com/{self.repo}/actions/runs/{state['run_id']}"
            if match.get("status") == "completed":
                state["conclusion"] = match.get("conclusion")
                state["status"] = (("updated" if self.release.get("commit") == state["target"] else "verifying")
                                   if match.get("conclusion") == "success" else "failed")
            else:
                state["status"] = match.get("status") if match.get("status") in ACTIVE else "waiting"
        state["polled_at"] = stamp()
        self.db.execute("BEGIN IMMEDIATE")
        current = read(self.db, "update")
        if current.get("request_id") == state["request_id"] and current.get("status") in ACTIVE:
            write(self.db, "update", state)
        else:
            state = current
        self.db.commit()
        return state

    def dismiss(self):
        state = self.poll()
        if state.get("run_id") and state.get("status") not in {"failed", "updated", "verifying"}:
            raise MaintenanceError("部署仍在运行，不能清除记录。")
        if not state.get("run_id") and state.get("status") != "failed":
            raise MaintenanceError("尚未定位部署记录，请先到 GitHub 核实；不要重复提交更新。")
        state["status"] = "dismissed"
        write(self.db, "update", state)
        self.db.commit()
        return state
