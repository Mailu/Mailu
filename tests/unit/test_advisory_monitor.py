import importlib.util
import json
import tempfile
import io
import os
import fcntl
import http.client
import http.server
import contextlib
import subprocess
import sys
import threading
import urllib.error
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
MONITOR = ROOT / 'core/admin/mailu/advisory_monitor.py'
if not MONITOR.exists():
    MONITOR = ROOT / 'mailu/advisory_monitor.py'
spec = importlib.util.spec_from_file_location('monitor', MONITOR)
monitor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(monitor)



def record(identifier='GHSA-fwf7-h2fc-8cc9', updated='2026-12-04T22:32:47Z'):
    return {'ghsa_id': identifier, 'state': 'published', 'severity': 'critical',
            'updated_at': updated, 'summary': 'A real security advisory'}


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'state.json'
        self.events = []

    def current(self, updated='2026-12-04T22:32:47Z'):
        return monitor.fetch_all(lambda url, token: ([record(updated=updated)], None))

    def test_first_run_repeat_and_changed_advisory(self):
        first = monitor.run(self.path, self.events.extend, self.current)
        self.assertEqual([x['change'] for x in first], ['new'])
        self.assertEqual(first[0]['applicability'], 'unknown')
        self.assertEqual(monitor.run(self.path, self.events.extend, self.current), [])
        changed = monitor.run(self.path, self.events.extend, lambda: self.current('2026-12-05T00:00:00Z'))
        self.assertEqual([x['change'] for x in changed], ['updated'])
        self.assertEqual(len(self.events), 2)

    def test_failed_delivery_does_not_advance_and_retry_delivers(self):
        def broken(events):
            raise OSError('delivery failed')
        with self.assertRaises(OSError):
            monitor.run(self.path, broken, self.current)
        self.assertFalse(self.path.exists())
        self.assertEqual(len(monitor.run(self.path, self.events.extend, self.current)), 1)

    def test_fetch_failure_keeps_previous_checkpoint(self):
        monitor.run(self.path, self.events.extend, self.current)
        old = self.path.read_bytes()
        def broken():
            raise OSError('offline')
        with self.assertRaises(OSError):
            monitor.run(self.path, self.events.extend, broken)
        self.assertEqual(self.path.read_bytes(), old)

    def test_failed_second_page_never_commits_partial_results(self):
        def fetch(url, token):
            if 'after=' not in url:
                # Identifiers must be distinct within the page.
                chars = '23456789cfghjmpqrvwx'
                return ([record(f'GHSA-{chars[i // 20]}{chars[i % 20]}22-h2fc-8cc9') for i in range(100)], monitor.API + '?after=next')
            raise OSError('second page offline')
        with self.assertRaises(OSError):
            monitor.run(self.path, self.events.extend, lambda: monitor.fetch_all(fetch))
        self.assertEqual(self.events, [])
        self.assertFalse(self.path.exists())

    def test_invalid_page_and_duplicate_ids_rejected(self):
        with self.assertRaises(monitor.MonitorError):
            monitor.fetch_all(lambda url, token: ([record(), record()], None))
        bad = record(); bad['updated_at'] = 'yesterday'
        with self.assertRaises(monitor.MonitorError):
            monitor.fetch_all(lambda url, token: ([bad], None))

    def test_corrupt_state_does_not_reset(self):
        self.path.write_text('broken')
        with self.assertRaises(monitor.MonitorError):
            monitor.run(self.path, self.events.extend, self.current)
        self.assertEqual(self.path.read_text(), 'broken')

    def test_temporarily_missing_record_does_not_cause_false_new_event(self):
        monitor.run(self.path, self.events.extend, self.current)
        self.assertEqual([x['change'] for x in monitor.run(self.path, self.events.extend, lambda: {})], ['missing_from_feed'])
        self.assertEqual([x['change'] for x in monitor.run(self.path, self.events.extend, self.current)], ['reappeared'])

    def test_follow_cursor_and_reject_untrusted_or_looped_next_link(self):
        cursor = monitor.API + '?after=next'
        def fetch(url, token):
            if url == cursor:
                return ([record('GHSA-88m8-vx33-x49m')], None)
            return ([record()], cursor)
        self.assertEqual(len(monitor.fetch_all(fetch)), 2)
        with self.assertRaisesRegex(monitor.MonitorError, 'trusted'):
            monitor.fetch_all(lambda url, token: ([], 'https://evil.example/steal'))
        with self.assertRaisesRegex(monitor.MonitorError, 'loop'):
            monitor.fetch_all(lambda url, token: ([], cursor))
        self.assertEqual(monitor.next_link(f'<{cursor}>; rel="next"', monitor.API), cursor)
        numeric = 'https://api.github.com' + monitor.API_REPOSITORY_PATH + '?after=cursor'
        self.assertEqual(monitor.next_link(f'<{numeric}>; rel="next"', monitor.API), numeric)
        self.assertEqual(monitor.next_link(f'<{numeric}>; rel=next; title="Next"', monitor.API), numeric)
        with self.assertRaisesRegex(monitor.MonitorError, 'trusted'):
            monitor.next_link('<https://api.github.com/repositories/1/security-advisories?after=cursor>; rel="next"', monitor.API)
        with self.assertRaisesRegex(monitor.MonitorError, 'trusted'):
            monitor.next_link('<https://evil.example/x>; rel="next"', monitor.API)

    def test_missing_severity_timestamp_and_content_changes(self):
        initial = record(); initial['severity'] = None
        initial['summary'] = 'notice\x1b[31m\u202ewarning'
        initial['cve_id'] = 'CVE-2026-1234'
        initial['vulnerabilities'] = [{'package': {'name': 'demo'}, 'patched_versions': '1.0'}]
        first = monitor.fetch_all(lambda u, t: ([initial], None))
        item = first[initial['ghsa_id']]
        self.assertEqual(item['severity'], 'unknown')
        self.assertNotIn('\x1b', item['summary'])
        self.assertNotIn('\u202e', item['summary'])
        same = dict(initial, updated_at='2026-12-04T22:32:47+00:00')
        self.assertEqual(monitor.fingerprint(item), monitor.fingerprint(monitor.fetch_all(lambda u,t: ([same], None))[item['id']]))
        changed = dict(same, cve_id='CVE-2026-9999')
        self.assertNotEqual(monitor.fingerprint(item), monitor.fingerprint(monitor.fetch_all(lambda u,t: ([changed], None))[item['id']]))

    def test_cli_preview_does_not_commit_and_failed_command_retries(self):
        expected = self.current()
        with patch.object(monitor, 'fetch_all', return_value=expected):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(monitor.main(['--state', str(self.path)]), 0)
            self.assertEqual(len(json.loads(out.getvalue())['events']), 1)
            self.assertFalse(self.path.exists())
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(monitor.main(['--state', str(self.path), '--exec', sys.executable, '-c', 'import sys; sys.stdin.read(); sys.exit(1)']), 1)
            self.assertFalse(self.path.exists())
            self.assertEqual(monitor.main(['--state', str(self.path), '--exec', sys.executable, '-c', 'import sys; sys.stdin.read()']), 0)
            self.assertTrue(self.path.exists())

    def test_baseline_requires_explicit_init_and_silent_run_updates_heartbeat(self):
        with patch.object(monitor, 'fetch_all', return_value=self.current()):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(monitor.main(['--state', str(self.path), '--init']), 0)
            self.assertEqual(json.loads(out.getvalue())['events'], [])
            state = json.loads(self.path.read_text())
            previous = '2000-01-01T00:00:00+00:00'
            state['checked_at'] = previous
            self.path.write_text(json.dumps(state))
            monitor.run(self.path, self.events.extend, self.current)
            self.assertGreater(json.loads(self.path.read_text())['checked_at'], previous)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(monitor.main(['--state', str(self.path), '--init']), 2)

    def test_symlink_and_shared_directory_are_rejected(self):
        target = self.path.parent / 'target'
        self.path.symlink_to(target)
        with self.assertRaises(monitor.MonitorError):
            monitor.run(self.path, self.events.extend, self.current)
        self.assertFalse(target.exists())
        self.path.unlink()
        os.chmod(self.path.parent, 0o777)
        try:
            with self.assertRaises(monitor.MonitorError):
                monitor.run(self.path, self.events.extend, self.current)
        finally:
            os.chmod(self.path.parent, 0o700)

    def test_locked_run_is_rejected_without_waiting(self):
        lock_path = self.path.with_name(self.path.name + '.lock')
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with self.assertRaisesRegex(monitor.MonitorError, 'active'):
                monitor.run(self.path, self.events.extend, self.current)
        finally:
            os.close(fd)

    def test_fchmod_error_closes_fd_and_directory_sync_reports_uncertain(self):
        captured = []
        actual = monitor.tempfile.mkstemp
        def mkstemp(*args, **kwargs):
            fd, name = actual(*args, **kwargs); captured.append(fd); return fd, name
        with patch.object(monitor.tempfile, 'mkstemp', side_effect=mkstemp), patch.object(monitor.os, 'fchmod', side_effect=OSError('failure')):
            with self.assertRaises(OSError): monitor.save_state(self.path, {})
        with self.assertRaises(OSError): os.fstat(captured[0])
        actual_fsync = os.fsync
        count = []
        def fsync(fd):
            count.append(fd)
            if len(count) == 2: raise OSError('directory error')
            return actual_fsync(fd)
        with patch.object(monitor.os, 'fsync', side_effect=fsync):
            with self.assertRaises(monitor.CommitUncertain): monitor.save_state(self.path, {})
        self.assertTrue(self.path.exists())

    def test_protocol_and_json_recursion_errors_return_documented_codes(self):
        for error, expected in ((http.client.IncompleteRead(b''), 1), (http.client.BadStatusLine('bad'), 1), (RecursionError(), 2)):
            with patch.object(monitor, 'fetch_all', side_effect=error), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(monitor.main(['--state', str(self.path)]), expected)
            self.assertFalse(self.path.exists())

    def test_http_transport_blocks_redirect_and_rejects_truncation(self):
        captured = []
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                captured.append(self.path)
                if 'redirect' in self.path:
                    self.send_response(302)
                    self.send_header('Location', '/stolen')
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.send_header('Content-Length', '50')
                    self.end_headers()
                    self.wfile.write(b'[]')
            def log_message(self, *args):
                pass
        server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        api = f'http://127.0.0.1:{server.server_port}/advisories'
        with patch.object(monitor, 'API', api):
            with self.assertRaises((monitor.MonitorError, http.client.HTTPException)):
                monitor.request_json(api, 'secret')
            with self.assertRaises(urllib.error.HTTPError):
                monitor.request_json(api + '?redirect', 'secret')
        self.assertEqual(len(captured), 2)

    def test_http_response_size_and_api_version_header(self):
        class Headers:
            def get_all(self, name, default): return default
        class Response:
            headers = Headers()
            status = 200
            length = None
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read1(self, size): return b'a' * size
        class Opener:
            def open(self, request, timeout):
                self.request = request
                return Response()
        opener = Opener()
        with patch.object(monitor.urllib.request, 'build_opener', return_value=opener), patch.object(monitor, 'MAX_BODY', 16):
            with self.assertRaisesRegex(monitor.MonitorError, 'size limit'):
                monitor.request_json(monitor.API, 'secret')
        self.assertEqual(opener.request.get_header('X-github-api-version'), '2022-11-28')

    def test_multiple_link_headers_and_partial_status(self):
        api_ref = []
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(206 if 'partial' in self.path else 200)
                self.send_header('Link', f'<{api_ref[0]}?before=1>; rel="prev"')
                self.send_header('Link', f'<{api_ref[0]}?after=2>; rel="next"')
                self.end_headers(); self.wfile.write(b'[]')
            def log_message(self, *args): pass
        server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close); self.addCleanup(server.shutdown)
        api = f'http://127.0.0.1:{server.server_port}/advisories'; api_ref.append(api)
        with patch.object(monitor, 'API', api):
            self.assertEqual(monitor.request_json(api)[1], api + '?after=2')
            with self.assertRaises(monitor.TransientError): monitor.request_json(api + '?partial')

    def test_token_files_must_be_private_regular_nonempty(self):
        token = self.path.parent / 'token'
        token.write_text('secret'); os.chmod(token, 0o644)
        with self.assertRaises(monitor.MonitorError): monitor.read_token(token)
        os.chmod(token, 0o600)
        self.assertEqual(monitor.read_token(token), 'secret')
        symlink = self.path.parent / 'link'; symlink.symlink_to(token)
        with self.assertRaises(monitor.MonitorError): monitor.read_token(symlink)
        token.write_text('  ')
        with self.assertRaises(monitor.MonitorError): monitor.read_token(token)

    def test_invalid_packages_fail_and_safe_text_filters_before_truncation(self):
        bad = record(); bad['vulnerabilities'] = ''
        with self.assertRaises(monitor.MonitorError): monitor.fetch_all(lambda u,t: ([bad], None))
        bad['vulnerabilities'] = [{'package': {'name':'x'}, 'patched_versions': {'unexpected': 'object'}}]
        with self.assertRaises(monitor.MonitorError): monitor.fetch_all(lambda u,t: ([bad], None))
        self.assertEqual(monitor.safe_text('\x1b' * 500 + 'visible\u2028next'), 'visiblenext')

    def test_exec_with_separator_and_temporary_lock_error_code(self):
        with patch.object(monitor, 'fetch_all', return_value=self.current()):
            self.assertEqual(monitor.main(['--state', str(self.path), '--exec', '--', sys.executable, '-c', 'import sys; sys.stdin.read()']), 0)
        with patch.object(monitor, 'fetch_all', side_effect=monitor.TransientError('retry')), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(monitor.main(['--state', str(self.path)]), 1)

    def test_schema_one_migration_marks_possible_repeat(self):
        identifier = 'GHSA-fwf7-h2fc-8cc9'
        self.path.write_text(json.dumps({'schema': 1, 'seen': {identifier: 'a' * 64}}))
        os.chmod(self.path, 0o600)
        events = monitor.run(self.path, self.events.extend, self.current)
        self.assertIn('migration', events[0]['reason'].lower())
        self.assertEqual(json.loads(self.path.read_text())['schema'], 2)

    def test_configuration_errors_differ_from_temporary_failures(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(monitor.main(['--state', str(self.path), '--github-token-file', str(self.path.parent / 'missing')]), 2)
        with patch.object(monitor, 'fetch_all', return_value=self.current()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(monitor.main(['--state', str(self.path), '--exec', '/nonexistent/command']), 2)
        self.path.with_name(self.path.name + '.lock').unlink()
        self.path.with_name(self.path.name + '.lock').symlink_to(self.path.parent / 'missing')
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(monitor.main(['--state', str(self.path)]), 2)

    def test_link_parameters_respect_quotes_and_reject_malformed_values(self):
        api = monitor.API
        self.assertIsNone(monitor.next_link(f'<{api}?before=1>; title="foo; rel=next "', api))
        self.assertIsNone(monitor.next_link(f'<{api}?before=1>; rel="prev"; title="a; rel=next"', api))
        with self.assertRaises(monitor.MonitorError):
            monitor.next_link(f'<{api}?after=2>; rel=next,garbage', api)
        self.assertEqual(monitor.next_link(f"<{api}?after=2>; rel=next; title*=UTF-8''Next", api), f'{api}?after=2')
        self.assertEqual(monitor.next_link(f'<{api}?after=2>; title="a, b; rel=prev"; rel="next"', api), f'{api}?after=2')
        self.assertEqual(monitor.next_link(f'<{api}?before=1>; title="escaped \\\"; rel=next"; rel=prev', api), None)
        with self.assertRaises(monitor.MonitorError):
            monitor.next_link('<https://[invalid>; rel="next"', api)

    def test_token_read_only_group_and_newline_policy(self):
        token = self.path.parent / 'token'
        token.write_text('secret\n'); os.chmod(token, 0o440)
        self.assertEqual(monitor.read_token(token), 'secret')
        os.chmod(token, 0o600)
        token.write_text('secret\r\nX-injected: 1\n')
        with self.assertRaises(monitor.MonitorError): monitor.read_token(token)

    def test_root_owned_token_and_short_reads(self):
        token = self.path.parent / 'token'
        token.write_text('secret\n'); os.chmod(token, 0o400)
        real_fstat, real_read = os.fstat, os.read
        def fstat(fd):
            st = real_fstat(fd)
            return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, 0,
                                   st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime))
        with patch.object(monitor.os, 'fstat', side_effect=fstat), \
             patch.object(monitor.os, 'read', side_effect=lambda fd, n: real_read(fd, min(n, 2))):
            self.assertEqual(monitor.read_token(token), 'secret')

    def test_empty_link_header_does_not_hide_next(self):
        api_ref = []
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header('Link', '')
                self.send_header('Link', f'<{api_ref[0]}?after=2>; rel="next"')
                self.end_headers(); self.wfile.write(b'[]')
            def log_message(self, *args): pass
        server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close); self.addCleanup(server.shutdown)
        api = f'http://127.0.0.1:{server.server_port}/advisories'; api_ref.append(api)
        with patch.object(monitor, 'API', api):
            self.assertEqual(monitor.request_json(api)[1], api + '?after=2')

    def test_schema_boolean_and_lock_exit_code_are_rejected(self):
        self.path.write_text(json.dumps({'schema': True, 'seen': {}})); os.chmod(self.path, 0o600)
        with self.assertRaises(monitor.MonitorError): monitor.read_state(self.path)
        self.path.unlink()
        lock_path = self.path.with_name(self.path.name + '.lock')
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(monitor.main(['--state', str(self.path)]), 1)
        finally:
            os.close(fd)



if __name__ == '__main__':
    unittest.main()
