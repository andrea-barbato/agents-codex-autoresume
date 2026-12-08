import base64
import hashlib
import json
from pathlib import Path
import socket
import struct
import tempfile
import threading
import time
import unittest

from appserver import AppServer, AppServerError, MAX_MESSAGE

GUID = b'258EAFA5-E914-47DA-95CA-C5AB0DC85B11'


def read_frame(conn):
    first, second = conn.recv(2, socket.MSG_WAITALL)
    size = second & 0x7F
    if size == 126:
        size = struct.unpack('!H', conn.recv(2, socket.MSG_WAITALL))[0]
    elif size == 127:
        size = struct.unpack('!Q', conn.recv(8, socket.MSG_WAITALL))[0]
    assert second & 0x80, 'client frames must be masked'
    mask = conn.recv(4, socket.MSG_WAITALL)
    data = conn.recv(size, socket.MSG_WAITALL) if size else b''
    return first & 0x0F, bytes(b ^ mask[i % 4] for i, b in enumerate(data))


def send_frame(conn, text, fragments=1):
    data = text.encode()
    step = max(1, len(data) // fragments)
    chunks = [data[i:i + step] for i in range(0, len(data), step)]
    for index, chunk in enumerate(chunks):
        opcode = 0x1 if index == 0 else 0x0
        fin = 0x80 if index == len(chunks) - 1 else 0
        size = len(chunk)
        header = struct.pack('!BB', fin | opcode, size) if size < 126 else struct.pack('!BBH', fin | opcode, 126, size)
        conn.sendall(header + chunk)


class FakeDaemon(threading.Thread):
    """One-connection WebSocket JSON-RPC server, like the Codex app-server control socket."""
    def __init__(self, path):
        super().__init__(daemon=True)
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(path)
        self.server.listen(1)
        self.received = []

    def run(self):
        conn, _ = self.server.accept()
        with conn, self.server:
            self.serve(conn)

    def serve(self, conn):
        request = b''
        while b'\r\n\r\n' not in request:
            request += conn.recv(1024)
        key = next(line.split(b':', 1)[1].strip() for line in request.split(b'\r\n') if line.lower().startswith(b'sec-websocket-key'))
        accept = base64.b64encode(hashlib.sha1(key + GUID).digest())
        conn.sendall(b'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                     b'Sec-WebSocket-Accept: ' + accept + b'\r\n\r\n')
        conn.sendall(b'\x89\x02hi')  # a ping: the client must answer with a pong
        while True:
            try:
                opcode, payload = read_frame(conn)
            except (ValueError, OSError):
                return
            if opcode == 0x8:
                return
            if opcode == 0xA:
                self.received.append(('pong', payload))
                continue
            message = json.loads(payload)
            self.received.append(message)
            if message.get('method') == 'initialize':
                send_frame(conn, json.dumps({'id': message['id'], 'result': {'userAgent': 'fake'}}))
            elif message.get('method') == 'thread/queue/list':
                # an approval request first (must be left to the user), then a fragmented answer
                send_frame(conn, json.dumps({'id': 'srv-1', 'method': 'item/commandExecution/requestApproval', 'params': {}}))
                send_frame(conn, json.dumps({'id': message['id'], 'result': {'data': ['x' * 300]}}), fragments=3)
            elif message.get('method') == 'thread/queue/start':
                send_frame(conn, json.dumps({'id': message['id'], 'error': {'code': -1, 'message': 'private prompt or token'}}))
                send_frame(conn, json.dumps({'method': 'turn/started', 'params': {'threadId': 't', 'turn': {'id': 'u'}}}))


class AppServerTests(unittest.TestCase):
    def test_websocket_jsonrpc_round_trip(self):
        with tempfile.TemporaryDirectory() as temp:
            path = str(Path(temp) / 'control.sock')
            daemon = FakeDaemon(path)
            daemon.start()
            with AppServer(path, timeout=5) as server:
                self.assertEqual(server.request('thread/queue/list', {'threadId': 't'}), {'data': ['x' * 300]})
                with self.assertRaises(AppServerError) as caught:
                    server.request('thread/queue/start', {'threadId': 't'})
                self.assertEqual(str(caught.exception), 'thread/queue/start: RPC error (code=-1)')
                self.assertEqual(server.wait_event('turn/started', 't', 2), {'id': 'u'})
            daemon.join(5)
            methods = [m.get('method') if isinstance(m, dict) else m[0] for m in daemon.received]
            self.assertEqual([m for m in methods if m != 'pong'][:2], ['initialize', 'initialized'])
            self.assertIn('pong', methods)
            # This helper must not decide approvals, including those another client is displaying.
            replies = [m for m in daemon.received if isinstance(m, dict) and m.get('id') == 'srv-1']
            self.assertEqual(replies, [])

    def test_partial_frame_survives_a_wait_deadline(self):
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        server = AppServer.__new__(AppServer)
        server.sock, server.buffer, server.events = left, b'', []
        server.fragment = bytearray()
        server.fragmented = False
        payload = json.dumps({'method': 'turn/started', 'params': {'threadId': 't', 'turn': {'id': 'u'}}}).encode()
        right.sendall(bytes((0x81, len(payload))) + payload[:5])
        self.assertIsNone(server.wait_event('turn/started', 't', 0.02))
        right.sendall(payload[5:])
        self.assertEqual(server.wait_event('turn/started', 't', 0.2), {'id': 'u'})

    def test_fragmented_message_survives_a_wait_deadline(self):
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        server = AppServer.__new__(AppServer)
        server.sock, server.buffer, server.events = left, b'', []
        server.fragment = bytearray()
        server.fragmented = False
        payload = json.dumps({'method': 'turn/started', 'params': {'threadId': 't', 'turn': {'id': 'u'}}}).encode()
        right.sendall(bytes((0x01, 10)) + payload[:10])
        self.assertIsNone(server.wait_event('turn/started', 't', 0.02))
        right.sendall(bytes((0x80, len(payload) - 10)) + payload[10:])
        self.assertEqual(server.wait_event('turn/started', 't', 0.2), {'id': 'u'})

    def test_completed_notification_is_preserved_while_waiting_for_start(self):
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        server = AppServer.__new__(AppServer)
        server.sock, server.buffer, server.events = left, b'', []
        server.fragment = bytearray()
        server.fragmented = False
        send_frame(right, json.dumps({'method': 'turn/completed', 'params': {
            'threadId': 't', 'turn': {'id': 'u', 'status': 'completed'}}}))
        self.assertIsNone(server.wait_event('turn/started', 'other', 0.02))
        self.assertEqual(server.wait_turn('t', 'u', 0.02), 'completed')

    def test_missing_socket_is_a_clean_error(self):
        with self.assertRaises(AppServerError):
            AppServer('/nonexistent/codex.sock', timeout=1)

    def test_oversized_frame_is_rejected_before_waiting_for_its_body(self):
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        server = AppServer.__new__(AppServer)
        server.sock, server.buffer, server.events = left, b'', []
        server.fragment = bytearray()
        server.fragmented = False
        right.sendall(struct.pack('!BBQ', 0x81, 127, MAX_MESSAGE + 1))
        with self.assertRaisesRegex(AppServerError, 'frame size'):
            server.wait_event('turn/started', 't', 0.2)


if __name__ == '__main__':
    unittest.main()
