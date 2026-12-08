#!/usr/bin/env python3
"""Resume Codex sessions stopped by a usage limit, one minute after the limit resets.

Code only, no model polling: reads new lines of the rollout jsonl files, schedules the
resume from the recorded `rate_limits.resets_at`, then queues the prompt through the local
app-server and starts it, so it runs even when no Codex client is attached to the session.
"""
import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid

from appserver import AppServer, AppServerError, DEFAULT_SOCKET
import userservice

# Claude Code's resume prompt ("Continue from where you left off.") plus its restart caveat.
PROMPT = ('Continue from where you left off: the usage limit has reset. '
          'Do not repeat commands or steps that were already completed. '
          'Re-verify anything time-sensitive (branch state, running processes, prior partial work) before continuing.')
MARGIN = 60          # resume one minute after the reset
REBLOCK_DELAY = 900  # blocked again right after a resume: the reset data was stale, back off
RETRY_DELAY = 300    # the app-server could not start the resume
MAX_ATTEMPTS = 12
LOAD_WAIT = 5        # seconds for a loaded thread to start its queued input by itself
FULL = 95.0          # a window at or above this percentage is the one that blocked
HOME = Path.home()
DAEMON_CODEX = HOME / '.codex/packages/app-server-daemon/current/bin/codex'
DEFAULT_CODEX = DAEMON_CODEX if DAEMON_CODEX.is_file() else Path(shutil.which('codex') or DAEMON_CODEX)
BRIDGE_EXECUTABLE = HOME / '.codex/skills/telegram-bridge/bin/telegram-bridge'  # agent-telegram-bridge (Go)


class ResumeError(Exception):
    pass


def database(path):
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.executescript('''
        CREATE TABLE IF NOT EXISTS files (
            path TEXT PRIMARY KEY, offset INTEGER NOT NULL, thread_id TEXT, cwd TEXT,
            skip INTEGER NOT NULL DEFAULT 0, limits TEXT);
        CREATE TABLE IF NOT EXISTS blocks (
            thread_id TEXT PRIMARY KEY, cwd TEXT NOT NULL, blocked_at REAL NOT NULL,
            resume_at REAL NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            resumed_at REAL, reason TEXT, notified INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS notices (
            id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT, text TEXT NOT NULL,
            sent INTEGER NOT NULL DEFAULT 0);
    ''')
    if 'buttons' not in [column['name'] for column in conn.execute('PRAGMA table_info(notices)')]:
        conn.execute('ALTER TABLE notices ADD COLUMN buttons TEXT')  # JSON [[label, bridge command], ...]
    return conn


def epoch(timestamp):
    return dt.datetime.fromisoformat(timestamp.replace('Z', '+00:00')).timestamp()


def clock(value, now):
    moment = dt.datetime.fromtimestamp(value)
    same_day = moment.date() == dt.datetime.fromtimestamp(now).date()
    return moment.strftime('%H:%M' if same_day else '%d/%m %H:%M')


def try_again_at(message, blocked_at):
    """Fallback without rate_limits: 'try again at [Oct 4th, 2026 ]7:53 PM', in local time."""
    match = re.search(r'try again at (?:([A-Z][a-z]{2}) (\d{1,2})(?:st|nd|rd|th), (\d{4}) )?(\d{1,2}):(\d{2}) ([AP]M)',
                      message or '')
    if not match:
        return None
    month, day, year, hour, minute, half = match.groups()
    clock_time = dt.time(int(hour) % 12 + (12 if half == 'PM' else 0), int(minute))
    if year:
        date = dt.datetime.strptime(f'{month} {day} {year}', '%b %d %Y').date()
        return dt.datetime.combine(date, clock_time).timestamp()
    moment = dt.datetime.combine(dt.datetime.fromtimestamp(blocked_at).date(), clock_time)
    if moment.timestamp() <= blocked_at:
        moment += dt.timedelta(days=1)
    return moment.timestamp()


def reset_time(blocked_at, message, *samples):
    """Latest reset among the full windows; limits are account-wide, so any session's sample helps."""
    for sample in samples:
        if not sample:
            continue
        full = [w['resets_at'] for w in json.loads(sample)['windows']
                if w['resets_at'] > blocked_at and (w.get('used_percent') or 0) >= FULL]
        if full:
            return max(full), 'rate_limits'
    parsed = try_again_at(message, blocked_at)
    if parsed:
        return parsed, 'message'
    return blocked_at + 3600, 'unknown'


def meta(conn, key):
    row = conn.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
    return row['value'] if row else None


def notice(conn, thread_id, text, buttons=None):
    conn.execute('INSERT INTO notices (thread_id, text, buttons) VALUES (?, ?, ?)',
                 (thread_id, text, json.dumps(buttons) if buttons else None))


def toggle_buttons(thread_id):
    """Both, always: a tap by mistake is undone with the other one (the bridge runs `on`/`off`, no model)."""
    return [['⏸ Disattiva', f'/autoresume off {thread_id}'], ['▶️ Riattiva', f'/autoresume on {thread_id}']]


def on_block(conn, row, ts, message, now):
    thread_id, cwd = row['thread_id'], row['cwd']
    block = conn.execute('SELECT * FROM blocks WHERE thread_id=?', (thread_id,)).fetchone()
    reset, source = reset_time(ts, message, row['limits'], meta(conn, 'limits'))
    if block and block['status'] == 'scheduled':
        # More failed turns while waiting (e.g. messages queued by the Telegram bridge).
        conn.execute('UPDATE blocks SET resume_at=? WHERE thread_id=?',
                     (max(reset + MARGIN, block['resume_at']), thread_id))
        return
    reblocked = bool(block) and block['status'] == 'resumed' and ts >= (block['resumed_at'] or 0)
    attempts = block['attempts'] + 1 if reblocked else 0
    floor = now + (REBLOCK_DELAY if reblocked else MARGIN)
    status = 'failed' if attempts >= MAX_ATTEMPTS else 'scheduled'
    conn.execute('''INSERT OR REPLACE INTO blocks
        (thread_id, cwd, blocked_at, resume_at, status, attempts, resumed_at, reason, notified)
        VALUES (?, ?, ?, ?, ?, ?, NULL, ?, 0)''',
        (thread_id, cwd, ts, max(reset + MARGIN, floor), status, attempts, f'{source}: {message}'[:300]))
    if status == 'failed':
        notice(conn, thread_id, f'Codex {Path(cwd).name}: ancora bloccata dopo {attempts} riprese, smetto di riprovare.')


def handle(conn, cfg, path, event, now):
    kind, payload = event.get('type'), event.get('payload') or {}
    if kind == 'session_meta':
        source = payload.get('source')
        conn.execute('UPDATE files SET thread_id=?, cwd=?, skip=? WHERE path=?',
                     (str(uuid.UUID(payload['id'])), payload.get('cwd'),
                      int(isinstance(source, dict) and 'subagent' in source), path))
        return
    if kind != 'event_msg':
        return
    ts = epoch(event['timestamp'])
    if payload.get('type') == 'token_count':
        limits = payload.get('rate_limits') or {}
        windows = [w for w in (limits.get('primary'), limits.get('secondary'))
                   if isinstance(w, dict) and isinstance(w.get('resets_at'), (int, float))]
        if windows:
            sample = json.dumps({'ts': ts, 'windows': windows})
            conn.execute('UPDATE files SET limits=? WHERE path=?', (sample, path))
            latest = meta(conn, 'limits')
            if not latest or json.loads(latest)['ts'] <= ts:
                conn.execute('INSERT OR REPLACE INTO meta VALUES (?, ?)', ('limits', sample))
    elif payload.get('type') == 'task_complete':
        row = conn.execute('SELECT * FROM files WHERE path=?', (path,)).fetchone()
        if not row['thread_id'] or row['skip'] or not row['cwd']:
            return  # subagents continue with their parent session
        error = payload.get('error')
        if isinstance(error, dict) and error.get('codex_error_info') == 'usage_limit_exceeded':
            if ts >= cfg['since']:
                on_block(conn, row, ts, str(error.get('message') or ''), now)
        elif not error:
            # A turn that succeeded ends the block, also a switched-off one: `on` must not resume it later.
            conn.execute("UPDATE blocks SET status='done' WHERE thread_id=? AND status IN ('scheduled', 'resumed', 'cancelled') "
                         'AND blocked_at<?', (row['thread_id'], ts))


def scan(conn, cfg, now):
    for path in sorted(Path(cfg['sessions_dir']).glob('**/rollout-*.jsonl')):
        key = str(path)
        try:
            stat = path.stat()
        except OSError:
            continue
        row = conn.execute('SELECT * FROM files WHERE path=?', (key,)).fetchone()
        if row is None:
            # Sessions untouched since the cutoff start at their end: only later blocks count.
            with conn:
                conn.execute('INSERT INTO files (path, offset) VALUES (?, ?)',
                             (key, 0 if stat.st_mtime >= cfg['since'] else stat.st_size))
            row = conn.execute('SELECT * FROM files WHERE path=?', (key,)).fetchone()
        offset = row['offset'] if row['offset'] <= stat.st_size else 0
        if offset == stat.st_size:
            continue
        with path.open('rb') as stream:
            first = stream.readline() if row['thread_id'] is None and offset > 0 else b''
            stream.seek(offset)
            data = stream.read(stat.st_size - offset)
        end = data.rfind(b'\n') + 1  # a partial last line is read again next time
        with conn:
            for line in ([first] if first else []) + data[:end].splitlines():
                try:
                    handle(conn, cfg, key, json.loads(line), now)
                except (ValueError, KeyError, TypeError, AttributeError):
                    continue
            conn.execute('UPDATE files SET offset=? WHERE path=?', (offset + end, key))
    with conn:
        for block in conn.execute("SELECT * FROM blocks WHERE status='scheduled' AND notified=0").fetchall():
            notice(conn, block['thread_id'], f'Codex {Path(block["cwd"]).name} bloccata dal limite d\'uso. '
                   f'Ripresa automatica alle {clock(block["resume_at"], now)}.', toggle_buttons(block['thread_id']))
            conn.execute('UPDATE blocks SET notified=1 WHERE thread_id=?', (block['thread_id'],))


def queued_items(server, thread_id):
    """Read every queue page: a leftover resume may be behind many Telegram messages."""
    params = {'threadId': thread_id}
    items, seen = [], set()
    while True:
        response = server.request('thread/queue/list', params)
        items.extend(response.get('data') or [])
        cursor = response.get('nextCursor')
        if not cursor:
            return items
        if cursor in seen:
            raise AppServerError('thread/queue/list: repeated cursor')
        seen.add(cursor)
        params = {**params, 'cursor': cursor}


@contextlib.contextmanager
def resume_lock(cfg, thread_id):
    """Serialize the scheduler and `now` for one thread, including the DB status change."""
    state = Path(cfg['state_dir'])
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    state.chmod(0o700)
    with (state / f'resume-{uuid.UUID(thread_id)}.lock').open('a') as stream:
        os.fchmod(stream.fileno(), 0o600)
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ResumeError('Another resume operation is already running for this thread') from None
        yield


def start_resume(cfg, thread_id):
    """Queue PROMPT and make sure it runs; returns 'started', 'busy' or 'closed'.

    The app-server shuts a thread down a minute after its last client (TUI, VS Code) leaves, and
    only a loaded thread drains its queue. A closed thread is reloaded (thread/resume) only with
    `resume_closed`; otherwise it is left alone, without queuing anything for later.
    """
    try:
        server = AppServer(cfg['socket'])
    except AppServerError:
        subprocess.run([cfg['codex'], 'app-server', 'daemon', 'start'], stdin=subprocess.DEVNULL,
                       capture_output=True, timeout=60)
        server = AppServer(cfg['socket'])
    with server:
        loaded = server.request('thread/loaded/list').get('data') or []
        if thread_id not in loaded and not cfg.get('resume_closed'):
            return 'closed'
        thread = server.request('thread/resume', {'threadId': thread_id, 'excludeTurns': True}).get('thread') or {}
        if (thread.get('status') or {}).get('type') == 'active':
            return 'busy'  # a turn is already running there: its outcome decides the block
        if server.wait_event('turn/started', thread_id, LOAD_WAIT) is not None:
            return 'started'  # once loaded, the thread drained what was already queued (an earlier prompt included)

        def pending():
            return queued_items(server, thread_id)

        # Resume existing work in FIFO order; do not jump over Telegram messages with a new prompt.
        queued = pending()
        item = queued[0] if queued else None
        added = item is None
        if item is None:
            item = server.request('thread/queue/add', {
                'threadId': thread_id, 'clientUserMessageId': str(uuid.uuid4()),
                'input': [{'type': 'text', 'text': PROMPT, 'text_elements': []}]})['queuedSubmission']

        def started_outcome():
            if added and any(q['id'] == item['id'] for q in pending()):
                # A user started another turn while we queued ours. Remove only our unused prompt.
                server.request('thread/queue/delete', {'threadId': thread_id, 'queuedSubmissionId': item['id']})
                return 'busy'
            return 'started'

        if server.wait_event('turn/started', thread_id, LOAD_WAIT) is not None:
            return started_outcome()  # the loaded, idle thread may have started it by itself
        try:
            result = server.request('thread/queue/start', {'threadId': thread_id, 'queuedSubmissionId': item['id']})
        except AppServerError:
            # A disappeared item could have been deleted, not started. Require positive evidence.
            if server.wait_event('turn/started', thread_id, LOAD_WAIT) is not None:
                return started_outcome()
            raise
        if not (result.get('turn') or {}).get('id'):
            raise AppServerError('thread/queue/start: missing turn confirmation')
        return 'started'


def resume_due(conn, cfg, now):
    due = conn.execute("SELECT * FROM blocks WHERE status='scheduled' AND resume_at<=? ORDER BY resume_at", (now,))
    for block in due.fetchall():
        try:
            with resume_lock(cfg, block['thread_id']):
                # `now` or `cancel` may have changed this row since the due list was read.
                current = conn.execute("SELECT * FROM blocks WHERE thread_id=? AND status='scheduled' AND resume_at<=?",
                                       (block['thread_id'], now)).fetchone()
                if current:
                    resume_block(conn, cfg, now, current)
        except ResumeError:
            continue  # another process owns it; reconsider the DB on the next scan


def resume_block(conn, cfg, now, block):
    label = Path(block['cwd']).name
    try:
        outcome = start_resume(cfg, block['thread_id'])
    except (AppServerError, OSError, KeyError, subprocess.TimeoutExpired) as error:
        outcome = f'failed ({type(error).__name__})'
    ok = outcome in ('started', 'busy')
    with conn:
        if outcome == 'closed':
            conn.execute("UPDATE blocks SET status='closed' WHERE thread_id=?", (block['thread_id'],))
            notice(conn, block['thread_id'], f'Codex {label}: limite ripristinato, ma la chat è chiusa: non la riprendo. '
                   'Riaprila per continuare.')
        elif ok:
            conn.execute("UPDATE blocks SET status='resumed', resumed_at=? WHERE thread_id=?", (now, block['thread_id']))
            notice(conn, block['thread_id'], f'Codex {label}: limite ripristinato, sessione ripresa.' if outcome == 'started'
                   else f'Codex {label}: limite ripristinato, la sessione era già al lavoro.')
        elif block['attempts'] + 1 >= MAX_ATTEMPTS:
            conn.execute("UPDATE blocks SET status='failed' WHERE thread_id=?", (block['thread_id'],))
            notice(conn, block['thread_id'], f'Codex {label}: non riesco a far ripartire la sessione, ripresa annullata.')
        else:
            conn.execute('UPDATE blocks SET attempts=attempts+1, resume_at=? WHERE thread_id=?',
                         (now + RETRY_DELAY, block['thread_id']))
    print(f'resume {block["thread_id"]}: {outcome}', flush=True)


def bridge_executable(cfg):
    """The agent-telegram-bridge executable (Go version), looked up at every flush: installing the bridge later is enough."""
    for path in (cfg.get('bridge_bin'), BRIDGE_EXECUTABLE, shutil.which('telegram-bridge')):
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return str(path)
    return None


def bridge_buttons(cfg, executable):
    """Whether this bridge's `send` takes --button (0.5.21 and later); asked once per process."""
    if cfg.get('_buttons') is None:
        try:
            usage = subprocess.run([executable, 'send'], capture_output=True, text=True, timeout=30)
            cfg['_buttons'] = '--button' in usage.stdout + usage.stderr
        except (OSError, subprocess.SubprocessError):
            return False
    return cfg['_buttons']


def flush_notices(conn, cfg):
    pending = conn.execute('SELECT * FROM notices WHERE sent=0 ORDER BY id').fetchall()
    if not pending:
        return
    if not cfg.get('telegram_config'):
        with conn:
            conn.execute('UPDATE notices SET sent=1 WHERE sent=0')
        return
    executable = bridge_executable(cfg)
    if executable:
        for row in pending:
            command = [executable, 'send', '--config', cfg['telegram_config'], '--thread', row['thread_id'] or '',
                       '--delivery-id', f'autoresume-{row["id"]}']
            if row['buttons'] and bridge_buttons(cfg, executable):
                for label, action in json.loads(row['buttons']):
                    command += ['--button', f'{label}={action}']
            try:
                subprocess.run(command, input=row['text'], text=True, capture_output=True, timeout=120, check=True)
            except (OSError, subprocess.SubprocessError):
                print('notice delivery deferred', flush=True)
                return
            with conn:
                conn.execute('UPDATE notices SET sent=1 WHERE id=?', (row['id'],))
        return
    if cfg['bridge_dir'] not in sys.path:
        sys.path.insert(0, cfg['bridge_dir'])
    try:
        import bridge  # the Python version's scripts (optional): same bot, same pinned account
    except ImportError:
        print('notice delivery deferred: telegram bridge not installed', flush=True)
        return
    try:
        config, api = bridge.load_config(cfg['telegram_config'])
        for row in pending:
            bridge.send_text(config, api, row['text'], f'autoresume-{row["id"]}', row['thread_id'])
            with conn:
                conn.execute('UPDATE notices SET sent=1 WHERE id=?', (row['id'],))
    except (bridge.BridgeError, OSError, ValueError):
        print('notice delivery deferred', flush=True)


def settings(args):
    return {'since': dt.datetime.combine(dt.date.fromisoformat(args.since), dt.time()).timestamp(),
            'sessions_dir': args.sessions_dir, 'codex': args.codex, 'state_dir': args.state_dir,
            'telegram_config': args.telegram_config, 'bridge_dir': args.bridge_dir,
            'bridge_bin': getattr(args, 'bridge_bin', None),
            'socket': getattr(args, 'socket', None) or str(DEFAULT_SOCKET),
            'resume_closed': getattr(args, 'resume_closed', False)}


def run(args):
    import fcntl
    cfg = settings(args)
    state = Path(args.state_dir)
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(state / 'run.lock', 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ResumeError('autoresume is already running') from None
        with contextlib.closing(database(state / 'state.sqlite3')) as conn:
            print('autoresume started; reading rollouts in code (no model requests)', flush=True)
            while True:
                now = time.time()
                scan(conn, cfg, now)
                resume_due(conn, cfg, now)
                flush_notices(conn, cfg)
                if args.once:
                    return
                time.sleep(args.poll)


def describe(rows, now):
    return [{'thread_id': r['thread_id'], 'project': Path(r['cwd']).name, 'status': r['status'],
             'resume_at': clock(r['resume_at'], now), 'attempts': r['attempts'], 'reason': (r['reason'] or '')[:90]}
            for r in rows]


def plan(args):
    """Dry run on a throwaway database: what would be scheduled now. Sends nothing."""
    with contextlib.closing(database(':memory:')) as conn:
        now = time.time()
        scan(conn, settings(args), now)
        return describe(conn.execute("SELECT * FROM blocks WHERE status='scheduled' ORDER BY resume_at"), now)


def show(args):
    with contextlib.closing(database(Path(args.state_dir) / 'state.sqlite3')) as conn:
        return describe(conn.execute('SELECT * FROM blocks ORDER BY blocked_at DESC LIMIT 20'), time.time())


def resolve_block(conn, selector):
    selector = selector.strip().lower()
    if not re.fullmatch(r'[0-9a-f][0-9a-f-]{7,35}', selector):
        raise ResumeError('Use a full session UUID or a unique prefix of at least 8 characters')
    rows = conn.execute('SELECT thread_id FROM blocks WHERE thread_id LIKE ?', (selector + '%',)).fetchall()
    if len(rows) > 1:
        raise ResumeError('Ambiguous session prefix; use the full UUID')
    return rows[0]['thread_id'] if rows else str(uuid.UUID(selector))


# list, on, off: `codex-autoresume --list` and the bridge's /autoresume. A switched-off resume
# ('cancelled') goes back on with its time; one already past runs at the next scan.
STATES = {'scheduled': 'on', 'cancelled': 'off', 'resumed': 'resumed', 'done': 'done (the chat went on)',
          'closed': 'chat closed', 'failed': 'gave up'}
SWITCH = {'off': ('scheduled', 'cancelled'), 'on': ('cancelled', 'scheduled')}


def recent_blocks(conn):
    return conn.execute('SELECT * FROM blocks ORDER BY blocked_at DESC LIMIT 20').fetchall()


def entries(conn, now):
    return [{'number': n, 'thread_id': r['thread_id'], 'project': Path(r['cwd']).name, 'status': r['status'],
             'state': STATES.get(r['status'], r['status']), 'resume_at': clock(r['resume_at'], now)}
            for n, r in enumerate(recent_blocks(conn), 1)]


def table(rows):
    if not rows:
        return 'No auto-resume yet: a Codex chat stopped by a usage limit shows up here.'
    lines = [f'{"#":>2}  {"project":<24} {"state":<24} {"resume at":<11} session']
    for r in rows:
        lines.append(f'{r["number"]:>2}  {r["project"][:24]:<24} {r["state"]:<24} {r["resume_at"]:<11} {r["thread_id"][:8]}')
    return '\n'.join(lines)


def select_block(conn, selector):
    """A number of the list (1 = the latest block) or a session UUID / unique prefix."""
    selector = selector.strip()
    if re.fullmatch(r'\d{1,2}', selector):
        rows = recent_blocks(conn)
        if not 1 <= int(selector) <= len(rows):
            raise ResumeError(f'No auto-resume number {selector}: see codex-autoresume --list')
        return rows[int(selector) - 1]['thread_id']
    return resolve_block(conn, selector)


def switch(conn, state_dir, thread_id, action, now):
    before, after = SWITCH[action]
    with resume_lock({'state_dir': state_dir}, thread_id), conn:
        changed = conn.execute('UPDATE blocks SET status=? WHERE thread_id=? AND status=?',
                               (after, thread_id, before)).rowcount
        row = conn.execute('SELECT * FROM blocks WHERE thread_id=?', (thread_id,)).fetchone()
    if row is None:
        raise ResumeError('No auto-resume for this session')
    return {'thread_id': thread_id, 'project': Path(row['cwd']).name, 'status': row['status'],
            'state': STATES.get(row['status'], row['status']), 'changed': bool(changed),
            'resume_at': clock(row['resume_at'], now)}


def switch_text(result):
    project, state = result['project'], result['state']
    if result['status'] == 'scheduled':
        return f'{project}: on, it resumes at {result["resume_at"]}.' if result['changed'] else \
            f'{project}: already on (resumes at {result["resume_at"]}).'
    if result['status'] == 'cancelled':
        return f'{project}: off.' if result['changed'] else f'{project}: already off.'
    return f'{project}: {state}, nothing to switch.'


def list_command(args):
    with contextlib.closing(database(Path(args.state_dir) / 'state.sqlite3')) as conn:
        if args.json:
            return entries(conn, time.time())
        print(table(entries(conn, time.time())))
        while sys.stdin.isatty() and sys.stdout.isatty():
            rows = entries(conn, time.time())
            try:
                choice = input('\nNumber to switch on/off (Enter to quit): ').strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not choice:
                break
            try:
                thread_id = select_block(conn, choice)
                current = next((r for r in rows if r['thread_id'] == thread_id), None)
                action = 'on' if current and current['status'] == 'cancelled' else 'off'
                print(switch_text(switch(conn, args.state_dir, thread_id, action, time.time())))
            except ResumeError as error:
                print(error)
            print()
            print(table(entries(conn, time.time())))
    return None


def on_off(args):
    with contextlib.closing(database(Path(args.state_dir) / 'state.sqlite3')) as conn:
        result = switch(conn, args.state_dir, select_block(conn, args.thread), args.command, time.time())
    return result if args.json else switch_text(result)


def cancel(args):
    with contextlib.closing(database(Path(args.state_dir) / 'state.sqlite3')) as conn:
        thread_id = resolve_block(conn, args.thread)
        with resume_lock({'state_dir': args.state_dir}, thread_id), conn:
            return {'cancelled': conn.execute("UPDATE blocks SET status='cancelled' WHERE thread_id=? AND status='scheduled'",
                                              (thread_id,)).rowcount}


def resume_now(args):
    """Start the resume right away (e.g. after fixing a failed one), without waiting for the schedule."""
    with contextlib.closing(database(Path(args.state_dir) / 'state.sqlite3')) as conn:
        thread_id = resolve_block(conn, args.thread)
        cfg = {'codex': args.codex, 'socket': args.socket or str(DEFAULT_SOCKET),
               'resume_closed': True, 'state_dir': args.state_dir}
        with resume_lock(cfg, thread_id):
            outcome = start_resume(cfg, thread_id)
            with conn:
                conn.execute("UPDATE blocks SET status='resumed', resumed_at=? WHERE thread_id=?", (time.time(), thread_id))
        return {'thread_id': thread_id, 'outcome': outcome}


def install(args):
    unit = 'codex-autoresume.service'
    command = [sys.executable, str(Path(__file__).resolve()), 'run', '--since', args.since,
               '--state-dir', args.state_dir, '--sessions-dir', args.sessions_dir, '--codex', args.codex,
               '--bridge-dir', args.bridge_dir]
    if args.telegram_config:
        command += ['--telegram-config', args.telegram_config]
    if args.bridge_bin:
        command += ['--bridge-bin', args.bridge_bin]
    if args.socket:
        command += ['--socket', args.socket]
    if args.resume_closed:
        command += ['--resume-closed']
    active = userservice.install(unit, 'Resume Codex sessions after usage-limit resets', command,
                                 'MemoryMax=512M\nCPUQuota=50%\n')
    return {'unit': unit, 'active': active, 'resume_closed': args.resume_closed, 'logs': userservice.logs_hint(unit)}


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    for name in ('run', 'plan', 'install', 'status', 'cancel', 'now', 'list', 'on', 'off'):
        cmd = sub.add_parser(name)
        cmd.add_argument('--state-dir', default=str(HOME / '.local/state/codex-autoresume'))
        if name in ('run', 'plan', 'install'):
            cmd.add_argument('--since', default=dt.date.today().isoformat(), help='Only blocks from this date (YYYY-MM-DD)')
            cmd.add_argument('--sessions-dir', default=str(HOME / '.codex/sessions'))
            cmd.add_argument('--codex', default=str(DEFAULT_CODEX))
            cmd.add_argument('--telegram-config', help='Telegram bridge config.json, for notices')
            cmd.add_argument('--bridge-bin', help='agent-telegram-bridge executable (default: the installed Go version, '
                             'then telegram-bridge on PATH)')
            cmd.add_argument('--bridge-dir', default=str(HOME / '.codex/skills/telegram-bridge/scripts'),
                             help='Python version of the bridge, used when no executable is found')
        if name == 'run':
            cmd.add_argument('--poll', type=float, default=10.0)
            cmd.add_argument('--once', action='store_true')
        if name in ('run', 'install', 'now'):
            cmd.add_argument('--socket', help='Codex app-server control socket (default: $CODEX_HOME/app-server-control/...)')
        if name in ('run', 'install'):
            cmd.add_argument('--resume-closed', action='store_true',
                             help='Also resume sessions no Codex client has open (reloads them in the app-server)')
        if name == 'now':
            cmd.add_argument('--codex', default=str(DEFAULT_CODEX))
        if name in ('cancel', 'now'):
            cmd.add_argument('thread', help='Session UUID or prefix')
        if name in ('on', 'off'):
            cmd.add_argument('thread', help='Number of the list, session UUID or prefix')
        if name in ('list', 'on', 'off'):
            cmd.add_argument('--json', action='store_true', help='Machine-readable output (the Telegram bridge reads it)')
    argv = sys.argv[1:]
    if argv[:1] == ['--list']:
        argv[0] = 'list'
    args = parser.parse_args(argv)
    try:
        if args.command == 'run':
            run(args)
            return 0
        result = {'plan': plan, 'install': install, 'status': show, 'cancel': cancel, 'now': resume_now,
                  'list': list_command, 'on': on_off, 'off': on_off}[args.command](args)
        if isinstance(result, str):
            print(result)
        elif result is not None:
            print(json.dumps(result, ensure_ascii=False, indent=1))
    except (ResumeError, AppServerError, userservice.ServiceError, OSError, ValueError, subprocess.TimeoutExpired) as error:
        print(str(error) if isinstance(error, (ResumeError, AppServerError, userservice.ServiceError)) else type(error).__name__,
              file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
