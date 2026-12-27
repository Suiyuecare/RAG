"""Offline launchd staging with fixture directories and fake endpoints only."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from ops import host_jobs as jobs


class HostJobs(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        if not os.geteuid():
            # CI can run in a root-owned container. Simulate a service identity
            # while still checking the real owner and mode of each fixture.
            safe = jobs.safe
            stack.enter_context(patch.object(os, 'geteuid', return_value=501))
            stack.enter_context(patch.object(jobs, 'safe', side_effect=lambda p, u, **kw: safe(p, 0, **kw)))
            stack.enter_context(patch.object(jobs.pwd, 'getpwuid', return_value=SimpleNamespace(
                pw_name='fixture-user', pw_uid=501, pw_dir='/nonexistent')))
        self.temp = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.root = self.temp / 'fixture'
        self.out = self.temp / 'staging'
        self.out.mkdir(mode=0o700)
        jobs.bundle(self.root)
        self.repo = self.root / 'RAG'
        digest_file = self.repo / 'ops/worker-files.json'
        digests = json.loads(digest_file.read_text())
        for name in digests:
            if name.endswith('.plist'):
                path = self.repo / name
                path.write_text(path.read_text().replace('/opt/suiyue', str(self.root)))
                digests[name] = jobs.hashlib.sha256(path.read_bytes()).hexdigest()
        digest_file.write_text(json.dumps(digests))
        for sub in ('logs', 'secrets', 'RAG/rag_storage', 'RAG/.venv/bin'):
            (self.root / sub).mkdir(mode=0o700, parents=True)
        (self.repo / '.venv/bin/python').symlink_to(sys.executable)
        self.cfg = self.root / 'secrets/law-watch.env'
        self.cfg.write_text('KNOWLEDGE_LAW_WATCH_SECRET=' + 'fixture' * 6)
        self.cfg.chmod(0o600)
        sync = self.root / 'secrets/knowledge.env'
        sync.write_text('KNOWLEDGE_SYNC_SECRET=' + 'synthetic' * 4 + '\nANTHROPIC_API_KEY=fixture')
        sync.chmod(0o600)
        stack.enter_context(patch.multiple(jobs, ROOT=self.root, REPO=self.repo))
        self.loaded = stack.enter_context(patch.object(jobs, 'loaded', return_value=False))
        self.call = stack.enter_context(patch.object(subprocess, 'run'))
        # The test never invokes the launch daemon, preflight process or worker.
        self.exec = stack.enter_context(patch.object(os, 'execv', side_effect=AssertionError))
        stack.enter_context(patch.object(jobs, 'REGION', str(Path('/etc/localtime').resolve()).lstrip('/')))

    def test_bundle_only_approved_files(self):
        names = {p.relative_to(self.repo).as_posix() for p in self.repo.rglob('*') if p.is_file()}
        self.assertEqual(names, set(jobs.files('law') + jobs.files('sync')) |
                         {'ops/worker-files.json', '.venv/bin/python'})
        self.assertTrue(all('knowledge/' not in name and '.env' not in name for name in names))
        with self.assertRaises(ValueError):
            jobs.bundle(self.root)
        self.assertTrue(json.loads((self.repo / 'ops/worker-files.json').read_text()))

    def test_audit_does_not_read_credentials_or_contact_any_service(self):
        original = Path.read_text
        def guard(path, *args, **kwargs):
            if path.suffix == '.env':
                self.fail('opened a credential file')
            return original(path, *args, **kwargs)
        with patch.object(Path, 'read_text', guard):
            for job in jobs.JOBS:
                self.assertEqual(jobs.audit(job), [])
        self.call.assert_not_called()

    def test_holds_incomplete_host_but_jobs_are_independent(self):
        self.cfg.unlink()
        self.assertIn('missing_or_unsafe_law-watch.env', jobs.audit('law'))
        self.assertEqual(jobs.audit('sync'), [])
        with self.assertRaises(ValueError):
            jobs.stage('law', self.out)
        self.call.assert_not_called()
        self.assertEqual(list(self.out.iterdir()), [])

    def test_permissions_and_links(self):
        self.cfg.chmod(0o644)
        self.assertIn('missing_or_unsafe_law-watch.env', jobs.audit('law'))
        self.cfg.unlink()
        self.cfg.symlink_to(self.root / 'secrets/knowledge.env')
        self.assertIn('missing_or_unsafe_law-watch.env', jobs.audit('law'))
        (self.repo / '.env').touch()
        self.assertIn('checkout_env_forbidden', jobs.audit('sync'))

    def test_release_drift_blocks_before_or_during_probe(self):
        path = self.repo / 'law_watch.py'
        self.call.side_effect = lambda *a, **kw: path.write_text('# changed')
        with self.assertRaises(ValueError):
            jobs.stage('law', self.out)
        self.assertIn('release_differs_from_bundle', jobs.audit('law'))
        self.assertFalse(list(self.out.iterdir()))

    def test_probe_or_job_collision_do_not_replace_an_installed_job(self):
        self.loaded.return_value = True
        with self.assertRaises(ValueError):
            jobs.stage('sync', self.out)
        self.call.assert_not_called()
        self.loaded.return_value = False
        self.call.side_effect = subprocess.CalledProcessError(2, 'check')
        with self.assertRaises(subprocess.CalledProcessError):
            jobs.stage('sync', self.out)
        self.assertFalse(list(self.out.iterdir()))

    def test_stage_each_job_explicitly_but_never_bootstrap(self):
        with patch.object(jobs, 'template', wraps=jobs.template):
            for job in ('sync', 'law'):
                reply = jobs.stage(job, self.out)
                self.assertFalse(reply['loaded'])
                plan = plistlib.loads((self.out / (jobs.label(job) + '.plist')).read_bytes())
                self.assertIn('UserName', plan)
                self.assertNotEqual(plan['UserName'], 'root')
                self.assertEqual(plan['Umask'], 0o077)
                self.assertEqual(plan['ProgramArguments'][-2:], ['run', job])
                self.assertEqual(self.call.call_args.args[0][-2:], ['probe', job])
                self.assertNotIn('fixturefixture', str(plan))
                if job == 'law':
                    self.assertEqual(plan['StartCalendarInterval'], {'Hour': 6, 'Minute': 20})
                else:
                    self.assertTrue(plan['KeepAlive'])
                with self.assertRaises(ValueError):
                    jobs.stage(job, self.out)
        self.assertEqual(self.call.call_count, 2)
        self.exec.assert_not_called()

    def test_probe_checks_only_first_page_and_wont_submit_a_report(self):
        rpc = Mock(return_value={'items': []})
        with ExitStack() as stack:
            stack.enter_context(patch.object(sys, 'path', list(sys.path)))
            stack.enter_context(patch.object(sys, 'prefix', str(self.repo / '.venv')))
            stack.enter_context(patch.object(sys, 'version_info', (3, 12)))
            stack.enter_context(patch.object(os, 'environ', {}))
            stack.enter_context(patch.object(os, 'chdir'))
            stack.enter_context(patch.object(os, 'umask'))
            stack.enter_context(patch.dict(sys.modules, law_watch=SimpleNamespace(
                SIGNING_ENV_NAME='KNOWLEDGE_LAW_WATCH_SECRET', rpc=rpc)))
            jobs.runtime('law', probe=True)
            rpc.assert_called_once()
            self.assertEqual(rpc.call_args.args[1], {'action': 'list', 'after': None})
            self.cfg.write_text('KNOWLEDGE_LAW_WATCH_SECRET=short')
            with self.assertRaises(ValueError):
                jobs.runtime('law', probe=True)
            rpc.assert_called_once()
