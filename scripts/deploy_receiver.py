#!/usr/bin/env python3
"""Receive a release over a forced SSH command on a single Morrow host.

Install this file root-owned outside the release tree. The deploy key must use
restrict,command="/usr/bin/python3.11 /usr/local/sbin/morrow-deploy-receiver".
"""

import contextlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request

ROOT = Path('/opt/morrow')
SHARED = ROOT / 'shared'
BACKUPS = Path('/var/backups/morrow')
MAX_ARCHIVE = 64 * 1024 * 1024
MAX_EXPANDED = 256 * 1024 * 1024


def parse_command(command):
    match = re.fullmatch(r'deploy ([0-9a-f]{40}) ([0-9]{1,20}-[0-9]{1,10})', command)
    if not match:
        raise ValueError('Only a checked release deployment is allowed.')
    return match.groups()


def checked_members(archive, sha):
    members, seen, total = [], set(), 0
    for member in archive.getmembers():
        path = PurePosixPath(member.name)
        if path.is_absolute() or '..' in path.parts or '\\' in member.name:
            raise ValueError('Unsafe archive path.')
        name = path.as_posix()
        if name == '.' and member.isdir():
            continue
        if (not path.parts or path.parts[0] in {'.git', '.env', '.venv', 'data', 'node_modules'}
                or name in seen or not (member.isfile() or member.isdir())):
            raise ValueError('Unsafe or duplicate archive member.')
        seen.add(name)
        total += member.size
        if total > MAX_EXPANDED or len(seen) > 10000:
            raise ValueError('Source archive exceeds deployment limits.')
        members.append((member, name))
    required = {'app.py', 'wsgi.py', 'requirements.txt', 'package-lock.json', 'nook-release-sha'}
    if not required.issubset({name for member, name in members if member.isfile()}):
        raise ValueError('Incomplete release archive.')
    marker = next(member for member, name in members if name == 'nook-release-sha')
    if marker.size != 41 or archive.extractfile(marker).read(42).decode('ascii').strip() != sha:
        raise ValueError('Source commit does not match the requested version.')
    return members


def receive_archive(stream, target):
    size = 0
    with target.open('xb') as output:
        while chunk := stream.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_ARCHIVE:
                raise ValueError('Source archive is too large.')
            output.write(chunk)


def run(args, *, cwd=None, env=None, log=None, timeout=900):
    subprocess.run(args, cwd=cwd, env=env, stdout=log, stderr=log, check=True, timeout=timeout)


def healthy(*, allow_legacy=False):
    for _ in range(30):
        try:
            with urllib.request.urlopen('http://127.0.0.1:5151/api/health/live', timeout=2) as response:
                if response.status == 200 and json.load(response) == {'service':'morrow', 'ok':True}:
                    return True
        except urllib.error.HTTPError as exc:
            if allow_legacy and exc.code == 404:
                try:
                    with urllib.request.urlopen('http://127.0.0.1:5151/api/auth/check', timeout=2) as response:
                        if response.status == 200 and json.load(response) == {'authed': False}:
                            return True
                except (OSError, ValueError):
                    pass
        except (OSError, ValueError):
            pass
        time.sleep(1)
    return False


def switch_to(target):
    temporary = ROOT / '.current-next'
    temporary.unlink(missing_ok=True)
    temporary.symlink_to(target)
    temporary.replace(ROOT / 'current')


def deploy(sha, request_id, stream):
    import fcntl
    import pwd

    os.umask(0o077)
    account = pwd.getpwnam('morrow')
    release = ROOT / 'releases' / (sha[:12] + '-' + request_id)
    previous = (ROOT / 'current').resolve(strict=True)
    if previous.parent != ROOT / 'releases' or not previous.is_dir():
        raise ValueError('Bootstrap the application before deploying updates.')
    if (SHARED / 'data').is_symlink() or (SHARED / 'data/nook.db').is_symlink():
        raise ValueError('Deployment data must use the configured directory and a regular database.')
    if release.exists():
        raise ValueError('This deployment request has already been received.')
    if shutil.disk_usage(ROOT).free < 2 * 1024**3:
        raise ValueError('Not enough free space for a deployment.')
    with (ROOT / 'deploy.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        BACKUPS.mkdir(mode=0o700, exist_ok=True)
        work = BACKUPS / ('deploy-' + request_id)
        work.mkdir(mode=0o700)
        archive_path = work / 'source.tar.gz'
        receive_archive(stream, archive_path)
        with tarfile.open(archive_path, 'r:gz') as archive:
            members = checked_members(archive, sha)
            release.mkdir(mode=0o750)
            for member, name in members:
                target = release / name
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.extractfile(member) as source, target.open('xb') as output:
                        shutil.copyfileobj(source, output)
                    target.chmod(0o755 if member.mode & 0o111 else 0o644)
        for folder, dirs, files in os.walk(release, topdown=False):
            for name in files:
                os.chown(Path(folder) / name, account.pw_uid, account.pw_gid, follow_symlinks=False)
            os.chmod(folder, 0o750)
            os.chown(folder, account.pw_uid, account.pw_gid, follow_symlinks=False)
        python = release / '.venv/bin/python'
        config_path = Path('/etc/morrow/deploy.json')
        config = json.loads(config_path.read_text()) if config_path.exists() else {}
        user_command = ['/usr/sbin/runuser', '-u', 'morrow', '--']
        with (work / 'build.log').open('w') as log:
            print('Preparing the checked release.', flush=True)
            run(user_command + ['/usr/bin/python3.11', '-m', 'venv', str(release / '.venv')], log=log)
            pip = [str(python), '-m', 'pip', 'install', '--disable-pip-version-check', '--timeout', '30', '--retries', '2']
            if config.get('pip_index_url'):
                pip += ['--index-url', config['pip_index_url']]
            run(user_command + pip + ['-r', str(release / 'requirements.txt'), 'gunicorn>=23,<24'], log=log)
            npm = ['/usr/bin/env', 'npm', 'ci', '--omit=dev', '--ignore-scripts', '--no-audit', '--no-fund']
            if config.get('npm_registry'):
                npm += ['--registry', config['npm_registry']]
            run(user_command + npm, cwd=release, log=log)
            probe = release / '.preflight'
            probe.mkdir(mode=0o700)
            os.chown(probe, account.pw_uid, account.pw_gid)
            database = SHARED / 'data/nook.db'
            if database.is_file():
                with contextlib.closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as source:
                    with contextlib.closing(sqlite3.connect(probe / 'nook.db')) as destination:
                        source.backup(destination)
                os.chown(probe / 'nook.db', account.pw_uid, account.pw_gid)
            environment = dict(os.environ, PYTHON_DOTENV_DISABLED='1', AUTH_PASSWORD='deployment-test-only',
                               SECRET_KEY='deployment-test-secret-only', FLASK_DEBUG='0', DB_PATH=str(probe / 'nook.db'))
            run(user_command + [str(python), '-c',
                "import app; c=app.app.test_client(); assert c.get('/').status_code==200; "
                "assert c.get('/api/version').status_code==401; "
                "assert c.post('/api/login',json={'password':'deployment-test-only'}).status_code==200; "
                "assert c.get('/api/chat/sessions').status_code==200"], cwd=release, env=environment, log=log)
            shutil.rmtree(probe)
        (release / '.env').symlink_to(SHARED / 'morrow.env')
        (release / 'data').symlink_to(SHARED / 'data')
        snapshot = work / 'before-update.tar.gz'
        switched = False
        stopped = False
        try:
            print('Taking a consistent private snapshot and switching releases.', flush=True)
            run(['/usr/bin/systemctl', 'stop', 'morrow-tunnel'])
            stopped = True
            run(['/usr/bin/systemctl', 'stop', 'morrow'])
            if (SHARED / 'data').is_symlink():
                raise ValueError('The deployment data directory changed unexpectedly.')
            with tarfile.open(snapshot, 'w:gz') as backup:
                backup.add(SHARED / 'data', arcname='data')
            switch_to(release)
            switched = True
            run(['/usr/bin/systemctl', 'start', 'morrow'])
            if not healthy():
                raise RuntimeError('The new release did not become ready.')
            run(['/usr/bin/systemctl', 'start', 'morrow-tunnel'])
        except Exception:
            if stopped:
                run(['/usr/bin/systemctl', 'stop', 'morrow'])
                if switched:
                    (SHARED / 'data').rename(work / 'failed-data')
                    with tarfile.open(snapshot, 'r:gz') as backup:
                        backup.extractall(SHARED, filter='data')
                    for folder, dirs, files in os.walk(SHARED / 'data'):
                        os.chown(folder, account.pw_uid, account.pw_gid, follow_symlinks=False)
                        for name in files:
                            os.chown(Path(folder) / name, account.pw_uid, account.pw_gid, follow_symlinks=False)
                    switch_to(previous)
                run(['/usr/bin/systemctl', 'start', 'morrow'])
                if not healthy(allow_legacy=True):
                    raise RuntimeError('Rollback needs administrator attention.')
                run(['/usr/bin/systemctl', 'start', 'morrow-tunnel'])
                print('Previous release restored and checked.', flush=True)
            raise
        print('Morrow deployment completed: ' + sha, flush=True)


def main():
    try:
        sha, request_id = parse_command(os.environ.get('SSH_ORIGINAL_COMMAND', ''))
        deploy(sha, request_id, sys.stdin.buffer)
    except Exception:
        # Detailed application/build output stays in root-only server logs.
        print('Deployment failed; inspect the private server deployment log.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
