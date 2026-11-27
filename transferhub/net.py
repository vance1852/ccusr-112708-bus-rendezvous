"""本地 TCP 接入：车辆、站台和调度台模拟端可跨进程接入同一引擎。

协议为每行一帧 JSON（与 data/frames.jsonl 的信封一致），
服务端按到达顺序喂给 :class:`~transferhub.engine.HubEngine`，
并对 ``ask`` 帧回送该转乘组的追踪视图。仅使用标准库，默认绑回环地址。

服务端::

    python -m transferhub.net --serve --port 9101

客户端::

    from transferhub.net import HubClient
    with HubClient.connect(9101) as client:
        client.send(frame)
        print(client.ask("G2"))
"""
from __future__ import annotations

import argparse
import json
import socket
import socketserver
import threading

from .engine import HubEngine

HOST = "127.0.0.1"


class _EngineHub:
    def __init__(self, profile: dict):
        self.engine = HubEngine(profile)
        self.lock = threading.Lock()

    def handle(self, frame: dict) -> dict | None:
        with self.lock:
            self.engine.ingest(frame)
            if frame.get("type") == "ask":
                tid = frame["args"][0]
                return self.engine.trace_transfer(tid)
            return None


class _Handler(socketserver.StreamRequestHandler):
    def handle(self):
        hub: _EngineHub = self.server.hub  # type: ignore[attr-defined]
        for line in self.rfile:
            line = line.strip()
            if not line:
                continue
            frame = json.loads(line)
            reply = hub.handle(frame)
            if reply is not None:
                self.wfile.write(json.dumps(reply, ensure_ascii=False).encode("utf-8") + b"\n")
                self.wfile.flush()


class ReuseTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def serve(profile: dict, port: int, host: str = HOST) -> ReuseTCPServer:
    server = ReuseTCPServer((host, port), _Handler)
    server.hub = _EngineHub(profile)  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


class HubClient:
    """模拟端客户端：原样发送帧信封，ask 会同步取回追踪视图。"""

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self._buf = b""
        self._arrival = 0

    @classmethod
    def connect(cls, port: int, host: str = HOST) -> "HubClient":
        sock = socket.create_connection((host, port), timeout=5)
        return cls(sock)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def send(self, frame: dict) -> None:
        self.sock.sendall(json.dumps(frame, ensure_ascii=False).encode("utf-8") + b"\n")

    def ask(self, tid: str, *, source: str = "desk", at: int = 0) -> dict:
        self._arrival += 1
        frame = {
            "arrival": self._arrival,
            "received": at,
            "captured": at,
            "source": source,
            "type": "ask",
            "args": [tid],
        }
        self.send(frame)
        return self.read_reply()

    def read_reply(self) -> dict:
        while b"\n" not in self._buf:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("服务端关闭了连接")
            self._buf += chunk
        line, self._buf = self._buf.split(b"\n", 1)
        return json.loads(line)

    def close(self):
        self.sock.close()


def main():  # pragma: no cover - 手工联调入口
    from device_replay import load_profile

    parser = argparse.ArgumentParser(description="转乘引擎本地 TCP 接入服务")
    parser.add_argument("--port", type=int, default=9101)
    parser.add_argument("--host", default=HOST)
    args = parser.parse_args()
    server = serve(load_profile(), args.port, args.host)
    print(f"转乘引擎监听 {args.host}:{args.port}，Ctrl-C 退出")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":  # pragma: no cover
    main()
