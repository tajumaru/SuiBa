import importlib.util
import contextlib
import os
import sqlite3
import subprocess
import sys
import tarfile
import time
import uuid
import json
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

spec = importlib.util.spec_from_file_location('controller', Path(__file__).with_name('controller.py'))
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)


class FakeBroker:
    @staticmethod
    @contextlib.contextmanager
    def directory(path):
        if os.name == 'nt': yield None
        else:
            fd = os.open(path, os.O_RDONLY|os.O_DIRECTORY)
            try: yield fd
            finally: os.close(fd)
    decode = staticmethod(json.loads)
    read_trusted = staticmethod(lambda path, maximum=65536: path.read_bytes())
    @staticmethod
    def atomic(path, value):
        temp = path.with_name(path.name+'.'+uuid.uuid4().hex)
        temp.write_text(json.dumps(value))
        temp.replace(path)


def reset_scope(error='UPSTREAM_HTTP_429', pending=True):
    return {'version': 1, 'bootId': str(uuid.UUID(int=0)), 'pair': 'SUI_USDC',
            'generation': '0'*64, 'expectedError': error, 'eligible': True, 'reason': None, 'pending': pending}


def initialize(ctl):
    FakeBroker.STATE = ctl.state
    record = {'id': 'a'*32, 'status': 'in_progress', 'admitted': True,
              'cutoff': int(time.time()*1000)+1800000, 'controller': {'pid': 99999999, 'start': '0', 'boot': str(uuid.UUID(int=0))}}
    (ctl.state/record['id']).mkdir(exist_ok=True)
    ctl.record = ctl.state/'run.json'
    ctl.record.write_text(json.dumps(record))
    ctl.run_id = record['id']
    ctl.terminate = lambda record: True
    ctl.exited = lambda record: True
    return record


class StopTests(unittest.TestCase):
    def setUp(self):
        if os.name == 'nt':
            flags = patch.object(os, 'O_NOFOLLOW', 0, create=True)
            flags.start(); self.addCleanup(flags.stop)
            @contextlib.contextmanager
            def local_lock(*args, **kwargs): yield
            self.local_lock = patch.object(c.Controller, 'locked', local_lock)
            self.local_lock.start()
            self.addCleanup(self.local_lock.stop)

    def test_retry_permission_bound_to_run_and_consumed_before_fsync_failure(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = object.__new__(c.Controller)
            ctl.b = FakeBroker
            record = {'id': 'a'*32, 'status': 'failed_requires_review'}
            permit = Path(root)/'retry-approved.json'
            FakeBroker.atomic(permit, {'id': 'b'*32})
            with self.assertRaises(Exception):
                ctl.consume_retry(record, permit)
            self.assertTrue(permit.exists())
            FakeBroker.atomic(permit, {'id': record['id']})
            with patch.object(os, 'fsync', side_effect=OSError('fixture fsync failure')):
                with self.assertRaises(OSError):
                    ctl.consume_retry(record, permit)
            self.assertFalse(permit.exists())
            self.assertEqual(json.loads(permit.with_name('failed-run.json').read_bytes()), record)
            FakeBroker.atomic(permit, {'id': record['id']})
            with self.assertRaises(Exception):
                ctl.consume_retry(record, permit)

    @unittest.skipIf(os.name == 'nt', 'Linux flock and directory fsync')
    def test_deploy_review_requires_clean_proof_and_is_exclusive(self):
        import re
        from types import SimpleNamespace
        for failure in (None, 'diagnostic', 'quiescent', 'helper', 'pair', 'wrong-id', 'retry', 'expired'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
                root = Path(tmp)
                paper, state, policy = [root/name for name in ('paper', 'broker', 'policy')]
                for folder in (paper, state, policy, policy/'approvals'):
                    folder.mkdir(mode=0o700)
                ctl = object.__new__(c.Controller)
                ctl.state, ctl.record = paper, paper/'run.json'
                record = initialize(ctl)
                record['status'] = 'failed_requires_review'
                FakeBroker.atomic(ctl.record, record)
                FakeBroker.atomic(state/'paper-check.json', {'status': 'in_progress'})
                (state/'lock').touch(mode=0o600)
                @contextlib.contextmanager
                def regular(path):
                    fd = os.open(path, os.O_RDONLY)
                    try:
                        yield fd
                    finally:
                        os.close(fd)
                ctl.b = SimpleNamespace(STATE=state, POLICY=policy, SHA=re.compile(r'[a-f0-9]{40}'),
                    regular=regular, decode=FakeBroker.decode, read_trusted=FakeBroker.read_trusted,
                    atomic=FakeBroker.atomic, directory=FakeBroker.directory)
                FakeBroker.atomic(policy/'policy.json', {'helper_image': 'fixture', 'compose_sha256': 'fixture'})
                sha = 'f'*40
                approval = {'sha': sha, 'operation': 'deploy', 'expires': int(time.time())+60}
                if failure == 'expired':
                    approval['expires'] = 0
                FakeBroker.atomic(policy/'approvals'/(sha+'.json'), approval)
                FakeBroker.atomic(paper/record['id']/'stop.json', {'id': record['id'], 'status': 'clean_stopped'})
                def check(stage):
                    if failure == stage:
                        raise RuntimeError('fixture')
                ctl.quiescent = lambda: check('quiescent')
                ctl.diagnose_locked = lambda: check('diagnostic') or {
                    'stop': {'status': 'clean_stopped'}, 'requires_review': False,
                    'diagnostics': {'exit_code': 0, 'oom_killed': False}}
                ctl.helper = lambda: (SimpleNamespace(helper=lambda *args: check('helper')), 'fixture')
                ctl.verify_sui = lambda: check('pair')
                if failure == 'retry':
                    FakeBroker.atomic(paper/record['id']/'retry-approved.json', {})
                run_id = 'b'*32 if failure == 'wrong-id' else record['id']
                permit = state/('paper-deploy-'+sha+'.json')
                if failure:
                    with self.assertRaises(Exception):
                        ctl.approve_deploy(run_id, sha)
                    self.assertFalse(permit.exists())
                else:
                    ctl.approve_deploy(run_id, sha)
                    self.assertEqual(json.loads(permit.read_bytes())['id'], record['id'])
                    self.assertEqual(json.loads(ctl.record.read_bytes())['status'], 'failed_requires_review')
                    with self.assertRaises(Exception):
                        ctl.approve_deploy(run_id, sha)

    def test_renderer_uses_the_same_failure_allowlists(self):
        # This cross-file check belongs in the repository suite. The isolated
        # broker security image intentionally contains only /tests and broker code.
        import ast
        script = Path(__file__).parents[2]/'docker/ssh-paper-status.sh'
        renderer = script.read_text().split("<<'PYCODE'", 1)[1].split('\n', 1)[1].rsplit('\nPYCODE', 1)[0]
        values = {}
        for node in ast.walk(ast.parse(renderer)):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Tuple):
                for name in node.targets:
                    if isinstance(name, ast.Name): values[name.id] = ast.literal_eval(node.value)
        broker = Path(__file__).parent.parent/'broker/broker.py'
        source = ast.parse(broker.read_text())
        constants = {node.targets[0].id: ast.literal_eval(node.value) for node in source.body
            if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id in ('FAILURE_CODES', 'FAILURE_STAGES')}
        self.assertEqual(values['codes'], constants['FAILURE_CODES'])
        self.assertEqual(values['stages'], constants['FAILURE_STAGES'])

    def test_diagnostic_summary_is_safe_and_accepts_older_reports(self):
        import io
        script = Path(__file__).parents[2]/"docker/ssh-paper-status.sh"
        renderer = script.read_text().split("<<'PYCODE'", 1)[1].split("\n", 1)[1].rsplit("\nPYCODE", 1)[0]
        payload = {
            'run': {'id': 'a'*32, 'status': 'failed_requires_review'},
            'stop': {'id': 'a'*32, 'status': 'clean_stopped'}, 'requires_review': False,
            'diagnostics': {'stage': 'worker-readiness', 'maintenance': True, 'backup_verified': True,
                'oom_killed': False, 'exit_code': 0, 'healthcheck_exit': 0, 'http_status': None,
                'deltas': {pair: {'starts': 0, 'orders': 0, 'fills': 0} for pair in ('SUI_USDC', 'WAL_USDC')}},
        }
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            path = Path(tmp)/'response'
            def render():
                path.write_text(json.dumps(payload))
                output = io.StringIO()
                with patch.object(c.sys, 'argv', ['summary', str(path), 'diagnose', str(script.with_name('paper-fixed-reason.py'))]), contextlib.redirect_stdout(output):
                    exec(compile(renderer, 'summary', 'exec'), {})
                return output.getvalue()
            self.assertIn('worker-readiness', render())
            payload['diagnostics']['runtime'] = {pair: {'running': False, 'emergency': False,
                'error': 'API_CANCELLED', 'before_error': 'API_CANCELLED'} for pair in ('SUI_USDC', 'WAL_USDC')}
            payload['diagnostics']['selected_pair'] = 'SUI_USDC'
            output = render()
            self.assertIn('before-run error=API_CANCELLED', output)
            self.assertIn('running=False', output)
            host = {'restart_disabled': True, 'paper': True, 'fault_marker': False,
                'timer_active': False, 'timer_elapsed': False, 'timer_next_scheduled': False,
                'timer_job_pending': False, 'sequence': 6, 'sha': 'a'*40,
                'ledger_status': 'failed_state_unknown', 'paper_gate': 'in_progress',
                'container_status': 'exited', 'controller_sha256': 'a'*64, 'broker_sha256': 'b'*64,
                'broker_failure': {'version': 1, 'stage': 'verify-databases', 'code': 'DOCKER_OPERATION_FAILED',
                    'process': {'phase': 'wait', 'exit_code': 23, 'stdout_bytes': 0, 'stderr_bytes': 17}}}
            payload['diagnostics']['host'] = host
            self.assertIn('stage=verify-databases, code=DOCKER_OPERATION_FAILED', render())
            self.assertIn('exit=23', render())
            host['broker_failure']['code'] = 'secret-fixture-do-not-log'
            with self.assertRaises(SystemExit): render()
            host['broker_failure']['code'] = 'DOCKER_OPERATION_FAILED'
            host['broker_last_failure'] = {'at': 1794115200, 'operation': 'deploy', 'sha': 'c'*40,
                'code': 'PAPER_DEPLOY_PERMIT_MISSING'}
            self.assertIn('- Last broker rejection: code=PAPER_DEPLOY_PERMIT_MISSING, operation=deploy, SHA='
                          + 'c'*40 + ', at=1794115200', render())
            host['broker_last_failure']['code'] = 'secret-fixture-do-not-log'
            with self.assertRaises(SystemExit): render()
            host['broker_last_failure'] = None
            payload['diagnostics']['runtime']['SUI_USDC']['error'] = 'secret-fixture-do-not-log'
            with self.assertRaises(SystemExit) as failure:
                render()
            self.assertEqual(str(failure.exception), 'PAPER_STATUS_INVALID')

    def test_diagnostic_backup_is_none_before_the_backup_stage(self):
        ctl = object.__new__(c.Controller)
        self.assertIsNone(ctl.diagnostic_backup({'id': 'a'*32}, None))

    def test_container_checks_name_the_failing_item(self):
        import re
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            root = Path(tmp)
            FakeBroker.atomic(root/'ledger.json', {'status': 'prepared_stopped', 'sequence': 6,
                'sha': 'a'*40, 'transaction': 'b'*32})
            tx = root/('b'*32)
            tx.mkdir()
            FakeBroker.atomic(tx/'compose.json', {'services': {'bot': {'image': 'img:1'}}})
            FakeBroker.atomic(root/'paper-check.json', {'status': 'in_progress'})
            ctl = object.__new__(c.Controller)
            ctl.b = SimpleNamespace(STATE=root, SHA=re.compile(r'[a-f0-9]{40}'), decode=json.loads,
                read_trusted=FakeBroker.read_trusted, __file__=c.__file__)
            container = {'State': {'Status': 'created', 'Running': False, 'ExitCode': 0, 'OOMKilled': False},
                'HostConfig': {'RestartPolicy': {'Name': 'no'},
                    'PortBindings': {'3100/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '3101'}]},
                    'Memory': 1024**3, 'MemorySwap': 1024**3},
                'Config': {'User': '1000:1000', 'Image': 'img:1',
                    'Env': ['MODE=PAPER', 'TRADING_PAIR=SUI_USDC', 'PAPER_CHECK_MODE=sui-30m',
                            'MARKET_DATA_PROVIDER=geckoterminal'],
                    'Labels': {'org.opencontainers.image.revision': 'a'*40}}}
            response = b'ActiveState=inactive\nSubState=dead\nNextElapseUSecMonotonic=\nNextElapseUSecRealtime=\nJob=\n'
            with patch.object(c.subprocess, 'check_output', return_value=response):
                checks = ctl.diagnostic_host(container)['container_checks']
            self.assertEqual(checks, {'state': True, 'restart_user': True, 'env': True, 'ports': False,
                                      'memory': True, 'label': True, 'image': True})
            # A complete DeepBook profile (provider + verified
            # reconstruction) passes the env check; the provider
            # alone does not, and neither does the flip-flopping
            # 'auto' mode.
            base = ['MODE=PAPER', 'TRADING_PAIR=SUI_USDC', 'PAPER_CHECK_MODE=sui-30m']
            for env, expected in (
                    (base+['MARKET_DATA_PROVIDER=deepbook', 'DEEPBOOK_RECONSTRUCT_CANDLES=verified'], True),
                    (base+['MARKET_DATA_PROVIDER=deepbook'], False),
                    (base+['MARKET_DATA_PROVIDER=auto'], False)):
                container['Config']['Env'] = env
                with patch.object(c.subprocess, 'check_output', return_value=response):
                    checks = ctl.diagnostic_host(container)['container_checks']
                self.assertEqual(checks['env'], expected, env)

    def test_approve_deploy_materializes_the_ci_approval_record(self):
        import re
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            root = Path(tmp)
            paper, state, policy = [root/name for name in ('paper', 'broker', 'policy')]
            for folder in (paper, state, policy, policy/'approvals'):
                folder.mkdir(mode=0o700)
            ctl = object.__new__(c.Controller)
            ctl.state, ctl.record = paper, paper/'run.json'
            record = initialize(ctl)
            record['status'] = 'failed_requires_review'
            FakeBroker.atomic(ctl.record, record)
            FakeBroker.atomic(state/'paper-check.json', {'status': 'in_progress'})
            (state/'lock').touch(mode=0o600)
            @contextlib.contextmanager
            def regular(path):
                fd = os.open(path, os.O_RDONLY)
                try:
                    yield fd
                finally:
                    os.close(fd)
            ctl.b = SimpleNamespace(STATE=state, POLICY=policy, SHA=re.compile(r'[a-f0-9]{40}'),
                regular=regular, decode=FakeBroker.decode, read_trusted=FakeBroker.read_trusted,
                atomic=FakeBroker.atomic, directory=FakeBroker.directory)
            FakeBroker.atomic(policy/'policy.json', {'helper_image': 'fixture', 'compose_sha256': 'fixture',
                                                     'approval_source': 'ci'})
            FakeBroker.atomic(paper/record['id']/'stop.json', {'id': record['id'], 'status': 'clean_stopped'})
            ctl.quiescent = lambda: None
            ctl.diagnose_locked = lambda: {'stop': {'status': 'clean_stopped'}, 'requires_review': False,
                                           'diagnostics': {'exit_code': 0, 'oom_killed': False}}
            ctl.helper = lambda: (SimpleNamespace(helper=lambda *args: None), 'fixture')
            ctl.verify_sui = lambda: None
            sha = 'f'*40
            ctl.approve_deploy(record['id'], sha)
            approval = json.loads((policy/'approvals'/(sha+'.json')).read_bytes())
            self.assertEqual(approval['sha'], sha)
            self.assertEqual(approval['operation'], 'deploy')
            self.assertTrue(int(time.time()) < approval['expires'] <= int(time.time()) + 3600)
            permit = json.loads((state/('paper-deploy-'+sha+'.json')).read_bytes())
            import hashlib as hl
            self.assertEqual(permit['approval_sha256'],
                             hl.sha256((policy/'approvals'/(sha+'.json')).read_bytes()).hexdigest())

    def make_reconcile_fixture(self, root):
        import re
        from types import SimpleNamespace
        paper, state, backups_root, data = root/'paper', root/'broker', root/'backups', root/'data'
        for folder in (paper, state, backups_root, data):
            folder.mkdir(mode=0o700, parents=True)
        ctl = object.__new__(c.Controller)
        ctl.state, ctl.record = paper, paper/'run.json'
        record = initialize(ctl)
        record['status'] = 'failed_requires_review'
        FakeBroker.atomic(ctl.record, record)
        folder = paper/record['id']
        stop = {'id': record['id'], 'status': 'failed_state_unknown', 'errors': ['PREFLIGHT_INCOMPLETE']}
        FakeBroker.atomic(folder/'stop.json', stop)
        FakeBroker.atomic(paper/'stop.json', stop)
        (folder/'fault-fixture.json').write_text('{}')
        FakeBroker.atomic(state/'paper-check-failed.json', {'status': 'manual_reconciliation_required'})
        FakeBroker.atomic(state/'ledger.json', {'status': 'prepared_stopped', 'sequence': 6,
                                                'sha': 'a'*40, 'transaction': 'b'*32})
        (data/'bot.sqlite.maintenance').write_text('deployment\n')
        ctl.b = SimpleNamespace(STATE=state, DATA='suiba-vps-data', SHA=re.compile(r'[a-f0-9]{40}'),
            decode=FakeBroker.decode, read_trusted=FakeBroker.read_trusted, atomic=FakeBroker.atomic,
            directory=FakeBroker.directory)
        ctl.inspect = lambda: {'State': {'StartedAt': '0001-01-01T00:00:00Z', 'Running': False, 'ExitCode': 0}}
        ctl.docker = SimpleNamespace(call=lambda args, timeout=0: json.dumps(
            [{'Name': 'suiba-vps-data', 'Mountpoint': str(data)}]))
        ctl.quiescent = lambda: None
        ctl.diagnose = lambda: {'stop': {'status': 'clean_stopped'}, 'requires_review': False}
        return ctl, record, paper, state, backups_root

    def reconcile_fixture(self, root):
        ctl, record, paper, state, backups_root = self.make_reconcile_fixture(root)
        inactive = b'ActiveState=inactive\nJob=\n'
        return ctl, record, paper, state, backups_root, inactive

    def test_reconcile_retry_heals_and_approves(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            ctl, record, paper, state, backups_root, inactive = self.reconcile_fixture(Path(tmp))
            with patch.object(c, 'RECONCILE_BACKUPS', backups_root), \
                 patch.object(c.subprocess, 'check_output', return_value=inactive):
                result = ctl.reconcile_preflight('retry')
            self.assertEqual(result['mode'], 'retry')
            self.assertTrue(result['reconciled'])
            folder = paper/record['id']
            self.assertEqual(json.loads((folder/'retry-approved.json').read_bytes()), {'id': record['id']})
            for stop_path in (folder/'stop.json', paper/'stop.json'):
                healed = json.loads(stop_path.read_bytes())
                self.assertEqual(healed['status'], 'clean_stopped')
                self.assertEqual(healed['errors'], [])
            self.assertFalse((state/'paper-check-failed.json').exists())
            self.assertFalse((folder/'fault-fixture.json').exists())
            backup = backups_root/result['backup']
            self.assertTrue((backup/'run.json').exists())
            self.assertTrue((backup/'paper-check-failed.json').exists())
            self.assertTrue((backup/'fault-fixture.json').exists())

    def test_reconcile_deploy_approves_the_given_sha(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            ctl, record, paper, state, backups_root, inactive = self.reconcile_fixture(Path(tmp))
            calls = []
            ctl.approve_deploy = lambda run_id, sha: calls.append((run_id, sha))
            with patch.object(c, 'RECONCILE_BACKUPS', backups_root), \
                 patch.object(c.subprocess, 'check_output', return_value=inactive):
                result = ctl.reconcile_preflight('deploy', 'e'*40)
            self.assertEqual(result['mode'], 'deploy')
            self.assertEqual(calls, [(record['id'], 'e'*40)])
            self.assertFalse((paper/record['id']/'retry-approved.json').exists())

    def test_reconcile_refuses_on_unexpected_evidence(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            ctl, record, paper, state, backups_root, inactive = self.reconcile_fixture(Path(tmp))
            folder = paper/record['id']
            FakeBroker.atomic(folder/'stop.json', {'id': record['id'], 'status': 'failed_state_unknown',
                                                   'errors': ['SOMETHING_ELSE']})
            with patch.object(c, 'RECONCILE_BACKUPS', backups_root), \
                 patch.object(c.subprocess, 'check_output', return_value=inactive):
                with self.assertRaises(Exception):
                    ctl.reconcile_preflight('retry')
            self.assertTrue((state/'paper-check-failed.json').exists())
            self.assertEqual(json.loads((folder/'stop.json').read_bytes())['errors'], ['SOMETHING_ELSE'])
            self.assertEqual(list(backups_root.iterdir()), [])

    def make_heal_fixture(self, root):
        ctl, record, paper, state, backups_root = self.make_reconcile_fixture(root)
        folder = paper/record['id']
        stop = {'id': record['id'], 'status': 'failed_state_unknown',
                'errors': ['OPERATION_COMPLETION_UNCONFIRMED', 'LATCHED_FAILURE']}
        FakeBroker.atomic(folder/'stop.json', stop)
        FakeBroker.atomic(paper/'stop.json', stop)
        FakeBroker.atomic(folder/'failure.json', {'id': record['id'], 'stage': 'paper-start', 'http_status': 409})
        FakeBroker.atomic(folder/'mutation.json', {'id': record['id'], 'pending': 'paper-start'})
        ctl.exited = lambda r: True
        ctl.quiescent = lambda: None
        wedged = {'run': {'id': record['id'], 'status': 'failed_requires_review'},
                  'stop': {'status': 'failed_state_unknown'},
                  'diagnostics': {'exit_code': 0, 'oom_killed': False, 'maintenance': True,
                                  'clean_lifecycle': True, 'backup_verified': True},
                  'requires_review': True}
        clean = {'run': {'id': record['id'], 'status': 'failed_requires_review'},
                 'stop': {'status': 'clean_stopped'}, 'requires_review': False}
        reports = iter([wedged, clean])
        ctl.diagnose = lambda: next(reports)
        return ctl, record, paper, state, backups_root

    def test_heal_run_clears_the_refused_operation_wedge(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            ctl, record, paper, state, backups_root = self.make_heal_fixture(Path(tmp))
            with patch.object(c, 'RECONCILE_BACKUPS', backups_root):
                result = ctl.heal_run()
            self.assertEqual(result['healed'], record['id'])
            self.assertTrue(result['backup'].startswith('heal-'))
            folder = paper/record['id']
            self.assertEqual(json.loads((folder/'mutation.json').read_text())['pending'], None)
            for stop_path in (folder/'stop.json', paper/'stop.json'):
                healed = json.loads(stop_path.read_text())
                self.assertEqual(healed['status'], 'clean_stopped')
                self.assertEqual(healed['errors'], [])
            self.assertFalse((state/'paper-check-failed.json').exists())
            self.assertFalse((folder/'fault-fixture.json').exists())
            backup = backups_root/result['backup']
            self.assertTrue((backup/'failure.json').exists())
            self.assertTrue((backup/'mutation.json').exists())
            self.assertTrue((backup/'paper-check-failed.json').exists())
            self.assertTrue((backup/'fault-fixture.json').exists())

    def test_heal_run_refuses_on_unexpected_evidence(self):
        for mutate in ('errors', 'http', 'pending'):
            with self.subTest(mutate=mutate), tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
                ctl, record, paper, state, backups_root = self.make_heal_fixture(Path(tmp))
                folder = paper/record['id']
                if mutate == 'errors':
                    FakeBroker.atomic(folder/'stop.json', {'id': record['id'], 'status': 'failed_state_unknown',
                        'errors': ['OPERATION_COMPLETION_UNCONFIRMED', 'LATCHED_FAILURE', 'UNCLEAN_OR_UNKNOWN']})
                elif mutate == 'http':
                    FakeBroker.atomic(folder/'failure.json', {'id': record['id'], 'stage': 'paper-start', 'http_status': 500})
                else:
                    FakeBroker.atomic(folder/'mutation.json', {'id': record['id'], 'pending': 'arm'})
                with patch.object(c, 'RECONCILE_BACKUPS', backups_root):
                    with self.assertRaises(Exception): ctl.heal_run()
                self.assertTrue((state/'paper-check-failed.json').exists())
                self.assertEqual(list(backups_root.iterdir()), [])

    def test_guard_clears_pending_only_for_a_definitive_refusal(self):
        import urllib.error
        for code, expected in ((409, None), (500, 'paper-start')):
            with self.subTest(code=code), tempfile.TemporaryDirectory(prefix='paper-check-test-', dir=Path(__file__).parent) as root:
                ctl = object.__new__(c.Controller)
                ctl.b, ctl.state = FakeBroker, Path(root)
                record = initialize(ctl)
                def refuse():
                    raise urllib.error.HTTPError('http://fixture', code, 'fixture', {}, None)
                with self.assertRaises(urllib.error.HTTPError):
                    ctl.guard('paper-start', refuse)
                mutation = json.loads((Path(root)/record['id']/'mutation.json').read_text())
                self.assertEqual(mutation['pending'], expected)

    def test_recheck_clears_only_a_matching_predecessor_before_paper_start(self):
        blocked = {'readiness': {'runtimeClear': False, 'apiAccess': True}, 'resetScope': reset_scope()}
        clear = {'readiness': {'runtimeClear': True, 'apiAccess': True}, 'resetScope': reset_scope(pending=False)}
        ctl = object.__new__(c.Controller)
        ctl.retry_admitted = True
        calls = []
        pages = iter([blocked, clear])
        def api(method, path, value=None):
            calls.append((method, path, value))
            if path == '/api/control': return {'running': False}
            return next(pages)
        ctl.api = api
        with patch.object(c.time, 'sleep'):
            ctl.recheck_start_blockers(10**13)
        self.assertEqual(ctl.stale_reset_attempts, 1)
        self.assertTrue(ctl.stale_reset_ok)
        # A blocker that never clears fails within the window.
        ctl = object.__new__(c.Controller)
        ctl.retry_admitted = True
        ctl.api = lambda *a: blocked
        with patch.object(c.time, 'monotonic', side_effect=[0, 0, 21]), patch.object(c.time, 'sleep'):
            with self.assertRaises(RuntimeError): ctl.recheck_start_blockers(10**13)

    def test_reset_scope_changes_and_emergency_abort_without_refreshing_expectation(self):
        for patch_value, expected in (({'generation': '1'*64}, 'RESET_SCOPE_CHANGED'),
                                      ({'eligible': False, 'reason': 'RESET_SCOPE_CHANGED'}, 'RESET_SCOPE_CHANGED'),
                                      ({'eligible': False, 'reason': 'RESET_EMERGENCY_ACTIVE'}, 'RESET_EMERGENCY_ACTIVE')):
            with self.subTest(expected=expected):
                ctl = object.__new__(c.Controller)
                ctl.retry_admitted = True
                ctl.capture_reset_scope({'resetScope': reset_scope()})
                before = dict(ctl.expected_reset)
                page = {'readiness': {'runtimeClear': False, 'apiAccess': True},
                        'resetScope': {**reset_scope(), **patch_value}}
                calls = []
                ctl.api = lambda *args: calls.append(args) or page
                with self.assertRaisesRegex(RuntimeError, expected): ctl.recheck_start_blockers(10**13)
                self.assertEqual(ctl.reset_refusal, expected)
                self.assertEqual(ctl.expected_reset, before)
                self.assertEqual([call[0] for call in calls], ['GET'])

    def test_reset_409_is_final_and_only_busy_or_transport_can_retry(self):
        import io
        for code in ('RESET_SCOPE_CHANGED', 'RESET_EMERGENCY_ACTIVE', 'RESET_BUSY'):
            ctl = object.__new__(c.Controller)
            ctl.retry_admitted = True
            ctl.capture_reset_scope({'resetScope': reset_scope()})
            def api(*args):
                raise c.urllib.error.HTTPError('http://fixture', 409, 'SECRET_FIXTURE', {},
                    io.BytesIO(json.dumps({'error': code, 'secret': 'SECRET_FIXTURE'}).encode()))
            ctl.api = api
            if code == 'RESET_BUSY':
                ctl.send_stale_reset()
                self.assertFalse(getattr(ctl, 'stale_reset_ok', False))
            else:
                with self.assertRaisesRegex(RuntimeError, code): ctl.send_stale_reset()
                self.assertEqual(ctl.reset_refusal, code)

    def test_retry_reset_requires_worker_scope_and_never_falls_back_to_bare_reset(self):
        ctl = object.__new__(c.Controller)
        ctl.retry_admitted = True
        with self.assertRaisesRegex(RuntimeError, 'RESET_SCOPE_UNAVAILABLE'):
            ctl.capture_reset_scope({'startReady': True, 'readiness': {'runtimeClear': True}})
        with self.assertRaisesRegex(RuntimeError, 'RESET_SCOPE_UNAVAILABLE'): ctl.send_stale_reset()

    def test_record_preflight_keeps_only_check_and_error_class(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            state = Path(tmp)/'paper'
            (state/('a'*32)).mkdir(parents=True)
            ctl = object.__new__(c.Controller)
            ctl.state = state
            ctl.b = SimpleNamespace(atomic=FakeBroker.atomic, directory=FakeBroker.directory)
            try:
                raise RuntimeError('sensitive path /var/lib/secret')
            except RuntimeError as error:
                ctl.record_preflight({'id': 'a'*32}, 'container', error)
            saved = json.loads((state/('a'*32)/'preflight.json').read_bytes())
            self.assertEqual(saved, {'id': 'a'*32, 'check': 'container', 'error': 'RuntimeError'})
            ctl.record_preflight({'id': 'a'*32}, 'container', RuntimeError('fixture'), 'env')
            saved = json.loads((state/('a'*32)/'preflight.json').read_bytes())
            self.assertEqual(saved, {'id': 'a'*32, 'check': 'container', 'error': 'RuntimeError', 'detail': 'env'})

    def test_approve_retry_op_writes_the_permit_only_for_a_clean_failure(self):
        def fixture(root, stop_status='clean_stopped', requires_review=False):
            ctl = object.__new__(c.Controller)
            ctl.b, ctl.state = FakeBroker, root
            record = initialize(ctl)
            record['status'] = 'failed_requires_review'
            run = {'id': record['id'], 'status': 'failed_requires_review'}
            ctl.diagnose = lambda: {'run': run, 'stop': {'status': stop_status},
                                    'requires_review': requires_review}
            ctl.current = lambda: record
            ctl.locked = lambda name: contextlib.nullcontext()
            return ctl, record
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            ctl, record = fixture(Path(tmp))
            self.assertEqual(ctl.approve_retry(record['id']), {'approved': record['id']})
            saved = json.loads((Path(tmp)/record['id']/'retry-approved.json').read_text())
            self.assertEqual(saved, {'id': record['id']})
            # A second approval is refused: the permit is single-use.
            with self.assertRaises(RuntimeError): ctl.approve_retry(record['id'])
        for patch in ({'stop_status': 'failed_state_unknown'}, {'requires_review': True}):
            with self.subTest(**patch), tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
                ctl, record = fixture(Path(tmp), **patch)
                with self.assertRaises(RuntimeError): ctl.approve_retry(record['id'])
                self.assertFalse((Path(tmp)/record['id']/'retry-approved.json').exists())
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            ctl, record = fixture(Path(tmp))
            with self.assertRaises(RuntimeError): ctl.approve_retry('b'*32)

    def test_revoke_retry_removes_only_an_unconsumed_permit(self):
        def fixture(root):
            ctl = object.__new__(c.Controller)
            ctl.b, ctl.state = FakeBroker, root
            record = initialize(ctl)
            record['status'] = 'failed_requires_review'
            ctl.current = lambda: record
            ctl.locked = lambda name: contextlib.nullcontext()
            return ctl, record
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            ctl, record = fixture(Path(tmp))
            folder = Path(tmp)/record['id']
            FakeBroker.atomic(folder/'retry-approved.json', {'id': record['id']})
            self.assertEqual(ctl.revoke_retry(), {'revoked': record['id']})
            self.assertFalse((folder/'retry-approved.json').exists())
            # Nothing left to withdraw: a second revoke is refused.
            with self.assertRaises(Exception): ctl.revoke_retry()
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            ctl, record = fixture(Path(tmp))
            folder = Path(tmp)/record['id']
            FakeBroker.atomic(folder/'retry-approved.json', {'id': record['id']})
            FakeBroker.atomic(folder/'retry-consumed.json', {'id': record['id']})
            with self.assertRaises(RuntimeError): ctl.revoke_retry()
            self.assertTrue((folder/'retry-approved.json').exists())
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            ctl, record = fixture(Path(tmp))
            record['status'] = 'completed'
            with self.assertRaises(RuntimeError): ctl.revoke_retry()

    def test_release_cutoff_stops_only_armed_timers_for_a_terminal_record(self):
        def fixture(root, status='failed_requires_review'):
            ctl = object.__new__(c.Controller)
            ctl.b, ctl.state = FakeBroker, root
            record = initialize(ctl)
            record['status'] = status
            ctl.current = lambda: record
            calls = []
            ctl.system = lambda *args: calls.append(args)
            return ctl, record, calls
        def show(states):
            def fake(args, **kwargs):
                unit = args[2]
                return ('ActiveState=%s\nJob=\n' % states[unit]).encode()
            return fake
        states = {c.SERVICE: 'inactive', c.CUTOFF: 'inactive',
                  c.cutoff_timer('30m'): 'active', c.cutoff_timer('2h'): 'inactive',
                  c.cutoff_timer('6h'): 'inactive', c.cutoff_timer('24h'): 'inactive'}
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            ctl, record, calls = fixture(Path(tmp))
            with patch.object(c.subprocess, 'check_output', show(states)):
                self.assertEqual(ctl.release_cutoff(), {'released': [c.cutoff_timer('30m')], 'run': record['id']})
            self.assertEqual(calls, [('stop', c.cutoff_timer('30m'))])
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            ctl, record, calls = fixture(Path(tmp), status='in_progress')
            with patch.object(c.subprocess, 'check_output', show(states)):
                with self.assertRaises(RuntimeError): ctl.release_cutoff()
            self.assertEqual(calls, [])
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            ctl, record, calls = fixture(Path(tmp))
            live = dict(states, **{c.SERVICE: 'active'})
            with patch.object(c.subprocess, 'check_output', show(live)):
                with self.assertRaises(RuntimeError): ctl.release_cutoff()
            self.assertEqual(calls, [])

    def test_diagnostic_summary_accepts_a_run_without_backup(self):
        import io
        script = Path(__file__).parents[2]/'docker/ssh-paper-status.sh'
        renderer = script.read_text().split("<<'PYCODE'", 1)[1].split('\n', 1)[1].rsplit('\nPYCODE', 1)[0]
        payload = {
            'run': {'id': 'a'*32, 'status': 'failed_requires_review', 'duration': '6h'},
            'stop': {'id': 'a'*32, 'status': 'failed_state_unknown', 'errors': ['PREFLIGHT_INCOMPLETE']},
            'requires_review': True,
            'diagnostics': {'stage': None, 'maintenance': True, 'backup_verified': False,
                'oom_killed': False, 'exit_code': 0, 'healthcheck_exit': None, 'http_status': None,
                'deltas': None},
        }
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            path = Path(tmp)/'response'
            def render():
                path.write_text(json.dumps(payload))
                output = io.StringIO()
                with patch.object(c.sys, 'argv', ['summary', str(path), 'diagnose', str(script.with_name('paper-fixed-reason.py'))]), contextlib.redirect_stdout(output):
                    exec(compile(renderer, 'summary', 'exec'), {})
                return output.getvalue()
            output = render()
            self.assertIn('PREFLIGHT_INCOMPLETE', output)
            self.assertIn('not taken', output)
            self.assertIn('unavailable', output)
            payload['diagnostics']['preflight'] = {'check': 'container', 'error': 'RuntimeError'}
            self.assertIn('check=container, error=RuntimeError', render())
            payload['diagnostics']['preflight'] = {'check': 'secret-fixture', 'error': 'RuntimeError'}
            with self.assertRaises(SystemExit):
                render()
            payload['diagnostics']['preflight'] = {'check': 'container', 'error': 'RuntimeError', 'detail': 'env'}
            self.assertIn('check=container, error=RuntimeError, detail=env', render())
            payload['diagnostics']['preflight'] = {'check': 'container', 'error': 'RuntimeError', 'detail': 'secret-fixture'}
            with self.assertRaises(SystemExit):
                render()
            payload['diagnostics']['preflight'] = {'check': 'ledger', 'error': 'RuntimeError', 'detail': 'env'}
            with self.assertRaises(SystemExit):
                render()
            payload['diagnostics']['preflight'] = None
            payload['diagnostics']['market'] = {'source': 'GeckoTerminal', 'lastSuccessAt': None, 'reason': 'UPSTREAM_TIMEOUT'}
            self.assertIn('source=GeckoTerminal, lastSuccessAt=None, reason=UPSTREAM_TIMEOUT', render())
            payload['diagnostics']['market'] = {'source': 'GeckoTerminal', 'lastSuccessAt': None, 'reason': 'free text'}
            with self.assertRaises(SystemExit):
                render()
            payload['diagnostics']['market'] = None
            payload['diagnostics']['preflight'] = None
            host = {'restart_disabled': True, 'paper': True, 'fault_marker': True,
                'timer_active': False, 'timer_elapsed': False, 'timer_next_scheduled': False,
                'timer_job_pending': False, 'sequence': 6, 'sha': 'a'*40,
                'ledger_status': 'prepared_stopped', 'paper_gate': 'in_progress',
                'container_status': 'created', 'controller_sha256': 'a'*64, 'broker_sha256': 'b'*64,
                'broker_failure': None,
                'container_checks': {'state': True, 'restart_user': True, 'env': True, 'ports': False,
                                     'memory': True, 'label': True, 'image': True}}
            payload['diagnostics']['host'] = host
            self.assertIn('ports=NG', render())
            host['container_checks']['ports'] = 'yes'
            with self.assertRaises(SystemExit):
                render()
            # Differences claimed without a verified backup are a lie.
            payload['diagnostics']['deltas'] = {pair: {'starts': 0, 'orders': 0, 'fills': 0}
                                                 for pair in ('SUI_USDC', 'WAL_USDC')}
            with self.assertRaises(SystemExit):
                render()
            payload['diagnostics']['deltas'] = None
            payload['stop']['errors'] = ['secret-fixture-do-not-log']
            with self.assertRaises(SystemExit):
                render()

    def test_host_diagnostic_reports_deployment_gate_timer_and_versions(self):
        import re
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            root = Path(tmp)
            FakeBroker.atomic(root/'ledger.json', {'status': 'prepared_stopped', 'sequence': 5, 'sha': 'a'*40})
            FakeBroker.atomic(root/'paper-check.json', {'status': 'in_progress'})
            ctl = object.__new__(c.Controller)
            ctl.b = SimpleNamespace(STATE=root, SHA=re.compile(r'[a-f0-9]{40}'), decode=json.loads,
                read_trusted=FakeBroker.read_trusted, __file__=c.__file__)
            container = {'State': {'Status': 'exited'}, 'HostConfig': {'RestartPolicy': {'Name': 'no'}},
                         'Config': {'Env': ['MODE=PAPER']}}
            for next_time in ('0', 'infinity', '1min'):
                response = ('ActiveState=active\nSubState=elapsed\nNextElapseUSecMonotonic='+next_time+'\nNextElapseUSecRealtime=\nJob=\n').encode()
                with patch.object(c.subprocess, 'check_output', return_value=response):
                    result = ctl.diagnostic_host(container)
                self.assertEqual(result['timer_next_scheduled'], next_time == '1min')
            self.assertEqual(result['sequence'], 5)
            self.assertEqual(result['paper_gate'], 'in_progress')
            self.assertTrue(result['timer_elapsed'])
            self.assertFalse(result['fault_marker'])
            self.assertEqual(len(result['controller_sha256']), 64)
            self.assertIsNone(result['broker_failure'])

    def test_host_diagnostic_reports_broker_last_failure(self):
        import re
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            root = Path(tmp)
            FakeBroker.atomic(root/'ledger.json', {'status': 'prepared_stopped', 'sequence': 5, 'sha': 'a'*40})
            FakeBroker.atomic(root/'paper-check.json', {'status': 'in_progress'})
            ctl = object.__new__(c.Controller)
            ctl.b = SimpleNamespace(STATE=root, SHA=re.compile(r'[a-f0-9]{40}'), decode=json.loads,
                read_trusted=FakeBroker.read_trusted, __file__=c.__file__,
                PRE_TRANSACTION_STAGES=('directories', 'lock', 'paper-gate'))
            container = {'State': {'Status': 'exited'}, 'HostConfig': {'RestartPolicy': {'Name': 'no'}},
                         'Config': {'Env': ['MODE=PAPER']}}
            response = b'ActiveState=active\nSubState=elapsed\nNextElapseUSecMonotonic=0\nNextElapseUSecRealtime=\nJob=\n'
            def diagnose():
                with patch.object(c.subprocess, 'check_output', return_value=response):
                    return ctl.diagnostic_host(container)
            # No record on the host: the field is simply absent data.
            self.assertIsNone(diagnose()['broker_last_failure'])
            # A well-formed record is surfaced with the version dropped.
            FakeBroker.atomic(root/'last-failure.json', {'version': 1, 'at': 1794115200,
                'operation': 'deploy', 'sha': 'c'*40, 'code': 'PAPER_DEPLOY_PERMIT_MISSING'})
            self.assertEqual(diagnose()['broker_last_failure'],
                {'at': 1794115200, 'operation': 'deploy', 'sha': 'c'*40, 'code': 'PAPER_DEPLOY_PERMIT_MISSING'})
            # A whitelisted OS_ERROR detail (errno + fixed stage) is
            # surfaced with the record; anything beyond those two
            # fields degrades the record to None.
            FakeBroker.atomic(root/'last-failure.json', {'version': 1, 'at': 1794115200,
                'operation': 'deploy', 'sha': 'c'*40, 'code': 'OS_ERROR',
                'detail': {'errno': 11, 'stage': 'lock'}})
            self.assertEqual(diagnose()['broker_last_failure'],
                {'at': 1794115200, 'operation': 'deploy', 'sha': 'c'*40, 'code': 'OS_ERROR',
                 'detail': {'errno': 11, 'stage': 'lock'}})
            for detail in ({'errno': 11, 'stage': 'somewhere-else'},
                           {'errno': 11, 'stage': 'lock', 'message': 'do-not-log'},
                           {'errno': '11', 'stage': 'lock'}):
                FakeBroker.atomic(root/'last-failure.json', {'version': 1, 'at': 1794115200,
                    'operation': 'deploy', 'sha': 'c'*40, 'code': 'OS_ERROR', 'detail': detail})
                self.assertIsNone(diagnose()['broker_last_failure'], detail)
            # Malformed records degrade to None; the diagnosis itself
            # still succeeds (the record is best-effort evidence).
            for value in (
                    {'version': 1, 'at': 1794115200, 'operation': 'deploy', 'sha': 'c'*40,
                     'code': 'not-a-public-code'},
                    {'version': 1, 'at': 1794115200, 'operation': 'deploy', 'sha': 'c'*40,
                     'code': 'PAPER_DEPLOY_PERMIT_MISSING', 'extra': True},
                    {'version': 2, 'at': 1794115200, 'operation': 'deploy', 'sha': 'c'*40,
                     'code': 'PAPER_DEPLOY_PERMIT_MISSING'}):
                FakeBroker.atomic(root/'last-failure.json', value)
                result = diagnose()
                self.assertIsNone(result['broker_last_failure'], value)
                self.assertEqual(result['sequence'], 5)

    def test_host_diagnostic_reports_broker_lock_holder_detail(self):
        import re
        from types import SimpleNamespace
        broker_spec = importlib.util.spec_from_file_location(
            'broker', Path(__file__).parents[1]/'broker'/'broker.py')
        broker = importlib.util.module_from_spec(broker_spec)
        broker_spec.loader.exec_module(broker)
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            root = Path(tmp)
            FakeBroker.atomic(root/'ledger.json', {'status': 'prepared_stopped', 'sequence': 5, 'sha': 'a'*40})
            FakeBroker.atomic(root/'paper-check.json', {'status': 'in_progress'})
            ctl = object.__new__(c.Controller)
            ctl.b = SimpleNamespace(STATE=root, SHA=re.compile(r'[a-f0-9]{40}'), decode=json.loads,
                read_trusted=FakeBroker.read_trusted, __file__=c.__file__,
                PRE_TRANSACTION_STAGES=broker.PRE_TRANSACTION_STAGES,
                valid_lock_holder=broker.valid_lock_holder)
            container = {'State': {'Status': 'exited'}, 'HostConfig': {'RestartPolicy': {'Name': 'no'}},
                         'Config': {'Env': ['MODE=PAPER']}}
            response = b'ActiveState=active\nSubState=elapsed\nNextElapseUSecMonotonic=0\nNextElapseUSecRealtime=\nJob=\n'
            def diagnose():
                with patch.object(c.subprocess, 'check_output', return_value=response):
                    return ctl.diagnostic_host(container)
            base = {'version': 1, 'at': 1794115200, 'operation': 'deploy', 'sha': 'c'*40, 'code': 'OS_ERROR'}
            # A lock-contention detail naming its holder — or the
            # explicit unknown — is surfaced with the record.
            for holder in ({'role': 'controller', 'operation': 'prod-run', 'pid': 4242, 'at': 1794115200},
                           'unknown'):
                FakeBroker.atomic(root/'last-failure.json',
                                  {**base, 'detail': {'errno': 11, 'stage': 'lock', 'holder': holder}})
                self.assertEqual(diagnose()['broker_last_failure']['detail']['holder'], holder)
            # A holder on any other stage/errno, or a malformed one,
            # is beyond the whitelist: the record degrades to None.
            for detail in ({'errno': 11, 'stage': 'directories', 'holder': 'unknown'},
                           {'errno': 13, 'stage': 'lock', 'holder': 'unknown'},
                           {'errno': 11, 'stage': 'lock',
                            'holder': {'role': 'nobody', 'operation': 'prod-run', 'pid': 4242, 'at': 1794115200}},
                           {'errno': 11, 'stage': 'lock', 'holder': 'a-process-name'}):
                FakeBroker.atomic(root/'last-failure.json', {**base, 'detail': detail})
                self.assertIsNone(diagnose()['broker_last_failure'], detail)

    @unittest.skipUnless(os.name == 'posix', 'mocked shell pipeline runs on Linux')
    def test_actions_logs_equal_validated_summary_and_never_echo_secrets(self):
        script = Path(__file__).parents[2]/'docker/ssh-paper-status.sh'
        payload = {'run': {'id': 'a'*32, 'status': 'failed_requires_review'},
            'stop': {'id': 'a'*32, 'status': 'clean_stopped'}, 'requires_review': False,
            'diagnostics': {'stage': 'worker-readiness', 'maintenance': True, 'backup_verified': True,
                'oom_killed': False, 'exit_code': 0, 'healthcheck_exit': 0, 'http_status': None,
                'deltas': {pair: {'starts': 0, 'orders': 0, 'fills': 0} for pair in ('SUI_USDC', 'WAL_USDC')},
                'runtime': {pair: {'running': False, 'emergency': False, 'error': 'API_CANCELLED',
                    'before_error': 'API_CANCELLED'} for pair in ('SUI_USDC', 'WAL_USDC')},
                'selected_pair': 'SUI_USDC'}}
        with tempfile.TemporaryDirectory(dir=script.parent) as tmp:
            root = Path(tmp)
            (root/'bin').mkdir(); (root/'runner').mkdir()
            for name, body in (
                ('ssh-keygen', '#!/bin/sh\nprintf "%s" "secret-key-output"\n'),
                ('ssh', '#!/bin/sh\ncat >/dev/null\ncat "$MOCK_RESPONSE"\nprintf "%s" "secret-ssh-stderr" >&2\n')):
                path = root/'bin'/name
                path.write_text(body); path.chmod(0o755)
            env = {**os.environ, 'PATH': str(root/'bin')+':'+os.environ['PATH'],
                'RUNNER_TEMP': str(root/'runner'), 'VPS_HOST': 'fixture.invalid',
                'VPS_USER': 'suiba-deploy', 'VPS_PORT': '22', 'VPS_SSH_KEY': 'secret-key-fixture',
                'VPS_KNOWN_HOSTS': 'fixture-only', 'MOCK_RESPONSE': str(root/'response'),
                'PAPER_STATUS_CONFIRMATION': 'CHECK-PAPER-DIAGNOSTICS',
                'GITHUB_STEP_SUMMARY': str(root/'summary')}
            for valid in (True, False):
                if not valid:
                    payload['diagnostics']['runtime']['SUI_USDC']['error'] = 'secret-response-fixture'
                (root/'response').write_text(json.dumps(payload))
                (root/'summary').write_text('')
                result = c.subprocess.run(['/bin/bash', str(script)], env=env, text=True,
                                          capture_output=True, timeout=15)
                summary = (root/'summary').read_text()
                self.assertEqual(result.returncode == 0, valid)
                self.assertEqual(result.stdout, summary)
                if valid:
                    self.assertIn('before-run error=API_CANCELLED', result.stdout)
                else:
                    self.assertEqual(result.stdout, '')
                self.assertNotIn('secret-', result.stdout+result.stderr+summary)
                self.assertEqual(list((root/'runner').iterdir()), [])

    def test_normal_api_failure_docker_hang_oom_and_db_failure(self):
        for failure in (None, 'api', 'stop', 'daemon', 'oom', 'db'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory(prefix='paper-check-test-', dir=Path(__file__).parent) as root:
                ctl = object.__new__(c.Controller)
                ctl.b, ctl.state = FakeBroker, Path(root)
                ctl.record = Path(root)/'run.json'
                initialize(ctl)
                calls = []
                class Docker:
                    def call(self, args, **kwargs):
                        calls.append(args)
                        if failure == 'daemon' or (failure == 'stop' and args[0] == 'stop'):
                            raise TimeoutError()
                        return ''
                ctl.docker = Docker()
                def api(*args):
                    calls.append(['api'])
                    if failure == 'api':
                        raise TimeoutError()
                ctl.api = api
                ctl.inspect = lambda: {'State': {'Running': False, 'ExitCode': 0, 'OOMKilled': failure == 'oom'}}
                ctl.maintenance = lambda value: calls.append(['maintenance', value])
                class Helper:
                    def helper(self, *args):
                        if failure == 'db':
                            raise RuntimeError()
                ctl.helper = lambda: (Helper(), 'fixture')
                ctl.verify_sui = lambda: None
                good = ctl.stop()
                self.assertEqual(good, failure in (None, 'api'))
                self.assertTrue(any(a[0] == 'stop' for a in calls))
                self.assertIn(['maintenance', True], calls)
                receipt = json.loads((Path(root)/'stop.json').read_text())
                self.assertEqual(receipt['status'], 'clean_stopped' if good else 'failed_state_unknown')

    def test_health_starting_healthy_unhealthy_timeout(self):
        for outcome in ('healthy', 'unhealthy', 'timeout'):
            ctl = object.__new__(c.Controller)
            values = iter(['starting', 'healthy' if outcome == 'healthy' else 'unhealthy'])
            calls = []
            ctl.inspect = lambda: {'State': {'Running': True, 'OOMKilled': False, 'Health': {'Status': next(values)}}, 'RestartCount': 0}
            ctl.api = lambda *a: calls.append(a) or {'startReady': True, 'readiness': {'ledger': True, 'secret': 'fixture'}}
            with patch.object(c.time, 'monotonic', side_effect=[0, 0, 61] if outcome == 'timeout' else [0, 0, 1]), patch.object(c.time, 'time', return_value=0), patch.object(c.time, 'sleep'):
                if outcome == 'healthy':
                    self.assertTrue(ctl.wait_ready(100000)['startReady'])
                    self.assertEqual(ctl.readiness, {'health': 'healthy', 'ledger': True})
                    self.assertEqual(len(calls), 1)
                else:
                    with self.assertRaises(RuntimeError): ctl.wait_ready(100000)
                    self.assertEqual(calls, [])

    def test_readiness_reset_only_for_retry_admitted_starts(self):
        stale = {'startReady': False, 'readiness': {'apiAccess': False, 'runtimeClear': False, 'ledger': True}, 'resetScope': reset_scope()}
        ready = {'startReady': True, 'readiness': {'apiAccess': True, 'runtimeClear': True, 'ledger': True}, 'resetScope': reset_scope(pending=False)}
        for admitted, pages, clock, expect in (
                (True, [stale, stale, ready], [0, 0, 1, 2], 1),
                (True, [ready], [0, 0], 0),
                (False, [stale, stale], [0, 0, 61], 0)):
            with self.subTest(admitted=admitted, pages=len(pages)):
                ctl = object.__new__(c.Controller)
                ctl.inspect = lambda: {'State': {'Running': True, 'OOMKilled': False, 'Health': {'Status': 'healthy'}}, 'RestartCount': 0}
                ctl.retry_admitted = admitted
                calls = []
                page_iter = iter(pages)
                def api(method, path, value=None):
                    calls.append((method, path, value))
                    if path == '/api/control': return {'running': False}
                    return next(page_iter)
                ctl.api = api
                with patch.object(c.time, 'monotonic', side_effect=clock), patch.object(c.time, 'time', return_value=0), patch.object(c.time, 'sleep'):
                    if expect or len(pages) == 1:
                        self.assertTrue(ctl.wait_ready(100000)['startReady'])
                    else:
                        with self.assertRaises(RuntimeError): ctl.wait_ready(100000)
                resets = [x for x in calls if x[1] == '/api/control']
                self.assertEqual(len(resets), expect)
                if expect:
                    self.assertEqual(resets[0][2], {'command': 'reset', 'expectedReset': {key: value for key, value in reset_scope().items() if key not in ('eligible', 'reason', 'pending')}})
                    self.assertTrue(ctl.readiness['staleReset'])
        # A reset send that fails is resent on the next poll until
        # one lands (the seq-10 run lost its readiness window to a
        # single-shot send that never took effect); attempts are
        # counted either way.
        ctl = object.__new__(c.Controller)
        ctl.inspect = lambda: {'State': {'Running': True, 'OOMKilled': False, 'Health': {'Status': 'healthy'}}, 'RestartCount': 0}
        ctl.retry_admitted = True
        calls = []
        page_iter = iter([stale, stale, ready])
        attempts = {'n': 0}
        def flaky_api(method, path, value=None):
            calls.append((method, path, value))
            if path == '/api/control':
                attempts['n'] += 1
                if attempts['n'] == 1: raise RuntimeError('send failed')
                return {'running': False}
            return next(page_iter)
        ctl.api = flaky_api
        with patch.object(c.time, 'monotonic', side_effect=[0, 0, 1, 2, 3]), patch.object(c.time, 'time', return_value=0), patch.object(c.time, 'sleep'):
            self.assertTrue(ctl.wait_ready(100000)['startReady'])
        self.assertEqual(ctl.stale_reset_attempts, 2)
        self.assertTrue(ctl.stale_reset_ok)

    def test_lost_reset_reply_is_confirmed_with_the_same_scope_even_when_readiness_is_clear(self):
        ctl = object.__new__(c.Controller)
        ctl.retry_admitted = True
        ctl.inspect = lambda: {'State': {'Running': True, 'OOMKilled': False, 'Health': {'Status': 'healthy'}}, 'RestartCount': 0}
        stale = {'startReady': False, 'readiness': {'runtimeClear': False}, 'resetScope': reset_scope()}
        ready = {'startReady': True, 'readiness': {'runtimeClear': True, 'apiAccess': True}, 'resetScope': reset_scope(pending=False)}
        pages = iter([stale, ready, ready])
        sent = []
        def api(method, path, value=None):
            if method == 'GET': return next(pages)
            sent.append(value)
            if len(sent) == 1: raise RuntimeError('SECRET_FIXTURE lost reply after commit')
            return {'running': False}
        ctl.api = api
        with patch.object(c.time, 'sleep'):
            self.assertTrue(ctl.wait_ready(10**13)['startReady'])
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0], sent[1])
        self.assertIn('expectedReset', sent[0])
        self.assertTrue(ctl.stale_reset_ok)

    def test_market_fresh_waits_for_the_first_success(self):
        fresh = {'source': 'GeckoTerminal', 'lastSuccessAt': 1000}
        cold = {'source': 'GeckoTerminal', 'lastSuccessAt': None}
        # Already fresh: returns on the passed-in summary, never polls.
        ctl = object.__new__(c.Controller)
        def forbidden(*a): raise AssertionError('must not poll')
        ctl.api = forbidden
        with patch.object(c.time, 'time', return_value=1.0):
            ctl.wait_market_fresh(fresh, 10**13)
        # Cold start (no success recorded yet) then a success: the
        # wait polls instead of dying on the None like the old
        # single-shot check did.
        ctl = object.__new__(c.Controller)
        calls = []
        pages = iter([{'summary': {'marketData': cold}}, {'summary': {'marketData': fresh}}])
        ctl.api = lambda *a: calls.append(a) or next(pages)
        with patch.object(c.time, 'time', return_value=1.0), patch.object(c.time, 'sleep'):
            ctl.wait_market_fresh(cold, 10**13)
        self.assertEqual(len(calls), 2)
        # The wait keeps the last observed market as failure evidence.
        self.assertEqual(ctl.market, {'source': 'GeckoTerminal', 'lastSuccessAt': 1000, 'reason': None})
        # Evidence is whitelisted: a free-text reason is dropped, a
        # code-shaped one is kept.
        ctl.note_market({'source': 'GeckoTerminal', 'lastSuccessAt': None, 'reason': 'fetch failed (secret)'})
        self.assertEqual(ctl.market, {'source': 'GeckoTerminal', 'lastSuccessAt': None, 'reason': None})
        ctl.note_market({'source': 'GeckoTerminal', 'lastSuccessAt': 500, 'reason': 'UPSTREAM_TIMEOUT'})
        self.assertEqual(ctl.market['reason'], 'UPSTREAM_TIMEOUT')
        # Never fresh: the two-minute deadline rejects the run.
        ctl = object.__new__(c.Controller)
        ctl.api = lambda *a: {'summary': {'marketData': cold}}
        with patch.object(c.time, 'monotonic', side_effect=[0, 0, 121]), patch.object(c.time, 'time', return_value=1.0), patch.object(c.time, 'sleep'):
            with self.assertRaises(RuntimeError): ctl.wait_market_fresh(cold, 10**13)
        # A DeepBook deployment waits for the DeepBook source, and a
        # GeckoTerminal summary does not satisfy it.
        ctl = object.__new__(c.Controller)
        ctl.expected_source = 'DeepBook'
        ctl.api = lambda *a: (_ for _ in ()).throw(AssertionError('must not poll'))
        with patch.object(c.time, 'time', return_value=1.0):
            ctl.wait_market_fresh({'source': 'DeepBook', 'lastSuccessAt': 1000}, 10**13)
        ctl.api = lambda *a: {'summary': {'marketData': fresh}}
        with patch.object(c.time, 'monotonic', side_effect=[0, 0, 121]), patch.object(c.time, 'time', return_value=1.0), patch.object(c.time, 'sleep'):
            with self.assertRaises(RuntimeError): ctl.wait_market_fresh(fresh, 10**13)

    def test_release_timeout_retires_helper_before_relatch(self):
        for failure in ('start', 'daemon', None):
            with tempfile.TemporaryDirectory(prefix='paper-check-test-', dir=Path(__file__).parent) as root:
                ctl = object.__new__(c.Controller)
                ctl.b, ctl.state = FakeBroker, Path(root)
                initialize(ctl)
                FakeBroker.DATA = 'fixture-data'
                events = []
                class Docker:
                    def call(self, args, **kwargs):
                        events.append(args[0])
                        if args[0] == 'start' and failure:
                            raise TimeoutError()
                        if args[0] == 'rm' and failure == 'daemon':
                            raise TimeoutError()
                        if args[0] == 'inspect':
                            return '[{"State":{"Running":false,"ExitCode":0,"OOMKilled":false}}]'
                        return ''
                ctl.docker = Docker()
                class Helper:
                    def helper(self, *args): events.append('relatch')
                ctl.helper = lambda: (Helper(), 'fixture')
                if failure:
                    with self.assertRaises(TimeoutError): ctl.maintenance(False)
                else: ctl.maintenance(False)
                if failure == 'daemon':
                    with self.assertRaises(TimeoutError): ctl.maintenance(True)
                    self.assertNotIn('relatch', events)
                    self.assertFalse(json.loads((Path(root)/'release-helper.json').read_text())['retired'])
                else:
                    ctl.maintenance(True)
                    self.assertLess(events.index('rm'), events.index('relatch'))
                    self.assertTrue(json.loads((Path(root)/'release-helper.json').read_text())['retired'])
                # The delayed start target is removed, rather than an untracked
                # running helper able to unlink the newly restored latch.
                self.assertIn('create', events)
                self.assertIn('rm', events)

    def test_termination_failure_and_survival_are_latched(self):
        for failure in ('signal', 'alive'):
            with tempfile.TemporaryDirectory(prefix='paper-check-test-', dir=Path(__file__).parent) as root:
                ctl = object.__new__(c.Controller)
                ctl.b, ctl.state = FakeBroker, Path(root)
                record = initialize(ctl)
                ctl.exited = lambda r: failure != 'alive'
                def terminate(record): raise TimeoutError()
                ctl.terminate = terminate
                ctl.docker = type('Docker', (), {'call': lambda *args, **kwargs: ''})()
                ctl.api = lambda *a: None
                ctl.inspect = lambda: {'State': {'Running': False, 'ExitCode': 0, 'OOMKilled': False}}
                ctl.maintenance = lambda value: None
                ctl.helper = lambda: (type('Helper', (), {'helper': lambda *a: None})(), 'fixture')
                ctl.verify_sui = lambda: None
                self.assertFalse(ctl.stop())
                self.assertEqual(json.loads((ctl.state/'stop.json').read_text())['status'], 'failed_state_unknown')
                # Later successful cleanup must not erase the signal failure.
                ctl.terminate = lambda r: True
                ctl.exited = lambda r: True
                self.assertFalse(ctl.stop())
                for operation in ('unlatch', 'worker-start', 'arm', 'paper-start'):
                    with self.assertRaises(RuntimeError): ctl.guard(operation, lambda: self.fail('mutation admitted after stop'))

    def test_self_stop_is_pending_until_post_stop_confirms_exit(self):
        with tempfile.TemporaryDirectory(prefix='paper-check-test-', dir=Path(__file__).parent) as root:
            ctl = object.__new__(c.Controller)
            ctl.b, ctl.state = FakeBroker, Path(root)
            record = initialize(ctl)
            record['controller']['pid'] = os.getpid()
            ctl.b.atomic(ctl.record, record)
            ctl.exited = lambda r: False
            ctl.docker = type('Docker', (), {'call': lambda *a, **k: ''})()
            ctl.api = lambda *a: None
            ctl.inspect = lambda: {'State': {'Running': False, 'ExitCode': 0, 'OOMKilled': False}}
            ctl.maintenance = lambda value: None
            ctl.helper = lambda: (type('Helper', (), {'helper': lambda *a: None})(), 'fixture')
            ctl.verify_sui = lambda: None
            self.assertTrue(ctl.stop(own=True, source='normal'))
            self.assertEqual(json.loads((ctl.state/'stop.json').read_text())['status'], 'worker_stopped_pending_controller_exit')
            record['status'] = 'finishing'; ctl.b.atomic(ctl.record, record)
            ctl.exited = lambda r: True
            ctl.quiescent = lambda: None
            self.assertTrue(ctl.stop(source='post-stop'))
            self.assertEqual(ctl.current()['status'], 'completed')
            self.assertEqual(json.loads((ctl.state/'stop.json').read_text())['status'], 'clean_stopped')
            ctl.fault(ctl.current(), 'LATE_STOP_FAILURE')
            self.assertFalse(ctl.stop())

    def test_cutoff_defers_to_a_normal_completion_in_flight(self):
        # Regression (2026-11-07): the 30m run completed monitoring
        # and its clean stop, but the cutoff timer fired during
        # finalization and its cleanup demoted the run to
        # failed_requires_review — only post-stop may complete a
        # run. A cutoff that finds the run's own normal stop in
        # flight must defer; one that finds no stop still backstops.
        with tempfile.TemporaryDirectory(prefix='paper-check-test-', dir=Path(__file__).parent) as root:
            ctl = object.__new__(c.Controller)
            ctl.b, ctl.state = FakeBroker, Path(root)
            record = initialize(ctl)
            record['controller']['pid'] = os.getpid()
            ctl.b.atomic(ctl.record, record)
            ctl.exited = lambda r: False
            ctl.docker = type('Docker', (), {'call': lambda *a, **k: ''})()
            ctl.api = lambda *a: None
            ctl.inspect = lambda: {'State': {'Running': False, 'ExitCode': 0, 'OOMKilled': False}}
            ctl.maintenance = lambda value: None
            ctl.helper = lambda: (type('Helper', (), {'helper': lambda *a: None})(), 'fixture')
            ctl.verify_sui = lambda: None
            self.assertTrue(ctl.stop(own=True, source='normal'))
            record['status'] = 'finishing'; ctl.b.atomic(ctl.record, record)
            ctl.exited = lambda r: True
            ctl.quiescent = lambda: None
            # The timer fires mid-finalization: it must not touch
            # the record or the receipt.
            self.assertTrue(ctl.stop(source='cutoff'))
            self.assertEqual(ctl.current()['status'], 'finishing')
            self.assertEqual(json.loads((ctl.state/'stop.json').read_text())['status'],
                             'worker_stopped_pending_controller_exit')
            # Post-stop then completes the run as designed.
            self.assertTrue(ctl.stop(source='post-stop'))
            self.assertEqual(ctl.current()['status'], 'completed')
        # No normal stop in flight: the cutoff still performs its
        # backstop cleanup and the run cannot complete.
        with tempfile.TemporaryDirectory(prefix='paper-check-test-', dir=Path(__file__).parent) as root:
            ctl = object.__new__(c.Controller)
            ctl.b, ctl.state = FakeBroker, Path(root)
            record = initialize(ctl)
            ctl.b.atomic(ctl.record, record)
            ctl.exited = lambda r: True
            ctl.docker = type('Docker', (), {'call': lambda *a, **k: ''})()
            ctl.api = lambda *a: None
            ctl.inspect = lambda: {'State': {'Running': False, 'ExitCode': 0, 'OOMKilled': False}}
            ctl.maintenance = lambda value: None
            ctl.helper = lambda: (type('Helper', (), {'helper': lambda *a: None})(), 'fixture')
            ctl.verify_sui = lambda: None
            ctl.quiescent = lambda: None
            self.assertTrue(ctl.stop(source='cutoff'))
            self.assertEqual(ctl.current()['status'], 'failed_requires_review')

    def test_cutoff_waits_for_a_live_controller_then_defers(self):
        # Regression (2026-11-07, second entrance): the timer fired
        # while the controller was only just leaving its monitoring
        # loop — no 'normal' stop-request existed yet — so the
        # PR #93 deferral never engaged and the cutoff terminated a
        # healthy controller, demoting a completed-in-fact run.
        # While the controller is alive the cutoff now waits for
        # its stop to become visible, then defers as before.
        with tempfile.TemporaryDirectory(prefix='paper-check-test-', dir=Path(__file__).parent) as root:
            ctl = object.__new__(c.Controller)
            ctl.b, ctl.state = FakeBroker, Path(root)
            record = initialize(ctl)
            ctl.exited = lambda r: False
            polls = iter([False, False, True, True])
            ctl.defer_to_normal_completion = lambda r: next(polls)
            ctl.accept_stop = lambda *a: self.fail('cutoff accepted a stop it should defer')
            ctl.cleanup = lambda *a: self.fail('cutoff cleaned up a run it should defer')
            with patch.object(c.time, 'sleep'):
                self.assertTrue(ctl.stop(source='cutoff'))
            self.assertEqual(ctl.current()['status'], 'in_progress')

    def test_cutoff_backstops_a_live_controller_that_never_stops(self):
        # The grace is bounded: a live controller that never begins
        # its own stop is still force-stopped when it expires.
        with tempfile.TemporaryDirectory(prefix='paper-check-test-', dir=Path(__file__).parent) as root:
            ctl = object.__new__(c.Controller)
            ctl.b, ctl.state = FakeBroker, Path(root)
            record = initialize(ctl)
            ctl.exited = lambda r: False
            ctl.defer_to_normal_completion = lambda r: False
            calls = []
            ctl.cleanup = lambda record, own, source: calls.append(source) or True
            ctl.terminate = lambda r: True
            ticks = iter([0, 0])
            with patch.object(c.time, 'monotonic', side_effect=lambda: next(ticks, 61)), \
                 patch.object(c.time, 'sleep'):
                self.assertTrue(ctl.stop(source='cutoff'))
            self.assertEqual(calls, ['cutoff'])

    @unittest.skipIf(os.name == 'nt', 'actual flock is tested in Linux CI')
    def test_stop_lock_failure_preserves_receipt_and_blocks_reentry(self):
        with tempfile.TemporaryDirectory(prefix='paper-check-test-', dir=Path(__file__).parent) as root:
            ctl = object.__new__(c.Controller)
            ctl.b, ctl.state = FakeBroker, Path(root)
            record = initialize(ctl)
            ctl.b.atomic(ctl.state/'stop.json', {'id': record['id'], 'status':'stopping_state_unknown'})
            original = ctl.locked
            @contextlib.contextmanager
            def no_wait(name, **kwargs):
                with original(name, wait=0): yield
            with original('stop'), patch.object(ctl, 'locked', no_wait):
                self.assertFalse(ctl.stop())
            self.assertEqual(json.loads((ctl.state/'stop.json').read_text())['status'], 'stopping_state_unknown')
            self.assertTrue(ctl.faults(record))
            with self.assertRaises(RuntimeError): ctl.guard('worker-start', lambda: self.fail('unexpected action'))

    def test_stale_stop_cannot_write_new_run(self):
        with tempfile.TemporaryDirectory(prefix='paper-check-test-', dir=Path(__file__).parent) as root:
            ctl = object.__new__(c.Controller)
            ctl.b, ctl.state = FakeBroker, Path(root)
            initialize(ctl)
            with self.assertRaises(RuntimeError): ctl.stop(expected='b'*32)
            self.assertFalse((ctl.state/'stop.json').exists())

    def test_rejected_preflight_does_not_touch_ordinary_paper(self):
        with tempfile.TemporaryDirectory(prefix='paper-check-test-', dir=Path(__file__).parent) as root:
            ctl = object.__new__(c.Controller)
            ctl.b, ctl.state = FakeBroker, Path(root)
            ctl.record = Path(root)/'run.json'
            self.assertTrue(ctl.stop())
            record = initialize(ctl)
            record['status'] = 'completed'
            ctl.record.write_text(json.dumps(record))
            self.assertTrue(ctl.stop())


class DurationTests(unittest.TestCase):
    def make(self, root):
        ctl = object.__new__(c.Controller)
        ctl.b, ctl.state = FakeBroker, Path(root)
        return ctl

    def test_cutoff_timer_names_follow_the_fixed_units(self):
        self.assertEqual(c.cutoff_timer('30m'), c.TIMER)
        self.assertEqual(c.cutoff_timer('2h'), 'suiba-paper-check-cutoff-2h.timer')
        self.assertEqual(c.cutoff_timer('6h'), 'suiba-paper-check-cutoff-6h.timer')
        self.assertEqual(c.cutoff_timer('24h'), 'suiba-paper-check-cutoff-24h.timer')
        self.assertEqual(c.cutoff_timers(), (c.TIMER, 'suiba-paper-check-cutoff-2h.timer',
                                             'suiba-paper-check-cutoff-6h.timer',
                                             'suiba-paper-check-cutoff-24h.timer'))
        self.assertEqual(c.DURATIONS, {'30m': 1800, '2h': 7200, '6h': 21600, '24h': 86400})

    def test_start_request_defaults_without_a_note(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(self.make(root).take_start_request(), ('30m', 'safe'))

    def test_start_request_round_trip_consumes_the_note(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            ctl.note_start_request('24h')
            self.assertEqual(ctl.take_start_request(), ('24h', 'safe'))
            self.assertFalse((Path(root)/'start-request.json').exists())
            consumed = json.loads((Path(root)/'start-request-consumed.json').read_text())
            self.assertEqual(consumed['duration'], '24h')
            self.assertEqual(consumed['preset'], 'safe')
            self.assertEqual(ctl.take_start_request(), ('30m', 'safe'))

    def test_start_request_rejects_unknown_duration(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(Exception):
                self.make(root).note_start_request('12h')

    def test_start_request_stale_note_falls_back_to_default(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            FakeBroker.atomic(Path(root)/'start-request.json',
                              {'duration': '6h', 'at': int(time.time()*1000)-660000})
            self.assertEqual(ctl.take_start_request(), ('30m', 'safe'))
            self.assertTrue((Path(root)/'start-request-consumed.json').exists())

    def test_start_request_future_note_is_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            FakeBroker.atomic(Path(root)/'start-request.json',
                              {'duration': '6h', 'at': int(time.time()*1000)+120000})
            with self.assertRaises(Exception):
                ctl.take_start_request()

    @unittest.skipUnless(os.name == 'posix', 'mocked shell pipeline runs on Linux')
    def test_start_script_sends_only_the_fixed_request(self):
        script = Path(__file__).parents[2]/'docker/ssh-paper-start.sh'
        with tempfile.TemporaryDirectory(dir=script.parent) as tmp:
            root = Path(tmp)
            (root/'bin').mkdir(); (root/'runner').mkdir()
            for name, body in (
                ('ssh-keygen', '#!/bin/sh\nprintf "%s" "secret-key-output"\n'),
                ('ssh', '#!/bin/sh\ncat > "$MOCK_STDIN"\ncat "$MOCK_RESPONSE"\nprintf "%s" "secret-ssh-stderr" >&2\n')):
                path = root/'bin'/name
                path.write_text(body); path.chmod(0o755)
            env = {**os.environ, 'PATH': str(root/'bin')+':'+os.environ['PATH'],
                'RUNNER_TEMP': str(root/'runner'), 'VPS_HOST': 'fixture.invalid',
                'VPS_USER': 'suiba-deploy', 'VPS_PORT': '22', 'VPS_SSH_KEY': 'secret-key-fixture',
                'VPS_KNOWN_HOSTS': 'fixture-only', 'MOCK_RESPONSE': str(root/'response'),
                'MOCK_STDIN': str(root/'stdin'), 'PAPER_START_CONFIRMATION': 'START-PAPER',
                'PAPER_START_DURATION': '6h', 'GITHUB_STEP_SUMMARY': str(root/'summary')}
            (root/'response').write_text('PAPER_CHECK_REQUEST_ACCEPTED\n')
            (root/'summary').write_text('')
            result = c.subprocess.run(['/bin/bash', str(script)], env=env, text=True,
                                      capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 0)
            self.assertEqual((root/'stdin').read_text(), '{"operation":"start","duration":"6h","preset":"safe"}\n')
            self.assertIn('- Duration: `6h`', result.stdout)
            self.assertIn('- Preset: `safe`', result.stdout)
            self.assertEqual(result.stdout, (root/'summary').read_text())
            self.assertNotIn('secret-', result.stdout+result.stderr)
            self.assertEqual(list((root/'runner').iterdir()), [])
            (root/'response').write_text('unexpected-response\n')
            result = c.subprocess.run(['/bin/bash', str(script)], env=env, text=True,
                                      capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 1)
            self.assertNotIn('unexpected-response', result.stdout+result.stderr)
            env['PAPER_START_DURATION'] = '12h'
            (root/'stdin').unlink()
            result = c.subprocess.run(['/bin/bash', str(script)], env=env, text=True,
                                      capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 1)
            self.assertFalse((root/'stdin').exists())
            env['PAPER_START_DURATION'] = '6h'
            env['PAPER_START_PRESET'] = 'hard'
            (root/'response').write_text('PAPER_CHECK_REQUEST_ACCEPTED\n')
            result = c.subprocess.run(['/bin/bash', str(script)], env=env, text=True,
                                      capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 0)
            self.assertEqual((root/'stdin').read_text(), '{"operation":"start","duration":"6h","preset":"hard"}\n')
            self.assertIn('- Preset: `hard`', result.stdout)
            env['PAPER_START_PRESET'] = 'wild'
            (root/'stdin').unlink()
            result = c.subprocess.run(['/bin/bash', str(script)], env=env, text=True,
                                      capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 1)
            self.assertFalse((root/'stdin').exists())

    def test_start_request_malformed_note_is_rejected_and_consumed(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            FakeBroker.atomic(Path(root)/'start-request.json', {'duration': '6h'})
            with self.assertRaises(Exception):
                ctl.take_start_request()
            self.assertFalse((Path(root)/'start-request.json').exists())

    def test_start_request_preset_round_trip(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            ctl.note_start_request('6h', 'hard')
            self.assertEqual(ctl.take_start_request(), ('6h', 'hard'))

    def test_start_request_legacy_note_without_preset_is_safe(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            FakeBroker.atomic(Path(root)/'start-request.json',
                              {'duration': '2h', 'at': int(time.time()*1000)})
            self.assertEqual(ctl.take_start_request(), ('2h', 'safe'))

    def test_start_request_rejects_unknown_preset(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            with self.assertRaises(Exception):
                ctl.note_start_request('6h', 'wild')
            FakeBroker.atomic(Path(root)/'start-request.json',
                              {'duration': '6h', 'preset': 'wild', 'at': int(time.time()*1000)})
            with self.assertRaises(Exception):
                ctl.take_start_request()


class PresetSettingsTests(unittest.TestCase):
    def make(self, root):
        ctl = object.__new__(c.Controller)
        ctl.b, ctl.state = FakeBroker, Path(root)
        return ctl

    def seed_db(self, root, settings):
        import sqlite3
        db_path = Path(root)/'bot.sqlite'
        with contextlib.closing(sqlite3.connect(str(db_path))) as db:
            with db:
                db.execute("CREATE TABLE bot_runtime_state(key TEXT PRIMARY KEY, json TEXT NOT NULL)")
                db.execute("CREATE TABLE bot_settings(id TEXT PRIMARY KEY, timestamp INTEGER NOT NULL, json TEXT NOT NULL)")
                db.execute("INSERT INTO bot_runtime_state(key, json) VALUES('settings', ?)",
                           (json.dumps(settings),))
        return db_path

    def test_settings_round_trip_writes_kv_and_audit(self):
        with tempfile.TemporaryDirectory() as root:
            db_path = self.seed_db(root, {'oversold': 30, 'custom': 'keep'})
            self.assertEqual(c.read_current_settings(db_path), {'oversold': 30, 'custom': 'keep'})
            c.write_current_settings(db_path, {'oversold': 45, 'custom': 'keep'}, 1700000000000)
            self.assertEqual(c.read_current_settings(db_path), {'oversold': 45, 'custom': 'keep'})
            import sqlite3
            with contextlib.closing(sqlite3.connect(str(db_path))) as db:
                rows = db.execute("SELECT id, timestamp, json FROM bot_settings").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertTrue(rows[0][0].startswith('1700000000000:'))
            self.assertEqual(rows[0][1], 1700000000000)
            self.assertEqual(json.loads(rows[0][2]), {'oversold': 45, 'custom': 'keep'})

    def test_apply_and_restore_preset_swaps_only_the_hard_keys(self):
        with tempfile.TemporaryDirectory() as root:
            original = {'oversold': 30, 'maxOrder': 2, 'emaGapShrinkEnabled': False,
                        'feeRate': 0.003, 'unrelated': [1, 2]}
            db_path = self.seed_db(root, original)
            ctl = self.make(root)
            ctl.sui_db_path = lambda: db_path
            record = {'id': 'b'*32}
            (Path(root)/record['id']).mkdir()
            ctl.apply_preset(record)
            applied = c.read_current_settings(db_path)
            for key, value in c.HARD_PRESET.items():
                self.assertEqual(applied[key], value)
            self.assertEqual(applied['feeRate'], 0.003)
            self.assertEqual(applied['unrelated'], [1, 2])
            ctl.restore_preset(record)
            self.assertEqual(c.read_current_settings(db_path), original)
            # A second restore is a no-op (idempotent finalization).
            ctl.restore_preset(record)
            self.assertEqual(c.read_current_settings(db_path), original)

    def test_restore_without_snapshot_is_a_noop(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = {'id': 'c'*32}
            (Path(root)/record['id']).mkdir()
            ctl.restore_preset(record)


@unittest.skipIf(os.name == 'nt', 'production host lifecycle requires Linux flock and procfs')
class ProductionTests(unittest.TestCase):
    def setUp(self):
        # CI's light Python job runs as an unprivileged runner. Only the
        # fixture's deploy-lock ownership stands in for the root-owned host;
        # flock, inode/mode checks and the per-user mutation locks stay real.
        self.broker_locks = set()
        original = os.fstat
        def fstat(fd):
            value = original(fd)
            if os.readlink('/proc/self/fd/'+str(fd)) in self.broker_locks:
                fields = list(value); fields[4] = 0
                return os.stat_result(fields)
            return value
        ownership = patch.object(os, 'fstat', fstat)
        ownership.start(); self.addCleanup(ownership.stop)

    def test_controller_digest_is_pinned_in_the_same_change(self):
        import hashlib
        import re
        controller = Path(__file__).with_name('controller.py')
        setup = controller.with_name('setup-paper-check.sh').read_text()
        digest = re.search(r"'controller.py\|([a-f0-9]{64})\|", setup).group(1)
        self.assertEqual(digest, hashlib.sha256(controller.read_bytes().replace(b'\r\n', b'\n')).hexdigest())

    def make(self, root):
        import re
        from types import SimpleNamespace
        root = Path(root)
        validation, broker, backups = (root/name for name in ('validation', 'broker', 'backups'))
        for folder in (validation, broker, backups): folder.mkdir(mode=0o700)
        self.broker_locks.add(str(broker/'lock'))
        self.calls = []
        self.running = False
        self.trading = False
        self.armed = False
        self.market_failure = False
        self.policy = root/'prod-policy.json'
        FakeBroker.atomic(self.policy, {'enabled': True})
        self.patch_policy = patch.object(c, 'PROD_POLICY', self.policy)
        self.patch_policy.start(); self.addCleanup(self.patch_policy.stop)
        b = SimpleNamespace(STATE=broker, BACKUPS=backups, SHA=re.compile(r'[a-f0-9]{40}\Z'),
            decode=FakeBroker.decode, read_trusted=FakeBroker.read_trusted,
            atomic=FakeBroker.atomic, directory=FakeBroker.directory,
            Broker=lambda **kw: SimpleNamespace(check_paper_session=lambda: self.calls.append('validation-gate')))
        def docker(args, **kwargs):
            self.calls.append(tuple(args))
            if args[:1] == ['start']: self.running = True
            if args[:1] == ['stop']: self.running = False
            if args[:1] == ['stats']: return json.dumps({'MemPerc': '10%'})
            return ''
        b.Docker = lambda state: SimpleNamespace(call=docker)
        self.patch_watchdog = patch.object(c, 'WATCHDOG_RECORD', Path(root)/'watchdog/status.json')
        self.patch_watchdog.start(); self.addCleanup(self.patch_watchdog.stop)
        ctl = c.ProductionController(b, validation)
        ctl.prepare_state()
        ctl.identity = lambda pid: ({'pid': pid, 'start': '0', 'boot': str(uuid.UUID(int=0))}, 'S')
        ctl.exited = lambda record: True
        ctl.terminate = lambda record: self.calls.append('terminate') or True
        ctl.quiescent = lambda: self.calls.append('quiescent')
        ctl.system = lambda *args: self.calls.append(('system', *args))
        self.sha, transaction = 'e'*40, 'b'*32
        FakeBroker.atomic(broker/'ledger.json', {'status': 'prepared_stopped', 'sha': self.sha, 'transaction': transaction})
        (broker/transaction).mkdir(mode=0o700)
        FakeBroker.atomic(broker/transaction/'compose.json', {'services': {'bot': {'image': 'fixture-image'}}})
        def inspect():
            return {'State': {'Status': 'running' if self.running else 'exited', 'Running': self.running,
                             'ExitCode': 0, 'OOMKilled': False, 'Health': {'Status': 'healthy'}},
                    'RestartCount': 0, 'HostConfig': {'RestartPolicy': {'Name': 'no'},
                        'PortBindings': {'3100/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '3100'}]},
                        'Memory': 1024**3, 'MemorySwap': 1024**3},
                    'Config': {'User': '1000:1000', 'Env': ['MODE=PAPER', 'TRADING_PAIR=SUI_USDC',
                        'PAPER_CHECK_MODE=sui-prod', 'MARKET_DATA_PROVIDER=deepbook',
                        'DEEPBOOK_RECONSTRUCT_CANDLES=verified'],
                        'Labels': {'org.opencontainers.image.revision': self.sha}, 'Image': 'fixture-image'}}
        ctl.inspect = inspect
        def api(method, path, value=None):
            self.calls.append((method, path, value))
            if path == '/api/deployment':
                return {'mode': 'PAPER', 'running': self.trading, 'maintenance': False,
                        'databaseHealthy': True, 'ledgerOk': True, 'hasPosition': False, 'startReady': True,
                        'paperCheck': {'enabled': True, 'armed': self.armed, 'expired': False, 'expires': None}}
            if path == '/api/pairs': return {'selected': 'SUI_USDC'}
            if path == '/api/dashboard/summary':
                return {'summary': {'marketData': {'source': 'DeepBook',
                    'lastSuccessAt': 0 if self.market_failure else time.time()*1000, 'reason': None}}}
            if path == '/api/paper-check/arm':
                self.armed = True
                return {'enabled': True, 'armed': True, 'expired': False, 'expires': None}
            if path == '/api/control':
                self.trading = value['command'] == 'start'
                return {'running': self.trading}
            raise AssertionError('unexpected API')
        ctl.api = api
        ctl.backup = lambda: self.calls.append('backup') or {'file': 'fixture.tar', 'sha256': 'f'*64}
        ctl.maintenance = lambda enabled: self.calls.append(('maintenance', enabled))
        ctl.helper = lambda: (SimpleNamespace(helper=lambda image, operation: self.calls.append(('helper', operation))), 'fixture')
        ctl.verify_sui = lambda: self.calls.append('verify-sui')
        return ctl

    def admit(self, ctl):
        ctl.note_start()
        record, duration, timer = ctl.admit_session()
        self.assertIsNone(duration); self.assertIsNone(timer)
        self.assertNotIn('cutoff', record)
        return record

    def test_production_policy_is_independent_and_strictly_opt_in(self):
        for policy in (None, {'enabled': False}, {'enabled': 1}, {'enabled': True, 'mode': 'sui-30m'}):
            with self.subTest(policy=policy), tempfile.TemporaryDirectory() as root:
                ctl = self.make(root)
                if policy is None: self.policy.unlink()
                else: FakeBroker.atomic(self.policy, policy)
                with self.assertRaises(Exception): ctl.prod_start()
                self.assertFalse(any(isinstance(x, tuple) and x[:2] == ('system', 'start') for x in self.calls))
                self.assertFalse(ctl.record.exists())
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            # No validation policy is present; only the independent prod policy is needed.
            self.assertEqual(ctl.prod_start(), {'status': 'accepted'})
            self.assertIn(('system', 'start', '--no-block', c.PROD_SERVICE), self.calls)

    def test_admission_separates_all_production_evidence_and_refuses_reentry(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            before = sorted(ctl.b.STATE.iterdir())
            record = self.admit(ctl)
            self.assertEqual(sorted(ctl.b.STATE.iterdir()), before)
            self.assertFalse((ctl.validation_state/'run.json').exists())
            self.assertEqual(record['mode'], 'sui-prod')
            with self.assertRaises(Exception): ctl.admit_session()
            with self.assertRaises(Exception): ctl.prod_start()
            ctl.fault(record, 'FIXTURE_FAILURE')
            self.assertTrue((ctl.state/'failed.json').exists())
            self.assertFalse((ctl.b.STATE/'paper-check-failed.json').exists())

    def test_validation_and_cutoff_interlocks_reject_before_worker_changes(self):
        for gate in ('validation', 'cutoff', 'inhibit'):
            with self.subTest(gate=gate), tempfile.TemporaryDirectory() as root:
                ctl = self.make(root)
                if gate == 'validation':
                    FakeBroker.atomic(ctl.validation_state/'run.json', {'status': 'in_progress'})
                elif gate == 'cutoff': ctl.quiescent = lambda: c.require(False)
                else: FakeBroker.atomic(ctl.state/'abort-inhibit.json', {})
                with self.assertRaises(Exception): ctl.admit_session()
                self.assertFalse(ctl.record.exists())
                self.assertFalse(self.running)

    def test_preflight_uses_the_same_checks_but_requires_production_env(self):
        from types import SimpleNamespace
        for bad in (None, 'token', 'restart', 'memory', 'image', 'provider', 'pair', 'profile'):
            with self.subTest(bad=bad), tempfile.TemporaryDirectory() as root:
                ctl = self.make(root)
                record = self.admit(ctl)
                original = ctl.inspect
                def inspect():
                    i = original()
                    if bad == 'token': i['Config']['Env'][2] = 'PAPER_CHECK_MODE=sui-30m'
                    if bad == 'restart': i['HostConfig']['RestartPolicy']['Name'] = 'always'
                    if bad == 'memory': i['HostConfig']['Memory'] = 0
                    if bad == 'image': i['Config']['Image'] = 'wrong-image'
                    if bad == 'provider': i['Config']['Env'][3] = 'MARKET_DATA_PROVIDER=auto'
                    if bad == 'pair': i['Config']['Env'][1] = 'TRADING_PAIR=WAL_USDC'
                    if bad == 'profile': i['Config']['Env'] = [e for e in i['Config']['Env']
                        if not e.startswith('DEEPBOOK_RECONSTRUCT_CANDLES=')]
                    return i
                ctl.inspect = inspect
                with patch.object(os, 'statvfs', return_value=SimpleNamespace(f_bavail=30*1024**3, f_frsize=1, f_favail=200000), create=True):
                    if bad:
                        with self.assertRaises(Exception): ctl.preflight(record)
                        self.assertFalse(ctl.current()['admitted'])
                    else:
                        ctl.preflight(record)
                        self.assertEqual(ctl.current()['sha'], self.sha)
                        self.assertEqual(ctl.expected_source, 'DeepBook')
                self.assertFalse(self.running)

    def test_only_explicit_prod_stop_can_complete_and_late_stop_cannot_hide_failure(self):
        for source in ('prod-stop', 'post-stop', 'failure', 'cutoff'):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as root:
                ctl = self.make(root)
                record = self.admit(ctl)
                record['admitted'] = True
                FakeBroker.atomic(ctl.record, record)
                self.running = self.trading = True
                self.assertTrue(ctl.stop(expected=record['id'], source=source))
                self.assertFalse(self.running); self.assertFalse(self.trading)
                self.assertIn(('maintenance', True), self.calls)
                self.assertIn(('helper', 'verify'), self.calls)
                self.assertIn('verify-sui', self.calls)
                self.assertEqual(ctl.current()['status'], 'completed' if source == 'prod-stop' else 'failed_requires_review')
                self.assertEqual(json.loads((ctl.state/'stop.json').read_bytes())['status'], 'clean_stopped')
                if source != 'prod-stop':
                    self.assertTrue(ctl.stop(expected=record['id'], source='prod-stop'))
                    self.assertEqual(ctl.current()['status'], 'failed_requires_review')
                    with self.assertRaises(Exception): ctl.prod_start()
                self.assertFalse((ctl.b.STATE/'paper-check.json').exists())

    def test_stop_errors_fail_closed_and_never_restart(self):
        for failure in ('exit', 'db', 'pending', 'controller'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as root:
                ctl = self.make(root)
                record = self.admit(ctl); record['admitted'] = True
                FakeBroker.atomic(ctl.record, record)
                if failure == 'exit':
                    original = ctl.inspect
                    def inspect():
                        i = original(); i['State']['ExitCode'] = 1
                        return i
                    ctl.inspect = inspect
                if failure == 'db': ctl.verify_sui = lambda: c.require(False)
                if failure == 'pending': FakeBroker.atomic(ctl.folder(record)/'mutation.json', {'pending': 'arm'})
                if failure == 'controller': ctl.exited = lambda record: False
                self.assertFalse(ctl.stop(expected=record['id'], source='prod-stop'))
                self.assertEqual(ctl.current()['status'], 'failed_requires_review')
                self.assertTrue(ctl.faults(record))
                self.assertNotIn(('start', c.CONTAINER), self.calls)

    def test_status_is_read_only_and_never_returns_api_payloads_or_credentials(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            self.assertEqual(ctl.prod_status()['run'], None)
            ctl.state.rmdir()
            self.assertEqual(ctl.prod_status(), {'run': None, 'requires_review': False, 'watchdog': {'record': None, 'code': 'WATCHDOG_RECORD_MISSING'}})
            self.assertFalse(ctl.state.exists())
            ctl.prepare_state()
            record = self.admit(ctl)
            record['admitted'] = True
            FakeBroker.atomic(ctl.record, record)
            ctl.exited = lambda record: False
            original = ctl.api
            def api(*args):
                result = original(*args); result['secret'] = 'DO_NOT_RETURN_FIXTURE'
                result['shadow'] = {'total': 4, 'aiOnlyBuy': 1, 'errors': 1,
                                    'lastDecisionAt': int(time.time()*1000)}
                return result
            ctl.api = api
            before = {p: p.read_bytes() for p in Path(root).rglob('*') if p.is_file()}
            status = ctl.prod_status()
            after = {p: p.read_bytes() for p in Path(root).rglob('*') if p.is_file()}
            self.assertEqual(before, after)
            self.assertNotIn('DO_NOT_RETURN_FIXTURE', json.dumps(status))
            self.assertTrue(status['controller_alive'])
            self.assertEqual(status['worker']['running'], False)
            self.assertEqual(status['shadow']['aiOnlyBuy'], 1)

    def test_reachable_prod_status_preserves_the_exact_existing_response(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.admit(ctl); record['admitted'] = True
            FakeBroker.atomic(ctl.record, record)
            ctl.exited = lambda record: False
            self.assertEqual(ctl.prod_status(), {
                'run': {key: record.get(key) for key in ('id', 'status', 'started', 'stopped', 'sha', 'stage', 'admitted')},
                'controller_alive': True,
                'worker': {'running': False, 'maintenance': False, 'databaseHealthy': True, 'ledgerOk': True, 'paper': True,
                           'hasPosition': False, 'networkPause': None, 'networkStopReason': None},
                'shadow': None,
                'requires_review': False,
                'watchdog': {'record': None, 'code': 'WATCHDOG_RECORD_MISSING'},
            })

    def test_stop_checks_records_first_failed_stage_and_keeps_clean_receipt_shape(self):
        from types import SimpleNamespace
        for stage in ('maintenance', 'verify', 'verify_sui', None):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as root:
                ctl = self.make(root)
                record = self.admit(ctl); record['admitted'] = True
                FakeBroker.atomic(ctl.record, record)
                stages = []
                def run(name):
                    stages.append(name)
                    if name == stage:
                        raise RuntimeError('fixture failure')
                ctl.maintenance = lambda enabled: run('maintenance')
                ctl.helper = lambda: (SimpleNamespace(helper=lambda *_: run('verify')), 'fixture')
                ctl.verify_sui = lambda: run('verify_sui')
                errors = ctl.stop_checks(record, False)
                order = ['maintenance', 'verify', 'verify_sui']
                self.assertEqual(stages, order if stage is None else order[:order.index(stage)+1])
                receipt = json.loads((ctl.folder(record)/'stop.json').read_bytes())
                self.assertEqual(receipt, json.loads((ctl.state/'stop.json').read_bytes()))
                if stage is None:
                    self.assertEqual(errors, [])
                    self.assertEqual(set(receipt), {'id', 'status', 'errors', 'at'})
                else:
                    self.assertEqual(errors, ['DB_OR_MAINTENANCE_UNCONFIRMED'])
                    self.assertEqual(receipt['diagnosis'], {'stage': stage})

    def test_stop_checks_carries_only_valid_offline_diagnosis(self):
        from types import SimpleNamespace
        valid = {'error': 'VPS_UNKNOWN_DATABASE', 'unknown_files': ['extra.sqlite']}
        cases = (
            ('verify', valid, valid),
            ('verify', {**valid, 'name': 'bot.sqlite'}, {**valid, 'name': 'bot.sqlite'}),
            ('verify', {**valid, 'name': None}, valid),
            ('verify', {**valid, 'name': '../bot.sqlite'}, valid),
            ('verify', None, {}),
            ('verify', {**valid, 'unknown_files': ['../extra.sqlite']}, {}),
            ('verify', {**valid, 'extra': 'fixture'}, {}),
            ('verify_sui', 'WAL_USDC', {'actual': 'WAL_USDC'}),
            ('verify_sui', 'WAL_USDC\n', {}),
        )
        for stage, result, expected in cases:
            with self.subTest(stage=stage, result=result), tempfile.TemporaryDirectory() as root:
                ctl = self.make(root)
                record = self.admit(ctl); record['admitted'] = True
                FakeBroker.atomic(ctl.record, record)
                ctl.b.DATA = 'fixture-volume'
                original = ctl.docker.call
                def fail(*args):
                    raise RuntimeError('fixture failure')
                if stage == 'verify':
                    ctl.helper = lambda: (SimpleNamespace(helper=fail), 'fixture')
                else:
                    ctl.verify_sui = fail
                def docker(args, **kwargs):
                    if args[0] != 'run':
                        return original(args, **kwargs)
                    self.assertIn('fixture-volume:/app/data:ro', args)
                    self.assertIn('--read-only', args)
                    self.assertIn('no-new-privileges', args)
                    if stage == 'verify':
                        self.assertEqual(args[-4:], ['--import', 'tsx', 'docker/verify-diagnosis.mjs', '/app/data/bot.sqlite'])
                    else:
                        self.assertIn('SELECT json FROM bot_runtime_state WHERE key=?', args[-1])
                    if result is None:
                        raise RuntimeError('old helper image')
                    return json.dumps(result)
                ctl.docker.call = patch_docker = Mock(side_effect=docker)
                self.assertEqual(ctl.stop_checks(record, False), ['DB_OR_MAINTENANCE_UNCONFIRMED'])
                receipt = json.loads((ctl.folder(record)/'stop.json').read_bytes())
                self.assertEqual(receipt['diagnosis'], {'stage': stage, **expected})
                self.assertEqual(sum(call.args[0][0] == 'run' for call in patch_docker.call_args_list), 1)

    def test_prod_status_projects_stop_receipt_and_readable_faults(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.admit(ctl)
            folder = ctl.folder(record)
            path = folder/'stop.json'
            self.assertNotIn('stop', ctl.prod_status())
            path.write_text('invalid json')
            self.assertNotIn('stop', ctl.prod_status())
            code = 'DB_OR_MAINTENANCE_UNCONFIRMED'
            diagnosis = {'stage': 'verify', 'error': 'VPS_UNKNOWN_DATABASE', 'unknown_files': ['extra.sqlite'],
                         'name': 'bot.sqlite'}
            ctl.receipt(record, 'failed_state_unknown', [code], diagnosis)
            for fault in ('STOP_UNKNOWN', code, 'STOP_UNKNOWN'):
                ctl.fault(record, fault)
            (folder/'fault-unreadable.json').write_text('invalid json')
            expected = {'status': 'failed_state_unknown', 'errors': [code],
                        'faults': [code, 'STOP_UNKNOWN'], 'diagnosis': diagnosis}
            self.assertEqual(ctl.prod_status()['stop'], expected)
            ctl.receipt(record, expected['status'], expected['errors'], {**diagnosis, 'extra': 'secret'})
            self.assertEqual(ctl.prod_status()['stop'], {**expected, 'diagnosis': None})
            ctl.fault(record, 'invalid code')
            self.assertNotIn('stop', ctl.prod_status())

    def test_prod_status_reports_the_failure_summary_for_a_failed_run(self):
        # The diagnosis the owner otherwise needs a root terminal
        # for: the failed run's stage, its recorded fault code, the
        # HTTP status when the failure recorded one, and whether
        # the run's backup is confirmed — all from the read-only
        # status, as an additive key only.
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.admit(ctl); record['admitted'] = True
            record['status'] = 'failed_requires_review'; record['stage'] = 'backup'
            FakeBroker.atomic(ctl.record, record)
            ctl.exited = lambda record: True
            folder = ctl.folder(record)
            FakeBroker.atomic(folder/'failure.json', {'id': record['id'], 'stage': 'worker-readiness', 'http_status': 503})
            FakeBroker.atomic(folder/'fault-1.json', {'id': record['id'], 'error': 'BACKUP_UNCONFIRMED'})
            status = ctl.prod_status()
            self.assertEqual(status['failure'], {'status': 'failed_requires_review', 'stage': 'worker-readiness',
                                                 'code': 'BACKUP_UNCONFIRMED', 'http_status': 503,
                                                 'backup': 'unconfirmed'})
            self.assertTrue(status['requires_review'])

    def test_prod_status_backup_confirmation_states(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.admit(ctl); record['admitted'] = True
            record['status'] = 'failed_requires_review'; record['stage'] = 'backup'
            FakeBroker.atomic(ctl.folder(record)/'failure.json', {'id': record['id'], 'stage': 'backup'})
            ctl.exited = lambda record: True
            # A malformed backup entry degrades to unknown.
            record['backup'] = {'file': 'paper-check-nope.tar', 'sha256': 'b'*64}
            FakeBroker.atomic(ctl.record, record)
            self.assertEqual(ctl.prod_status()['failure']['backup'], 'unknown')
            # A well-formed entry whose archive is present with the
            # watchdog's expected shape is confirmed; the lstat is
            # faked so the verdict does not depend on the test
            # runner's uid.
            name = 'paper-check-' + 'a'*32 + '.tar'
            record['backup'] = {'file': name, 'sha256': 'b'*64}
            FakeBroker.atomic(ctl.record, record)
            archive = ctl.b.BACKUPS/name
            archive.write_bytes(b'fixture')
            real_lstat = Path.lstat
            def lstat(path, *args, **kwargs):
                if Path(path) == archive:
                    return SimpleNamespace(st_mode=0o100600, st_uid=0, st_nlink=1)
                return real_lstat(path, *args, **kwargs)
            with patch.object(Path, 'lstat', lstat):
                self.assertEqual(ctl.prod_status()['failure']['backup'], 'confirmed')
            # A well-formed entry with no archive on disk is
            # unconfirmed — the BACKUP_UNCONFIRMED case.
            archive.unlink()
            self.assertEqual(ctl.prod_status()['failure']['backup'], 'unconfirmed')

    def test_prod_status_failure_summary_degrades_on_corrupt_evidence(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.admit(ctl); record['admitted'] = True
            record['status'] = 'failed_requires_review'; record['stage'] = 'monitoring'
            FakeBroker.atomic(ctl.record, record)
            ctl.exited = lambda record: True
            folder = ctl.folder(record)
            (folder/'failure.json').write_bytes(b'{corrupt')
            # No exception; the record's own stage stands in and the
            # rest degrades to unknown (None).
            self.assertEqual(ctl.prod_status()['failure'],
                             {'status': 'failed_requires_review', 'stage': 'monitoring',
                              'code': None, 'http_status': None, 'backup': 'unconfirmed'})
            # A preflight record still names its error class.
            (folder/'failure.json').unlink()
            FakeBroker.atomic(folder/'preflight.json', {'id': record['id'], 'check': 'storage', 'error': 'PermissionError'})
            summary = ctl.prod_status()['failure']
            self.assertEqual(summary['code'], 'PermissionError')
            self.assertEqual(summary['stage'], 'preflight')

    def worker_db(self, root, runtime):
        import sqlite3
        path = Path(root)/'worker-bot.sqlite'
        with contextlib.closing(sqlite3.connect(str(path))) as db:
            with db:
                db.execute("CREATE TABLE bot_runtime_state(key TEXT PRIMARY KEY, json TEXT NOT NULL)")
                db.execute("INSERT INTO bot_runtime_state(key, json) VALUES('runtime', ?)",
                           (json.dumps(runtime),))
        return path

    def monitoring_record(self, ctl):
        record = self.admit(ctl); record['admitted'] = True
        record['stage'] = 'monitoring'
        FakeBroker.atomic(ctl.record, record)
        self.running = self.trading = True
        return record

    def test_midrun_closeout_persists_the_workers_stop_reason(self):
        # A session that reached monitoring and died there: the
        # run() handler recorded only the stage. Close-out fills
        # the worker's own latched stop reason into the failure
        # record, and the read-only status surfaces it — the
        # diagnosis the owner otherwise needs a host terminal for.
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.monitoring_record(ctl)
            folder = ctl.folder(record)
            FakeBroker.atomic(folder/'failure.json', {'id': record['id'], 'stage': 'monitoring'})
            ctl.sui_db_path = lambda: self.worker_db(root, {
                'running': False, 'emergency': False,
                'error': 'UPSTREAM_HTTP_500', 'lastCandle': None})
            self.assertTrue(ctl.stop(expected=record['id'], source='failure'))
            self.assertEqual(ctl.current()['status'], 'failed_requires_review')
            self.assertEqual(json.loads((folder/'failure.json').read_bytes()),
                             {'id': record['id'], 'stage': 'monitoring',
                              'code': 'UPSTREAM_HTTP_500'})
            self.assertEqual(ctl.prod_status()['failure'],
                             {'status': 'failed_requires_review', 'stage': 'monitoring',
                              'code': 'UPSTREAM_HTTP_500', 'http_status': None,
                              'backup': 'unconfirmed'})

    def test_midrun_closeout_creates_the_failure_record_when_none_exists(self):
        # The supervisor died with the session: no run() handler
        # ever wrote failure.json. The post-stop close-out creates
        # it with the worker's latched reason, so the run carries
        # diagnosable evidence instead of only REVIEW_REQUIRED.
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.monitoring_record(ctl)
            folder = ctl.folder(record)
            self.assertFalse((folder/'failure.json').exists())
            ctl.sui_db_path = lambda: self.worker_db(root, {
                'running': False, 'emergency': False,
                'error': 'PAPER_RECOVERY_EXHAUSTED', 'lastCandle': None})
            self.assertTrue(ctl.stop(expected=record['id'], source='post-stop'))
            self.assertEqual(ctl.current()['status'], 'failed_requires_review')
            self.assertEqual(json.loads((folder/'failure.json').read_bytes()),
                             {'id': record['id'], 'stage': 'monitoring',
                              'code': 'PAPER_RECOVERY_EXHAUSTED'})
            self.assertEqual(ctl.prod_status()['failure']['code'], 'PAPER_RECOVERY_EXHAUSTED')

    def test_clean_prod_stop_close_writes_no_failure_record(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.monitoring_record(ctl)
            ctl.sui_db_path = lambda: self.worker_db(root, {
                'running': False, 'emergency': False, 'error': None, 'lastCandle': None})
            self.assertTrue(ctl.stop(expected=record['id'], source='prod-stop'))
            self.assertEqual(ctl.current()['status'], 'completed')
            self.assertFalse((ctl.folder(record)/'failure.json').exists())
            self.assertNotIn('failure', ctl.prod_status())

    def test_note_run_failure_falls_back_to_the_market_reason(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.monitoring_record(ctl)
            record['status'] = 'failed_requires_review'
            FakeBroker.atomic(ctl.record, record)
            folder = ctl.folder(record)
            market = {'source': 'DeepBook', 'lastSuccessAt': 1, 'reason': 'MARKET_DATA_STALLED'}
            FakeBroker.atomic(folder/'failure.json',
                              {'id': record['id'], 'stage': 'monitoring', 'market': market})
            ctl.sui_db_path = lambda: self.worker_db(root, {
                'running': False, 'emergency': False, 'error': None, 'lastCandle': None})
            ctl.note_run_failure(record)
            self.assertEqual(json.loads((folder/'failure.json').read_bytes()),
                             {'id': record['id'], 'stage': 'monitoring', 'market': market,
                              'code': 'MARKET_DATA_STALLED'})

    def test_note_run_failure_names_an_emergency_stop(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.monitoring_record(ctl)
            ctl.sui_db_path = lambda: self.worker_db(root, {
                'running': False, 'emergency': True, 'error': None, 'lastCandle': None})
            ctl.note_run_failure(record)
            failure = json.loads((ctl.folder(record)/'failure.json').read_bytes())
            self.assertEqual(failure['code'], 'EMERGENCY_STOP')

    def test_note_run_failure_sanitizes_an_unknown_worker_error(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.monitoring_record(ctl)
            ctl.sui_db_path = lambda: self.worker_db(root, {
                'running': False, 'emergency': False,
                'error': 'a free-form failure the worker should never persist',
                'lastCandle': None})
            ctl.note_run_failure(record)
            failure = json.loads((ctl.folder(record)/'failure.json').read_bytes())
            self.assertEqual(failure['code'], 'OTHER_RUNTIME_ERROR')

    def test_note_run_failure_leaves_unreadable_evidence_untouched(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.monitoring_record(ctl)
            path = ctl.folder(record)/'failure.json'
            path.write_bytes(b'{corrupt')
            ctl.sui_db_path = lambda: self.worker_db(root, {
                'running': False, 'emergency': False,
                'error': 'UPSTREAM_HTTP_500', 'lastCandle': None})
            ctl.note_run_failure(record)
            self.assertEqual(path.read_bytes(), b'{corrupt')

    def test_note_run_failure_preserves_an_existing_code(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.monitoring_record(ctl)
            folder = ctl.folder(record)
            FakeBroker.atomic(folder/'failure.json',
                              {'id': record['id'], 'stage': 'monitoring',
                               'code': 'CONSECUTIVE_API_ERRORS'})
            ctl.sui_db_path = lambda: self.worker_db(root, {
                'running': False, 'emergency': False,
                'error': 'UPSTREAM_HTTP_500', 'lastCandle': None})
            ctl.note_run_failure(record)
            failure = json.loads((folder/'failure.json').read_bytes())
            self.assertEqual(failure['code'], 'CONSECUTIVE_API_ERRORS')

    def test_note_run_failure_without_a_source_records_unknown(self):
        # The worker DB is unreadable and nothing else knows a
        # reason: the failure record and summary explicitly name UNKNOWN.
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.monitoring_record(ctl)
            record['status'] = 'failed_requires_review'
            FakeBroker.atomic(ctl.record, record)
            ctl.sui_db_path = lambda: Path(root)/'absent.sqlite'
            ctl.note_run_failure(record)
            failure = json.loads((ctl.folder(record)/'failure.json').read_bytes())
            self.assertEqual(failure['code'], 'UNKNOWN')
            self.assertIsNone(failure['detail']['lastHealthyAt'])
            self.assertEqual(ctl.prod_status()['failure'],
                             {'status': 'failed_requires_review', 'stage': 'monitoring',
                              'code': 'UNKNOWN', 'http_status': None, 'backup': 'unconfirmed'})

    def test_host_stop_reason_branches_and_timestamp_boundaries(self):
        import sqlite3
        finished = '2026-11-14T00:00:00.000000000Z'
        finished_ms = 1794614400000
        cases = [
            (0, False, 24, None, 'EXTERNAL_STOP'),
            (0, False, 300, None, 'EXTERNAL_STOP'),
            (0, False, 300.001, None, 'WORKER_EXITED_CLEAN'),
            (0, False, -1, None, 'EXTERNAL_STOP'),
            (0, False, None, None, 'UNKNOWN'),
            (137, True, 24, None, 'WORKER_OOM'),
            (42, False, 24, None, 'WORKER_EXITED'),
            (0, False, 24, 'UPSTREAM_HTTP_500', 'UPSTREAM_HTTP_500'),
        ]
        for exit_code, oom, gap, error, expected in cases:
            with self.subTest(expected=expected, gap=gap), tempfile.TemporaryDirectory() as root:
                ctl = self.make(root)
                record = self.monitoring_record(ctl)
                record['status'] = 'failed_requires_review'
                FakeBroker.atomic(ctl.record, record)
                path = self.worker_db(root, {'error': error, 'emergency': False})
                timing = {'lastAnalysisAt': finished_ms-gap*1000 if gap is not None else None,
                          'lastFetchSuccessAt': finished_ms-600000, 'secret': 'SECRET_FIXTURE'}
                if gap is None:
                    timing['lastFetchSuccessAt'] = None
                with contextlib.closing(sqlite3.connect(str(path))) as db:
                    with db:
                        db.execute("INSERT INTO bot_runtime_state VALUES('operation_state', ?)",
                                   (json.dumps(timing),))
                ctl.sui_db_path = lambda: path
                ctl.inspect = lambda: {'State': {'Status': 'exited', 'ExitCode': exit_code,
                                                'OOMKilled': oom, 'FinishedAt': finished,
                                                'Env': ['SECRET_FIXTURE']}}
                ctl.note_run_failure(record)
                raw = (ctl.folder(record)/'failure.json').read_text()
                failure = json.loads(raw)
                self.assertEqual(failure['code'], expected)
                self.assertEqual(ctl.prod_status()['failure']['code'], expected)
                self.assertNotIn('SECRET_FIXTURE', raw)
                if error is None:
                    detail = failure['detail']
                    self.assertEqual(detail['exitCode'], exit_code)
                    self.assertEqual(detail['oomKilled'], oom)
                    self.assertEqual(detail['containerFinishedAt'], finished)
                    if gap is not None:
                        self.assertAlmostEqual(detail['gapSeconds'], gap, places=5)
                        self.assertEqual(detail['lastHealthyAt'], timing['lastAnalysisAt'])
                else:
                    self.assertNotIn('detail', failure)

    def test_missing_container_is_unknown_and_fault_precedes_host_fallback(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.monitoring_record(ctl)
            ctl.inspect = lambda: (_ for _ in ()).throw(RuntimeError('SECRET_FIXTURE'))
            ctl.sui_db_path = lambda: Path(root)/'absent.sqlite'
            ctl.note_run_failure(record)
            path = ctl.folder(record)/'failure.json'
            self.assertEqual(json.loads(path.read_text())['code'], 'UNKNOWN')
            self.assertNotIn('SECRET_FIXTURE', path.read_text())
            path.unlink()
            FakeBroker.atomic(ctl.folder(record)/'fault-first.json',
                              {'id': record['id'], 'error': 'STOP_FAILED'})
            ctl.note_run_failure(record)
            self.assertEqual(json.loads(path.read_text())['code'], 'STOP_FAILED')

    def test_host_stop_reason_uses_the_latest_healthy_timestamp(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            path = self.worker_db(root, {'error': None, 'emergency': False})
            with contextlib.closing(sqlite3.connect(str(path))) as db:
                with db:
                    db.execute("INSERT INTO bot_runtime_state VALUES('operation_state', ?)",
                               (json.dumps({'lastAnalysisAt': 1794613800000,
                                            'lastFetchSuccessAt': 1794614376000}),))
            ctl.sui_db_path = lambda: path
            ctl.inspect = lambda: {'State': {'Status': 'exited', 'ExitCode': 0,
                'OOMKilled': False, 'FinishedAt': '2026-11-14T00:00:00Z'}}
            code, detail = ctl.host_stop_reason()
            self.assertEqual(code, 'EXTERNAL_STOP')
            self.assertEqual(detail['lastHealthyAt'], 1794614376000)
            self.assertEqual(detail['gapSeconds'], 24)

    def test_note_run_failure_ignores_non_monitoring_stages(self):
        # A start-stage failure keeps today's evidence exactly:
        # the worker DB may still hold a predecessor's error, so
        # it is never consulted before monitoring.
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.admit(ctl); record['admitted'] = True
            record['stage'] = 'worker-readiness'
            FakeBroker.atomic(ctl.record, record)
            ctl.sui_db_path = lambda: self.worker_db(root, {
                'running': False, 'emergency': False,
                'error': 'UPSTREAM_HTTP_500', 'lastCandle': None})
            ctl.note_run_failure(record)
            self.assertFalse((ctl.folder(record)/'failure.json').exists())

    def test_failure_summary_prefers_the_reset_refusal_over_a_recorded_code(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.admit(ctl); record['admitted'] = True
            record['status'] = 'failed_requires_review'; record['stage'] = 'monitoring'
            FakeBroker.atomic(ctl.record, record)
            ctl.exited = lambda record: True
            FakeBroker.atomic(ctl.folder(record)/'failure.json',
                              {'id': record['id'], 'stage': 'monitoring',
                               'reset_refusal': 'RESET_SCOPE_CHANGED',
                               'code': 'UPSTREAM_HTTP_500'})
            self.assertEqual(ctl.prod_status()['failure']['code'], 'RESET_SCOPE_CHANGED')

    def test_prod_status_answers_while_the_deployment_lock_is_held(self):
        # The status path never takes the deployment lock: while a
        # supervisor holds it — exactly when the owner needs the
        # diagnosis — the failure summary must still be readable.
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.admit(ctl); record['admitted'] = True
            record['status'] = 'failed_requires_review'; record['stage'] = 'backup'
            FakeBroker.atomic(ctl.record, record)
            ctl.exited = lambda record: True
            FakeBroker.atomic(ctl.folder(record)/'failure.json', {'id': record['id'], 'stage': 'backup'})
            validation = c.Controller(ctl.b, ctl.validation_state)
            with validation.deployment_lock():
                status = ctl.prod_status()
            self.assertEqual(status['failure'], {'status': 'failed_requires_review', 'stage': 'backup',
                                                 'code': None, 'http_status': None, 'backup': 'unconfirmed'})

    def test_optional_watchdog_record_is_validated_without_writes_or_leaks(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            missing = {'record': None, 'code': 'WATCHDOG_RECORD_MISSING'}
            self.assertEqual(ctl.prod_status()['watchdog'], missing)
            c.WATCHDOG_RECORD.parent.mkdir()
            value = {'at': int(time.time()), 'verdict': 'ok', 'reasons': [], 'run_id': 'a'*32,
                     'shadow': {'total': 4, 'aiOnlyBuy': 1, 'errors': 1,
                                'lastDecisionAt': int(time.time()*1000)}}
            c.WATCHDOG_RECORD.write_text(json.dumps(value))
            before = c.WATCHDOG_RECORD.read_bytes()
            self.assertEqual(ctl.prod_status()['watchdog'], {'record': value, 'code': None})
            self.assertEqual(c.WATCHDOG_RECORD.read_bytes(), before)
            invalid = [json.dumps({**value, 'at': True}), json.dumps({**value, 'at': 10**50}),
                       json.dumps({**value, 'reasons': ['SECRET_FIXTURE'], 'verdict': 'attention'}),
                       json.dumps({**value, 'extra': 'SECRET_FIXTURE'}),
                       json.dumps({**value, 'run_id': 'SECRET_FIXTURE'}),
                       json.dumps({**value, 'verdict': 'attention'}),
                       '{"at":1,"at":2}', '{"at":NaN}', 'SECRET_FIXTURE'*1000]
            for raw in invalid:
                c.WATCHDOG_RECORD.write_text(raw)
                self.assertEqual(ctl.prod_status()['watchdog'], {'record': None, 'code': 'WATCHDOG_RECORD_INVALID'})
                self.assertEqual(c.WATCHDOG_RECORD.read_text(), raw)
            with patch.object(ctl.b, 'read_trusted', side_effect=PermissionError('SECRET_FIXTURE')):
                self.assertEqual(ctl.watchdog_status(), {'record': None, 'code': 'WATCHDOG_RECORD_INVALID'})

    def test_unreachable_worker_returns_a_fixed_value_without_mutating_or_leaking(self):
        errors = (c.urllib.error.URLError('SECRET_FIXTURE'), TimeoutError('SECRET_FIXTURE'),
                  ConnectionRefusedError('SECRET_FIXTURE'), c.http.client.RemoteDisconnected('SECRET_FIXTURE'),
                  c.urllib.error.HTTPError('https://SECRET_FIXTURE', 503, 'SECRET_FIXTURE', {}, None))
        for error in errors:
            with self.subTest(error=type(error).__name__), tempfile.TemporaryDirectory() as root:
                ctl = self.make(root)
                record = self.admit(ctl); record['admitted'] = True
                FakeBroker.atomic(ctl.record, record)
                ctl.exited = lambda record: False
                def api(*args): raise error
                ctl.api = api
                before = {p: p.read_bytes() for p in Path(root).rglob('*') if p.is_file()}
                result = ctl.prod_status()
                self.assertEqual(result['worker'], {'reachable': False, 'reason': 'WORKER_UNREACHABLE'})
                self.assertTrue(result['controller_alive'])
                self.assertEqual(result['run']['status'], 'in_progress')
                self.assertNotIn('SECRET_FIXTURE', json.dumps(result))
                self.assertEqual(before, {p: p.read_bytes() for p in Path(root).rglob('*') if p.is_file()})

    def test_prod_status_does_not_mask_invalid_local_credentials_as_transport_failure(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.admit(ctl); record['admitted'] = True
            FakeBroker.atomic(ctl.record, record)
            ctl.exited = lambda record: False
            def api(*args): raise FileNotFoundError('fixture token absent')
            ctl.api = api
            with self.assertRaises(FileNotFoundError): ctl.prod_status()

    @unittest.skipIf(os.name == 'nt', 'Linux broker flock and procfs')
    def test_preparation_and_start_failures_record_stage_and_do_not_retry_mutations(self):
        from types import SimpleNamespace
        for failure in ('preflight', 'backup', 'maintenance-release', 'worker-readiness', 'arm', 'paper-start'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as root:
                ctl = self.make(root)
                ctl.note_start()
                def reject(*args, **kwargs): raise RuntimeError('SECRET_FIXTURE_MUST_NOT_LEAK')
                if failure == 'preflight': ctl.inspect = reject
                if failure == 'backup': ctl.backup = reject
                if failure == 'worker-readiness': ctl.wait_ready = reject
                if failure == 'maintenance-release':
                    original_maintenance = ctl.maintenance
                    def maintenance(enabled):
                        if not enabled: reject()
                        original_maintenance(enabled)
                    ctl.maintenance = maintenance
                original_api = ctl.api
                def api(method, path, value=None):
                    if failure == 'arm' and path == '/api/paper-check/arm': reject()
                    if failure == 'paper-start' and path == '/api/control' and value == {'command': 'start'}: reject()
                    return original_api(method, path, value)
                ctl.api = api
                with patch.object(os, 'statvfs', return_value=SimpleNamespace(f_bavail=30*1024**3, f_frsize=1, f_favail=200000)):
                    with self.assertRaises(Exception): ctl.run()
                record = ctl.current()
                self.assertEqual(record['status'], 'failed_requires_review')
                self.assertEqual(record['stage'], failure)
                evidence = (ctl.folder(record)/'failure.json').read_text()
                self.assertNotIn('SECRET_FIXTURE_MUST_NOT_LEAK', evidence)
                self.assertFalse(self.trading)
                self.assertLessEqual(self.calls.count(('start', c.CONTAINER)), 1)
                with self.assertRaises(Exception): ctl.prod_start()

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_stop_cancels_queued_start_even_after_a_completed_session(self):
        for previous in (False, True):
            with self.subTest(previous=previous), tempfile.TemporaryDirectory() as root:
                ctl = self.make(root)
                if previous:
                    record = self.admit(ctl); record['admitted'] = True
                    FakeBroker.atomic(ctl.record, record)
                    self.assertTrue(ctl.stop(expected=record['id'], source='prod-stop'))
                ctl.prod_start()
                result = ctl.prod_stop()
                self.assertEqual(result['status'], 'completed' if previous else 'not_started')
                self.assertFalse((ctl.state/'start-request.json').exists())
                with self.assertRaises(Exception): ctl.admit_session()
                self.assertFalse(self.running)
                # A later *explicit* start can issue a fresh request.
                self.assertEqual(ctl.prod_start(), {'status': 'accepted'})
                ctl.admit_session()

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_production_and_validation_share_the_deploy_lock(self):
        import fcntl
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            validation = c.Controller(ctl.b, ctl.validation_state)
            with ctl.deployment_lock():
                with self.assertRaises(BlockingIOError):
                    with validation.deployment_lock(): self.fail('validation entered production lock')
                fd = os.open(ctl.b.STATE/'lock', os.O_RDWR)
                try:
                    with self.assertRaises(BlockingIOError): fcntl.flock(fd, fcntl.LOCK_EX|fcntl.LOCK_NB)
                finally: os.close(fd)
            with validation.deployment_lock():
                with self.assertRaises(BlockingIOError):
                    with ctl.deployment_lock(): self.fail('production entered validation lock')

    @unittest.skipIf(os.name == 'nt', 'Linux broker flock and procfs')
    def test_real_run_reuses_ordered_start_and_monitors_without_cutoff_then_stops_on_failure(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            ctl.note_start()
            original = ctl.monitor_once
            cycles = []
            def monitor(timer):
                self.assertIsNone(timer)
                cycles.append(timer)
                if len(cycles) == 3: self.market_failure = True
                original(timer)
            ctl.monitor_once = monitor
            original_read = Path.read_text
            def read(path, *args, **kwargs):
                if str(path) == '/proc/meminfo': return 'MemAvailable: 1048576 kB\n'
                return original_read(path, *args, **kwargs)
            with patch.object(os, 'statvfs', return_value=SimpleNamespace(f_bavail=30*1024**3, f_frsize=1, f_favail=200000)), \
                 patch.object(Path, 'read_text', read), patch.object(c.time, 'sleep'):
                with self.assertRaises(Exception): ctl.run()
            self.assertEqual(len(cycles), 3)
            self.assertEqual(ctl.current()['status'], 'failed_requires_review')
            self.assertEqual(ctl.current()['stage'], 'monitoring')
            self.assertFalse(self.running); self.assertFalse(self.trading)
            self.assertLess(self.calls.index('backup'), self.calls.index(('maintenance', False)))
            self.assertLess(self.calls.index(('maintenance', False)), self.calls.index(('start', c.CONTAINER)))
            arms = [x for x in self.calls if isinstance(x, tuple) and x[:2] == ('POST', '/api/paper-check/arm')]
            self.assertEqual(len(arms), 1)
            self.assertEqual(set(arms[0][2]), {'issuedAt'})
            self.assertEqual(self.calls.count(('start', c.CONTAINER)), 1)
            self.assertFalse(any(isinstance(x, tuple) and x[:2] == ('system', 'start') for x in self.calls))
            self.assertEqual(json.loads((ctl.folder(ctl.current())/'failure.json').read_bytes())['stage'], 'monitoring')

    def wedge_preflight(self, ctl, faults=('PREFLIGHT_INCOMPLETE',)):
        # The durable shape the 2026-11-11 production start left
        # behind: admitted in preflight, failed there, and faulted
        # PREFLIGHT_INCOMPLETE by its own cleanup's stop_checks.
        record = self.admit(ctl)
        record['status'] = 'failed_requires_review'
        FakeBroker.atomic(ctl.record, record)
        FakeBroker.atomic(ctl.folder(record)/'failure.json',
                          {'id': record['id'], 'stage': 'preflight', 'error': 'RuntimeError'})
        for code in faults:
            ctl.fault(record, code)
        return ctl.current()

    def with_started_at(self, ctl, started_at):
        original = ctl.inspect
        def inspect():
            i = original(); i['State']['StartedAt'] = started_at
            return i
        ctl.inspect = inspect

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_prod_stop_closes_a_preflight_failure(self):
        for variant in ('never-started', 'started-before'):
            with self.subTest(variant=variant), tempfile.TemporaryDirectory() as root:
                ctl = self.make(root)
                record = self.wedge_preflight(ctl)
                if variant == 'never-started':
                    self.with_started_at(ctl, '0001-01-01T00:00:00Z')
                else:
                    past = time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(record['started']//1000 - 3600))
                    self.with_started_at(ctl, past + '.123456789Z')
                self.assertEqual(ctl.prod_stop(), {'status': 'completed'})
                closed = ctl.current()
                self.assertEqual(closed['status'], 'completed')
                self.assertEqual(closed['stage'], 'stopped')
                self.assertGreaterEqual(closed['stopped'], closed['started'])
                receipt = json.loads((ctl.folder(closed)/'stop.json').read_bytes())
                self.assertEqual(receipt['id'], closed['id'])
                self.assertEqual(receipt['status'], 'clean_stopped')
                self.assertEqual(receipt['errors'], [])
                self.assertFalse((ctl.state/'failed.json').exists())
                self.assertEqual(list(ctl.folder(closed).glob('fault-*.json')), [])
                self.assertFalse(ctl.faults(closed))
                # The wedge is gone: a fresh explicit start is admitted.
                self.assertEqual(ctl.prod_start(), {'status': 'accepted'})

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_prod_stop_closes_a_preflight_failure_with_a_latched_fault(self):
        # The live 2026-11-11 wedge after one more stop attempt:
        # stop_checks faulted the already-latched record again, so
        # the folder carries the derived LATCHED_FAILURE next to the
        # original PREFLIGHT_INCOMPLETE. No new failure occurred, and
        # the close-out still applies.
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.wedge_preflight(
                ctl, faults=('PREFLIGHT_INCOMPLETE', 'LATCHED_FAILURE'))
            self.with_started_at(ctl, '0001-01-01T00:00:00Z')
            self.assertEqual(ctl.prod_stop(), {'status': 'completed'})
            closed = ctl.current()
            self.assertEqual(closed['status'], 'completed')
            receipt = json.loads((ctl.folder(closed)/'stop.json').read_bytes())
            self.assertEqual(receipt['status'], 'clean_stopped')
            self.assertEqual(receipt['errors'], [])
            self.assertFalse((ctl.state/'failed.json').exists())
            self.assertEqual(list(ctl.folder(closed).glob('fault-*.json')), [])
            self.assertFalse(ctl.faults(closed))

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_prod_stop_refuses_a_latched_failure_with_an_unknown_fault(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.wedge_preflight(
                ctl, faults=('PREFLIGHT_INCOMPLETE', 'LATCHED_FAILURE',
                             'UNCLEAN_OR_UNKNOWN'))
            self.with_started_at(ctl, '0001-01-01T00:00:00Z')
            with self.assertRaises(Exception): ctl.prod_stop()
            after = ctl.current()
            self.assertEqual(after['id'], record['id'])
            self.assertEqual(after['status'], 'failed_requires_review')
            self.assertTrue((ctl.state/'failed.json').exists())
            errors = {json.loads(f.read_bytes())['error']
                      for f in ctl.folder(after).glob('fault-*.json')}
            self.assertIn('UNCLEAN_OR_UNKNOWN', errors)

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_prod_stop_refuses_a_preflight_failure_with_other_faults(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.wedge_preflight(ctl, faults=('PREFLIGHT_INCOMPLETE', 'UNCLEAN_OR_UNKNOWN'))
            self.with_started_at(ctl, '0001-01-01T00:00:00Z')
            with self.assertRaises(Exception): ctl.prod_stop()
            after = ctl.current()
            self.assertEqual(after['id'], record['id'])
            self.assertEqual(after['status'], 'failed_requires_review')
            self.assertTrue((ctl.state/'failed.json').exists())
            errors = {json.loads(f.read_bytes())['error']
                      for f in ctl.folder(after).glob('fault-*.json')}
            self.assertIn('UNCLEAN_OR_UNKNOWN', errors)

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_prod_stop_closes_a_preflight_failure_after_the_admission_flip(self):
        # Audit F-3: preflight persists the admission flip before
        # ProductionController.preflight persists stage='backup',
        # so a death between the two writes leaves exactly the R1
        # wedge shape except admitted=True — the worker provably
        # never started, so the preflight close-out (retargeted
        # from the admitted flag to the never-started evidence)
        # closes it. This reverses the refusal this fixture
        # asserted before F-3.
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.wedge_preflight(ctl)
            record['admitted'] = True
            FakeBroker.atomic(ctl.record, record)
            self.with_started_at(ctl, '0001-01-01T00:00:00Z')
            self.assertEqual(ctl.prod_stop(), {'status': 'completed'})
            closed = ctl.current()
            self.assertEqual(closed['status'], 'completed')
            self.assertEqual(closed['stage'], 'stopped')
            self.assertFalse((ctl.state/'failed.json').exists())
            self.assertEqual(list(ctl.folder(closed).glob('fault-*.json')), [])
            self.assertEqual(ctl.prod_start(), {'status': 'accepted'})

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_prod_stop_refuses_a_failure_after_preflight(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.wedge_preflight(ctl)
            record['stage'] = 'backup'
            FakeBroker.atomic(ctl.record, record)
            FakeBroker.atomic(ctl.folder(record)/'failure.json',
                              {'id': record['id'], 'stage': 'backup', 'error': 'RuntimeError'})
            self.with_started_at(ctl, '0001-01-01T00:00:00Z')
            with self.assertRaises(Exception): ctl.prod_stop()
            self.assertEqual(ctl.current()['status'], 'failed_requires_review')
            self.assertTrue((ctl.state/'failed.json').exists())

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_prod_stop_refuses_when_the_container_started_with_the_session(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.wedge_preflight(ctl)
            later = time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(record['started']//1000 + 1))
            self.with_started_at(ctl, later + '.123456789Z')
            with self.assertRaises(Exception): ctl.prod_stop()
            self.assertEqual(ctl.current()['status'], 'failed_requires_review')
            self.assertTrue((ctl.state/'failed.json').exists())

    def wedge_admitted(self, ctl, faults=('LATCHED_FAILURE', 'CONTROLLER_EXIT_UNCONFIRMED')):
        # The durable shape the first production run left behind:
        # admitted, failed mid-run (the 2026-11-11 upstream HTTP
        # 500 hard stop), then faulted once more by the refused
        # prod-stop attempt itself. Every fault is one the stop
        # machinery produces against an already-dead run.
        record = self.admit(ctl)
        record['admitted'] = True
        record['status'] = 'failed_requires_review'
        record['stage'] = 'monitoring'
        FakeBroker.atomic(ctl.record, record)
        FakeBroker.atomic(ctl.folder(record)/'failure.json',
                          {'id': record['id'], 'stage': 'monitoring', 'error': 'RuntimeError'})
        for code in faults:
            ctl.fault(record, code)
        return ctl.current()

    def with_inspect_state(self, ctl, **state):
        original = ctl.inspect
        def inspect():
            i = original(); i['State'].update(state)
            return i
        ctl.inspect = inspect

    def started_at_during(self, record, delta=30):
        return time.strftime('%Y-%m-%dT%H:%M:%S',
                             time.gmtime(record['started']//1000 + delta)) + 'Z'

    def crash_fixture(self, root, *, oom=False):
        ctl = self.make(root)
        record = self.wedge_admitted(ctl)
        record['started'] -= 60_000
        FakeBroker.atomic(ctl.record, record)
        inspection = ctl.inspect()
        inspection['Id'] = 'a'*64
        inspection['State'].update(StartedAt=self.started_at_during(record),
                                   ExitCode=137 if oom else 1, OOMKilled=oom)
        inspection['Config']['Labels'].update({
            'com.docker.compose.project': 'suiba-vps',
            'com.docker.compose.service': 'bot',
        })
        ctl.inspect = lambda: inspection
        ctl.offline_node = lambda *args, **kwargs: self.calls.append(tuple(args[3:]))
        return ctl, record, inspection

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_prod_stop_closes_crash_and_saves_full_inspection_before_removal(self):
        for oom in (False, True):
            with self.subTest(oom=oom), tempfile.TemporaryDirectory() as root:
                ctl, record, inspection = self.crash_fixture(root, oom=oom)
                folder = ctl.folder(record)
                failure = (folder/'failure.json').read_bytes()

                def remove(args, **kwargs):
                    self.assertEqual(args, ['rm', inspection['Id']])
                    saved = json.loads((folder/'crash-closeout.json').read_bytes())
                    self.assertEqual(saved, {
                        'id': record['id'], 'container_id': inspection['Id'],
                        'StartedAt': inspection['State']['StartedAt'],
                        'ExitCode': 137 if oom else 1, 'OOMKilled': oom,
                        'verify': 'passed', 'inspect': [inspection],
                    })
                    self.calls.append('removed')

                ctl.docker.call = remove
                self.assertEqual(ctl.prod_stop(), {'status': 'completed'})
                actions = [('verify-without-lifecycle',), ('crash-closeout', record['id']),
                           ('helper', 'verify'), 'removed']
                self.assertEqual([call for call in self.calls if call in actions], actions)
                for path in (folder/'stop.json', ctl.state/'stop.json'):
                    self.assertEqual(json.loads(path.read_bytes())['status'], 'clean_stopped')
                self.assertFalse((ctl.state/'failed.json').exists())
                self.assertFalse(ctl.faults(record))
                self.assertEqual((folder/'failure.json').read_bytes(), failure)
                self.assertEqual(ctl.current()['status'], 'completed')

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_prod_stop_retries_after_removal_before_completion_receipts(self):
        with tempfile.TemporaryDirectory() as root:
            ctl, record, inspection = self.crash_fixture(root)

            def absent():
                raise RuntimeError('no such container')

            def docker(args, **kwargs):
                if args == ['rm', inspection['Id']]:
                    ctl.inspect = absent
                    return ''
                self.assertEqual(args[:2], ['ps', '-aq'])
                return ''

            ctl.docker.call = docker
            with patch.object(ctl, 'receipt', side_effect=OSError('interrupted')):
                with self.assertRaisesRegex(OSError, 'interrupted'):
                    ctl.prod_stop()
            self.assertEqual(ctl.current()['status'], 'failed_requires_review')
            self.assertTrue((ctl.folder(record)/'crash-closeout.json').exists())
            self.assertEqual(ctl.prod_stop(), {'status': 'completed'})

    def test_crash_closeout_refuses_missing_or_conflicting_evidence(self):
        def fail(*args, **kwargs):
            raise RuntimeError('fixture verification failed')

        for case in ('wrong record', 'preflight', 'running', 'old start', 'future start',
                     'partial verify', 'full verify', 'fault', 'foreign latch',
                     'pending mismatch', 'pending not proven', 'project', 'service', 'state'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as root:
                ctl, record, inspection = self.crash_fixture(root)
                folder = ctl.folder(record)
                failure = json.loads((folder/'failure.json').read_bytes())
                if case == 'wrong record':
                    failure['id'] = 'b'*32
                if case == 'preflight':
                    failure['stage'] = 'preflight'
                if case == 'running':
                    inspection['State']['Running'] = True
                if case in ('old start', 'future start'):
                    inspection['State']['StartedAt'] = self.started_at_during(
                        record, delta=-10 if case == 'old start' else 120)
                if case == 'partial verify':
                    ctl.offline_node = fail
                if case == 'full verify':
                    helper, image = ctl.helper()
                    helper.helper = fail
                    ctl.helper = lambda: (helper, image)
                if case == 'fault':
                    ctl.fault(record, 'UNRELATED_FAILURE')
                if case == 'foreign latch':
                    FakeBroker.atomic(ctl.state/'failed.json', {'id': 'b'*32})
                if case in ('pending mismatch', 'pending not proven'):
                    if case == 'pending not proven':
                        failure['stage'] = 'backup'
                    FakeBroker.atomic(folder/'mutation.json', {'pending': 'backup'})
                if case in ('project', 'service'):
                    inspection['Config']['Labels']['com.docker.compose.'+case] = 'other'
                if case == 'state':
                    inspection['State']['Status'] = 'dead'
                FakeBroker.atomic(folder/'failure.json', failure)

                self.assertFalse(ctl.crash_closeout_eligible(record))
                self.assertFalse((folder/'crash-closeout.json').exists())
                self.assertFalse(any(isinstance(call, tuple) and call[:1] == ('rm',)
                                     for call in self.calls))
                self.assertEqual(ctl.current()['status'], 'failed_requires_review')
                if case == 'full verify':
                    self.assertIn(('crash-closeout', record['id']), self.calls)
                else:
                    self.assertNotIn(('crash-closeout', record['id']), self.calls)

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_prod_stop_closes_an_admitted_failure(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.wedge_admitted(ctl)
            self.with_started_at(ctl, self.started_at_during(record))
            self.assertEqual(ctl.prod_stop(), {'status': 'completed'})
            closed = ctl.current()
            self.assertEqual(closed['status'], 'completed')
            self.assertEqual(closed['stage'], 'stopped')
            self.assertGreaterEqual(closed['stopped'], closed['started'])
            receipt = json.loads((ctl.folder(closed)/'stop.json').read_bytes())
            self.assertEqual(receipt['id'], closed['id'])
            self.assertEqual(receipt['status'], 'clean_stopped')
            self.assertEqual(receipt['errors'], [])
            self.assertFalse((ctl.state/'failed.json').exists())
            self.assertEqual(list(ctl.folder(closed).glob('fault-*.json')), [])
            self.assertFalse(ctl.faults(closed))
            # failure.json stays as the evidence of why the run failed.
            self.assertTrue((ctl.folder(closed)/'failure.json').exists())
            # The wedge is gone: a fresh explicit start is admitted.
            self.assertEqual(ctl.prod_start(), {'status': 'accepted'})

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_prod_stop_closes_a_monitoring_failure_whose_record_the_closeout_created(self):
        # The verify_prod explicit-stop sequence at unit level, for
        # the one state this change adds: a monitoring-stage session
        # is first finalized failed_requires_review by a stop that is
        # not prod-stop (its own failure stop / the post-stop hook),
        # and that close-out — not a run() handler — creates
        # failure.json, carrying the worker's stop reason as its
        # code. A later lawful prod_stop must close the record
        # through the same admitted close-out as a handler-written
        # record: the persisted code is evidence for the status,
        # never a blocker. An unaccepted fault still refuses.
        for faults, closes in (
                ((), True),
                (('LATCHED_FAILURE', 'CONTROLLER_EXIT_UNCONFIRMED'), True),
                (('DB_OR_MAINTENANCE_UNCONFIRMED',), False)):
            with self.subTest(faults=faults), tempfile.TemporaryDirectory() as root:
                ctl = self.make(root)
                record = self.monitoring_record(ctl)
                ctl.sui_db_path = lambda: self.worker_db(root, {
                    'running': False, 'emergency': False,
                    'error': 'UPSTREAM_HTTP_500', 'lastCandle': None})
                self.assertTrue(ctl.stop(expected=record['id'], source='failure'))
                self.assertEqual(ctl.current()['status'], 'failed_requires_review')
                folder = ctl.folder(record)
                self.assertEqual(json.loads((folder/'failure.json').read_bytes()),
                                 {'id': record['id'], 'stage': 'monitoring',
                                  'code': 'UPSTREAM_HTTP_500'})
                for code in faults:
                    ctl.fault(record, code)
                self.running = False
                self.with_started_at(ctl, self.started_at_during(record))
                path = folder/'closeout-diagnosis.json'
                if closes:
                    self.assertEqual(ctl.prod_stop(), {'status': 'completed'})
                    self.assertFalse(path.exists())
                    self.assertEqual(ctl.current()['status'], 'completed')
                    # The close-out's record of why the run failed
                    # stays in the folder, code included.
                    self.assertEqual(json.loads((folder/'failure.json').read_bytes()),
                                     {'id': record['id'], 'stage': 'monitoring',
                                      'code': 'UPSTREAM_HTTP_500'})
                else:
                    with self.assertRaises(Exception):
                        ctl.prod_stop()
                    self.assertEqual(ctl.current()['status'], 'failed_requires_review')
                    diagnosis = json.loads(path.read_bytes())
                    self.assertEqual(diagnosis, {
                        'id': record['id'], 'at': diagnosis['at'],
                        'preflight': 'failure_mismatch', 'admitted': 'fault_not_accepted',
                    })
                    self.assertEqual(ctl.prod_status()['closeout'], {
                        'preflight': 'failure_mismatch', 'admitted': 'fault_not_accepted',
                    })

    def test_prod_status_omits_invalid_closeout_diagnosis(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.admit(ctl)
            path = ctl.folder(record)/'closeout-diagnosis.json'
            self.assertNotIn('closeout', ctl.prod_status())
            path.write_text('invalid json')
            self.assertNotIn('closeout', ctl.prod_status())
            valid = {'id': record['id'], 'at': int(time.time()),
                     'preflight': None, 'admitted': 'verify_failed'}
            for change in ({'id': 'another-run'}, {'at': True}, {'at': -1},
                           {'admitted': 'arbitrary_code'}, {'preflight': []}, {'extra': None}):
                with self.subTest(change=change):
                    FakeBroker.atomic(path, {**valid, **change})
                    self.assertNotIn('closeout', ctl.prod_status())
            FakeBroker.atomic(path, valid)
            self.assertEqual(ctl.prod_status()['closeout'], {'preflight': None, 'admitted': 'verify_failed'})

    def test_closeout_refusal_records_first_failed_check(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.wedge_monitoring_db_failure(ctl)
            failure = ctl.folder(record)/'failure.json'
            self.assertFalse(ctl.preflight_closeout_eligible(record))
            self.assertEqual(ctl._closeout_refusal, ('preflight', 'failure_mismatch'))
            FakeBroker.atomic(failure, {'id': 'another-run', 'stage': 'preflight'})
            self.assertFalse(ctl.admitted_closeout_eligible(record))
            self.assertEqual(ctl._closeout_refusal, ('admitted', 'failure_mismatch'))
            FakeBroker.atomic(failure, {'id': record['id'], 'stage': 'preflight'})
            self.with_started_at(ctl, '0001-01-01T00:00:00Z')
            self.assertFalse(ctl.preflight_closeout_eligible(record))
            self.assertEqual(ctl._closeout_refusal, ('preflight', 'fault_not_accepted'))
            with patch.object(ctl, 'inspect', side_effect=RuntimeError('unreadable')):
                self.assertFalse(ctl.admitted_closeout_eligible(record))
            self.assertEqual(ctl._closeout_refusal, ('admitted', 'evidence_unreadable'))

    def wedge_monitoring_db_failure(self, ctl):
        code = 'DB_OR_MAINTENANCE_UNCONFIRMED'
        record = self.wedge_admitted(ctl, faults=(code, 'LATCHED_FAILURE'))
        FakeBroker.atomic(ctl.folder(record)/'failure.json',
                          {'id': record['id'], 'stage': 'monitoring', 'code': code})
        ctl.receipt(record, 'failed_state_unknown', ['LATCHED_FAILURE'])
        self.with_started_at(ctl, self.started_at_during(record))
        return record

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_prod_stop_closes_a_reverified_monitoring_db_failure(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.wedge_monitoring_db_failure(ctl)
            self.assertTrue(ctl.admitted_closeout_eligible(record))
            self.assertEqual(ctl.prod_stop(), {'status': 'completed'})
            self.assertFalse(ctl.faults(record))
            self.assertEqual(ctl.prod_stop(), {'status': 'completed'})

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_admitted_closeout_requires_matching_monitoring_db_failure_evidence(self):
        for artifact, change in (
                ('failure.json', {'stage': 'paper-start'}),
                ('failure.json', {'code': 'UPSTREAM_HTTP_500'}),
                ('mutation.json', {'pending': 'paper-start'}),
                ('fault-concrete.json', {'error': 'UNCLEAN_OR_UNKNOWN'})):
            with self.subTest(artifact=artifact, change=change), tempfile.TemporaryDirectory() as root:
                ctl = self.make(root)
                record = self.wedge_monitoring_db_failure(ctl)
                path = ctl.folder(record)/artifact
                evidence = json.loads(path.read_bytes()) if path.exists() else {'id': record['id']}
                FakeBroker.atomic(path, {**evidence, **change})
                self.assertFalse(ctl.admitted_closeout_eligible(record))

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_admitted_closeout_requires_both_monitoring_db_failure_receipts(self):
        for location in ('run', 'state'):
            for change in (
                    {'id': 'another-run'},
                    {'status': 'clean_stopped'},
                    {'errors': 'LATCHED_FAILURE'},
                    {'errors': ['LATCHED_FAILURE', 'UNCLEAN_OR_UNKNOWN']}):
                with self.subTest(location=location, change=change), tempfile.TemporaryDirectory() as root:
                    ctl = self.make(root)
                    record = self.wedge_monitoring_db_failure(ctl)
                    path = (ctl.folder(record) if location == 'run' else ctl.state)/'stop.json'
                    receipt = json.loads(path.read_bytes())
                    FakeBroker.atomic(path, {**receipt, **change})
                    self.assertFalse(ctl.admitted_closeout_eligible(record))
                    self.assertEqual(ctl._closeout_refusal, ('admitted', 'db_closeout_shape'))

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_admitted_closeout_rejects_monitoring_db_failure_when_helper_verify_fails(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.wedge_monitoring_db_failure(ctl)
            helper, image = ctl.helper()
            with patch.object(helper, 'helper', side_effect=RuntimeError('fixture verification failure')) as verify, \
                    patch.object(ctl, 'helper', return_value=(helper, image)):
                self.assertFalse(ctl.admitted_closeout_eligible(record))
                self.assertEqual(ctl._closeout_refusal, ('admitted', 'verify_failed'))
                verify.assert_called_once_with(image, 'verify')

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_prod_stop_refuses_an_admitted_failure_with_an_unclean_exit(self):
        for overrides in ({'ExitCode': 1}, {'OOMKilled': True}):
            with self.subTest(overrides=overrides), tempfile.TemporaryDirectory() as root:
                ctl = self.make(root)
                record = self.wedge_admitted(ctl)
                self.with_started_at(ctl, self.started_at_during(record))
                self.with_inspect_state(ctl, **overrides)
                self.assertFalse(ctl.admitted_closeout_eligible(record))
                self.assertEqual(ctl._closeout_refusal, ('admitted', 'container_not_clean'))
                with self.assertRaises(Exception): ctl.prod_stop()
                self.assertEqual(ctl.current()['status'], 'failed_requires_review')
                self.assertTrue((ctl.state/'failed.json').exists())

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_prod_stop_refuses_an_admitted_failure_when_db_verification_fails(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.wedge_admitted(ctl)
            self.with_started_at(ctl, self.started_at_during(record))
            def verify_sui():
                raise RuntimeError('fixture verification failure')
            ctl.verify_sui = verify_sui
            with self.assertRaises(Exception): ctl.prod_stop()
            self.assertEqual(ctl.current()['status'], 'failed_requires_review')
            self.assertTrue((ctl.state/'failed.json').exists())

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_prod_stop_refuses_an_admitted_failure_with_an_unknown_fault(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.wedge_admitted(
                ctl, faults=('LATCHED_FAILURE', 'DB_OR_MAINTENANCE_UNCONFIRMED'))
            self.with_started_at(ctl, self.started_at_during(record))
            with self.assertRaises(Exception): ctl.prod_stop()
            after = ctl.current()
            self.assertEqual(after['status'], 'failed_requires_review')
            self.assertTrue((ctl.state/'failed.json').exists())
            errors = {json.loads(f.read_bytes())['error']
                      for f in ctl.folder(after).glob('fault-*.json')}
            self.assertIn('DB_OR_MAINTENANCE_UNCONFIRMED', errors)

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_prod_stop_refuses_an_admitted_failure_with_a_pending_mutation(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.wedge_admitted(ctl)
            self.with_started_at(ctl, self.started_at_during(record))
            FakeBroker.atomic(ctl.folder(record)/'mutation.json',
                              {'pending': {'operation': 'fixture'}})
            with self.assertRaises(Exception): ctl.prod_stop()
            self.assertEqual(ctl.current()['status'], 'failed_requires_review')
            self.assertTrue((ctl.state/'failed.json').exists())

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_prod_stop_refuses_an_admitted_failure_while_the_container_runs(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.wedge_admitted(ctl)
            self.with_started_at(ctl, self.started_at_during(record))
            self.running = True
            with self.assertRaises(Exception): ctl.prod_stop()
            self.assertEqual(ctl.current()['status'], 'failed_requires_review')
            self.assertTrue((ctl.state/'failed.json').exists())

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_prod_stop_refuses_an_admitted_failure_when_the_container_never_started(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.wedge_admitted(ctl)
            self.with_started_at(ctl, '0001-01-01T00:00:00Z')
            with self.assertRaises(Exception): ctl.prod_stop()
            self.assertEqual(ctl.current()['status'], 'failed_requires_review')
            self.assertTrue((ctl.state/'failed.json').exists())

    def wedge_pending(self, ctl, stage, pending, faults=('OPERATION_COMPLETION_UNCONFIRMED', 'LATCHED_FAILURE')):
        # The durable shape a guarded operation leaves when it dies
        # on a non-4xx error (audit F-2): admission passed, the
        # failure record names the operation's stage, the pending
        # marker only the dead runner could clear is still set, and
        # the runner's own cleanup faulted the stranded pending.
        record = self.admit(ctl)
        record['admitted'] = True
        record['status'] = 'failed_requires_review'
        record['stage'] = stage
        FakeBroker.atomic(ctl.record, record)
        FakeBroker.atomic(ctl.folder(record)/'failure.json',
                          {'id': record['id'], 'stage': stage, 'error': 'RuntimeError'})
        FakeBroker.atomic(ctl.folder(record)/'mutation.json',
                          {'id': record['id'], 'pending': pending})
        for code in faults:
            ctl.fault(record, code)
        return ctl.current()

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_prod_stop_closes_an_admitted_failure_with_a_stranded_backup_pending(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.wedge_pending(ctl, 'backup', 'backup')
            self.with_started_at(ctl, '0001-01-01T00:00:00Z')
            self.assertEqual(ctl.prod_stop(), {'status': 'completed'})
            closed = ctl.current()
            self.assertEqual(closed['status'], 'completed')
            self.assertFalse((ctl.state/'failed.json').exists())
            self.assertEqual(list(ctl.folder(closed).glob('fault-*.json')), [])
            # The stranded pending and the failure record stay in
            # the folder as the evidence of the shape that was
            # closed; nothing downstream reads a completed folder's
            # mutation journal.
            mutation = json.loads((ctl.folder(closed)/'mutation.json').read_bytes())
            self.assertEqual(mutation['pending'], 'backup')
            self.assertTrue((ctl.folder(closed)/'failure.json').exists())
            self.assertEqual(ctl.prod_start(), {'status': 'accepted'})

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_prod_stop_closes_a_stranded_unlatch_pending_under_its_stage_name(self):
        # The one stage whose journaled operation differs from the
        # stage name: failure.json says 'maintenance-release',
        # mutation.json says 'unlatch' (GUARD_STAGE_OPERATIONS).
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.wedge_pending(ctl, 'maintenance-release', 'unlatch')
            self.with_started_at(ctl, '0001-01-01T00:00:00Z')
            self.assertEqual(ctl.prod_stop(), {'status': 'completed'})
            self.assertEqual(ctl.current()['status'], 'completed')
            self.assertEqual(ctl.prod_start(), {'status': 'accepted'})

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_prod_stop_closes_a_stranded_arm_pending_after_the_worker_started(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.wedge_pending(ctl, 'arm', 'arm')
            self.with_started_at(ctl, self.started_at_during(record))
            self.assertEqual(ctl.prod_stop(), {'status': 'completed'})
            self.assertEqual(ctl.current()['status'], 'completed')
            self.assertEqual(ctl.prod_start(), {'status': 'accepted'})

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_prod_stop_refuses_a_pending_that_mismatches_the_failure_stage(self):
        for stage, pending in (('monitoring', 'backup'), ('arm', 'paper-start'),
                               ('backup', 'arm'), ('monitoring', 'unlatch')):
            with self.subTest(stage=stage, pending=pending), tempfile.TemporaryDirectory() as root:
                ctl = self.make(root)
                record = self.wedge_pending(ctl, stage, pending)
                self.with_started_at(ctl, self.started_at_during(record))
                with self.assertRaises(Exception): ctl.prod_stop()
                self.assertEqual(ctl.current()['status'], 'failed_requires_review')
                self.assertTrue((ctl.state/'failed.json').exists())

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_prod_stop_refuses_a_stranded_backup_pending_when_the_container_started(self):
        # The backup's not-in-effect proof is the never-started
        # evidence; a container that started with the session
        # disproves nothing about the backup but breaks the proof,
        # so the shape stays manual.
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.wedge_pending(ctl, 'backup', 'backup')
            self.with_started_at(ctl, self.started_at_during(record))
            with self.assertRaises(Exception): ctl.prod_stop()
            self.assertEqual(ctl.current()['status'], 'failed_requires_review')
            self.assertTrue((ctl.state/'failed.json').exists())

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_prod_stop_retires_an_orphan_failed_latch(self):
        # Audit F-7: a latch whose runner died before publishing
        # any record blocks prod_start forever and nothing else
        # removes it. prod_stop retires it as evidence.
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            FakeBroker.atomic(ctl.state/'failed.json',
                              {'id': 'c'*32, 'status': 'manual_reconciliation_required'})
            self.assertTrue(ctl.prod_status()['requires_review'])
            with self.assertRaises(Exception): ctl.prod_start()
            self.assertEqual(ctl.prod_stop(), {'status': 'not_started'})
            self.assertFalse((ctl.state/'failed.json').exists())
            retired = ctl.state/('failed-orphan-'+'c'*32+'.json')
            self.assertEqual(json.loads(retired.read_bytes()),
                             {'id': 'c'*32, 'status': 'manual_reconciliation_required'})
            self.assertFalse(ctl.prod_status()['requires_review'])
            self.assertEqual(ctl.prod_start(), {'status': 'accepted'})

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_prod_stop_leaves_an_unreadable_orphan_latch_in_place(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            (ctl.state/'failed.json').write_bytes(b'not-json{')
            self.assertEqual(ctl.prod_stop(), {'status': 'not_started'})
            self.assertTrue((ctl.state/'failed.json').exists())
            self.assertEqual(list(ctl.state.glob('failed-orphan-*.json')), [])
            with self.assertRaises(Exception): ctl.prod_start()

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_cleanup_lock_contention_returns_false_without_faulting(self):
        # Audit F-9: a deployment holding the shared lock while a
        # stop finalizes is transient contention. The production
        # cleanup must report failure without latching a fault, so
        # the same stop can close the run once the deployment ends.
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.wedge_admitted(ctl, faults=())
            self.with_started_at(ctl, self.started_at_during(record))
            validation = c.Controller(ctl.b, ctl.validation_state)
            with validation.deployment_lock():
                self.assertFalse(ctl.stop(expected=record['id'], source='prod-stop'))
            self.assertEqual(ctl.current()['status'], 'failed_requires_review')
            self.assertFalse((ctl.state/'failed.json').exists())
            self.assertEqual(list(ctl.folder(record).glob('fault-*.json')), [])
            self.assertFalse((ctl.folder(record)/'stop.json').exists())
            self.assertEqual(ctl.prod_stop(), {'status': 'completed'})

    def test_prod_status_marks_an_abort_inhibit_as_requiring_review(self):
        # Audit F-8: the inhibit blocks prod_start outright, so
        # prod_status must surface it instead of leaving the start
        # refusal reasonless.
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root)
            record = self.admit(ctl)
            self.assertFalse(ctl.prod_status()['requires_review'])
            FakeBroker.atomic(ctl.state/'abort-inhibit.json',
                              {'status': 'manual_reconciliation_required'})
            self.assertTrue(ctl.prod_status()['requires_review'])
            with self.assertRaises(Exception): ctl.prod_start()


class ProductionMatrixTests(unittest.TestCase):
    # The standing state-matrix net from the 2026-11-11 production
    # lifecycle audit. Every reachable production record shape is
    # built with the ProductionTests fakes and driven through
    # prod_stop (and prod_start behind it) against the expectation
    # table below. A shape marked 'refuses' is a deliberate
    # decision — manual reconciliation — not an accident, and a
    # shape marked 'closes' must stay closable: the table documents
    # intent, so a controller change that silently wedges a
    # closable shape, or silently closes one that must stay
    # manual, fails here instead of on the host. The orphan-latch
    # and abort-inhibit rows have their own methods because their
    # prod_stop expectation is not a record status.
    def setUp(self):
        # Same deploy-lock ownership stand-in as ProductionTests.
        self.broker_locks = set()
        original = os.fstat
        def fstat(fd):
            value = original(fd)
            if os.readlink('/proc/self/fd/'+str(fd)) in self.broker_locks:
                fields = list(value); fields[4] = 0
                return os.stat_result(fields)
            return value
        ownership = patch.object(os, 'fstat', fstat)
        ownership.start(); self.addCleanup(ownership.stop)

    def fixture(self, root):
        fx = ProductionTests()
        fx.broker_locks = self.broker_locks
        ctl = fx.make(root)
        self.addCleanup(fx.patch_policy.stop)
        self.addCleanup(fx.patch_watchdog.stop)
        return fx, ctl

    def shape_running(self, fx, ctl, trading=True):
        record = fx.admit(ctl)
        record['admitted'] = True
        FakeBroker.atomic(ctl.record, record)
        fx.running = True
        fx.trading = trading
        return ctl.current()

    def shape_completed(self, fx, ctl):
        self.shape_running(fx, ctl)
        self.assertEqual(ctl.prod_stop(), {'status': 'completed'})
        return ctl.current()

    def shape_preflight(self, fx, ctl):
        record = fx.wedge_preflight(ctl)
        fx.with_started_at(ctl, '0001-01-01T00:00:00Z')
        return record

    def shape_boundary(self, fx, ctl):
        record = self.shape_preflight(fx, ctl)
        record['admitted'] = True
        FakeBroker.atomic(ctl.record, record)
        return ctl.current()

    def shape_admitted(self, fx, ctl):
        record = fx.wedge_admitted(ctl)
        fx.with_started_at(ctl, fx.started_at_during(record))
        return record

    def shape_crash(self, fx, ctl):
        record = self.shape_admitted(fx, ctl)
        fx.with_inspect_state(ctl, ExitCode=1)
        return record

    def shape_post_stop_intent(self, fx, ctl):
        record = self.shape_admitted(fx, ctl)
        FakeBroker.atomic(ctl.folder(record)/'stop-request.json',
                          {'id': record['id'], 'source': 'post-stop'})
        return record

    def shape_failed(self, fx, ctl, stage, pending=None, faults=(), started='during'):
        record = fx.admit(ctl)
        record['admitted'] = True
        record['status'] = 'failed_requires_review'
        record['stage'] = stage
        FakeBroker.atomic(ctl.record, record)
        FakeBroker.atomic(ctl.folder(record)/'failure.json',
                          {'id': record['id'], 'stage': stage, 'error': 'RuntimeError'})
        if pending is not None:
            FakeBroker.atomic(ctl.folder(record)/'mutation.json',
                              {'id': record['id'], 'pending': pending})
        for code in faults:
            ctl.fault(record, code)
        fx.with_started_at(ctl, '0001-01-01T00:00:00Z' if started == 'never'
                           else fx.started_at_during(record))
        return ctl.current()

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_state_matrix(self):
        occ = ('OPERATION_COMPLETION_UNCONFIRMED', 'LATCHED_FAILURE')
        rows = [
            # (1) a healthy in_progress session, stopped by prod_stop
            ('normal-stop', lambda fx, ctl: self.shape_running(fx, ctl), 'closes'),
            # (2) an already completed session
            ('completed', lambda fx, ctl: self.shape_completed(fx, ctl), 'closes'),
            # (3) the R1 preflight wedge (PR #186/#187)
            ('r1-preflight', lambda fx, ctl: self.shape_preflight(fx, ctl), 'closes'),
            # (4) the R3 admitted monitoring failure (PR #189)
            ('r3-monitoring', lambda fx, ctl: self.shape_admitted(fx, ctl), 'closes'),
            # (5) F-2: stranded backup pending, worker never started
            ('f2-pending-backup', lambda fx, ctl: self.shape_failed(
                fx, ctl, 'backup', 'backup', occ, 'never'), 'closes'),
            # (6) F-3: preflight failure after the admission flip
            ('f3-boundary', lambda fx, ctl: self.shape_boundary(fx, ctl), 'closes'),
            # (7) readiness failure: no faults at all, R3 closes it
            ('readiness', lambda fx, ctl: self.shape_failed(
                fx, ctl, 'worker-readiness'), 'closes'),
            # (8) crash / non-zero exit: manual reconciliation, by design
            ('crash-exit-1', lambda fx, ctl: self.shape_crash(fx, ctl), 'refuses'),
            # (9) in_progress zombie: controller dead, worker still up
            ('zombie', lambda fx, ctl: self.shape_running(fx, ctl, trading=False), 'closes'),
            # (12) F-1 with the post-stop hook's intent written first
            ('post-stop-intent', lambda fx, ctl: self.shape_post_stop_intent(fx, ctl), 'closes'),
            # F-2 companions: the stage-name mapping row, a started
            # operation row, and the two refusal rows (stage
            # mismatch, and a backup whose container did start).
            ('f2-unlatch', lambda fx, ctl: self.shape_failed(
                fx, ctl, 'maintenance-release', 'unlatch', occ, 'never'), 'closes'),
            ('f2-arm', lambda fx, ctl: self.shape_failed(
                fx, ctl, 'arm', 'arm', occ, 'during'), 'closes'),
            ('f2-mismatch', lambda fx, ctl: self.shape_failed(
                fx, ctl, 'monitoring', 'backup', occ, 'during'), 'refuses'),
            ('f2-backup-started', lambda fx, ctl: self.shape_failed(
                fx, ctl, 'backup', 'backup', occ, 'during'), 'refuses'),
        ]
        for name, build, expected in rows:
            with self.subTest(shape=name), tempfile.TemporaryDirectory() as root:
                fx, ctl = self.fixture(root)
                build(fx, ctl)
                if expected == 'closes':
                    self.assertEqual(ctl.prod_stop(), {'status': 'completed'})
                    self.assertEqual(ctl.current()['status'], 'completed')
                    self.assertEqual(ctl.prod_start(), {'status': 'accepted'})
                else:
                    with self.assertRaises(Exception): ctl.prod_stop()
                    self.assertEqual(ctl.current()['status'], 'failed_requires_review')
                    with self.assertRaises(Exception): ctl.prod_start()

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_orphan_latch_row(self):
        # (10) F-7: no record, only the failed.json latch.
        with tempfile.TemporaryDirectory() as root:
            fx, ctl = self.fixture(root)
            FakeBroker.atomic(ctl.state/'failed.json',
                              {'id': 'c'*32, 'status': 'manual_reconciliation_required'})
            self.assertEqual(ctl.prod_stop(), {'status': 'not_started'})
            self.assertFalse((ctl.state/'failed.json').exists())
            self.assertTrue((ctl.state/('failed-orphan-'+'c'*32+'.json')).exists())
            self.assertEqual(ctl.prod_start(), {'status': 'accepted'})

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_abort_inhibit_row(self):
        # (11) F-8: a completed session behind an abort inhibit —
        # prod_stop is unaffected, prod_start refuses, and
        # prod_status surfaces the reason.
        with tempfile.TemporaryDirectory() as root:
            fx, ctl = self.fixture(root)
            self.shape_completed(fx, ctl)
            FakeBroker.atomic(ctl.state/'abort-inhibit.json',
                              {'status': 'manual_reconciliation_required'})
            self.assertTrue(ctl.prod_status()['requires_review'])
            self.assertEqual(ctl.prod_stop(), {'status': 'completed'})
            with self.assertRaises(Exception): ctl.prod_start()


class ProductionRetryResetTests(unittest.TestCase):
    # F-10 (2026-11-11): a production session that hard-stops
    # leaves its runtime error latched in the worker database.
    # The paper lineage clears that stale error once at a
    # retry-admitted start; production never admitted a retry,
    # so every start after the first hard stop failed at
    # worker-readiness with runtimeClear stuck false (field runs
    # 5a8cd997 and 71ef9ce2, whose failure.json carried no
    # stale_reset field at all). The R3 close-out in prod_stop is
    # the human review of the failure, so a predecessor closed
    # that way — completed/clean_stopped with failure.json in its
    # folder naming its own id — admits the next start as a
    # retry, and the shared wait_ready machinery sends the
    # worker's scoped reset exactly once.
    def setUp(self):
        # Same deploy-lock ownership stand-in as ProductionTests.
        self.broker_locks = set()
        original = os.fstat
        def fstat(fd):
            value = original(fd)
            if os.readlink('/proc/self/fd/'+str(fd)) in self.broker_locks:
                fields = list(value); fields[4] = 0
                return os.stat_result(fields)
            return value
        ownership = patch.object(os, 'fstat', fstat)
        ownership.start(); self.addCleanup(ownership.stop)

    def fixture(self, root):
        fx = ProductionTests()
        fx.broker_locks = self.broker_locks
        ctl = fx.make(root)
        self.addCleanup(fx.patch_policy.stop)
        self.addCleanup(fx.patch_watchdog.stop)
        return fx, ctl

    def closed_predecessor(self, fx, ctl, failure='same'):
        # The durable shape after prod_stop closes a session out:
        # the record is completed with a clean_stopped receipt,
        # and a failed session's folder keeps failure.json as
        # evidence. 'same' names the record itself (an R3-closed
        # failure); the other variants must not admit a retry.
        record = fx.admit(ctl)
        FakeBroker.atomic(ctl.folder(record)/'stop.json',
                          {'id': record['id'], 'status': 'clean_stopped'})
        if failure == 'same':
            FakeBroker.atomic(ctl.folder(record)/'failure.json',
                              {'id': record['id'], 'stage': 'monitoring', 'error': 'RuntimeError'})
        elif failure == 'other':
            FakeBroker.atomic(ctl.folder(record)/'failure.json',
                              {'id': '0'*32, 'stage': 'monitoring', 'error': 'RuntimeError'})
        elif failure == 'garbage':
            (ctl.folder(record)/'failure.json').write_bytes(b'\xff\xfe not json')
        record['status'] = 'completed'
        FakeBroker.atomic(ctl.record, record)
        return record

    def deployment(self, runtime_clear, scope):
        return {'startReady': runtime_clear,
                'readiness': {'connectivity': True, 'apiAccess': True, 'emergencyClear': True,
                              'runtimeClear': runtime_clear, 'suiHealthy': runtime_clear,
                              'suiFresh': runtime_clear, 'ledger': True},
                'resetScope': scope}

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_start_after_closed_failure_admits_retry_and_resets_once(self):
        with tempfile.TemporaryDirectory() as root:
            fx, ctl = self.fixture(root)
            self.closed_predecessor(fx, ctl)
            ctl.note_start()
            ctl.admit_session()
            self.assertTrue(ctl.retry_admitted)
            fx.running = True
            pages = iter([self.deployment(False, reset_scope()),
                          self.deployment(True, reset_scope(pending=False))])
            resets = []
            def api(method, path, value=None):
                if path == '/api/control':
                    resets.append(value)
                    return {'running': False}
                return next(pages)
            ctl.api = api
            with patch.object(c.time, 'sleep'):
                self.assertTrue(ctl.wait_ready(10**13)['startReady'])
            expected = {key: value for key, value in reset_scope().items()
                        if key not in ('eligible', 'reason', 'pending')}
            self.assertEqual(resets, [{'command': 'reset', 'expectedReset': expected}])
            self.assertTrue(ctl.stale_reset_ok)

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_start_after_normal_stop_is_fresh_and_never_resets(self):
        with tempfile.TemporaryDirectory() as root:
            fx, ctl = self.fixture(root)
            self.closed_predecessor(fx, ctl, failure='none')
            ctl.note_start()
            ctl.admit_session()
            self.assertFalse(ctl.retry_admitted)
            fx.running = True
            calls = []
            stale = self.deployment(False, reset_scope())
            def api(method, path, value=None):
                calls.append((method, path, value))
                return stale
            ctl.api = api
            with patch.object(c.time, 'monotonic', side_effect=[0, 0, 61]), \
                 patch.object(c.time, 'time', return_value=0), patch.object(c.time, 'sleep'):
                with self.assertRaises(RuntimeError): ctl.wait_ready(10**13)
            self.assertEqual([x for x in calls if x[1] == '/api/control'], [])
            self.assertEqual(getattr(ctl, 'stale_reset_attempts', 0), 0)

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_mismatched_or_unreadable_failure_evidence_stays_fresh(self):
        for failure in ('other', 'garbage'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as root:
                fx, ctl = self.fixture(root)
                self.closed_predecessor(fx, ctl, failure=failure)
                ctl.note_start()
                ctl.admit_session()
                self.assertFalse(ctl.retry_admitted)

    @unittest.skipIf(os.name == 'nt', 'Linux flock')
    def test_retry_start_still_refuses_on_emergency_or_ineligible_scope(self):
        from types import SimpleNamespace
        cases = []
        emergency = self.deployment(False, reset_scope())
        emergency['readiness']['emergencyClear'] = False
        cases.append((emergency, 'RESET_EMERGENCY_ACTIVE'))
        ineligible = self.deployment(False, {**reset_scope(), 'eligible': False,
                                             'reason': 'RESET_SCOPE_CHANGED'})
        cases.append((ineligible, 'RESET_SCOPE_CHANGED'))
        for page, code in cases:
            with self.subTest(code=code), tempfile.TemporaryDirectory() as root:
                fx, ctl = self.fixture(root)
                self.closed_predecessor(fx, ctl)
                original_api = ctl.api
                def api(method, path, value=None):
                    if path == '/api/deployment':
                        return {'mode': 'PAPER', 'running': False, 'maintenance': False,
                                'databaseHealthy': True, 'ledgerOk': True,
                                'paperCheck': {'enabled': True, 'armed': False}, **page}
                    return original_api(method, path, value)
                ctl.api = api
                ctl.note_start()
                with patch.object(os, 'statvfs', return_value=SimpleNamespace(
                        f_bavail=30*1024**3, f_frsize=1, f_favail=200000)):
                    with self.assertRaisesRegex(RuntimeError, code): ctl.run()
                self.assertTrue(ctl.retry_admitted)
                record = ctl.current()
                self.assertEqual(record['status'], 'failed_requires_review')
                self.assertEqual(record['stage'], 'worker-readiness')
                evidence = json.loads((ctl.folder(record)/'failure.json').read_bytes())
                self.assertEqual(evidence['reset_refusal'], code)
                self.assertNotIn('stale_reset', evidence)


class ProgramReadTests(unittest.TestCase):
    def test_controller_fits_its_program_read_maximum(self):
        # main() reads this file whole through the broker's
        # read_trusted before dispatching anything. The 64 KiB
        # default fits state files only; the controller passed it
        # at the production-ops stage, after which every host
        # entry point refused to run — while FakeBroker, which
        # ignores the maximum, kept this suite green.
        source = Path(c.__file__).read_bytes()
        self.assertLess(len(source), c.PROGRAM_READ_MAXIMUM)
        self.assertIn('read_trusted(Path(__file__), maximum=PROGRAM_READ_MAXIMUM)',
                      source.decode())

    def test_diagnostics_carry_reset_outcome_and_cycle_evidence(self):
        # The 2026-11-07 readiness failure could not be attributed:
        # the record showed only the predecessor's persisted error,
        # not whether the stale reset landed or what the worker's
        # own cycles failed with. These three carriers close that
        # gap; keep them wired together.
        source = Path(c.__file__).read_text()
        self.assertIn("failure['stale_reset'] = {'sent': True,", source)
        self.assertIn('operation_events ORDER BY timestamp DESC LIMIT 10',
                      c.DIAGNOSTIC_QUERY)
        self.assertIn("key='operation_state'", c.DIAGNOSTIC_QUERY)
        self.assertIn("'evidence': report['evidence'] if report is not None else None",
                      source)


class ExportBackupWaitTests(unittest.TestCase):
    # An export issued right after start races the supervisor,
    # which records the pre-run backup only after admission
    # creates it. export_snapshot now waits for that record,
    # bounded, and only while the same run is in_progress.
    BACKUP_FILE = 'paper-check-' + 'b'*32 + '.tar'

    def record(self, **overrides):
        base = {'id': 'a'*32, 'status': 'in_progress',
                'controller': {'pid': 99999999, 'start': '0', 'boot': str(uuid.UUID(int=0))}}
        base.update(overrides)
        return base

    def with_backup(self, **overrides):
        return self.record(backup={'file': self.BACKUP_FILE, 'sha256': 'c'*64}, **overrides)

    def make(self, root, script):
        from types import SimpleNamespace
        root = Path(root)
        backups = root/'backups'; backups.mkdir(mode=0o700)
        (backups/self.BACKUP_FILE).write_bytes(b'fixture-archive')
        program = root/'export_fixture.py'
        program.write_text("def build_export(stream, record):\n"
                           "    return b'pkg:'+stream.read()+b':'+record['id'].encode()\n")
        @contextlib.contextmanager
        def regular(path):
            fd = os.open(path, os.O_RDONLY)
            try: yield fd
            finally: os.close(fd)
        ctl = object.__new__(c.Controller)
        ctl.b = SimpleNamespace(BACKUPS=backups, regular=regular,
            decode=FakeBroker.decode, read_trusted=FakeBroker.read_trusted)
        self.reads = 0
        def current(expected=None):
            self.reads += 1
            return script[min(self.reads, len(script))-1]
        ctl.current = current
        self.clock = [0.0]
        self.sleeps = []
        def sleep(seconds):
            self.sleeps.append(seconds)
            self.clock[0] += seconds
        fake_time = SimpleNamespace(monotonic=lambda: self.clock[0], sleep=sleep, time=time.time)
        patcher = patch.object(c, 'EXPORT_PROGRAM', program)
        patcher.start(); self.addCleanup(patcher.stop)
        patcher = patch.object(c, 'time', fake_time)
        patcher.start(); self.addCleanup(patcher.stop)
        return ctl

    def refused(self, ctl):
        with self.assertRaises(c.SnapshotExportRejected) as raised:
            ctl.export_snapshot()
        self.assertEqual(raised.exception.code, 'EXPORT_BACKUP_MISSING')

    def test_backup_already_recorded_exports_without_waiting(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root, [self.with_backup(status='completed')])
            self.assertEqual(ctl.export_snapshot(), b'pkg:fixture-archive:' + b'a'*32)
            self.assertEqual(self.reads, 1)
            self.assertEqual(self.sleeps, [])

    def test_backup_appearing_on_a_later_poll_exports(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root, [self.record(), self.record(), self.with_backup()])
            self.assertEqual(ctl.export_snapshot(), b'pkg:fixture-archive:' + b'a'*32)
            self.assertEqual(self.reads, 3)
            self.assertEqual(self.sleeps, [c.EXPORT_BACKUP_POLL_SECONDS]*2)

    def test_terminal_record_without_backup_refuses_without_polling(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root, [self.record(status='completed')])
            self.refused(ctl)
            self.assertEqual(self.reads, 1)
            self.assertEqual(self.sleeps, [])

    def test_run_change_during_the_wait_refuses(self):
        with tempfile.TemporaryDirectory() as root:
            other = self.with_backup(id='d'*32)
            ctl = self.make(root, [self.record(), other])
            self.refused(ctl)
            self.assertEqual(self.reads, 2)
            self.assertEqual(self.sleeps, [c.EXPORT_BACKUP_POLL_SECONDS])

    def test_leaving_in_progress_during_the_wait_refuses(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root, [self.record(), self.record(status='finishing')])
            self.refused(ctl)
            self.assertEqual(self.reads, 2)
            self.assertEqual(self.sleeps, [c.EXPORT_BACKUP_POLL_SECONDS])

    def test_window_expiry_refuses(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = self.make(root, [self.record()])
            self.refused(ctl)
            self.assertEqual(sum(self.sleeps), c.EXPORT_BACKUP_WAIT_SECONDS)
            self.assertTrue(all(s == c.EXPORT_BACKUP_POLL_SECONDS for s in self.sleeps))
            self.assertEqual(self.reads, 1+len(self.sleeps))


class RequestCallerScopeTests(unittest.TestCase):
    ACCOUNTS = {'suiba-deploy': type('A', (), {'pw_name': 'suiba-deploy', 'pw_uid': 1001})(),
                'suiba-observe': type('A', (), {'pw_name': 'suiba-observe', 'pw_uid': 1002})()}

    def getpwnam(self, name):
        return self.ACCOUNTS[name]

    def test_deploy_caller_accepted(self):
        env = {'SUDO_USER': 'suiba-deploy', 'SUDO_UID': '1001'}
        self.assertEqual(c.request_caller(env, self.getpwnam), 'deploy')

    def test_observe_caller_accepted(self):
        env = {'SUDO_USER': 'suiba-observe', 'SUDO_UID': '1002'}
        self.assertEqual(c.request_caller(env, self.getpwnam), 'observe')

    def test_unknown_or_mismatched_caller_refused(self):
        for env in ({'SUDO_USER': 'ubuntu', 'SUDO_UID': '1000'},
                    {'SUDO_USER': 'suiba-observe', 'SUDO_UID': '1001'},
                    {'SUDO_USER': 'suiba-deploy'},
                    {}):
            with self.assertRaises(Exception):
                c.request_caller(env, self.getpwnam)

    def test_observe_scope_is_read_only_statuses_and_prod_public_extract_only(self):
        c.require_caller_scope('observe', {'operation': 'status'})
        c.require_caller_scope('observe', {'operation': 'prod-status'})
        c.require_caller_scope('observe', {'operation': 'export-prod-snapshot'})
        for request in ({'operation': 'start', 'duration': '30m'},
                        {'operation': 'diagnose'},
                        {'operation': 'prod-start'},
                        {'operation': 'prod-stop'},
                        {'operation': 'export-snapshot'},
                        {'operation': 'export-prod-snapshot', 'sha': 'x'},
                        {'operation': 'prod-status', 'sha': 'x'},
                        {'operation': 'status', 'sha': 'x'},
                        {'operation': 'status', 'duration': '30m'},
                        {}, 'status', None):
            with self.assertRaises(Exception):
                c.require_caller_scope('observe', request)

    def test_deploy_scope_unrestricted_by_caller_check(self):
        c.require_caller_scope('deploy', {'operation': 'start', 'duration': '6h'})
        c.require_caller_scope('deploy', {'operation': 'status'})
        c.require_caller_scope('deploy', {'operation': 'prod-status'})
        c.require_caller_scope('deploy', {'operation': 'prod-start'})


class DeclaredPauseTests(unittest.TestCase):
    def deployment(self, running, connectivity, runtime_clear=True, emergency_clear=True):
        return {'running': running,
                'readiness': {'connectivity': connectivity, 'runtimeClear': runtime_clear,
                              'emergencyClear': emergency_clear}}

    def test_only_the_declared_recovery_pause_qualifies(self):
        self.assertTrue(c.declared_pause(self.deployment(False, False)))
        self.assertFalse(c.declared_pause(self.deployment(True, False)))
        self.assertFalse(c.declared_pause(self.deployment(False, True)))
        self.assertFalse(c.declared_pause(self.deployment(False, False, runtime_clear=False)))
        self.assertFalse(c.declared_pause(self.deployment(False, False, emergency_clear=False)))
        self.assertFalse(c.declared_pause({'running': False}))
        self.assertFalse(c.declared_pause({'running': False, 'readiness': 'DEGRADED'}))
        self.assertFalse(c.declared_pause({'running': False, 'readiness': {'connectivity': False}}))


class MonitorPauseTests(unittest.TestCase):
    def build(self, tmp, deployment, market_age_ms=0):
        from types import SimpleNamespace
        root = Path(tmp)
        broker_state = root/'state'; broker_state.mkdir(exist_ok=True)
        backups = root/'backups'; backups.mkdir(exist_ok=True)
        b = SimpleNamespace(STATE=broker_state, BACKUPS=backups,
                            decode=FakeBroker.decode, read_trusted=FakeBroker.read_trusted,
                            atomic=FakeBroker.atomic, directory=FakeBroker.directory,
                            Docker=lambda state: SimpleNamespace(
                                call=lambda args, **kw: json.dumps({'MemPerc': '10%'})))
        ctl = c.Controller(b, broker_state)
        ctl.system = lambda *args: None
        ctl.inspect = lambda: {'State': {'Running': True, 'OOMKilled': False,
                                         'Health': {'Status': 'healthy'}}, 'RestartCount': 0}
        ctl.note_market = lambda market: None
        ctl.expected_source = 'DeepBook'
        now_ms = int(time.time()*1000)
        def api(method, path, body=None):
            if path == '/api/deployment': return deployment
            if path == '/api/pairs': return {'selected': 'SUI_USDC'}
            if path == '/api/dashboard/summary':
                return {'summary': {'marketData': {'source': 'DeepBook',
                                                   'lastSuccessAt': now_ms-market_age_ms}}}
            raise AssertionError(path)
        ctl.api = api
        return ctl

    def deployment(self, running, connectivity, runtime_clear=True, emergency_clear=True):
        return {'mode': 'PAPER', 'running': running, 'databaseHealthy': True, 'ledgerOk': True,
                'readiness': {'connectivity': connectivity, 'runtimeClear': runtime_clear,
                              'emergencyClear': emergency_clear}}

    def test_running_with_fresh_market_monitors_normally(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            ctl = self.build(tmp, self.deployment(True, True))
            ctl.monitor_once('timer')
            self.assertIsNone(ctl.pause_since)

    def test_running_with_stale_market_still_fails(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            ctl = self.build(tmp, self.deployment(True, True), market_age_ms=120000)
            with self.assertRaises(Exception): ctl.monitor_once('timer')

    def test_declared_pause_is_tolerated_and_tracked(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            ctl = self.build(tmp, self.deployment(False, False), market_age_ms=3600000)
            ctl.monitor_once('timer')
            self.assertIsNotNone(ctl.pause_since)

    def test_pause_beyond_the_outer_bound_fails(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            ctl = self.build(tmp, self.deployment(False, False), market_age_ms=3600000)
            ctl.pause_since = time.time()*1000 - c.PAUSE_OUTER_LIMIT_MS - 1000
            with self.assertRaises(Exception): ctl.monitor_once('timer')

    def test_stops_that_are_not_declared_pauses_still_fail(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            errored = self.build(tmp, self.deployment(False, False, runtime_clear=False))
            with self.assertRaises(Exception): errored.monitor_once('timer')
            plain = self.build(tmp, self.deployment(False, True))
            with self.assertRaises(Exception): plain.monitor_once('timer')
            emergency = self.build(tmp, self.deployment(False, False, emergency_clear=False))
            with self.assertRaises(Exception): emergency.monitor_once('timer')

    def test_resume_clears_the_pause_clock(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            ctl = self.build(tmp, self.deployment(False, False), market_age_ms=3600000)
            ctl.monitor_once('timer')
            self.assertIsNotNone(ctl.pause_since)
            paused_api = ctl.api
            running = self.deployment(True, True)
            now_ms = int(time.time()*1000)
            def api(method, path, body=None):
                if path == '/api/deployment': return running
                if path == '/api/dashboard/summary':
                    return {'summary': {'marketData': {'source': 'DeepBook', 'lastSuccessAt': now_ms}}}
                return paused_api(method, path, body)
            ctl.api = api
            ctl.monitor_once('timer')
            self.assertIsNone(ctl.pause_since)


class EpisodeEvidenceTests(unittest.TestCase):
    def test_valid_episode_shape(self):
        good = {'s': 1794000000000, 'm': 3000, 'f': 1, 'y': {'MarketData/CANDLE_STALE': 1}}
        self.assertTrue(c.valid_episode(good))
        self.assertTrue(c.valid_episode({'s': 1, 'm': 0, 'f': 0, 'y': {}}))
        self.assertFalse(c.valid_episode(None))
        self.assertFalse(c.valid_episode({'s': 1, 'm': 2, 'f': 3}))
        self.assertFalse(c.valid_episode({'s': 1, 'm': 2, 'f': 3, 'y': {}, 'x': 1}))
        self.assertFalse(c.valid_episode({'s': -1, 'm': 2, 'f': 3, 'y': {}}))
        self.assertFalse(c.valid_episode({'s': 1, 'm': 2, 'f': 3, 'y': {'bad key': 1}}))
        self.assertFalse(c.valid_episode({'s': 1, 'm': 2, 'f': 3, 'y': {'MarketData/CANDLE_STALE': 0}}))
        self.assertFalse(c.valid_episode({'s': 1, 'm': 2, 'f': 3, 'y': {'A/B': 1, 'C/D': 2, 'E/F': 3,
            'G/H': 4, 'I/J': 5, 'K/L': 6, 'M/N': 7, 'O/P': 8, 'Q/R': 9}}))

    def render(self, payload):
        import io
        script = Path(__file__).parents[2]/'docker/ssh-paper-status.sh'
        renderer = script.read_text().split("<<'PYCODE'", 1)[1].split("\n", 1)[1].rsplit("\nPYCODE", 1)[0]
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            path = Path(tmp)/'response'
            path.write_text(json.dumps(payload))
            output = io.StringIO()
            with patch.object(c.sys, 'argv', ['summary', str(path), 'diagnose', str(script.with_name('paper-fixed-reason.py'))]), contextlib.redirect_stdout(output):
                exec(compile(renderer, 'summary', 'exec'), {})
            return output.getvalue()

    def payload(self, events):
        return {
            'run': {'id': 'a'*32, 'status': 'failed_requires_review'},
            'stop': {'id': 'a'*32, 'status': 'clean_stopped'}, 'requires_review': True,
            'diagnostics': {'stage': 'monitoring', 'maintenance': True, 'backup_verified': True,
                'oom_killed': False, 'exit_code': 0, 'healthcheck_exit': 0, 'http_status': None,
                'deltas': {pair: {'starts': 0, 'orders': 0, 'fills': 0} for pair in ('SUI_USDC', 'WAL_USDC')},
                'evidence': {'events': events, 'timing': None}},
        }

    def test_renderer_shows_the_latest_episode(self):
        events = [
            {'t': 3, 'k': 'STOP', 'c': 'MANUAL_STOP', 'd': None,
             'e': {'s': 1000, 'm': 3000, 'f': 1, 'y': {'MarketData/CANDLE_STALE': 1}}},
            {'t': 2, 'k': 'STOP', 'c': 'PAPER_NETWORK_PAUSED', 'd': None},
            {'t': 1, 'k': 'ERROR', 'c': 'MARKET_DATA_STALLED', 'd': 'CANDLE_STALE'},
        ]
        output = self.render(self.payload(events))
        self.assertIn('- Latest episode: duration=3000ms, failures=1, tally=MarketData/CANDLE_STALE×1', output)

    def test_renderer_without_episode_stays_quiet(self):
        events = [{'t': 1, 'k': 'ERROR', 'c': 'MARKET_DATA_STALLED', 'd': 'CANDLE_STALE'}]
        output = self.render(self.payload(events))
        self.assertNotIn('Latest episode', output)

    def test_valid_episode_accepts_spaced_api_names_and_outcome(self):
        spaced = {'s': 1, 'm': 2, 'f': 3, 'y': {'DeepBook Indexer/UPSTREAM_NETWORK_FAILED': 2,
                                                 'Sui gRPC/SUI_READ_FAILED': 1}}
        self.assertTrue(c.valid_episode(spaced))
        self.assertTrue(c.valid_episode({**spaced, 'o': 'EXHAUSTED', 'l': 2}))
        self.assertFalse(c.valid_episode({**spaced, 'o': 'WEIRD'}))
        self.assertFalse(c.valid_episode({**spaced, 'l': -1}))
        self.assertFalse(c.valid_episode({**spaced, 'x': 1}))

    def test_valid_episode_ref_and_latency_shapes(self):
        episode = {'s': 1, 'm': 2, 'f': 3, 'y': {'MarketData/CANDLE_STALE': 1}, 'o': 'RECOVERED'}
        self.assertTrue(c.valid_episode_ref({'t': 9, 'c': 'PAPER_NETWORK_RECOVERED', 'e': episode}))
        self.assertFalse(c.valid_episode_ref({'t': 9, 'c': 'not a code', 'e': episode}))
        self.assertFalse(c.valid_episode_ref({'t': 9, 'c': 'PAPER_NETWORK_RECOVERED'}))
        self.assertTrue(c.valid_latency({'c': [10, 250, 900], 'b': None, 's': [1, None, None]}))
        self.assertFalse(c.valid_latency({'c': [0, 250, 900], 'b': None, 's': None}))
        self.assertFalse(c.valid_latency({'c': [10, 250], 'b': None, 's': None}))
        self.assertFalse(c.valid_latency({'c': [10, 250, 900]}))
        # The optional fourth element is the TTL cache-hit count
        # kept apart from the samples: a non-negative int only.
        self.assertTrue(c.valid_latency({'c': [10, 250, 900, 3], 'b': None, 's': [1, None, None, 0]}))
        self.assertFalse(c.valid_latency({'c': [10, 250, 900, -1], 'b': None, 's': None}))
        self.assertFalse(c.valid_latency({'c': [10, 250, 900, 1.5], 'b': None, 's': None}))
        self.assertFalse(c.valid_latency({'c': [10, 250, 900, 3, 4], 'b': None, 's': None}))

    def test_renderer_prefers_the_episode_pointer_and_shows_outcome(self):
        payload = self.payload([])
        payload['diagnostics']['evidence'] = {
            'events': [], 'timing': None,
            'episode': {'t': 9, 'c': 'PAPER_RECOVERY_EXHAUSTED',
                        'e': {'s': 1000, 'm': 182000, 'f': 1,
                              'y': {'DeepBook Indexer/UPSTREAM_NETWORK_FAILED': 1},
                              'o': 'EXHAUSTED', 'l': 3000}}}
        output = self.render(payload)
        self.assertIn('- Latest episode: duration=182000ms, failures=1, '
                      'tally=DeepBook Indexer/UPSTREAM_NETWORK_FAILED×1, outcome=EXHAUSTED', output)

    def test_renderer_shows_indexer_latency(self):
        payload = self.payload([])
        payload['diagnostics']['evidence'] = {
            'events': [], 'episode': None,
            'timing': {'dur': 120, 'att': 1, 'suc': 1,
                       'lat': {'c': [10, 250, 900], 'b': [4, 40, 80], 's': None}}}
        output = self.render(payload)
        self.assertIn('- Indexer latency in SUI database: candles n=10 median=250ms '
                      'max=900ms; book n=4 median=40ms max=80ms', output)

    def test_renderer_shows_indexer_latency_cached_counts(self):
        payload = self.payload([])
        payload['diagnostics']['evidence'] = {
            'events': [], 'episode': None,
            'timing': {'dur': 120, 'att': 1, 'suc': 1,
                       'lat': {'c': [10, 250, 900, 12], 'b': [4, 40, 80, 0], 's': None}}}
        output = self.render(payload)
        self.assertIn('- Indexer latency in SUI database: candles n=10 median=250ms '
                      'max=900ms cached=12; book n=4 median=40ms max=80ms cached=0', output)


class ApproveDeployReissueTests(unittest.TestCase):
    # 作業6 (decision A): approve_deploy may re-materialize a CI
    # approval record once it has expired, replacing only the stale
    # permit bound to that expired record's digest. A live record, a
    # consumed deploy, a foreign permit and any non-CI approval keep
    # refusing with nothing changed.
    SHA = 'f'*40

    def build(self, root, approval_source='ci'):
        import re
        from types import SimpleNamespace
        paper, state, policy = [root/name for name in ('paper', 'broker', 'policy')]
        for folder in (paper, state, policy, policy/'approvals'):
            folder.mkdir(mode=0o700)
        ctl = object.__new__(c.Controller)
        ctl.state, ctl.record = paper, paper/'run.json'
        record = initialize(ctl)
        record['status'] = 'failed_requires_review'
        FakeBroker.atomic(ctl.record, record)
        FakeBroker.atomic(state/'paper-check.json', {'status': 'in_progress'})
        (state/'lock').touch(mode=0o600)
        @contextlib.contextmanager
        def regular(path):
            fd = os.open(path, os.O_RDONLY)
            try:
                yield fd
            finally:
                os.close(fd)
        ctl.b = SimpleNamespace(STATE=state, POLICY=policy, SHA=re.compile(r'[a-f0-9]{40}'),
            regular=regular, decode=FakeBroker.decode, read_trusted=FakeBroker.read_trusted,
            atomic=FakeBroker.atomic, directory=FakeBroker.directory)
        policy_value = {'helper_image': 'fixture', 'compose_sha256': 'fixture'}
        if approval_source is not None:
            policy_value['approval_source'] = approval_source
        FakeBroker.atomic(policy/'policy.json', policy_value)
        FakeBroker.atomic(paper/record['id']/'stop.json', {'id': record['id'], 'status': 'clean_stopped'})
        ctl.quiescent = lambda: None
        ctl.diagnose_locked = lambda: {'stop': {'status': 'clean_stopped'}, 'requires_review': False,
                                       'diagnostics': {'exit_code': 0, 'oom_killed': False}}
        ctl.helper = lambda: (SimpleNamespace(helper=lambda *args: None), 'fixture')
        ctl.verify_sui = lambda: None
        return ctl, record, state, policy

    def place_approval(self, policy, expires):
        path = policy/'approvals'/(self.SHA+'.json')
        FakeBroker.atomic(path, {'sha': self.SHA, 'operation': 'deploy', 'expires': expires})
        return path

    def place_permit(self, state, approval_bytes):
        import hashlib as hl
        path = state/('paper-deploy-'+self.SHA+'.json')
        FakeBroker.atomic(path, {'id': 'a'*32, 'sha': self.SHA,
                                 'approval_sha256': hl.sha256(approval_bytes).hexdigest(),
                                 'run_sha256': '0'*64, 'stop_sha256': '0'*64})
        return path

    def test_expired_ci_approval_with_lineage_permit_is_reissued(self):
        import hashlib as hl
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            ctl, record, state, policy = self.build(Path(tmp))
            approval_path = self.place_approval(policy, int(time.time())-60)
            permit_path = self.place_permit(state, approval_path.read_bytes())
            ctl.approve_deploy(record['id'], self.SHA)
            approval = json.loads(approval_path.read_bytes())
            self.assertEqual(approval['sha'], self.SHA)
            self.assertEqual(approval['operation'], 'deploy')
            self.assertTrue(int(time.time()) < approval['expires'] <= int(time.time()) + 3600)
            permit = json.loads(permit_path.read_bytes())
            self.assertEqual(permit['id'], record['id'])
            self.assertEqual(permit['approval_sha256'],
                             hl.sha256(approval_path.read_bytes()).hexdigest())
            self.assertFalse(permit_path.with_suffix('.consumed.json').exists())
            # Single-use preserved: over the fresh record and its live
            # permit, a second approval refuses exactly as before.
            with self.assertRaises(Exception):
                ctl.approve_deploy(record['id'], self.SHA)

    def test_expired_ci_approval_without_permit_is_reissued(self):
        import hashlib as hl
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            ctl, record, state, policy = self.build(Path(tmp))
            approval_path = self.place_approval(policy, int(time.time())-60)
            old_bytes = approval_path.read_bytes()
            ctl.approve_deploy(record['id'], self.SHA)
            self.assertNotEqual(approval_path.read_bytes(), old_bytes)
            approval = json.loads(approval_path.read_bytes())
            self.assertTrue(int(time.time()) < approval['expires'] <= int(time.time()) + 3600)
            permit = json.loads((state/('paper-deploy-'+self.SHA+'.json')).read_bytes())
            self.assertEqual(permit['approval_sha256'],
                             hl.sha256(approval_path.read_bytes()).hexdigest())

    def test_live_approval_with_existing_permit_refuses_as_before(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            ctl, record, state, policy = self.build(Path(tmp))
            approval_path = self.place_approval(policy, int(time.time())+600)
            permit_path = self.place_permit(state, approval_path.read_bytes())
            approval_before, permit_before = approval_path.read_bytes(), permit_path.read_bytes()
            with self.assertRaises(Exception):
                ctl.approve_deploy(record['id'], self.SHA)
            self.assertEqual(approval_path.read_bytes(), approval_before)
            self.assertEqual(permit_path.read_bytes(), permit_before)

    def test_consumed_deploy_refuses_and_changes_nothing(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            ctl, record, state, policy = self.build(Path(tmp))
            approval_path = self.place_approval(policy, int(time.time())-60)
            permit_path = self.place_permit(state, approval_path.read_bytes())
            consumed = permit_path.with_suffix('.consumed.json')
            consumed.write_bytes(permit_path.read_bytes())
            before = {path: path.read_bytes() for path in (approval_path, permit_path, consumed)}
            with self.assertRaises(Exception):
                ctl.approve_deploy(record['id'], self.SHA)
            for path, data in before.items():
                self.assertEqual(path.read_bytes(), data)

    def test_foreign_permit_refuses_and_changes_nothing(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            ctl, record, state, policy = self.build(Path(tmp))
            approval_path = self.place_approval(policy, int(time.time())-60)
            permit_path = self.place_permit(state, b'a different approval record entirely')
            approval_before, permit_before = approval_path.read_bytes(), permit_path.read_bytes()
            with self.assertRaises(Exception):
                ctl.approve_deploy(record['id'], self.SHA)
            self.assertEqual(approval_path.read_bytes(), approval_before)
            self.assertEqual(permit_path.read_bytes(), permit_before)

    def test_non_ci_expired_approval_refuses_and_stays_untouched(self):
        with tempfile.TemporaryDirectory(dir=Path(__file__).parent) as tmp:
            ctl, record, state, policy = self.build(Path(tmp), approval_source='local')
            approval_path = self.place_approval(policy, int(time.time())-60)
            approval_before = approval_path.read_bytes()
            with self.assertRaises(Exception):
                ctl.approve_deploy(record['id'], self.SHA)
            self.assertEqual(approval_path.read_bytes(), approval_before)
            self.assertFalse((state/('paper-deploy-'+self.SHA+'.json')).exists())


class ProdStoppedExportTests(unittest.TestCase):
    def controller(self, volume):
        ctl = object.__new__(c.ProductionController)
        ctl.record = volume/'prod.json'
        ctl.b = FakeBroker()
        ctl.data_dir = lambda: volume
        ctl.identity = Mock(side_effect=FileNotFoundError)
        return ctl

    def write_record(self, ctl, status):
        record = {'id': 'a'*32, 'controller': {'pid': 2, 'start': '1', 'boot': str(uuid.uuid4())},
                  'mode': ctl.session_mode, 'status': status, 'started': 1, 'stopped': 2,
                  'stage': 'stopped', 'admitted': True}
        ctl.record.write_text(json.dumps(record))
        return record

    def assert_rejected(self, ctl, code):
        with self.assertRaises(c.SnapshotExportRejected) as error:
            ctl.export_prod_snapshot()
        self.assertEqual(error.exception.code, code)

    def test_stopped_statuses_export_detached_hot_wal(self):
        writer = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute('PRAGMA journal_mode=WAL')
db.execute('PRAGMA wal_autocheckpoint=0')
db.execute('CREATE TABLE baseline (value INTEGER)')
db.commit()
db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
db.execute('INSERT INTO baseline VALUES (42)')
db.commit()
os._exit(0)
"""
        for status in ('completed', 'failed_requires_review'):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                ctl = self.controller(root)
                record = self.write_record(ctl, status)
                subprocess.run([sys.executable, '-I', '-c', writer, str(root/'bot.sqlite')],
                               check=True, timeout=10)
                before = {p.name: p.read_bytes() for p in root.iterdir()}
                self.assertTrue(before['bot.sqlite-wal'])
                with contextlib.closing(sqlite3.connect((root/'bot.sqlite').as_uri()+'?immutable=1', uri=True)) as main:
                    self.assertEqual(main.execute('SELECT * FROM baseline').fetchall(), [])
                program = root/'export.py'
                program.write_text("""
import hashlib
def build_stopped_export(stream, record, digest):
    assert hashlib.sha256(stream.getvalue()).hexdigest() == digest
    return stream.read(), record
""")
                with patch.object(c, 'EXPORT_PROGRAM', program):
                    payload, actual_record = ctl.export_prod_snapshot()
                self.assertEqual(actual_record, record)
                self.assertEqual({p.name: p.read_bytes() for p in root.iterdir() if p != program}, before)
                with tarfile.open(fileobj=io.BytesIO(payload)) as archive:
                    self.assertEqual(archive.getnames(), ['./bot.sqlite'])
                    copy = root/'recovered.sqlite'
                    copy.write_bytes(archive.extractfile('./bot.sqlite').read())
                with contextlib.closing(sqlite3.connect(copy)) as restored:
                    self.assertEqual(restored.execute('SELECT * FROM baseline').fetchall(), [(42,)])

    def test_missing_or_transitional_record_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctl = self.controller(Path(tmp))
            self.assert_rejected(ctl, 'EXPORT_PROD_NOT_RUNNING')
            self.write_record(ctl, 'finishing')
            self.assert_rejected(ctl, 'EXPORT_PROD_NOT_RUNNING')
            ctl.identity.assert_not_called()

    def test_supervisor_alive_or_unreadable_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctl = self.controller(Path(tmp))
            record = self.write_record(ctl, 'completed')
            ctl.identity.side_effect = None
            ctl.identity.return_value = record['controller'], 'S'
            self.assert_rejected(ctl, 'EXPORT_PROD_NOT_RUNNING')
            ctl.identity.side_effect = PermissionError
            self.assert_rejected(ctl, 'EXPORT_PROD_NOT_RUNNING')

    def test_corrupt_database_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ctl = self.controller(root)
            self.write_record(ctl, 'completed')
            path = root/'bot.sqlite'
            with contextlib.closing(sqlite3.connect(path)) as db:
                db.execute('CREATE TABLE damaged (value INTEGER)')
                page_size = db.execute('PRAGMA page_size').fetchone()[0]
                page = db.execute("SELECT rootpage FROM sqlite_master WHERE name='damaged'").fetchone()[0]
            with path.open('r+b') as db:
                db.seek((page-1)*page_size)
                db.write(b'\x00')
            original = path.read_bytes()
            with patch.object(c, 'EXPORT_PROGRAM', Path(__file__).with_name('export_snapshot.py')):
                self.assert_rejected(ctl, 'EXPORT_DATABASE_INVALID')
            self.assertEqual(path.read_bytes(), original)


if __name__ == '__main__':
    unittest.main(verbosity=2)
