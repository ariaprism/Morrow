import importlib.util
import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest import mock


spec = importlib.util.spec_from_file_location('morrow_deploy_receiver', Path(__file__).resolve().parents[1] / 'scripts/deploy_receiver.py')
receiver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(receiver)
SHA = 'a' * 40


class DeploymentBoundaryTest(unittest.TestCase):
    def archive(self, extra=(), marker=SHA + '\n'):
        content = io.BytesIO()
        with tarfile.open(fileobj=content, mode='w:gz') as result:
            for name in ('app.py', 'wsgi.py', 'requirements.txt', 'package-lock.json', 'nook-release-sha'):
                value = (marker if name == 'nook-release-sha' else 'fixture').encode()
                member = tarfile.TarInfo(name)
                member.size = len(value)
                result.addfile(member, io.BytesIO(value))
            for member in extra:
                result.addfile(member, io.BytesIO(b'x' * member.size) if member.isfile() else None)
        content.seek(0)
        return tarfile.open(fileobj=content, mode='r:gz')

    def test_only_deploy_command_with_exact_sha_and_run_id_is_accepted(self):
        self.assertEqual(receiver.parse_command('deploy ' + SHA + ' 123-1'), (SHA, '123-1'))
        for value in ('', 'bash', 'deploy main 123-1', 'deploy ' + SHA + ' ../bad',
                      'deploy ' + SHA + ' 123-1; id', 'deploy ' + SHA + ' 123-1\n'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                receiver.parse_command(value)

    def test_complete_checked_source_is_accepted(self):
        with self.archive() as archive:
            self.assertEqual(len(receiver.checked_members(archive, SHA)), 5)
        with self.archive(marker='b' * 40 + '\n') as archive, self.assertRaises(ValueError):
            receiver.checked_members(archive, SHA)

    def test_paths_links_runtime_files_and_duplicates_are_rejected(self):
        for name in ('../escape', '/absolute', 'static/../../escape', 'static\\escape',
                     '.env', '.venv/bin/python', 'data/nook.db', '.git/config', 'node_modules/a', 'app.py'):
            member = tarfile.TarInfo(name)
            with self.subTest(name=name), self.archive([member]) as archive, self.assertRaises(ValueError):
                receiver.checked_members(archive, SHA)
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE, tarfile.FIFOTYPE):
            member = tarfile.TarInfo('static/link')
            member.type = kind
            member.linkname = '/etc/passwd'
            with self.subTest(kind=kind), self.archive([member]) as archive, self.assertRaises(ValueError):
                receiver.checked_members(archive, SHA)

    def test_archive_limits_prevent_unbounded_upload_and_expansion(self):
        with self.archive() as archive, mock.patch.object(receiver, 'MAX_EXPANDED', 1), self.assertRaises(ValueError):
            receiver.checked_members(archive, SHA)
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / 'upload.tar.gz'
            with mock.patch.object(receiver, 'MAX_ARCHIVE', 2), self.assertRaises(ValueError):
                receiver.receive_archive(io.BytesIO(b'123'), target)
            self.assertEqual(target.stat().st_size, 0)

    def test_readiness_requires_the_app_marker_and_legacy_is_only_for_old_rollbacks(self):
        def response(value):
            stream=io.BytesIO(json.dumps(value).encode())
            stream.status=200
            return stream
        with mock.patch.object(receiver.urllib.request,'urlopen',return_value=response({'service':'morrow','ok':True})):
            self.assertTrue(receiver.healthy())
        with mock.patch.object(receiver.time,'sleep'),mock.patch.object(receiver.urllib.request,'urlopen',side_effect=lambda *a,**k:response({'service':'other','ok':True})) as get:
            self.assertFalse(receiver.healthy())
            self.assertTrue(all('/api/health/live' in call.args[0] for call in get.call_args_list))
        missing=receiver.urllib.error.HTTPError('http://localhost/health',404,'missing',None,None)
        with mock.patch.object(receiver.urllib.request,'urlopen',side_effect=[missing,response({'authed':False})]):
            self.assertTrue(receiver.healthy(allow_legacy=True))
        unavailable=receiver.urllib.error.HTTPError('http://localhost/health',503,'unavailable',None,None)
        with mock.patch.object(receiver.time,'sleep'),mock.patch.object(receiver.urllib.request,'urlopen',side_effect=unavailable) as get:
            self.assertFalse(receiver.healthy(allow_legacy=True))
            self.assertTrue(all('/api/health/live' in call.args[0] for call in get.call_args_list))

    @unittest.skipUnless(os.name == 'posix', 'Requires Linux deployment filesystem semantics')
    def test_failed_readiness_restores_previous_release_and_data(self):
        import pwd
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            root = base / 'app'
            shared = root / 'shared'
            previous = root / 'releases/previous'
            previous.mkdir(parents=True)
            (shared / 'data').mkdir(parents=True)
            (shared / 'data/original').write_text('before update')
            (root / 'current').symlink_to(previous)
            source = io.BytesIO()
            with self.archive() as archive, tarfile.open(fileobj=source, mode='w:gz') as package:
                for member in archive:
                    package.addfile(member, archive.extractfile(member))
            source.seek(0)
            commands = []

            def fake_run(args, **kwargs):
                commands.append(args)
                if args == ['/usr/bin/systemctl', 'start', 'morrow'] and (root / 'current').resolve() != previous:
                    (shared / 'data/original').write_text('failed candidate changed data')

            with (mock.patch.object(receiver, 'ROOT', root), mock.patch.object(receiver, 'SHARED', shared),
                  mock.patch.object(receiver, 'BACKUPS', base / 'backups'),
                  mock.patch('pwd.getpwnam', return_value=pwd.getpwuid(os.getuid())),
                  mock.patch.object(receiver.os, 'chown'), mock.patch.object(receiver, 'run', side_effect=fake_run),
                  mock.patch.object(receiver, 'healthy', side_effect=[False, True])):
                with self.assertRaisesRegex(RuntimeError, 'did not become ready'):
                    receiver.deploy(SHA, '123-1', source)
            self.assertEqual((root / 'current').resolve(), previous)
            self.assertEqual((shared / 'data/original').read_text(), 'before update')
            self.assertEqual((base / 'backups/deploy-123-1/failed-data/original').read_text(), 'failed candidate changed data')
            self.assertEqual(commands[-1], ['/usr/bin/systemctl', 'start', 'morrow-tunnel'])


if __name__ == '__main__':
    unittest.main()
