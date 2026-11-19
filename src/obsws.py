import base64
import hashlib
import json
import os
import socket
import struct


class OBSError(Exception):
    pass


class NeedPassword(OBSError):
    pass


class BadPassword(OBSError):
    pass


class _Conn:
    def __init__(self, port):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.buf = b""
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall(
            f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Protocol: obswebsocket.json\r\n\r\n".encode()
        )
        while b"\r\n\r\n" not in self.buf:
            self._fill()
        head, _, self.buf = self.buf.partition(b"\r\n\r\n")
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise OBSError("OBS refused the WebSocket connection")

    def _fill(self):
        data = self.sock.recv(65536)
        if not data:
            raise OBSError("OBS closed the connection")
        self.buf += data

    def _take(self, n):
        while len(self.buf) < n:
            self._fill()
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, obj):
        payload = json.dumps(obj).encode()
        n = len(payload)
        head = bytes([0x81, 0x80 | n]) if n < 126 else bytes([0x81, 0x80 | 126]) + struct.pack(">H", n)
        mask = os.urandom(4)
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def recv(self):
        while True:
            b1, b2 = self._take(2)
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._take(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._take(8))[0]
            data = self._take(n)
            op = b1 & 0x0F
            if op == 8:
                code = struct.unpack(">H", data[:2])[0] if len(data) >= 2 else 0
                if code == 4009:
                    raise BadPassword("OBS rejected the WebSocket password")
                raise OBSError(f"OBS closed the connection ({code})")
            if op == 1:
                return json.loads(data)

    def close(self):
        self.sock.close()


def request(port, password, request_type, request_data):
    conn = _Conn(port)
    try:
        hello = conn.recv()
        identify = {"rpcVersion": 1}
        auth = hello.get("d", {}).get("authentication")
        if auth:
            if not password:
                raise NeedPassword("OBS asks for its WebSocket password")
            secret = base64.b64encode(hashlib.sha256((password + auth["salt"]).encode()).digest()).decode()
            identify["authentication"] = base64.b64encode(hashlib.sha256((secret + auth["challenge"]).encode()).digest()).decode()
        conn.send({"op": 1, "d": identify})
        while conn.recv().get("op") != 2:
            pass
        conn.send({"op": 6, "d": {"requestType": request_type, "requestId": "routepick", "requestData": request_data}})
        while True:
            msg = conn.recv()
            if msg.get("op") == 7:
                break
        status = msg["d"]["requestStatus"]
        if not status.get("result"):
            raise OBSError(status.get("comment") or f"OBS error {status.get('code')}")
        return msg["d"].get("responseData")
    finally:
        conn.close()
