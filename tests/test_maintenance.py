import json
import os
import shutil
import sqlite3
import sys
import types
import unittest
import uuid
import zipfile
from datetime import datetime
from pathlib import Path, PurePosixPath
from unittest import mock

import app
import backup_service
import maintenance_service as service
import push_service


class MaintenanceTest(unittest.TestCase):
    def setUp(self):
        self.environment = mock.patch.dict(os.environ, {'MORROW_UPDATE_REPO':'example-owner/example-repository', 'MORROW_UPDATE_BRANCH':'main', 'MORROW_PUBLIC_URL':'https://morrow.example.test'})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.root = Path('data/test-tmp') / uuid.uuid4().hex
        self.old = app.DB_PATH, app.DATA_DIR, app.UPLOAD_DIR
        app.DB_PATH = str(self.root / 'morrow.db')
        app.DATA_DIR, app.UPLOAD_DIR = str(self.root), str(self.root / 'uploads')
        app.init_db()
        self.db = service.connect(app.DB_PATH)
        self.client = app.app.test_client()
        with self.client.session_transaction() as session:
            session['authed'] = True
        self.sha, self.target = 'a' * 40, 'b' * 40
        self.updater = service.Updater(self.db, {'commit':self.sha, 'commit_short':self.sha[:7], 'version':'test'})
        self.updater.root = Path('/development/morrow')
        self.updater.token = 'test-secret-never-print'

    def tearDown(self):
        self.db.close()
        app.DB_PATH, app.DATA_DIR, app.UPLOAD_DIR = self.old
        shutil.rmtree(self.root, ignore_errors=True)

    def test_auth_protects_all_private_routes(self):
        client = app.app.test_client()
        for method, path in [('get',''), ('put','/schedule'), ('post','/health'), ('post','/updates/check'), ('post','/updates/start'), ('post','/updates/status'), ('post','/updates/dismiss')]:
            self.assertEqual(getattr(client, method)('/api/maintenance'+path).status_code, 401)
        live = client.get('/api/health/live')
        self.assertEqual(live.get_json(), {'service':'morrow','ok':True})
        self.assertEqual(live.headers['Cache-Control'], 'no-store')

    def test_missing_database_is_never_recreated_by_readiness_or_health(self):
        missing = self.root / 'missing.db'
        with mock.patch.object(app,'DB_PATH',str(missing)):
            self.assertEqual(self.client.get('/api/health/live').status_code, 503)
            self.assertEqual(self.client.post('/api/maintenance/health').status_code, 503)
            self.assertEqual(self.client.get('/api/maintenance').status_code, 503)
        report = service.health_report(missing, app.UPLOAD_DIR, public_check=False)
        self.assertEqual(report['status'],'error')
        self.assertFalse(missing.exists())

    def test_probe_rolls_back_and_handles_missing_uploads(self):
        before = self.db.execute('SELECT key,value FROM settings ORDER BY key').fetchall()
        report = service.health_report(app.DB_PATH, app.UPLOAD_DIR, public_check=False)
        items = {i['key']:i for i in report['items']}
        self.assertEqual(items['database']['status'],'healthy')
        self.assertEqual(items['integrity']['status'],'healthy')
        self.assertEqual(items['public']['status'],'unknown')
        self.assertEqual(items['backup']['status'],'warning')
        self.assertEqual(before,self.db.execute('SELECT key,value FROM settings ORDER BY key').fetchall())
        self.assertEqual(list(self.root.glob('.morrow-health-*')),[])
        report = service.health_report(app.DB_PATH, self.root/'absent', public_check=False)
        self.assertEqual(next(i for i in report['items'] if i['key']=='uploads')['status'],'error')

    def test_foreign_key_corruption_is_not_green(self):
        self.db.execute("INSERT INTO messages(session_id,role,content) VALUES(999999,'user','orphan')")
        self.db.commit()
        report=service.health_report(app.DB_PATH,app.UPLOAD_DIR,public_check=False)
        self.assertEqual(next(i for i in report['items'] if i['key']=='integrity')['status'],'error')

    def test_disk_threshold_and_public_marker(self):
        response=mock.Mock(status_code=200)
        response.json.return_value={'service':'other','ok':True}
        with mock.patch.object(service.shutil,'disk_usage',return_value=types.SimpleNamespace(total=100*1024**3,free=100*1024**2)),mock.patch.object(service.requests,'get',return_value=response) as get:
            report=service.health_report(app.DB_PATH,app.UPLOAD_DIR)
        items={i['key']:i for i in report['items']}
        self.assertEqual(items['disk']['status'],'error');self.assertEqual(items['public']['status'],'error')
        self.assertEqual(get.call_args.args[0], service.public_health_url())
        self.assertFalse(get.call_args.kwargs['allow_redirects'])

    def test_daily_claim_once_per_day_and_stale_worker_cannot_overwrite(self):
        now=datetime(2026,10,31,6,30,tzinfo=service.TZ)
        self.assertIsNone(service.claim_health(self.db,daily=True,now=now))
        service.save_schedule(self.db,{'enabled':True})
        self.assertIsNone(service.claim_health(self.db,daily=True,now=now.replace(minute=29)))
        token=service.claim_health(self.db,daily=True,now=now)
        self.assertTrue(token)
        self.assertIsNone(service.claim_health(self.db))
        report={'checked_at':service.stamp(),'status':'healthy','items':[]}
        self.assertFalse(service.finish_health(self.db,'old-token',report))
        service.finish_health(self.db,token,report)
        self.assertIsNone(service.claim_health(self.db,daily=True,now=now))
        self.assertTrue(service.claim_health(self.db,daily=True,now=now.replace(day=1,month=11)))

    def test_health_notifies_only_issue_changes_and_recovery(self):
        warning={'checked_at':service.stamp(),'status':'warning','items':[{'key':'backup','status':'warning'}]}
        token=service.claim_health(self.db)
        self.assertTrue(service.finish_health(self.db,token,warning))
        token=service.claim_health(self.db)
        self.assertFalse(service.finish_health(self.db,token,warning))
        token=service.claim_health(self.db)
        self.assertTrue(service.finish_health(self.db,token,{'checked_at':service.stamp(),'status':'healthy','items':[]}))

    def test_expired_health_lease_can_recover(self):
        service.write(self.db,'health',{'running_until':0,'run_token':'old'})
        self.db.commit()
        self.assertNotEqual(service.claim_health(self.db),'old')

    def test_daily_interrupted_worker_retries_same_day(self):
        now=datetime(2026,10,31,6,30,tzinfo=service.TZ)
        service.save_schedule(self.db,{'enabled':True})
        token=service.claim_health(self.db,daily=True,now=now)
        state=service.read(self.db,'health');state['running_until']=0
        service.write(self.db,'health',state);self.db.commit()
        self.assertNotEqual(service.claim_health(self.db,daily=True,now=now),token)

    def test_background_health_persists_before_attempting_push(self):
        token=service.claim_health(self.db)
        report={'checked_at':service.stamp(),'status':'error','items':[{'key':'disk','title':'磁盘余量','status':'error','detail':'剩余不足'}]}
        with mock.patch.object(service,'health_report',return_value=report),mock.patch.object(push_service,'send_notification',side_effect=RuntimeError('push unavailable')) as push:
            with self.assertLogs(app.app.logger,level='ERROR'):
                app._background_health_check(token)
        saved=service.read(self.db,'health')
        self.assertEqual(saved['status'],'error');self.assertEqual(saved['running_until'],0)
        self.assertEqual(push.call_args.kwargs['kind'],'maintenance')

    def test_manual_endpoint_claims_before_starting_worker(self):
        with mock.patch.object(app.threading,'Thread') as thread:
            self.assertEqual(self.client.post('/api/maintenance/health').get_json(),{'started':True})
            self.assertEqual(self.client.post('/api/maintenance/health').get_json(),{'started':False})
            self.assertEqual(thread.call_count,1)

    def test_production_requires_both_flag_and_release_identity(self):
        self.updater.root=PurePosixPath('/opt/morrow/releases/test-release')
        self.updater.enabled=True
        with mock.patch.object(service.os,'name','posix'):
            self.assertTrue(self.updater.config()['can_update'])
            self.updater.enabled=False
            self.assertFalse(self.updater.config()['can_update'])
            self.updater.enabled=True;self.updater.release['commit']=''
            self.assertFalse(self.updater.config()['can_update'])

    def test_schedule_validation_and_status_redacts_lease(self):
        for data in [[],{}, {'enabled':1,'time':'09:00'}, {'enabled':True,'time':'24:00'}, {'enabled':True,'time':'9:00'}]:
            self.assertEqual(self.client.put('/api/maintenance/schedule',json=data).status_code,400)
        self.assertEqual(self.client.put('/api/maintenance/schedule',json={'enabled':True,'time':'11:15'}).status_code,400)
        self.assertEqual(self.client.put('/api/maintenance/schedule',json={'enabled':True}).status_code,200)
        service.claim_health(self.db)
        status=self.client.get('/api/maintenance').get_json()
        self.assertTrue(status['health']['running']);self.assertNotIn('run_token',status['health'])
        self.assertNotIn('token',status['update'])

    def test_fixed_time_overrides_older_custom_schedule_without_disabling_it(self):
        service.write(self.db,'schedule',{'enabled':True,'time':'11:15'});self.db.commit()
        self.assertEqual(service.schedule(self.db),{'enabled':True,'time':'06:30','timezone':'Asia/Shanghai'})

    def mock_check(self):
        return {'latest':{'sha':self.target,'available':True}}

    def start_mocked(self, dispatch_error=None):
        def github(method,path,**kw):
            if method=='GET':return {'workflow_runs':[]}
            if dispatch_error:raise dispatch_error
            self.assertEqual(kw['json']['inputs']['expected_sha'],self.target)
            return {}
        with mock.patch.object(self.updater,'config',return_value={'can_update':True}),mock.patch.object(self.updater,'check',side_effect=self.mock_check),mock.patch.object(self.updater,'github',side_effect=github):
            return self.updater.start(self.target)

    def test_development_cannot_deploy_even_with_token_and_flag(self):
        self.updater.enabled=True
        self.assertFalse(self.updater.config()['can_update'])
        with self.assertRaises(service.MaintenanceError):self.updater.start(self.target)

    def test_check_compares_main_forward_only(self):
        for relation in ['ahead','behind','diverged','unknown']:
            with mock.patch.object(self.updater,'github',side_effect=[{'sha':self.target,'commit':{'message':'new\nbody'}},{'status':relation}]):
                checked=self.updater.check()['latest']
            self.assertEqual(checked['available'],relation=='ahead');self.assertEqual(checked['message'],'new')

    def test_branch_change_blocks_dispatch(self):
        with mock.patch.object(self.updater,'config',return_value={'can_update':True}),mock.patch.object(self.updater,'check',return_value={'latest':{'sha':'c'*40,'available':True}}),mock.patch.object(self.updater,'github') as github:
            with self.assertRaises(service.MaintenanceError):self.updater.start(self.target)
            github.assert_not_called()

    def test_dispatch_is_persistent_and_duplicate_click_returns_same_request(self):
        first=self.start_mocked()
        self.assertEqual(first['status'],'queued')
        with mock.patch.object(self.updater,'config',return_value={'can_update':True}),mock.patch.object(self.updater,'github') as github:
            self.assertEqual(self.updater.start(self.target)['request_id'],first['request_id']);github.assert_not_called()

    def test_ambiguous_dispatch_never_retries_and_explicit_rejection_is_retryable(self):
        first=self.start_mocked(service.MaintenanceError('timeout',uncertain=True))
        self.assertEqual(first['status'],'uncertain')
        with mock.patch.object(self.updater,'github',return_value={'workflow_runs':[]}):
            with self.assertRaises(service.MaintenanceError):self.updater.dismiss()
        service.write(self.db,'update',{});self.db.commit()
        first=self.start_mocked(service.MaintenanceError('HTTP 403'))
        self.assertEqual(first['status'],'failed')
        self.assertEqual(self.updater.dismiss()['status'],'dismissed')

    def test_busy_external_deploy_is_not_enqueued(self):
        with mock.patch.object(self.updater,'config',return_value={'can_update':True}),mock.patch.object(self.updater,'check',side_effect=self.mock_check),mock.patch.object(self.updater,'github',return_value={'workflow_runs':[{'status':'in_progress'}]}) as github:
            with self.assertRaises(service.MaintenanceError):self.updater.start(self.target)
            self.assertEqual(github.call_count,1)

    def test_poll_correlates_exact_request_and_requires_running_target(self):
        state=self.start_mocked()
        wrong={'id':1,'head_sha':self.target,'display_title':'Deploy Morrow','status':'completed','conclusion':'success'}
        right={**wrong,'id':2,'display_title':'Morrow update '+state['request_id']}
        with mock.patch.object(self.updater,'github',return_value={'workflow_runs':[wrong]}):
            self.assertEqual(self.updater.poll()['status'],'queued')
        with mock.patch.object(self.updater,'github',return_value={'workflow_runs':[wrong,right]}):
            self.assertEqual(self.updater.poll()['status'],'verifying')
        self.updater.release['commit']=self.target
        with mock.patch.object(self.updater,'github',return_value=right):
            self.assertEqual(self.updater.poll()['status'],'updated')

    def test_failed_workflow_does_not_claim_rollback_succeeded(self):
        state=self.start_mocked()
        run={'id':2,'head_sha':self.target,'display_title':'Morrow update '+state['request_id'],'status':'completed','conclusion':'failure'}
        with mock.patch.object(self.updater,'github',return_value={'workflow_runs':[run]}):
            self.assertEqual(self.updater.poll()['status'],'failed')
        self.assertEqual(self.updater.dismiss()['status'],'dismissed')

    def test_transport_errors_never_leak_secret(self):
        with mock.patch.object(service.requests,'request',side_effect=service.requests.ConnectionError(self.updater.token)):
            with self.assertRaises(service.MaintenanceError) as caught:self.updater.github('GET','commits/main')
        self.assertNotIn(self.updater.token,str(caught.exception))

    def test_maintenance_push_is_separate_and_honors_privacy(self):
        for preview in (0,1):
            self.db.execute('INSERT INTO push_subscriptions(endpoint,p256dh,auth,preview) VALUES(?,?,?,?)',(f'https://push.example.test/{preview}','key','auth',preview))
        self.db.commit();sent=[]
        fake=types.SimpleNamespace(WebPushException=type('WebPushException',(Exception,),{}),webpush=lambda **kw:sent.append(json.loads(kw['data'])))
        with mock.patch.object(push_service,'available',return_value=True),mock.patch.dict(sys.modules,{'pywebpush':fake}):
            result=push_service.send_notification(self.db,0,'磁盘异常',kind='maintenance',force_show=True)
        self.assertEqual(result['sent'],2)
        self.assertNotIn('磁盘异常',sent[0]['body']);self.assertEqual(sent[1]['body'],'磁盘异常')
        self.assertTrue(all(p['url']=='/?maintenance=1' and p['force_show'] for p in sent))

    def test_public_repository_can_be_checked_without_a_dispatch_credential(self):
        self.updater.token = ''
        response = mock.Mock(status_code=200, content=b'{}')
        response.json.return_value = {'sha':self.sha, 'commit':{'message':'Fictional release'}}
        with mock.patch.object(service.requests, 'request', return_value=response) as request:
            result = self.updater.check()
        self.assertEqual(result['latest']['relation'], 'identical')
        self.assertTrue(result['configured'])
        self.assertFalse(result['can_update'])
        self.assertNotIn('Authorization', request.call_args.kwargs['headers'])
        with self.assertRaises(service.MaintenanceError):
            self.updater.github('POST', 'actions/workflows/deploy.yml/dispatches')

    def test_unconfigured_or_invalid_repository_never_makes_a_request(self):
        for repo in ('', 'https://example.test/repo', 'owner/repo/extra', 'owner/repo?token=synthetic'):
            self.updater.repo = repo
            with mock.patch.object(service.requests, 'request') as request:
                with self.assertRaises(service.MaintenanceError):self.updater.check()
                request.assert_not_called()

    def test_header_auth_is_supported_and_missing_database_remains_absent(self):
        client = app.app.test_client()
        headers = {'X-Auth-Password':app.AUTH_PASSWORD}
        self.assertEqual(client.get('/api/maintenance', headers=headers).status_code, 200)
        missing = self.root / 'never-created.db'
        with mock.patch.object(app, 'DB_PATH', str(missing)):
            self.assertEqual(client.get('/api/maintenance').status_code, 401)
            self.assertEqual(client.get('/api/maintenance',headers=headers).status_code, 503)
            self.assertEqual(client.get('/api/health/live',headers=headers).status_code, 503)
        self.assertFalse(missing.exists())

    def test_server_configuration_and_public_probe_never_accept_embedded_credentials(self):
        for value in ('http://example.test','https://user:secret@example.test','https://example.test/path',
                      'https://example.test?token=secret','https://example.test#fragment'):
            with mock.patch.dict(os.environ, {'MORROW_PUBLIC_URL':value}):
                self.assertEqual(service.public_health_url(), '')

    def test_poll_revalidates_the_run_even_after_recording_its_id(self):
        state = self.start_mocked()
        state['run_id'] = 42
        service.write(self.db, 'update', state);self.db.commit()
        with mock.patch.object(self.updater,'github',return_value={'id':42,'head_sha':'c'*40,'display_title':'unrelated'}):
            with self.assertRaises(service.MaintenanceError):self.updater.poll()
        self.assertEqual(service.read(self.db, 'update')['status'], 'queued')

    def test_transport_result_does_not_overwrite_a_run_already_found_by_polling(self):
        def github(method,path,**kwargs):
            if method=='GET':return {'workflow_runs':[]}
            state=service.read(self.db,'update')
            state.update(status='in_progress',run_id=42)
            service.write(self.db,'update',state);self.db.commit()
            return {}
        with mock.patch.object(self.updater,'config',return_value={'can_update':True}),mock.patch.object(self.updater,'check',side_effect=self.mock_check),mock.patch.object(self.updater,'github',side_effect=github):
            state=self.updater.start(self.target)
        self.assertEqual(state['status'],'in_progress');self.assertEqual(state['run_id'],42)

    def test_backup_drops_remote_runtime_records_but_preserves_the_local_update(self):
        service.write(self.db,'health',{'running_until':9999999999,'run_token':'foreign'})
        service.write(self.db,'update',{'request_id':'foreign','status':'queued'})
        service.save_schedule(self.db,{'enabled':True})
        (Path(app.UPLOAD_DIR)/'.morrow-health-fixture').write_bytes(b'probe')
        (Path(app.UPLOAD_DIR)/'attachment.txt').write_text('Fictional attachment',encoding='utf-8')
        archive=self.root/'export.zip'
        backup_service.create_backup(self.db,app.UPLOAD_DIR,archive)
        with zipfile.ZipFile(archive) as zipped:
            data=json.loads(zipped.read('data.json'))
            self.assertIn('uploads/attachment.txt',zipped.namelist())
            self.assertNotIn('uploads/.morrow-health-fixture',zipped.namelist())
        keys={row['key'] for row in data['tables']['settings']['rows']}
        self.assertIn('maintenance_schedule',keys)
        self.assertNotIn('maintenance_health',keys);self.assertNotIn('maintenance_update',keys)
        legacy=self.root/'legacy.zip'
        with mock.patch.object(backup_service,'HOST_RUNTIME_SETTINGS',set()):
            backup_service.create_backup(self.db,app.UPLOAD_DIR,legacy)
        service.write(self.db,'update',{'request_id':'local','status':'in_progress'});self.db.commit()
        backup_service.restore_backup(self.db,app.UPLOAD_DIR,legacy,self.root/'safety')
        self.assertEqual(service.read(self.db,'update')['request_id'],'local')
        self.assertEqual(service.read(self.db,'health'),{})
        self.assertTrue(service.schedule(self.db)['enabled'])

    def test_settings_cards_are_folded_and_use_the_shared_confirmation(self):
        source=Path('static/index.html').read_text(encoding='utf-8')
        self.assertLess(source.index('id="githubBackupCard"'),source.index('id="maintenanceUpdateCard"'))
        self.assertLess(source.index('id="maintenanceHealthCard"'),source.index('id="logoutBtn"'))
        self.assertIn('aria-expanded="false" aria-controls="maintenanceUpdateBody"',source)
        self.assertIn('window.MorrowMaintenance?.open()',source)
        script=Path('static/maintenance.js').read_text(encoding='utf-8')
        self.assertIn('await bubbleConfirm(',script)
        self.assertNotIn('window.confirm(',script)



if __name__=='__main__':unittest.main()
