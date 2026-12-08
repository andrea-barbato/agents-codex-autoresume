import contextlib
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import autoresume
from appserver import AppServerError

SID = '01a12fc5-00d8-75d0-b73f-ae84aa06d2e7'
CHILD = '01a12fc5-1111-7111-a111-111111111111'
T0 = dt.datetime(2026, 10, 12, 21, 16, tzinfo=dt.timezone.utc).timestamp()


def iso(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat().replace('+00:00', 'Z')


def meta_line(sid, cwd, source='vscode'):
    return {'type': 'session_meta', 'payload': {'id': sid, 'cwd': cwd, 'source': source}}


def limits(ts, used, resets_at, weekly_reset=None):
    windows = {'primary': {'used_percent': used, 'window_minutes': 300, 'resets_at': resets_at},
               'secondary': {'used_percent': 20.0, 'window_minutes': 10080, 'resets_at': weekly_reset or resets_at + 86400}}
    return {'timestamp': iso(ts), 'type': 'event_msg', 'payload': {'type': 'token_count', 'rate_limits': windows}}


def done(ts, message=None):
    payload = {'type': 'task_complete'}
    if message:
        payload['error'] = {'message': message, 'codex_error_info': 'usage_limit_exceeded'}
    return {'timestamp': iso(ts), 'type': 'event_msg', 'payload': payload}


class FakeServer:
    """Stands in for the app-server: records requests, answers like an idle, unloaded thread."""
    def __init__(self, queued=(), status='idle', drains=None, start_error=False, loaded=False):
        self.calls, self.queued, self.status, self.loaded = [], list(queued), status, loaded
        self.drains, self.start_error = drains, start_error  # drains: 'load' or 'add'

    def __call__(self, sock):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def request(self, method, params=None):
        self.calls.append((method, params))
        if method == 'thread/loaded/list':
            return {'data': [SID] if self.loaded else []}
        if method == 'thread/resume':
            return {'thread': {'id': params['threadId'], 'status': {'type': self.status}}}
        if method == 'thread/queue/list':
            return {'data': self.queued}
        if method == 'thread/queue/add':
            item = {'id': 'q-new', 'input': params['input'], 'clientUserMessageId': params['clientUserMessageId']}
            self.queued.append(item)
            return {'queuedSubmission': item}
        if method == 'thread/queue/start':
            if self.start_error:
                raise AppServerError('thread/queue/start: unavailable')
            self.queued = [q for q in self.queued if q['id'] != params['queuedSubmissionId']]
            return {'turn': {'id': 'turn-1', 'status': 'inProgress'}}
        if method == 'thread/queue/delete':
            self.queued = [q for q in self.queued if q['id'] != params['queuedSubmissionId']]
            return {}
        raise AssertionError(method)

    def wait_event(self, method, thread_id, timeout, turn_id=None):
        self.calls.append(('wait ' + method, None))
        added = 'thread/queue/add' in self.methods()
        if (self.drains == 'load' and not added) or (self.drains == 'add' and added):
            self.queued = self.queued[1:]
            return {'id': 'turn-0'}
        return None

    def methods(self):
        return [method for method, _ in self.calls if not method.startswith('wait ')]


def prompt_item(ident):
    return {'id': ident, 'input': [{'type': 'text', 'text': autoresume.PROMPT, 'text_elements': []}]}


class AutoresumeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.sessions = self.root / 'sessions'
        self.sessions.mkdir()
        self.cfg = {'since': T0 - 86400, 'sessions_dir': str(self.sessions), 'codex': '/mock/codex',
                    'telegram_config': None, 'bridge_dir': str(self.root), 'socket': '/mock/socket',
                    'resume_closed': True, 'state_dir': str(self.root / 'state')}
        self.conn = autoresume.database(':memory:')
        self.addCleanup(self.conn.close)

    def write(self, sid, events, name=None, mtime=None):
        path = self.sessions / (name or f'rollout-{sid}.jsonl')
        with path.open('a') as stream:
            for event in events:
                stream.write(json.dumps(event) + '\n')
        if mtime:
            os.utime(path, (mtime, mtime))
        return path

    def block(self, sid=SID):
        return self.conn.execute('SELECT * FROM blocks WHERE thread_id=?', (sid,)).fetchone()

    def test_block_resumes_one_minute_after_the_full_window_resets(self):
        reset = T0 + 4 * 3600
        self.write(SID, [meta_line(SID, str(self.root)), limits(T0 - 5, 99.0, reset), done(T0, 'Your workspace is out of credits.')])
        autoresume.scan(self.conn, self.cfg, now=T0 + 10)
        self.assertEqual((self.block()['status'], self.block()['resume_at']), ('scheduled', reset + 60))
        notices = [r['text'] for r in self.conn.execute('SELECT * FROM notices')]
        self.assertEqual(len(notices), 1)

    def test_message_time_is_the_fallback_and_the_prompt_is_started(self):
        message = "You've hit your usage limit. ... or try again at Oct 13th, 2026 1:38 AM."
        self.write(SID, [meta_line(SID, str(self.root)), done(T0, message)])
        autoresume.scan(self.conn, self.cfg, now=T0 + 10)
        expected = dt.datetime(2026, 10, 13, 1, 38).timestamp() + 60
        self.assertEqual(self.block()['resume_at'], expected)
        server = FakeServer()
        with patch('autoresume.AppServer', server):
            autoresume.resume_due(self.conn, self.cfg, now=expected - 1)
            self.assertEqual(server.calls, [])
            autoresume.resume_due(self.conn, self.cfg, now=expected)
        # An unloaded thread does not drain its queue: it is resumed (loaded) and the prompt started.
        self.assertEqual(server.methods(), ['thread/loaded/list', 'thread/resume', 'thread/queue/list',
                                            'thread/queue/add', 'thread/queue/start'])
        requests = dict(c for c in server.calls if not c[0].startswith('wait '))
        self.assertEqual(requests['thread/resume']['threadId'], SID)
        self.assertEqual(requests['thread/queue/add']['input'][0]['text'], autoresume.PROMPT)
        self.assertEqual(requests['thread/queue/start']['queuedSubmissionId'], 'q-new')
        self.assertEqual(self.block()['status'], 'resumed')

    def test_leftover_prompt_is_reused_and_running_or_draining_threads_are_left_alone(self):
        leftover = FakeServer(queued=[prompt_item('q-old')])
        with patch('autoresume.AppServer', leftover):
            self.assertEqual(autoresume.start_resume(self.cfg, SID), 'started')
        self.assertNotIn('thread/queue/add', leftover.methods())
        self.assertEqual(leftover.calls[-1], ('thread/queue/start', {'threadId': SID, 'queuedSubmissionId': 'q-old'}))
        busy = FakeServer(status='active')
        with patch('autoresume.AppServer', busy):
            self.assertEqual(autoresume.start_resume(self.cfg, SID), 'busy')
        self.assertEqual(busy.methods(), ['thread/loaded/list', 'thread/resume'])
        # Loading the thread starts a prompt left over from before: nothing is added, no double prompt.
        on_load = FakeServer(queued=[prompt_item('q-old')], drains='load')
        with patch('autoresume.AppServer', on_load):
            self.assertEqual(autoresume.start_resume(self.cfg, SID), 'started')
        self.assertEqual(on_load.methods(), ['thread/loaded/list', 'thread/resume'])
        on_add = FakeServer(drains='add')
        with patch('autoresume.AppServer', on_add):
            self.assertEqual(autoresume.start_resume(self.cfg, SID), 'started')
        self.assertEqual(on_add.methods(), ['thread/loaded/list', 'thread/resume', 'thread/queue/list',
                                            'thread/queue/add', 'thread/queue/list'])

    def test_all_queue_pages_are_read_and_existing_user_work_keeps_fifo_order(self):
        user_item = {'id': 'user-first', 'input': [{'type': 'text', 'text': 'my next request'}]}
        class Paginated(FakeServer):
            def request(self, method, params=None):
                if method == 'thread/queue/list':
                    self.calls.append((method, params))
                    if 'cursor' not in params:
                        return {'data': [user_item], 'nextCursor': 'page2'}
                    return {'data': [prompt_item('q-old')], 'nextCursor': None}
                return super().request(method, params)
        server = Paginated()
        with patch('autoresume.AppServer', server):
            self.assertEqual(autoresume.start_resume(self.cfg, SID), 'started')
        self.assertNotIn('thread/queue/add', server.methods())
        self.assertIn(('thread/queue/list', {'threadId': SID, 'cursor': 'page2'}), server.calls)
        self.assertEqual(server.calls[-1][1]['queuedSubmissionId'], 'user-first')

    def test_deleted_queue_item_is_not_reported_as_a_started_turn(self):
        class Deleted(FakeServer):
            def request(self, method, params=None):
                if method == 'thread/queue/start':
                    self.queued = []
                    raise AppServerError('item removed by another client')
                return super().request(method, params)
        with patch('autoresume.AppServer', Deleted()):
            with self.assertRaises(AppServerError):
                autoresume.start_resume(self.cfg, SID)

    def test_an_unstarted_resume_prompt_is_removed_if_the_user_starts_another_turn(self):
        class RacingUser(FakeServer):
            def wait_event(self, method, thread_id, timeout, turn_id=None):
                if 'thread/queue/add' not in self.methods():
                    return None
                if self.start_error and 'thread/queue/start' not in self.methods():
                    return None
                return {'id': 'user-turn'}
        for start_error in (False, True):
            server = RacingUser(start_error=start_error)
            with self.subTest(start_error=start_error), patch('autoresume.AppServer', server):
                self.assertEqual(autoresume.start_resume(self.cfg, SID), 'busy')
            self.assertEqual(server.queued, [])
            self.assertEqual(server.calls[-1], ('thread/queue/delete', {'threadId': SID, 'queuedSubmissionId': 'q-new'}))

    def test_concurrent_scheduler_and_now_share_a_lock(self):
        self.write(SID, [meta_line(SID, str(self.root)), done(T0, 'limit')])
        autoresume.scan(self.conn, self.cfg, T0 + 10)
        with autoresume.resume_lock(self.cfg, SID), patch('autoresume.start_resume') as start:
            autoresume.resume_due(self.conn, self.cfg, self.block()['resume_at'])
            start.assert_not_called()
        self.assertEqual(self.block()['status'], 'scheduled')

    def test_cancel_and_now_reject_wildcards_and_ambiguous_prefixes(self):
        self.write(SID, [meta_line(SID, str(self.root)), done(T0, 'limit')])
        self.write(CHILD, [meta_line(CHILD, str(self.root)), done(T0, 'limit')])
        autoresume.scan(self.conn, self.cfg, T0 + 10)
        for selector in ('%', '', '01a12fc5'):
            with self.assertRaises(autoresume.ResumeError):
                autoresume.resolve_block(self.conn, selector)
        self.assertEqual(autoresume.resolve_block(self.conn, SID[:12]), SID)

    def test_closed_session_is_left_alone_unless_resume_closed(self):
        self.write(SID, [meta_line(SID, str(self.root)), limits(T0 - 5, 99.0, T0 + 600), done(T0, 'limit')])
        autoresume.scan(self.conn, self.cfg, now=T0 + 10)
        closed = FakeServer()
        with patch('autoresume.AppServer', closed):
            autoresume.resume_due(self.conn, {**self.cfg, 'resume_closed': False}, now=T0 + 700)
        self.assertEqual(closed.methods(), ['thread/loaded/list'])  # nothing loaded, nothing queued
        self.assertEqual(self.block()['status'], 'closed')
        self.assertIn('chiusa', self.conn.execute('SELECT text FROM notices ORDER BY id DESC').fetchone()[0])
        # An open session (a client keeps it loaded) is resumed even without the flag.
        is_open = FakeServer(loaded=True, drains='add')
        with patch('autoresume.AppServer', is_open):
            self.assertEqual(autoresume.start_resume({**self.cfg, 'resume_closed': False}, SID), 'started')

    def test_manual_resume_cancels_and_subagents_or_old_sessions_are_ignored(self):
        path = self.write(SID, [meta_line(SID, str(self.root)), limits(T0 - 5, 99.0, T0 + 600), done(T0, 'limit')])
        self.write(CHILD, [meta_line(CHILD, str(self.root), {'subagent': {'other': 'guardian'}}), done(T0, 'limit')])
        old = self.write('old', [meta_line('01a00000-0000-7000-a000-000000000000', str(self.root)),
                                 done(T0 - 3 * 86400, 'limit')], mtime=T0 - 2 * 86400)
        autoresume.scan(self.conn, self.cfg, now=T0 + 10)
        self.assertIsNone(self.block(CHILD))
        self.assertEqual(self.conn.execute('SELECT count(*) FROM blocks').fetchone()[0], 1)
        self.write(SID, [done(T0 + 60)], name=path.name)
        autoresume.scan(self.conn, self.cfg, now=T0 + 70)
        self.assertEqual(self.block()['status'], 'done')
        self.assertEqual(self.conn.execute('SELECT offset FROM files WHERE path=?', (str(old),)).fetchone()[0],
                         old.stat().st_size)

    def test_reblock_after_resume_backs_off_and_gives_up(self):
        self.write(SID, [meta_line(SID, str(self.root)), limits(T0 - 5, 99.0, T0 + 600), done(T0, 'limit')])
        now = T0 + 10
        autoresume.scan(self.conn, self.cfg, now)
        for attempt in range(autoresume.MAX_ATTEMPTS):
            now = self.block()['resume_at']
            with patch('autoresume.AppServer', FakeServer()):
                autoresume.resume_due(self.conn, self.cfg, now)
            self.write(SID, [done(now + 1, 'limit')])  # stale reset: blocked again immediately
            autoresume.scan(self.conn, self.cfg, now + 2)
            if self.block()['status'] == 'failed':
                break
            self.assertGreaterEqual(self.block()['resume_at'], now + 2 + autoresume.REBLOCK_DELAY)
        self.assertEqual(self.block()['status'], 'failed')

    def test_partial_line_is_read_once_complete_and_start_failure_retries(self):
        path = self.write(SID, [meta_line(SID, str(self.root))])
        line = json.dumps(done(T0, 'limit'))
        with path.open('a') as stream:
            stream.write(line[:20])
        autoresume.scan(self.conn, self.cfg, now=T0 + 10)
        self.assertIsNone(self.block())
        with path.open('a') as stream:
            stream.write(line[20:] + '\n')
        autoresume.scan(self.conn, self.cfg, now=T0 + 10)
        due = self.block()['resume_at']
        with patch('autoresume.AppServer', FakeServer(start_error=True)):
            autoresume.resume_due(self.conn, self.cfg, due)
        self.assertEqual((self.block()['status'], self.block()['resume_at']), ('scheduled', due + autoresume.RETRY_DELAY))


class NoticeTests(unittest.TestCase):
    def test_missing_bridge_defers_notices_instead_of_crashing(self):
        with tempfile.TemporaryDirectory() as temp, contextlib.closing(autoresume.database(':memory:')) as conn:
            with conn:
                autoresume.notice(conn, SID, 'ciao')
            cfg = {'telegram_config': temp + '/config.json', 'bridge_dir': temp}
            with patch.dict('sys.modules', {'bridge': None}), patch('autoresume.bridge_executable', return_value=None):
                autoresume.flush_notices(conn, cfg)
            self.assertEqual(conn.execute('SELECT sent FROM notices').fetchone()[0], 0)

    def test_notices_go_through_the_bridge_executable(self):
        with contextlib.closing(autoresume.database(':memory:')) as conn:
            with conn:
                autoresume.notice(conn, SID, 'uno')
                autoresume.notice(conn, SID, 'due')
            cfg = {'telegram_config': '/cfg.json', 'bridge_dir': '/nowhere', 'bridge_bin': '/bin/telegram-bridge'}
            with patch('autoresume.bridge_executable', return_value='/bin/telegram-bridge'), \
                    patch('autoresume.subprocess.run') as run:
                autoresume.flush_notices(conn, cfg)
            self.assertEqual([c.kwargs['input'] for c in run.call_args_list], ['uno', 'due'])
            self.assertEqual(run.call_args_list[0].args[0], ['/bin/telegram-bridge', 'send', '--config', '/cfg.json',
                                                             '--thread', SID, '--delivery-id', 'autoresume-1'])
            self.assertEqual([r[0] for r in conn.execute('SELECT sent FROM notices ORDER BY id')], [1, 1])

    def test_failed_send_through_the_executable_is_retried_later(self):
        with contextlib.closing(autoresume.database(':memory:')) as conn:
            with conn:
                autoresume.notice(conn, SID, 'uno')
                autoresume.notice(conn, SID, 'due')
            cfg = {'telegram_config': '/cfg.json', 'bridge_dir': '/nowhere'}
            failure = subprocess.CalledProcessError(1, 'telegram-bridge')
            with patch('autoresume.bridge_executable', return_value='/bin/telegram-bridge'), \
                    patch('autoresume.subprocess.run', side_effect=[None, failure]) as run:
                autoresume.flush_notices(conn, cfg)
            self.assertEqual(run.call_count, 2)
            self.assertEqual([r[0] for r in conn.execute('SELECT sent FROM notices ORDER BY id')], [1, 0])

    def test_bridge_executable_prefers_the_explicit_one(self):
        with tempfile.TemporaryDirectory() as temp:
            exe = Path(temp) / 'telegram-bridge'
            exe.write_text('#!/bin/sh\n')
            exe.chmod(0o700)
            with patch('autoresume.BRIDGE_EXECUTABLE', Path(temp) / 'missing'), patch('autoresume.shutil.which', return_value=None):
                self.assertEqual(autoresume.bridge_executable({'bridge_bin': str(exe)}), str(exe))
                self.assertIsNone(autoresume.bridge_executable({'bridge_bin': None}))
                exe.chmod(0o600)
                self.assertIsNone(autoresume.bridge_executable({'bridge_bin': str(exe)}))


class SwitchTests(unittest.TestCase):
    """codex-autoresume --list / on / off, and the buttons of the notice (the bridge runs on/off)."""
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.sessions = self.root / 'sessions'
        self.sessions.mkdir()
        self.state = self.root / 'state'
        self.cfg = {'since': T0 - 86400, 'sessions_dir': str(self.sessions), 'state_dir': str(self.state)}
        self.state.mkdir()
        self.conn = autoresume.database(self.state / 'state.sqlite3')
        self.addCleanup(self.conn.close)
        for sid, at in ((SID, T0), (CHILD, T0 + 60)):
            with (self.sessions / f'rollout-{sid}.jsonl').open('a') as stream:
                for event in (meta_line(sid, str(self.root / sid[-4:])), limits(at - 5, 99.0, at + 600), done(at, 'limit')):
                    stream.write(json.dumps(event) + '\n')
        autoresume.scan(self.conn, self.cfg, T0 + 120)

    def args(self, command, thread=None, json_out=True):
        return type('Args', (), {'state_dir': str(self.state), 'command': command, 'thread': thread, 'json': json_out})()

    def test_list_numbers_the_latest_first_and_on_off_switch_by_number_or_id(self):
        rows = autoresume.list_command(self.args('list'))
        self.assertEqual([(r['number'], r['thread_id'], r['state']) for r in rows], [(1, CHILD, 'on'), (2, SID, 'on')])
        off = autoresume.on_off(self.args('off', '2'))
        self.assertEqual((off['thread_id'], off['status'], off['changed']), (SID, 'cancelled', True))
        self.assertEqual(autoresume.on_off(self.args('off', SID[:8] + '-00d8'))['changed'], False)
        on = autoresume.on_off(self.args('on', SID))
        self.assertEqual((on['status'], on['changed']), ('scheduled', True))
        self.assertIn('resumes at', autoresume.on_off(self.args('on', '2', json_out=False)))
        with self.assertRaises(autoresume.ResumeError):
            autoresume.on_off(self.args('on', '9'))
        self.assertIn('session', autoresume.table(autoresume.entries(self.conn, T0)))

    def test_a_turn_that_went_on_cannot_be_switched_back_on(self):
        autoresume.on_off(self.args('off', SID))
        with (self.sessions / f'rollout-{SID}.jsonl').open('a') as stream:
            stream.write(json.dumps(done(T0 + 300)) + '\n')  # the chat went on by itself
        autoresume.scan(self.conn, self.cfg, T0 + 310)
        result = autoresume.on_off(self.args('on', SID))
        self.assertEqual((result['status'], result['changed']), ('done', False))
        self.assertIn('nothing to switch', autoresume.switch_text(result))

    def test_the_block_notice_has_both_buttons_when_the_bridge_takes_them(self):
        texts = self.conn.execute("SELECT thread_id, buttons FROM notices WHERE text LIKE '%Ripresa automatica%'").fetchall()
        self.assertEqual(json.loads(texts[0]['buttons']), autoresume.toggle_buttons(texts[0]['thread_id']))
        cfg = {'telegram_config': '/cfg.json', 'bridge_dir': '/nowhere'}
        usage = subprocess.CompletedProcess([], 2, '', 'send [--file F] [--button LABEL=COMMAND]')
        with patch('autoresume.bridge_executable', return_value='/bin/telegram-bridge'), \
                patch('autoresume.subprocess.run', side_effect=[usage, None, None]) as run:
            autoresume.flush_notices(self.conn, cfg)
        first = run.call_args_list[1].args[0]
        self.assertIn('--button', first)
        self.assertIn(f'⏸ Disattiva=/autoresume off {texts[0]["thread_id"]}', first)
        self.assertIn(f'▶️ Riattiva=/autoresume on {texts[0]["thread_id"]}', first)
        # An older bridge without --button: the same notice, as plain text.
        with self.conn:
            self.conn.execute('UPDATE notices SET sent=0')
        old = subprocess.CompletedProcess([], 2, '', 'send [--file F]')
        with patch('autoresume.bridge_executable', return_value='/bin/telegram-bridge'), \
                patch('autoresume.subprocess.run', side_effect=[old, None, None]) as run:
            autoresume.flush_notices(self.conn, {'telegram_config': '/cfg.json', 'bridge_dir': '/nowhere'})  # asked again
        self.assertNotIn('--button', run.call_args_list[1].args[0])


if __name__ == '__main__':
    unittest.main()
