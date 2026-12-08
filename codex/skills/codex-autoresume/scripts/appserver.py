"""Minimal client for the local Codex app-server daemon (JSON-RPC over WebSocket on its Unix socket).

Used to start a queued message even when no Codex client (TUI, VS Code) is attached to the thread:
`codex queue` only stores the message, and an attached client is what normally starts it.
Standard library only, so it runs unchanged on Linux and macOS.
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import socket
import struct
import time

DEFAULT_SOCKET = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex') / 'app-server-control/app-server-control.sock'
MAX_MESSAGE = 8 * 1024 * 1024
MAX_HEADER = 16 * 1024
WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'


class AppServerError(Exception):
    pass


class AppServer:
    def __init__(self, sock_path=DEFAULT_SOCKET, name='codex-autoresume', timeout=60):
        self.timeout = timeout
        self.next_id = 0
        self.buffer = b''
        self.events = []  # notifications that arrived while waiting for a response
        self.fragment = bytearray()
        self.fragmented = False
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self.sock.settimeout(timeout)
            self.sock.connect(str(sock_path))
            self._handshake()
            self.request('initialize', {'clientInfo': {'name': name, 'version': '1'},
                                        'capabilities': {'experimentalApi': True}})
            self._send({'method': 'initialized'})
        except (OSError, AppServerError) as error:
            self.sock.close()
            raise AppServerError(f'app-server not reachable: {error}') from error

    # --- WebSocket framing (RFC 6455, client side) ---
    def _handshake(self):
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f'GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                           f'Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n').encode())
        deadline = time.monotonic() + self.timeout
        while b'\r\n\r\n' not in self.buffer:
            if len(self.buffer) > MAX_HEADER:
                raise AppServerError('websocket upgrade header too large')
            self._fill(deadline)
        head, self.buffer = self.buffer.split(b'\r\n\r\n', 1)
        if len(head) > MAX_HEADER or b' 101 ' not in head.split(b'\r\n', 1)[0]:
            raise AppServerError('websocket upgrade refused')
        headers = dict(line.lower().split(b':', 1) for line in head.split(b'\r\n')[1:] if b':' in line)
        expected = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest())
        # Header names are case insensitive; the accept value is not.
        accept = next((line.split(b':', 1)[1].strip() for line in head.split(b'\r\n')[1:]
                       if line.lower().startswith(b'sec-websocket-accept:')), b'')
        if (accept != expected or headers.get(b'upgrade', b'').strip() != b'websocket'
                or b'upgrade' not in headers.get(b'connection', b'').replace(b' ', b'').split(b',')):
            raise AppServerError('invalid websocket upgrade')

    def _fill(self, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise socket.timeout()
        self.sock.settimeout(remaining)
        chunk = self.sock.recv(65536)
        if not chunk:
            raise AppServerError('app-server connection closed')
        self.buffer += chunk

    def _ensure(self, size, deadline):
        while len(self.buffer) < size:
            self._fill(deadline)

    def _frame(self, opcode, payload):
        mask = os.urandom(4)
        size = len(payload)
        if size < 126:
            header = struct.pack('!BB', 0x80 | opcode, 0x80 | size)
        elif size < 1 << 16:
            header = struct.pack('!BBH', 0x80 | opcode, 0xFE, size)
        else:
            header = struct.pack('!BBQ', 0x80 | opcode, 0xFF, size)
        self.sock.sendall(header + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def _read_frame(self, deadline):
        # Do not consume a partial frame. A wait can time out between any two socket reads.
        self._ensure(2, deadline)
        first, second = self.buffer[:2]
        opcode, size = first & 0x0F, second & 0x7F
        if first & 0x70 or second & 0x80:
            raise AppServerError('invalid websocket flags')
        offset = 2
        if size in (126, 127):
            width = 2 if size == 126 else 8
            self._ensure(offset + width, deadline)
            size = int.from_bytes(self.buffer[offset:offset + width], 'big')
            offset += width
        if size > MAX_MESSAGE or (opcode >= 8 and (size > 125 or not first & 0x80)):
            raise AppServerError('invalid websocket frame size')
        if opcode < 8 and len(self.fragment) + size > MAX_MESSAGE:
            raise AppServerError('websocket message too large')
        self._ensure(offset + size, deadline)
        payload = self.buffer[offset:offset + size]
        self.buffer = self.buffer[offset + size:]
        return bool(first & 0x80), opcode, payload

    def _recv_message(self, deadline):
        while True:
            if time.monotonic() >= deadline:
                raise socket.timeout()
            final, opcode, payload = self._read_frame(deadline)
            if opcode == 0x8:
                raise AppServerError('app-server connection closed')
            if opcode == 0x9:
                self._frame(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            if opcode not in (0, 1) or (opcode == 0) != self.fragmented:
                raise AppServerError('invalid websocket continuation')
            self.fragment.extend(payload)
            self.fragmented = not final
            if final:
                data = bytes(self.fragment)
                self.fragment.clear()
                return data.decode()

    # --- JSON-RPC ---
    def _send(self, message):
        try:
            self._frame(0x1, json.dumps(message).encode())
        except OSError as error:
            raise AppServerError('app-server connection closed') from error

    def _next(self, deadline):
        try:
            message = json.loads(self._recv_message(deadline))
        except socket.timeout:
            return {}
        except OSError as error:
            raise AppServerError('app-server connection closed') from error
        except ValueError:
            raise AppServerError('invalid app-server JSON') from None
        if not isinstance(message, dict):
            raise AppServerError('invalid app-server message')
        # Never answer server requests: approving OR declining belongs to the user's client.
        # In particular, attaching while a turn is active must not cancel its pending approval.
        return message

    def _remember(self, message):
        if message.get('method') in ('turn/started', 'turn/completed') and 'id' not in message:
            if len(self.events) >= 1024:
                raise AppServerError('too many pending turn notifications')
            self.events.append(message)

    def request(self, method, params=None):
        self.next_id += 1
        ident = self.next_id
        self._send({'method': method, 'id': ident, 'params': params or {}})
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            message = self._next(deadline)
            if message.get('id') == ident and 'method' not in message:
                if 'error' in message:
                    # RPC error text can echo prompts and local secrets. Only report a numeric code.
                    code = (message['error'] or {}).get('code')
                    raise AppServerError(f'{method}: RPC error (code={code if isinstance(code, int) else "unknown"})')
                return message.get('result') or {}
            self._remember(message)
        raise AppServerError(f'{method}: timeout')

    def wait_event(self, method, thread_id, timeout, turn_id=None):
        """The first `method` notification for this thread (and turn, if given), or None on timeout."""
        def matches(message):
            params = message.get('params') or {}
            turn = params.get('turn') or {}
            return (message.get('method') == method and params.get('threadId') == thread_id
                    and turn_id in (None, turn.get('id')))

        for message in self.events:
            if matches(message):
                self.events.remove(message)
                return (message.get('params') or {}).get('turn') or {}
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            message = self._next(deadline)
            if matches(message):
                return (message.get('params') or {}).get('turn') or {}
            self._remember(message)
        return None

    def wait_turn(self, thread_id, turn_id, timeout):
        """Block until `turn/completed` for this turn; returns its status (or 'timeout')."""
        turn = self.wait_event('turn/completed', thread_id, timeout, turn_id)
        return 'timeout' if turn is None else turn.get('status') or 'completed'

    def close(self):
        try:
            self._frame(0x8, struct.pack('!H', 1000))
        except OSError:
            pass
        self.sock.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
