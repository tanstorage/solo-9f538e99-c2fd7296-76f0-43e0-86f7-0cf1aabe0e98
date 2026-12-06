"""本地 UDP 探测：模拟对端交换机接收探针并回报身份。

ReceiverManager 在 FastAPI 启动时监听多个本地 UDP 端口（模拟不同交换机），
收到探针后回 JSON 应答；send_probe 向指定目标发探针并等待应答。
"""
from __future__ import annotations

import json
import socket
import threading
from typing import Dict, List, Tuple

_BUFSIZE = 65535
_RX_TIMEOUT = 1.5


class ReceiverManager:
    """后台 UDP 监听线程集合，每个端口代表一台（模拟）对端交换机。"""

    def __init__(self, port_label: Dict[int, str]) -> None:
        # port_label: UDP 端口 -> 模拟交换机标识
        self._port_label = dict(port_label)
        self._sockets: List[socket.socket] = []
        self._threads: List[threading.Thread] = []
        self._stop = threading.Event()

    def start(self) -> None:
        for port, label in sorted(self._port_label.items()):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("0.0.0.0", port))
            sock.settimeout(0.2)
            self._sockets.append(sock)
            t = threading.Thread(
                target=self._serve, args=(sock, label), name=f"udp-rx-{port}", daemon=True
            )
            t.start()
            self._threads.append(t)

    def _serve(self, sock: socket.socket, label: str) -> None:
        while not self._stop.is_set():
            try:
                data, addr = sock.recvfrom(_BUFSIZE)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                payload = json.loads(data.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                payload = {"raw": data.hex()}
            reply = {
                "receiver": label,
                "listen_port": sock.getsockname()[1],
                "echo_port": payload.get("port"),
                "peer_system_id_seen": payload.get("peer_system_id"),
                "peer_agg_key_seen": payload.get("peer_agg_key"),
            }
            try:
                sock.sendto(json.dumps(reply).encode("utf-8"), addr)
            except OSError:
                pass

    def stop(self) -> None:
        self._stop.set()
        for sock in self._sockets:
            try:
                sock.close()
            except OSError:
                pass
        for t in self._threads:
            t.join(timeout=1.0)


def send_probe(host: str, port: int, payload: dict) -> Tuple[bool, str]:
    """发送一次 UDP 探针并等待应答。成功返回 (True, 实收端标识)。"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(_RX_TIMEOUT)
            s.sendto(json.dumps(payload).encode("utf-8"), (host, port))
            data, _ = s.recvfrom(_BUFSIZE)
        reply = json.loads(data.decode("utf-8"))
        return True, reply.get("receiver", "unknown")
    except (socket.timeout, OSError, ValueError, UnicodeDecodeError) as exc:
        return False, str(exc)
