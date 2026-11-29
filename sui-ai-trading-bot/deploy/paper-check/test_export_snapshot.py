"""Public export contracts: no live DB, remote SSH, Worker, or service calls."""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import runpy
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

HERE = Path(__file__).parent


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


e = load('snapshot_export', HERE/'export_snapshot.py')
c = load('controller', HERE/'controller.py')
client = load('public_package', HERE.parents[1]/'docker/public-snapshot-package.py')
SECRET = 'SECRET_FIXTURE_TOKEN_DO_NOT_EXPORT'
NOW_MS = int(time.time() * 1000)


class ExportTests(unittest.TestCase):
    def test_source_archive_limit_accepts_the_boundary_and_rejects_one_byte_over(self):
        class ReportedSizeStream(io.BytesIO):
            def __init__(self, reported_size):
                super().__init__(b'not a tar archive')
                self.reported_size = reported_size

            def tell(self):
                position = super().tell()
                return self.reported_size if position == len(self.getvalue()) else position

        record = {'id': 'a'*32, 'status': 'in_progress'}
        digest = hashlib.sha256(b'not a tar archive').hexdigest()
        with self.assertRaises(e.ExportError) as boundary:
            e.build_live_export(ReportedSizeStream(e.ARCHIVE_LIMIT), record, digest)
        self.assertEqual(boundary.exception.code, 'EXPORT_ARCHIVE_INVALID')
        with self.assertRaises(e.ExportError) as oversized:
            e.build_live_export(ReportedSizeStream(e.ARCHIVE_LIMIT + 1), record, digest)
        self.assertEqual(oversized.exception.code, 'EXPORT_LIMIT_EXCEEDED')

    def test_host_stop_codes_survive_the_public_event_export(self):
        for code in ('EXTERNAL_STOP', 'WORKER_OOM', 'WORKER_EXITED', 'WORKER_EXITED_CLEAN', 'UNKNOWN'):
            with self.subTest(code=code):
                self.assertEqual(e.sanitize('operation_events', {'kind': 'STOP', 'code': code})['code'], code)

    def test_audited_operation_codes_survive_the_public_event_export(self):
        audited = (e.SAFE_FAILURE_CODES | e.REQUEST_EVENT_CODES |
                   e.HTTP_EVENT_CODES | e.OPERATION_EVENT_CODES)
        for code in audited:
            with self.subTest(code=code):
                out = e.sanitize('operation_events', {'kind': 'ERROR', 'code': code})
                self.assertEqual(out['code'], code)

    def test_shadow_sanitize(self):
        raw = {'cycleId': 'private-cycle', 'status': 'OK', 'action': 'BUY',
               'confidence': .8, 'model': SECRET, 'promptVersion': 'shadow-s1-v1',
               'ruleAction': 'WAIT', 'selectedRule': 'NO_SIGNAL', 'conditionCount': 2,
               'candleTimestamp': 300, 'calledAt': 600000, 'latencyMs': 10,
               'usage': {'inputTokens': 10, 'outputTokens': 5, 'cost': 0, 'secret': SECRET},
               'snapshot': {'evidence': {'inputs': {'price': 2}, 'thresholds': {'oversold': 30}},
                            'candles': [SECRET], 'settings': {'key': SECRET}},
               'prompt': SECRET, 'apiKey': SECRET,
               'rationale': {'text': SECRET, 'refs': [
                   {'type': 'book', 'key': 'bid', 'value': 1.99},
                   {'type': 'condition', 'key': 'emaUp', 'value': True},
                   {'type': 'book', 'key': SECRET, 'value': 1},
                   {'type': SECRET, 'key': 'bid', 'value': 1},
                   {'type': 'book', 'key': 'ask', 'value': SECRET}]}}
        out = e.sanitize('shadow_decisions', raw)
        self.assertNotIn(SECRET, json.dumps(out))
        for key in ('model', 'snapshot', 'settings', 'prompt', 'apiKey'):
            self.assertNotIn(key, out)
        self.assertEqual(out['promptVersion'], 'shadow-s1-v1')
        self.assertEqual(out['price'], 2)
        self.assertEqual(out['rationale'], {'refs': [{'type': 'book', 'key': 'bid', 'value': 1.99}]})
        self.assertEqual(e.sanitize('shadow_decisions', out, public=True), out)
        raw['promptVersion'] = SECRET
        self.assertNotIn('promptVersion', e.sanitize('shadow_decisions', raw))
        self.assertIn('shadow_decisions', e.TABLES)

    def test_shadow_owner_approved_model_and_prompt_version_shapes(self):
        for model in ('gpt-5.4-nano', 'gpt-5.4-mini', 'arbitrary-secret-model'):
            out = e.sanitize('shadow_decisions', {'status': 'OK', 'model': model, 'promptVersion': 'shadow-openai-nano-v99'})
            self.assertEqual(out.get('model'), model if model in ('gpt-5.4-nano', 'gpt-5.4-mini') else None)
            self.assertEqual(out['promptVersion'], 'shadow-openai-nano-v99')
            self.assertEqual(e.sanitize('shadow_decisions', out, public=True), out)
        invalid_versions = (
            'unknown',
            'shadow-openai-nano-v0',
            'shadow-openai-nano-v1/../../secret',
            'shadow-openai-nano version 4',
            'shadow-' + 'a' * 71 + '-v1',
        )
        for version in invalid_versions:
            with self.subTest(version=version):
                self.assertNotIn('promptVersion', e.sanitize('shadow_decisions', {'promptVersion': version}))
        for code in ('SHADOW_API_KEY_MISSING', 'OPENAI_REFUSAL', 'OPENAI_RATE_LIMITED'):
            self.assertEqual(e.sanitize('shadow_decisions', {'status': 'ERROR', 'reasonCode': code})['reasonCode'], code)

    def fixture(self, root, wal=False):
        root = Path(root)
        path = root/'bot.sqlite'
        db = sqlite3.connect(path)
        if wal: db.execute('PRAGMA journal_mode=WAL')
        records = {
            'forecast_records': {'pair': 'SUI_USDC', 'origin': NOW_MS // 1000,
                'startClose': 1, 'dir': 'up', 'up': [1.01, 1.02], 'lo': [.99, .98],
                'mid': [1, 1.01], 'touch': {'line': SECRET}},
            'forecast_calibrations': {'id': 'forecast-calib:'+SECRET, 'pair': 'SUI_USDC',
                'at': NOW_MS, 'previousScale': 1, 'scale': 1.05, 'scored': 30,
                'totalScored': 40, 'coveragePct': 70, 'widened': True},
            'shadow_decisions': {'cycleId': 'cycle', 'status': 'OK', 'action': 'BUY', 'model': SECRET, 'promptVersion': 'shadow-s1-v1', 'rationale': {'text': SECRET, 'refs': []}},
            'strategy_decisions': {'action': 'BUY', 'reason': SECRET, 'apiKey': SECRET, 'stopLossPct': 0.12345,
                'analysisContext': {'cycleId': 'cycle', 'runningAtAnalysis': True},
                'evidence': {'version': 1, 'candleTimestamp': 300, 'evaluatedAt': 600000, 'selectedRule': 'BUY_SIGNAL',
                    'thresholds': {'oversold': 30, 'secret': SECRET}, 'conditions': {'emaUp': True, SECRET: True},
                    'inputs': {'price': 1, 'current': {'rsi': 40, 'secret': SECRET}}}},
            'technical_indicators': {'rsi': 40, 'secret': SECRET},
            'operation_candidates': {'orderId': 'paper:deepbook:300:123:BUY', 'side': 'BUY',
                'finalAction': 'WAIT', 'minProfitUsdc': '0.12345',
                'requestedInputAtomic': '1000000', 'reason': SECRET,
                'risk': {'status': 'REJECTED',
                         'reasons': ['DAILY_BUY_LIMIT', SECRET, 3]}},
            'paper_orders': {'side': 'BUY', 'status': 'FILLED', 'quote': {'amountIn': '1000000', 'route': [SECRET], 'headers': {'Authorization': SECRET}}},
            'paper_trades': {'orderId': 'order-'+SECRET, 'side': 'SELL', 'fee': 0.01, 'realizedProfitUsdc': '1.2', 'costs': {'gasUsdc': '0.01', 'secret': SECRET}},
            'operation_events': {'kind': 'STOP', 'code': SECRET, 'payload': SECRET},
            'cycle_audits': {'cycleId': 'cycle', 'phase': 'END', 'candidateId': 'candidate'},
            'bot_settings': {'token': SECRET}, 'bot_runtime_state': {'token': SECRET}, 'auth_sessions': {'token': SECRET},
        }
        for table, value in records.items():
            db.execute(f'CREATE TABLE {table}(id TEXT PRIMARY KEY,timestamp INTEGER,json TEXT)')
            row_id = {'shadow_decisions': 'cycle', 'strategy_decisions': 'cycle', 'technical_indicators': 'cycle', 'operation_candidates': 'candidate', 'paper_orders': 'order-'+SECRET, 'paper_trades': 'order-'+SECRET}.get(table, table)
            db.execute(f'INSERT INTO {table} VALUES(?,?,?)', (row_id, NOW_MS, json.dumps(value)))
        db.execute('CREATE TABLE liquidation_buckets('
                   'bucket_at INTEGER PRIMARY KEY,long_usd REAL,short_usd REAL,'
                   'event_count INTEGER,updated_at INTEGER)')
        db.execute('INSERT INTO liquidation_buckets VALUES(?,?,?,?,?)',
                   (NOW_MS // 1000, 125000, 9000, 7, NOW_MS))
        db.execute('CREATE TABLE narration_entries('
                   'seq INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT NOT NULL UNIQUE,'
                   'pair TEXT NOT NULL,source_key TEXT NOT NULL,kind TEXT NOT NULL,'
                   'occurred_at INTEGER NOT NULL,created_at INTEGER NOT NULL,json TEXT NOT NULL)')
        narration = (
            ('narration-1', 'cycle', NOW_MS - 3000, 'known narration body '+SECRET),
            ('narration-2', 'trade', NOW_MS - 2000, 'trade narration body'),
            ('narration-3', 'levelUp', NOW_MS - 1000, 'latest narration body'),
        )
        db.executemany(
            'INSERT INTO narration_entries(id,pair,source_key,kind,occurred_at,created_at,json) '
            'VALUES(?,?,?,?,?,?,?)',
            ((row_id, 'SUI_USDC', 'source-'+row_id, kind, occurred_at, NOW_MS,
              json.dumps({'text': text, 'read': True, 'audio': SECRET}))
             for row_id, kind, occurred_at, text in narration))
        db.commit()
        if not wal: db.close()
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode='w') as archive:
            archive.add(path, arcname='./bot.sqlite')
            if wal: archive.add(str(path)+'-wal', arcname='./bot.sqlite-wal')
            raw = SECRET.encode()
            member = tarfile.TarInfo('./auth.json'); member.size = len(raw)
            archive.addfile(member, io.BytesIO(raw))
        if wal: db.close()
        raw = stream.getvalue()
        record = {'id': 'a'*32, 'status': 'completed', 'started': NOW_MS, 'duration': '6h', 'sha': 'b'*40,
                  'backup': {'file': 'paper-check-'+'c'*32+'.tar', 'sha256': hashlib.sha256(raw).hexdigest()}, 'secret': SECRET}
        return raw, record

    def test_manifest_mismatch_is_rejected_before_archive_parsing(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw, record = self.fixture(tmp)
            record['backup']['sha256'] = '0'*64
            with self.assertRaises(e.ExportError) as error: e.build_export(io.BytesIO(raw), record)
            self.assertEqual(error.exception.code, 'EXPORT_MANIFEST_MISMATCH')

    def test_only_allowlisted_tables_and_fields_are_exported_and_join_ids_survive(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw, record = self.fixture(tmp)
            package = e.build_export(io.BytesIO(raw), record)
            zip_path = Path(tmp)/'public.zip'; zip_path.write_bytes(package)
            output = Path(tmp)/'public'
            self.assertEqual(client.unpack(zip_path, output), 1)
            self.assertEqual({p.name for p in output.iterdir()}, {'manifest.json', 'SUI_USDC.sqlite'})
            self.assertNotIn(SECRET.encode(), b''.join(p.read_bytes() for p in output.iterdir()))
            db = sqlite3.connect(output/'SUI_USDC.sqlite')
            try:
                self.assertEqual({r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}, set(e.TABLES))
                decision_id, decision = db.execute('SELECT id,json FROM strategy_decisions').fetchone()
                self.assertEqual(decision_id, db.execute('SELECT id FROM technical_indicators').fetchone()[0])
                self.assertEqual(decision_id, db.execute('SELECT id FROM shadow_decisions').fetchone()[0])
                self.assertNotIn('thresholds', json.loads(decision)['evidence'])
                self.assertNotIn('stopLossPct', json.loads(decision))
                forecast = json.loads(db.execute('SELECT json FROM forecast_records').fetchone()[0])
                self.assertEqual(forecast, {'origin': NOW_MS // 1000,
                                            'up': [1.01, 1.02], 'lo': [.99, .98]})
                candidate = json.loads(db.execute('SELECT json FROM operation_candidates').fetchone()[0])
                self.assertNotIn('minProfitUsdc', candidate)
                self.assertEqual(candidate['orderId'], 'paper:deepbook:300:123:BUY')
                self.assertEqual(candidate['risk'], {
                    'status': 'REJECTED', 'reasons': ['DAILY_BUY_LIMIT']})
                self.assertEqual(json.loads(db.execute('SELECT json FROM operation_events').fetchone()[0])['code'], 'REDACTED')
                self.assertEqual(
                    db.execute('PRAGMA table_info(liquidation_buckets)').fetchall(),
                    [(0, 'bucket_at', 'INTEGER', 0, None, 1),
                     (1, 'long_usd', 'REAL', 1, None, 0)])
                self.assertEqual(
                    db.execute('SELECT * FROM liquidation_buckets').fetchall(),
                    [(NOW_MS // 1000, 125000.0)])
                narration_columns = [row[1] for row in
                    db.execute('PRAGMA table_info(narration_entries)').fetchall()]
                self.assertEqual(narration_columns, ['seq', 'kind', 'occurred_at'])
                narration = db.execute(
                    'SELECT seq,kind,occurred_at FROM narration_entries ORDER BY seq').fetchall()
                self.assertEqual(narration, [
                    (1, 'cycle', NOW_MS - 3000),
                    (2, 'trade', NOW_MS - 2000),
                    (3, 'levelUp', NOW_MS - 1000),
                ])
                self.assertEqual(dict(db.execute(
                    'SELECT kind,count(*) FROM narration_entries GROUP BY kind')),
                    {'cycle': 1, 'trade': 1, 'levelUp': 1})
                self.assertEqual([row[0] for row in narration],
                                 list(range(narration[0][0], narration[-1][0] + 1)))
            finally: db.close()
            manifest = json.loads((output/'manifest.json').read_text())
            self.assertEqual(manifest['scope'], 'PRE_RUN_BACKUP_PUBLIC_EXTRACT')
            self.assertEqual(manifest['sourceArchiveSha256'], record['backup']['sha256'])
            self.assertEqual(manifest['version'], 2)
            self.assertEqual(manifest['window']['to'] - manifest['window']['from'], e.WINDOW_MS)
            self.assertLessEqual(manifest['window']['from'], NOW_MS)
            self.assertGreaterEqual(manifest['window']['to'], NOW_MS)
            self.assertEqual(
                manifest['files']['SUI_USDC.sqlite']['rows']['narration_entries'], 3)
            self.assertEqual(manifest['files']['SUI_USDC.sqlite']['rows']['forecast_calibrations'], 1)
            self.assertEqual(manifest['aggregates'], {
                'shadowByVersion': {'shadow-s1-v1': {'total': 1, 'aiOnlyBuy': 1, 'errors': 0}},
                'paperRoundTrips': 1, 'paperRealizedPnlUsdc': 1.2,
                'narrationEntries': 3, 'forecastCalibrations': 1})

    def test_legacy_manifest_without_aggregates_is_accepted(self):
        # The host-installed export program gains 'aggregates' only when
        # setup-paper-check.sh is re-run; packages from the older installed
        # program carry the legacy manifest shape and must stay valid.
        with tempfile.TemporaryDirectory() as tmp:
            raw, record = self.fixture(tmp)
            package = e.build_export(io.BytesIO(raw), record)
            source = zipfile.ZipFile(io.BytesIO(package))
            legacy = io.BytesIO()
            with zipfile.ZipFile(legacy, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
                for name in source.namelist():
                    data = source.read(name)
                    if name == 'manifest.json':
                        manifest = json.loads(data)
                        del manifest['aggregates']
                        data = json.dumps(manifest, sort_keys=True,
                                          separators=(',', ':')).encode()
                    archive.writestr(name, data)
            zip_path = Path(tmp)/'legacy.zip'; zip_path.write_bytes(legacy.getvalue())
            output = Path(tmp)/'legacy'
            self.assertEqual(client.unpack(zip_path, output), 1)
            manifest = json.loads((output/'manifest.json').read_text())
            self.assertNotIn('aggregates', manifest)

    def test_candidate_risk_and_order_id_use_closed_allowlists(self):
        clean = e.sanitize('operation_candidates', {
            'orderId': 'paper:source:300:123:BUY',
            'risk': {'status': 'ALLOWED',
                     'reasons': ['MAX_ORDER', 'NOT_A_REAL_REASON']}})
        self.assertEqual(clean, {
            'orderId': 'paper:source:300:123:BUY',
            'risk': {'status': 'ALLOWED', 'reasons': ['MAX_ORDER']}})
        rejected = e.sanitize('operation_candidates', {
            'orderId': 'live:source:300:123:BUY',
            'risk': {'status': 'UNKNOWN', 'reasons': ['MAX_ORDER']}})
        self.assertNotIn('orderId', rejected)
        self.assertNotIn('risk', rejected)

    def test_hashed_candidate_order_id_survives_public_validation(self):
        # Extracts built by a producer that predates the raw paper join key
        # carry the hashed order id form; public validation must keep it,
        # or every such package is rejected as EXPORT_PACKAGE_INVALID.
        hashed = 'h:' + 'a' * 64
        produced = e.sanitize('operation_candidates', {
            'orderId': 'paper:source:300:123:BUY', 'side': 'BUY'})
        self.assertEqual(produced['orderId'], 'paper:source:300:123:BUY')
        legacy = {'orderId': hashed, 'side': 'BUY'}
        self.assertEqual(e.sanitize('operation_candidates', legacy, public=True), legacy)
        # The hashed form is validation-only: producing from it drops it.
        self.assertNotIn('orderId', e.sanitize('operation_candidates', legacy))

    def test_export_keeps_window_rows_and_excludes_older_history_under_row_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root/'bot.sqlite'
            db = sqlite3.connect(path)
            db.execute('CREATE TABLE shadow_decisions(id TEXT PRIMARY KEY,timestamp INTEGER,json TEXT)')
            db.execute('CREATE INDEX shadow_decisions_timestamp ON shadow_decisions(timestamp)')
            old_at = NOW_MS - e.WINDOW_MS - 1
            raw = json.dumps({'status': 'OK', 'action': 'WAIT'})
            # The former unbounded loop trips ROW_LIMIT on this history before
            # reaching the current row. The indexed window query reads one row.
            db.executemany('INSERT INTO shadow_decisions VALUES(?,?,?)',
                           ((f'old-{index}', old_at, raw) for index in range(e.ROW_LIMIT + 1)))
            db.execute('INSERT INTO shadow_decisions VALUES(?,?,?)', ('current', NOW_MS, raw))
            db.commit(); db.close()
            legacy = sqlite3.connect(path)
            try:
                with self.assertRaises(e.ExportError) as error:
                    total_rows = 0
                    for _ in legacy.execute('SELECT id,timestamp,json FROM shadow_decisions ORDER BY timestamp,id'):
                        total_rows += 1
                        e.check(total_rows <= e.ROW_LIMIT, 'EXPORT_LIMIT_EXCEEDED')
                self.assertEqual(error.exception.code, 'EXPORT_LIMIT_EXCEEDED')
                self.assertEqual(total_rows, e.ROW_LIMIT + 1)
            finally:
                legacy.close()
            stream = io.BytesIO()
            with tarfile.open(fileobj=stream, mode='w') as archive:
                archive.add(path, arcname='./bot.sqlite')
            archive_raw = stream.getvalue()
            record = {'id': 'a'*32, 'status': 'completed', 'started': NOW_MS, 'duration': '24h',
                      'backup': {'sha256': hashlib.sha256(archive_raw).hexdigest()}}
            with patch.object(e.time, 'time', return_value=NOW_MS / 1000):
                package = e.build_export(io.BytesIO(archive_raw), record)
            with zipfile.ZipFile(io.BytesIO(package)) as archive:
                manifest = json.loads(archive.read('manifest.json'))
                exported_path = root/'exported.sqlite'
                exported_path.write_bytes(archive.read('SUI_USDC.sqlite'))
            exported = sqlite3.connect(exported_path)
            try:
                rows = exported.execute('SELECT id,timestamp FROM shadow_decisions').fetchall()
            finally:
                exported.close()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0], (e.identifier('current'), NOW_MS))
            self.assertEqual(manifest['files']['SUI_USDC.sqlite']['rows']['shadow_decisions'], 1)
            self.assertEqual(manifest['window'], {'from': NOW_MS - e.WINDOW_MS, 'to': NOW_MS})
            self.assertLess(len(package), e.EXPORT_LIMIT)

    def test_liquidation_buckets_are_capped_to_the_latest_window_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root/'bot.sqlite'
            db = sqlite3.connect(path)
            db.execute('CREATE TABLE liquidation_buckets('
                       'bucket_at INTEGER PRIMARY KEY,long_usd REAL,short_usd REAL,'
                       'event_count INTEGER,updated_at INTEGER)')
            first = NOW_MS // 1000 - e.WINDOW_MS // 1000
            total = e.LIQUIDATION_ROW_LIMIT + 25
            db.executemany('INSERT INTO liquidation_buckets VALUES(?,?,?,?,?)',
                           ((first + index, 100000 + index, SECRET, SECRET, NOW_MS)
                            for index in range(total)))
            db.commit(); db.close()
            stream = io.BytesIO()
            with tarfile.open(fileobj=stream, mode='w') as archive:
                archive.add(path, arcname='./bot.sqlite')
            raw = stream.getvalue()
            record = {'id': 'a'*32, 'status': 'completed',
                      'backup': {'sha256': hashlib.sha256(raw).hexdigest()}}
            with patch.object(e.time, 'time', return_value=NOW_MS / 1000):
                package = e.build_export(io.BytesIO(raw), record)
            with zipfile.ZipFile(io.BytesIO(package)) as archive:
                manifest = json.loads(archive.read('manifest.json'))
                exported_path = root/'liquidations.sqlite'
                exported_path.write_bytes(archive.read('SUI_USDC.sqlite'))
            exported = sqlite3.connect(exported_path)
            try:
                count, minimum, maximum = exported.execute(
                    'SELECT count(*),min(bucket_at),max(bucket_at) '
                    'FROM liquidation_buckets').fetchone()
            finally:
                exported.close()
            self.assertEqual(count, e.LIQUIDATION_ROW_LIMIT)
            self.assertEqual(maximum, first + total - 1)
            self.assertEqual(minimum, first + total - e.LIQUIDATION_ROW_LIMIT)
            self.assertEqual(
                manifest['files']['SUI_USDC.sqlite']['rows']['liquidation_buckets'],
                e.LIQUIDATION_ROW_LIMIT)

    def test_window_rate_fixture_exceeds_old_caps_and_fits_new_caps(self):
        """Thirty-second cycles bound the 14-day extract without old history."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root/'bot.sqlite'
            db = sqlite3.connect(path)
            cycle_count = e.WINDOW_MS // 30000
            counts = {
                'shadow_decisions': e.WINDOW_DAYS * 200,
                'strategy_decisions': cycle_count,
                'technical_indicators': cycle_count,
                'operation_candidates': cycle_count,
                'paper_orders': cycle_count,
                'paper_trades': cycle_count,
                'operation_events': cycle_count,
                'cycle_audits': cycle_count * 2,
            }
            payloads = {
                'shadow_decisions': {'status': 'OK', 'action': 'WAIT', 'ruleAction': 'WAIT',
                    'selectedRule': 'NO_SIGNAL', 'promptVersion': 'shadow-openai-nano-v1',
                    'conditionCount': 2, 'confidence': .82, 'latencyMs': 1250,
                    'usage': {'inputTokens': 900, 'outputTokens': 80, 'cost': .0002},
                    'rationale': {'refs': [{'type': 'indicator', 'key': 'rsi', 'value': 48.2}]}},
                'strategy_decisions': {'action': 'WAIT', 'confidence': .8,
                    'evidence': {'version': 1, 'selectedRule': 'NO_SIGNAL',
                        'inputs': {'price': 3.12, 'latestVolume': 12345, 'previousVolume': 12000,
                            'current': {'ema20': 3.1, 'ema50': 3.0, 'rsi': 48.2}},
                        'conditions': {'emaUp': True, 'rsiRecovery': False}}},
                'technical_indicators': {'ema20': 3.1, 'ema50': 3.0, 'rsi': 48.2,
                    'macd': .02, 'signal': .01, 'histogram': .01, 'atr': .05},
                'operation_candidates': {'side': 'BUY', 'finalAction': 'WAIT',
                    'requestedInputAtomic': '1000000', 'quotePriceUsdc': '3.12',
                    'dexFeeUsdc': '.001', 'gasUsdc': '.002'},
                'paper_orders': {'side': 'BUY', 'status': 'FILLED',
                    'quote': {'amountIn': '1000000', 'amountOut': '320000000',
                        'minAmountOut': '316800000', 'priceImpact': .001, 'slippage': .01}},
                'paper_trades': {'side': 'BUY', 'quantity': 1, 'price': 3.12,
                    'fee': .003, 'slippage': .001, 'allocatedCostUsdc': '3.123',
                    'costs': {'gasUsdc': '.002', 'dexFeeUsdc': '.001'}},
                'operation_events': {'kind': 'WAIT', 'code': 'API_BACKOFF'},
                'cycle_audits': {'phase': 'END', 'runningAtStart': True, 'runningAtEnd': True},
            }
            first = NOW_MS - e.WINDOW_MS + 30000
            for table, count in counts.items():
                db.execute(f'CREATE TABLE {table}(id TEXT PRIMARY KEY,timestamp INTEGER,json TEXT)')
                raw = json.dumps(payloads[table], separators=(',', ':'))
                db.executemany(f'INSERT INTO {table} VALUES(?,?,?)',
                    ((f'{table}-{index}', first + (index % cycle_count) * 30000, raw)
                     for index in range(count)))
                db.execute(f'CREATE INDEX {table}_timestamp ON {table}(timestamp)')
            db.commit(); db.close()
            stream = io.BytesIO()
            with tarfile.open(fileobj=stream, mode='w') as archive:
                archive.add(path, arcname='./bot.sqlite')
            archive_raw = stream.getvalue()
            record = {'id': 'a'*32, 'status': 'completed', 'started': NOW_MS,
                'duration': '24h', 'backup': {'sha256': hashlib.sha256(archive_raw).hexdigest()}}
            with patch.object(e.time, 'time', return_value=NOW_MS / 1000), \
                 patch.object(e, 'ROW_LIMIT', 100000), patch.object(e, 'EXPORT_LIMIT', 16 * 1024**2):
                with self.assertRaises(e.ExportError) as error:
                    e.build_export(io.BytesIO(archive_raw), record)
            self.assertEqual(error.exception.code, 'EXPORT_LIMIT_EXCEEDED')
            with patch.object(e.time, 'time', return_value=NOW_MS / 1000):
                package = e.build_export(io.BytesIO(archive_raw), record)
            with zipfile.ZipFile(io.BytesIO(package)) as archive:
                manifest = json.loads(archive.read('manifest.json'))
            self.assertEqual(manifest['files']['SUI_USDC.sqlite']['rows'], counts)
            total_rows = sum(counts.values())
            self.assertGreaterEqual(e.ROW_LIMIT / total_rows, 2)
            self.assertGreaterEqual(e.EXPORT_LIMIT / manifest['files']['SUI_USDC.sqlite']['bytes'], 2)

    def test_episode_summary_survives_sanitization(self):
        event = {'kind': 'STOP', 'code': 'PAPER_RECOVERY_EXHAUSTED', 'fatal': False,
                 'episode': {'startedAt': 1000, 'endedAt': 183000, 'durationMs': 182000,
                             'failures': 3, 'lastFailureAt': 61000, 'outcome': 'EXHAUSTED',
                             'tally': {'DeepBook Indexer/UPSTREAM_NETWORK_FAILED': 2,
                                       'Sui gRPC/SUI_READ_FAILED': 1},
                             'note': SECRET},
                 'details': {'reasonDetail': SECRET}}
        out = e.sanitize('operation_events', event)
        self.assertEqual(out['code'], 'PAPER_RECOVERY_EXHAUSTED')
        self.assertEqual(out['episode'], {'startedAt': 1000, 'endedAt': 183000,
            'durationMs': 182000, 'failures': 3, 'lastFailureAt': 61000,
            'outcome': 'EXHAUSTED', 'tally': {'DeepBook Indexer/UPSTREAM_NETWORK_FAILED': 2,
            'Sui gRPC/SUI_READ_FAILED': 1}})
        self.assertNotIn(SECRET, json.dumps(out))
        for closing in ('PAPER_NETWORK_RECOVERED', 'PROCESS_RESTART_STOPPED', 'PAPER_NETWORK_PAUSED'):
            kept = e.sanitize('operation_events', {'kind': 'CONTROL', 'code': closing})
            self.assertEqual(kept['code'], closing)

    def test_malformed_episode_is_dropped_but_the_event_survives(self):
        event = {'kind': 'CONTROL', 'code': 'PAPER_NETWORK_RECOVERED',
                 'episode': {'startedAt': 'soon', 'outcome': 'WEIRD',
                             'tally': {'bad key': 1, 'MarketData/CANDLE_STALE': 'many',
                                       'DeepBook Indexer/UPSTREAM_TIMEOUT': 2}}}
        out = e.sanitize('operation_events', event)
        self.assertEqual(out['kind'], 'CONTROL')
        self.assertEqual(out['code'], 'PAPER_NETWORK_RECOVERED')
        self.assertEqual(out.get('episode'), {'tally': {'DeepBook Indexer/UPSTREAM_TIMEOUT': 2}})
        gone = e.sanitize('operation_events', {'kind': 'BOOT', 'code': 'PROCESS_RESTART_STOPPED',
                                               'episode': 'not-a-dict'})
        self.assertNotIn('episode', gone)

    def test_episode_summary_reaches_the_exported_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root/'bot.sqlite'
            db = sqlite3.connect(path)
            db.execute('CREATE TABLE operation_events(id TEXT PRIMARY KEY,timestamp INTEGER,json TEXT)')
            event = {'timestamp': NOW_MS, 'kind': 'STOP', 'code': 'PAPER_RECOVERY_EXHAUSTED',
                     'episode': {'startedAt': 1000, 'endedAt': 183000, 'durationMs': 182000,
                                 'failures': 1, 'lastFailureAt': 3000, 'outcome': 'EXHAUSTED',
                                 'tally': {'MarketData/SPREAD_TOO_WIDE': 1}}}
            db.execute('INSERT INTO operation_events VALUES(?,?,?)', ('event-1', NOW_MS, json.dumps(event)))
            db.commit(); db.close()
            stream = io.BytesIO()
            with tarfile.open(fileobj=stream, mode='w') as archive:
                archive.add(path, arcname='./bot.sqlite')
            raw = stream.getvalue()
            record = {'id': 'a'*32, 'status': 'completed', 'started': NOW_MS, 'duration': '24h',
                      'sha': 'b'*40, 'backup': {'file': 'paper-check-'+'c'*32+'.tar',
                      'sha256': hashlib.sha256(raw).hexdigest()}}
            package = e.build_export(io.BytesIO(raw), record)
            with zipfile.ZipFile(io.BytesIO(package)) as archive:
                out_path = root/'exported.sqlite'
                out_path.write_bytes(archive.read('SUI_USDC.sqlite'))
                exported = sqlite3.connect(out_path)
                row = json.loads(exported.execute('SELECT json FROM operation_events').fetchone()[0])
                exported.close()
            self.assertEqual(row['episode']['outcome'], 'EXHAUSTED')
            self.assertEqual(row['episode']['tally'], {'MarketData/SPREAD_TOO_WIDE': 1})
            self.assertEqual(row['episode']['lastFailureAt'], 3000)

    def test_boss_narration_kinds_survive_the_public_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root/'bot.sqlite'
            db = sqlite3.connect(path)
            db.execute('CREATE TABLE narration_entries('
                       'seq INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT NOT NULL UNIQUE,'
                       'pair TEXT NOT NULL,source_key TEXT NOT NULL,kind TEXT NOT NULL,'
                       'occurred_at INTEGER NOT NULL,created_at INTEGER NOT NULL,json TEXT NOT NULL)')
            db.executemany(
                'INSERT INTO narration_entries(id,pair,source_key,kind,occurred_at,created_at,json) '
                'VALUES(?,?,?,?,?,?,?)',
                ((f'narration-{kind}', 'SUI_USDC', f'source-{kind}', kind,
                  NOW_MS - 1000, NOW_MS, json.dumps({'text': 'boss narration body'}))
                 for kind in ('bossStart', 'bossEnd')))
            db.commit(); db.close()
            stream = io.BytesIO()
            with tarfile.open(fileobj=stream, mode='w') as archive:
                archive.add(path, arcname='./bot.sqlite')
            raw = stream.getvalue()
            record = {'id': 'a'*32, 'status': 'in_progress', 'started': NOW_MS, 'sha': 'b'*40}
            package = e.build_live_export(io.BytesIO(raw), record, hashlib.sha256(raw).hexdigest())
            with zipfile.ZipFile(io.BytesIO(package)) as archive:
                out_path = root/'exported.sqlite'
                out_path.write_bytes(archive.read('SUI_USDC.sqlite'))
                exported = sqlite3.connect(out_path)
                kinds = [row[0] for row in exported.execute(
                    'SELECT kind FROM narration_entries ORDER BY occurred_at,seq')]
                exported.close()
            self.assertEqual(kinds, ['bossStart', 'bossEnd'])

    def test_every_worker_narration_kind_is_exportable(self):
        source = (HERE.parents[1]/'apps/worker/src/narration-generator.ts').read_text()
        block = source.split('SERVER_NARRATION_KINDS = [', 1)[1].split(']', 1)[0]
        worker_kinds = set(re.findall(r'"([A-Za-z]+)"', block))
        self.assertTrue(worker_kinds)
        self.assertLessEqual(worker_kinds, e.NARRATION_KINDS)

    def test_wal_is_recovered_only_in_the_disposable_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw, record = self.fixture(tmp, wal=True)
            result = e.build_export(io.BytesIO(raw), record)
            with zipfile.ZipFile(io.BytesIO(result)) as archive:
                manifest = json.loads(archive.read('manifest.json'))
            self.assertEqual(manifest['files']['SUI_USDC.sqlite']['rows']['paper_trades'], 1)

    def test_active_run_export_performs_no_worker_service_or_latch_operation(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw, record = self.fixture(tmp)
            record['status'] = 'in_progress'
            archive = Path(tmp)/record['backup']['file']; archive.write_bytes(raw)
            ctl = object.__new__(c.Controller)
            ctl.current = lambda: record
            @contextlib.contextmanager
            def regular(path):
                with open(path, 'rb') as stream: yield stream.fileno()
            ctl.b = SimpleNamespace(BACKUPS=Path(tmp), regular=regular, read_trusted=lambda path, maximum: path.read_bytes())
            forbidden = lambda *args, **kwargs: self.fail('live operation called')
            ctl.docker = SimpleNamespace(call=forbidden)
            ctl.helper = ctl.system = ctl.api = ctl.maintenance = ctl.stop = forbidden
            before = {p.name: p.read_bytes() for p in Path(tmp).iterdir()}
            with patch.object(c, 'EXPORT_PROGRAM', HERE/'export_snapshot.py'):
                self.assertTrue(ctl.export_snapshot().startswith(b'PK'))
            self.assertEqual(before, {p.name: p.read_bytes() for p in Path(tmp).iterdir()})

    def test_tar_links_and_traversal_are_rejected(self):
        for name, kind in (('../bot.sqlite', tarfile.REGTYPE), ('bot.sqlite', tarfile.SYMTYPE)):
            stream = io.BytesIO()
            with tarfile.open(fileobj=stream, mode='w') as archive:
                member = tarfile.TarInfo(name); member.type = kind; member.linkname = '/secret'
                archive.addfile(member)
            raw = stream.getvalue()
            record = {'id': 'a'*32, 'status': 'completed', 'backup': {'sha256': hashlib.sha256(raw).hexdigest()}}
            with self.assertRaises(e.ExportError) as error: e.build_export(io.BytesIO(raw), record)
            self.assertEqual(error.exception.code, 'EXPORT_ARCHIVE_INVALID')

    def test_client_rejects_tampering_and_does_not_publish_partial_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw, record = self.fixture(tmp)
            original = zipfile.ZipFile(io.BytesIO(e.build_export(io.BytesIO(raw), record)))
            package = Path(tmp)/'tampered.zip'
            with zipfile.ZipFile(package, 'w') as target:
                for name in original.namelist(): target.writestr(name, original.read(name)+(b'bad' if name.endswith('.sqlite') else b''))
            destination = Path(tmp)/'public'
            with self.assertRaises(ValueError): client.unpack(package, destination)
            self.assertFalse(destination.exists())

    def test_workflow_is_gated_and_public_artifact_retention_is_seven_days(self):
        workflow = HERE.parents[2]/'.github/workflows/suiba-paper-export.yml'
        text = workflow.read_text()
        for value in ("environment: sakura-vps", "vars.SUIBA_PAPER_EXPORT_ENABLED == 'true'", "github.ref == 'refs/heads/main'", "retention-days: 7", "if-no-files-found: error"):
            self.assertIn(value, text)
        self.assertNotIn('always()', text)

    @unittest.skipIf(os.name == 'nt', 'mocked Bash pipeline runs on Linux')
    def test_fixed_ssh_request_artifact_boundary_and_safe_errors(self):
        for outcome in ('success', 'mismatch', 'unknown'):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                raw, record = self.fixture(tmp)
                package = root/'source.zip'; package.write_bytes(e.build_export(io.BytesIO(raw), record))
                (root/'bin').mkdir(); (root/'runner').mkdir()
                (root/'bin/ssh-keygen').write_text('#!/bin/sh\nexit 0\n')
                (root/'bin/ssh').write_text('''#!/usr/bin/python3
import json,os,sys
with open(os.environ['MOCK_CALLS'],'w') as out: json.dump({'command':sys.argv[-1], 'request':sys.stdin.read()},out)
outcome=os.environ['MOCK_OUTCOME']
if outcome != 'success':
    sys.stderr.write('SECRET_FIXTURE_TOKEN_DO_NOT_EXPORT\\nPAPER_EXPORT_REASON='+('EXPORT_MANIFEST_MISMATCH' if outcome=='mismatch' else 'SECRET_FIXTURE_TOKEN_DO_NOT_EXPORT')+'\\n')
    sys.exit(1)
sys.stdout.buffer.write(open(os.environ['MOCK_PACKAGE'],'rb').read())
''')
                for path in (root/'bin').iterdir(): path.chmod(0o755)
                env = {**os.environ, 'PATH': str(root/'bin')+':'+os.environ['PATH'], 'RUNNER_TEMP': str(root/'runner'),
                    'VPS_HOST': 'fixture.invalid', 'VPS_USER': 'suiba-deploy', 'VPS_PORT': '22',
                    'VPS_SSH_KEY': SECRET, 'VPS_KNOWN_HOSTS': SECRET, 'PAPER_EXPORT_CONFIRMATION': 'EXPORT-PAPER-PUBLIC',
                    'GITHUB_STEP_SUMMARY': str(root/'summary'), 'MOCK_CALLS': str(root/'calls'),
                    'MOCK_OUTCOME': outcome, 'MOCK_PACKAGE': str(package)}
                result = subprocess.run(['/bin/bash', str(HERE.parents[1]/'docker/ssh-paper-export.sh')],
                    env=env, capture_output=True, text=True, timeout=15)
                calls = json.loads((root/'calls').read_text())
                self.assertEqual(calls['command'], 'sudo -n -- /usr/local/sbin/suiba-paper-check')
                self.assertEqual(json.loads(calls['request']), {'operation': 'export-snapshot'})
                self.assertNotIn(SECRET, result.stdout+result.stderr)
                if outcome == 'success':
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual({p.name for p in (root/'runner').iterdir()}, {'suiba-public-export'})
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(list((root/'runner').iterdir()), [])
                    if outcome == 'mismatch': self.assertIn('EXPORT_MANIFEST_MISMATCH', result.stderr)


class ProdLiveExportTests(unittest.TestCase):
    def live_fixture(self, root):
        root = Path(root)
        path = root/'bot.sqlite'
        db = sqlite3.connect(path)
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA wal_autocheckpoint=0')
        records = {
            'strategy_decisions': {'action': 'WAIT', 'reason': SECRET, 'stopLossPct': 0.12345,
                'evidence': {'version': 1, 'candleTimestamp': 300, 'evaluatedAt': 600000, 'selectedRule': 'NO_SIGNAL',
                    'thresholds': {'oversold': 30, 'secret': SECRET}, 'conditions': {'emaUp': True},
                    'inputs': {'price': 1, 'current': {'rsi': 40, 'secret': SECRET}}}},
            'bot_settings': {'token': SECRET}, 'auth_sessions': {'token': SECRET},
        }
        for table, value in records.items():
            db.execute(f'CREATE TABLE {table}(id TEXT PRIMARY KEY,timestamp INTEGER,json TEXT)')
            db.execute(f'INSERT INTO {table} VALUES(?,?,?)', ('row-'+table, NOW_MS, json.dumps(value)))
        db.commit()
        pair = sqlite3.connect(root/'bot.sqlite.WAL_USDC.sqlite')
        pair.execute('CREATE TABLE paper_trades(id TEXT PRIMARY KEY,timestamp INTEGER,json TEXT)')
        pair.execute('INSERT INTO paper_trades VALUES(?,?,?)',
                     ('trade-1', NOW_MS, json.dumps({'side': 'SELL', 'fee': 0.01, 'secret': SECRET})))
        pair.commit(); pair.close()
        record = {'id': 'd'*32, 'status': 'in_progress', 'started': NOW_MS, 'sha': 'b'*40, 'secret': SECRET}
        return db, record

    def snapshot_stream(self, root):
        root = Path(root)
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode='w') as archive:
            archive.add(root/'bot.sqlite', arcname='./bot.sqlite')
            if (root/'bot.sqlite-wal').exists():
                archive.add(root/'bot.sqlite-wal', arcname='./bot.sqlite-wal')
            archive.add(root/'bot.sqlite.WAL_USDC.sqlite', arcname='./bot.sqlite.WAL_USDC.sqlite')
        return stream.getvalue()

    def build(self, root, record):
        raw = self.snapshot_stream(root)
        return e.build_live_export(io.BytesIO(raw), record, hashlib.sha256(raw).hexdigest())

    def test_live_export_uses_prod_scope_and_the_same_allowlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            db, record = self.live_fixture(tmp)
            try: package = self.build(tmp, record)
            finally: db.close()
            zip_path = Path(tmp)/'prod.zip'; zip_path.write_bytes(package)
            output = Path(tmp)/'public'
            self.assertEqual(client.unpack(zip_path, output), 2)
            self.assertEqual({p.name for p in output.iterdir()}, {'manifest.json', 'SUI_USDC.sqlite', 'WAL_USDC.sqlite'})
            self.assertNotIn(SECRET.encode(), b''.join(p.read_bytes() for p in output.iterdir()))
            manifest = json.loads((output/'manifest.json').read_text())
            self.assertEqual(manifest['scope'], 'PROD_LIVE_PUBLIC_EXTRACT')
            self.assertEqual(manifest['run'], {'id': 'd'*32, 'status': 'in_progress', 'pair': 'SUI_USDC',
                                               'mode': 'PAPER', 'started': NOW_MS, 'sha': 'b'*40})
            sui = sqlite3.connect(output/'SUI_USDC.sqlite')
            try:
                decision = json.loads(sui.execute('SELECT json FROM strategy_decisions').fetchone()[0])
                self.assertNotIn('thresholds', decision['evidence'])
                self.assertNotIn('stopLossPct', decision)
            finally: sui.close()
            wal = sqlite3.connect(output/'WAL_USDC.sqlite')
            try: self.assertEqual(wal.execute('SELECT count(*) FROM paper_trades').fetchone()[0], 1)
            finally: wal.close()

    def test_live_export_rejects_a_record_that_is_not_a_running_prod_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            db, record = self.live_fixture(tmp)
            try:
                for patch in ({'status': 'completed'}, {'status': 'failed_requires_review'}, {'id': 'x'*32}):
                    with self.assertRaises(e.ExportError) as error: self.build(tmp, {**record, **patch})
                    self.assertEqual(error.exception.code, 'EXPORT_RUN_INVALID')
                raw = self.snapshot_stream(tmp)
                with self.assertRaises(e.ExportError) as error:
                    e.build_live_export(io.BytesIO(raw), record, 'not-a-digest')
                self.assertEqual(error.exception.code, 'EXPORT_ARCHIVE_INVALID')
            finally: db.close()

    def test_client_rejects_a_tampered_prod_run_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            db, record = self.live_fixture(tmp)
            try: package = self.build(tmp, record)
            finally: db.close()
            original = zipfile.ZipFile(io.BytesIO(package))
            manifest = json.loads(original.read('manifest.json'))
            manifest['run']['status'] = 'completed'
            forged = Path(tmp)/'forged.zip'
            with zipfile.ZipFile(forged, 'w') as target:
                for name in original.namelist():
                    target.writestr(name, json.dumps(manifest) if name == 'manifest.json' else original.read(name))
            with self.assertRaises(Exception): client.unpack(forged, Path(tmp)/'public')

    def controller(self, record, volume):
        ctl = object.__new__(c.ProductionController)
        ctl.current = lambda: record
        ctl.b = SimpleNamespace(DATA='fixture-data', decode=lambda raw: json.loads(raw),
                                read_trusted=lambda path, maximum: path.read_bytes())
        ctl.docker = SimpleNamespace(call=lambda args, timeout=None: json.dumps(
            [{'Name': 'fixture-data', 'Mountpoint': str(volume)}]))
        forbidden = lambda *args, **kwargs: self.fail('live operation called')
        ctl.helper = ctl.system = ctl.api = ctl.maintenance = ctl.stop = forbidden
        return ctl

    def test_prod_snapshot_copies_the_live_db_and_never_touches_the_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            volume = Path(tmp)/'volume'; volume.mkdir()
            db, record = self.live_fixture(volume)
            # Data-bearing files only: the -shm WAL index is volatile shared
            # memory that any extra reader (including the worker's own
            # dashboard reads) updates; the database and WAL must not move.
            data_files = lambda: {p.name: p.read_bytes() for p in volume.iterdir() if not p.name.endswith('-shm')}
            before = data_files()
            ctl = self.controller(record, volume)
            with patch.object(c, 'EXPORT_PROGRAM', HERE/'export_snapshot.py'):
                package = ctl.export_prod_snapshot()
            self.assertTrue(package.startswith(b'PK'))
            # The writer connection stayed open the whole time and every data
            # file (database and its un-checkpointed WAL) is byte-identical.
            self.assertEqual(before, data_files())
            db.close()
            zip_path = Path(tmp)/'prod.zip'; zip_path.write_bytes(package)
            output = Path(tmp)/'public'
            self.assertEqual(client.unpack(zip_path, output), 2)
            manifest = json.loads((output/'manifest.json').read_text())
            self.assertEqual(manifest['scope'], 'PROD_LIVE_PUBLIC_EXTRACT')
            sui = sqlite3.connect(output/'SUI_USDC.sqlite')
            try: self.assertEqual(sui.execute('SELECT count(*) FROM strategy_decisions').fetchone()[0], 1)
            finally: sui.close()

    def test_public_stopped_run_projects_only_public_fields(self):
        record = {'id': 'd'*32, 'status': 'completed', 'started': 1, 'stopped': 2,
                  'sha': 'b'*40, 'stage': SECRET, 'pair': 'WAL_USDC', 'mode': SECRET}
        expected = {'id': 'd'*32, 'status': 'stopped', 'pair': 'SUI_USDC', 'mode': 'PAPER',
                    'started': 1, 'stopped': 2, 'sha': 'b'*40}
        self.assertEqual(e.public_stopped_run(record), expected)
        self.assertEqual(e.public_stopped_run({**record, 'status': 'failed_requires_review'}), expected)
        self.assertEqual(e.public_stopped_run({**record, 'started': True, 'stopped': -1, 'sha': SECRET}),
                         {key: expected[key] for key in ('id', 'status', 'pair', 'mode')})
        for status in ('in_progress', 'finishing', 'stopped'):
            with self.assertRaises(e.ExportError) as error:
                e.public_stopped_run({**record, 'status': status})
            self.assertEqual(error.exception.code, 'EXPORT_RUN_INVALID')

    def test_stopped_controller_export_validates_and_generates_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db, record = self.live_fixture(root)
            with contextlib.closing(db):
                for table in ('paper_orders', 'paper_trades'):
                    db.execute(f'CREATE TABLE {table}(id TEXT PRIMARY KEY,timestamp INTEGER,json TEXT)')
                db.commit()
            ctl = self.controller({**record, 'status': 'completed', 'stopped': NOW_MS}, root)
            ctl.exited = lambda record: True
            with patch.object(c, 'EXPORT_PROGRAM', HERE/'export_snapshot.py'):
                package = ctl.export_prod_snapshot()
            zip_path = root/'prod.zip'
            zip_path.write_bytes(package)
            output = root/'public'
            self.assertEqual(client.unpack(zip_path, output), 2)
            manifest = json.loads((output/'manifest.json').read_text())
            self.assertEqual(manifest['scope'], 'PROD_STOPPED_PUBLIC_EXTRACT')
            self.assertEqual(manifest['run'], {'id': 'd'*32, 'status': 'stopped', 'pair': 'SUI_USDC',
                                               'mode': 'PAPER', 'started': NOW_MS, 'stopped': NOW_MS, 'sha': 'b'*40})
            self.assertEqual(manifest['window']['to'] - manifest['window']['from'], e.WINDOW_MS)
            report = root/'report.md'
            candles = root/'candles.json'
            candles.write_text('{"candles": []}')
            since, until = NOW_MS//1000-86399, NOW_MS//1000+1
            result = subprocess.run([sys.executable, '-I', str(HERE.parents[1]/'docker/run-review.py'),
                                     str(output/'SUI_USDC.sqlite'), '--since', str(since), '--until', str(until),
                                     '--candles', str(candles), '--out', str(report)],
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(report.read_text().startswith('#'))

    def test_client_rejects_mismatched_scope_and_run_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db, record = self.live_fixture(root)
            db.close()
            raw = self.snapshot_stream(root)
            package = e.build_stopped_export(io.BytesIO(raw), {**record, 'status': 'completed'},
                                             hashlib.sha256(raw).hexdigest())
            forged = root/'forged.zip'
            with zipfile.ZipFile(io.BytesIO(package)) as original:
                for scope, status in (('PROD_LIVE_PUBLIC_EXTRACT', 'stopped'),
                                      ('PROD_STOPPED_PUBLIC_EXTRACT', 'in_progress'),
                                      ('PROD_STOPPED_PUBLIC_EXTRACT', 'completed')):
                    with self.subTest(scope=scope, status=status):
                        manifest = json.loads(original.read('manifest.json'))
                        manifest['scope'] = scope
                        manifest['run']['status'] = status
                        with zipfile.ZipFile(forged, 'w') as target:
                            for name in original.namelist():
                                target.writestr(name, json.dumps(manifest) if name == 'manifest.json' else original.read(name))
                        with self.assertRaises((ValueError, RuntimeError)):
                            client.unpack(forged, root/'public')

    def test_prod_review_workflow_is_gated_observe_only_and_windowed(self):
        workflow = HERE.parents[2]/'.github/workflows/suiba-prod-review.yml'
        text = workflow.read_text()
        for value in ("environment: sakura-vps-observe", "vars.SUIBA_PROD_REVIEW_ENABLED == 'true'",
                      "github.ref == 'refs/heads/main'", "cron: '17 15 * * *'", "ssh-prod-export.sh",
                      "--since", "--until", "suiba-run-review", "retention-days: 1", "if-no-files-found: error"):
            self.assertIn(value, text)
        self.assertNotIn('always()', text)
        self.assertNotIn('environment: sakura-vps\n', text)

    @unittest.skipIf(os.name == 'nt', 'mocked Bash pipeline runs on Linux')
    def test_fixed_prod_ssh_request_artifact_boundary_and_safe_errors(self):
        for outcome in ('success', 'not_running'):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                db, record = self.live_fixture(root)
                try: package = self.build(root, record)
                finally: db.close()
                source = root/'source.zip'; source.write_bytes(package)
                (root/'bin').mkdir(); (root/'runner').mkdir()
                (root/'bin/ssh-keygen').write_text('#!/bin/sh\nexit 0\n')
                (root/'bin/ssh').write_text('''#!/usr/bin/python3
import json,os,sys
with open(os.environ['MOCK_CALLS'],'w') as out: json.dump({'command':sys.argv[-1], 'request':sys.stdin.read()},out)
if os.environ['MOCK_OUTCOME'] != 'success':
    sys.stderr.write('SECRET_FIXTURE_TOKEN_DO_NOT_EXPORT\\nPAPER_EXPORT_REASON=EXPORT_PROD_NOT_RUNNING\\n')
    sys.exit(1)
sys.stdout.buffer.write(open(os.environ['MOCK_PACKAGE'],'rb').read())
''')
                for path in (root/'bin').iterdir(): path.chmod(0o755)
                env = {**os.environ, 'PATH': str(root/'bin')+':'+os.environ['PATH'], 'RUNNER_TEMP': str(root/'runner'),
                    'VPS_HOST': 'fixture.invalid', 'VPS_USER': 'suiba-observe', 'VPS_PORT': '22',
                    'VPS_SSH_KEY': SECRET, 'VPS_KNOWN_HOSTS': SECRET, 'PROD_EXPORT_CONFIRMATION': 'EXPORT-PROD-PUBLIC',
                    'GITHUB_STEP_SUMMARY': str(root/'summary'), 'MOCK_CALLS': str(root/'calls'),
                    'MOCK_OUTCOME': outcome, 'MOCK_PACKAGE': str(source)}
                result = subprocess.run(['/bin/bash', str(HERE.parents[1]/'docker/ssh-prod-export.sh')],
                    env=env, capture_output=True, text=True, timeout=15)
                calls = json.loads((root/'calls').read_text())
                self.assertEqual(calls['command'], 'sudo -n -- /usr/local/sbin/suiba-paper-observe')
                self.assertEqual(json.loads(calls['request']), {'operation': 'export-prod-snapshot'})
                self.assertNotIn(SECRET, result.stdout+result.stderr)
                if outcome == 'success':
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual({p.name for p in (root/'runner').iterdir()}, {'suiba-prod-export'})
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(list((root/'runner').iterdir()), [])
                    self.assertIn('EXPORT_PROD_NOT_RUNNING', result.stderr)


if __name__ == '__main__': unittest.main(verbosity=2)
