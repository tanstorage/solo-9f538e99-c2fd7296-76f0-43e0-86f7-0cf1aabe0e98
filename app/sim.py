"""双端 LACP 协商模拟：每个成员口一条本地 UDP 回环链路，两端各自维护收发拍与状态。

模型要点：
  * 每口有本端（local）与模拟对端（peer）两个端点，各自有系统 ID/聚合键、主被动角色、
    通告周期、有效期、发送暂停开关，以及收发计数、收发拍号与最近收发虚拟时刻；
  * 本端主动：按周期发送；对端被动：只在本端通告到达时应答；双被动：无人发报，保持静默；
  * 主动端学到对端身份后，可当拍补发一份带对端身份的通告（immediate_partner_update），
    也可以等下一条周期通告再带上对端身份；
  * 成员资格：两个方向收到的通告都未过期，且各自认对对方**当前**系统 ID 与聚合键
    （接收方核验通告发送端身份，以及通告 partner 字段是否认对了自己）。

通告走真实的本机 UDP 回环（每端一个临时端口），但发送时刻、接收时刻、拍号全部由
虚拟时钟决定，收发在进程内同步完成，因此结果可复现。
"""
from __future__ import annotations

import json
import math
import socket
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

_BUFSIZE = 65535
_RECV_TIMEOUT = 0.05
_MAX_TICKS = 64          # 每端保留的收发拍号条数上限
_MAX_DRAIN = 16          # 单次同步收包最多读取的报文数
_MAX_DEPTH = 32          # 单拍内应答/补发的递归深度上限
_MAX_EVENTS = 4096       # 单次 advance 内每口最多处理的周期事件数
_MAX_AUDIT = 200         # 每口保留的通告留痕条数

Side = str               # "local" / "peer"

_EPS = 1e-9


def tick_of(t: float, tick_interval: float) -> int:
    """虚拟时刻对应的拍号（从 0 起）。"""
    if tick_interval <= 0:
        return 0
    return int(math.floor(t / tick_interval + _EPS))


def _record_tick(ticks: List[int], tick: int) -> None:
    ticks.append(tick)
    if len(ticks) > _MAX_TICKS:
        del ticks[: len(ticks) - _MAX_TICKS]


@dataclass
class Endpoint:
    """链路一端的协商状态。"""

    side: Side
    role: str                     # active / passive
    period: float
    ttl: float
    system_id: str
    agg_key: int
    tx_paused: bool = False
    sock: Optional[socket.socket] = None
    next_tx_at: Optional[float] = None

    tx_count: int = 0
    rx_count: int = 0
    tx_ticks: List[int] = field(default_factory=list)
    rx_ticks: List[int] = field(default_factory=list)
    last_tx_at: Optional[float] = None
    last_rx_at: Optional[float] = None
    last_rx_expires_at: Optional[float] = None

    # 本端从收到的通告里学到的对端身份（即通告发送端身份）
    partner_system_id: Optional[str] = None
    partner_agg_key: Optional[int] = None
    partner_learned_at: Optional[float] = None

    # 最近一条收到通告的原始要素（展示与核验用）
    last_rx_sender_system_id: Optional[str] = None
    last_rx_sender_agg_key: Optional[int] = None
    last_rx_partner_system_id: Optional[str] = None
    last_rx_partner_agg_key: Optional[int] = None


@dataclass
class Link:
    """一个成员口的双端模拟链路。"""

    port: str
    local: Endpoint
    peer: Endpoint
    immediate_partner_update: bool = True
    probe_host: str = "127.0.0.1"
    probe_port: int = 9101
    audit: List[dict] = field(default_factory=list)

    @property
    def endpoints(self) -> Tuple[Endpoint, Endpoint]:
        return (self.local, self.peer)

    def other(self, ep: Endpoint) -> Endpoint:
        return self.peer if ep is self.local else self.local

    def add_audit(self, entry: dict) -> None:
        self.audit.append(entry)
        if len(self.audit) > _MAX_AUDIT:
            del self.audit[: len(self.audit) - _MAX_AUDIT]

    # ---- 成员资格 ------------------------------------------------------

    @staticmethod
    def _direction_check(receiver: Endpoint, peer_now: Endpoint, now: float) -> Tuple[bool, List[str]]:
        """接收端核验最近一条收到的通告：未过期、发送端身份对得上、且认对了接收端自己。"""
        reasons: List[str] = []
        if receiver.last_rx_at is None:
            reasons.append("尚未收到对端通告")
            return False, reasons
        if now >= (receiver.last_rx_expires_at or 0.0):
            reasons.append("收到的对端通告已过期")
        if receiver.last_rx_sender_system_id != peer_now.system_id:
            reasons.append("通告发送端系统 ID 与对端当前身份不符")
        if receiver.last_rx_sender_agg_key != peer_now.agg_key:
            reasons.append("通告发送端聚合键与对端当前聚合键不符")
        if receiver.last_rx_partner_system_id != receiver.system_id:
            reasons.append("对端通告未认对本端系统 ID")
        if receiver.last_rx_partner_agg_key != receiver.agg_key:
            reasons.append("对端通告未认对本端聚合键")
        return (not reasons), reasons

    def qualified(self, now: float) -> Tuple[bool, List[str], List[str]]:
        """两个方向都必须合格，该口才算合格成员。返回 (合格, 本端原因, 对端原因)。"""
        local_ok, local_reasons = self._direction_check(self.local, self.peer, now)
        peer_ok, peer_reasons = self._direction_check(self.peer, self.local, now)
        return (local_ok and peer_ok), local_reasons, peer_reasons


def _make_socket() -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.settimeout(_RECV_TIMEOUT)
    return sock


def create_link(
    port: str,
    local_system_id: str,
    local_agg_key: int,
    peer_system_id: str,
    peer_agg_key: int,
    local_role: str,
    peer_role: str,
    period: float,
    ttl: float,
    immediate_partner_update: bool,
    local_tx_paused: bool,
    peer_tx_paused: bool,
    probe_host: str,
    probe_port: int,
    now: float,
    tick_interval: float,
) -> Link:
    """建立一条双端链路；主动端在建立时刻立即发出一条（首条）通告。"""
    local = Endpoint("local", local_role, period, ttl, local_system_id, local_agg_key,
                     tx_paused=local_tx_paused, sock=_make_socket())
    peer = Endpoint("peer", peer_role, period, ttl, peer_system_id, peer_agg_key,
                    tx_paused=peer_tx_paused, sock=_make_socket())
    link = Link(port=port, local=local, peer=peer,
                immediate_partner_update=immediate_partner_update,
                probe_host=probe_host, probe_port=probe_port)
    # 主动端在链路建立时立即通告一次，之后按周期发报；被动端保持静默直到收到通告。
    for ep in link.endpoints:
        if ep.role == "active" and not ep.tx_paused:
            ep.next_tx_at = now
    for ep in link.endpoints:
        if ep.role == "active" and not ep.tx_paused:
            _transmit(link, ep, link.other(ep), now, tick_of(now, tick_interval),
                      "initial", 0, tick_interval)
            ep.next_tx_at = now + ep.period
    return link


def close_link(link: Link) -> None:
    for ep in link.endpoints:
        if ep.sock is not None:
            try:
                ep.sock.close()
            except OSError:
                pass
            ep.sock = None


def _transmit(link: Link, sender: Endpoint, receiver: Endpoint, now: float,
              tick: int, kind: str, depth: int, tick_interval: float) -> None:
    """发送一条通告到对端套接字，并在同一虚拟时刻同步完成接收与应答。"""
    if sender.tx_paused or sender.sock is None or receiver.sock is None:
        return
    sender.tx_count += 1
    _record_tick(sender.tx_ticks, tick)
    sender.last_tx_at = now
    payload = {
        "system_id": sender.system_id,
        "agg_key": sender.agg_key,
        "partner_system_id": sender.partner_system_id,
        "partner_agg_key": sender.partner_agg_key,
        "kind": kind,
        "from_side": sender.side,
        "tick": tick,
        "sent_at": now,
    }
    try:
        sender.sock.sendto(json.dumps(payload).encode("utf-8"),
                           receiver.sock.getsockname())
    except OSError as exc:
        link.add_audit({"at": now, "tick": tick, "side": sender.side, "kind": kind,
                        "action": "send_failed", "detail": str(exc)})
        return
    link.add_audit({"at": now, "tick": tick, "side": sender.side, "kind": kind,
                    "action": "tx", "system_id": sender.system_id,
                    "agg_key": sender.agg_key,
                    "partner_system_id": sender.partner_system_id,
                    "partner_agg_key": sender.partner_agg_key})
    _receive(link, receiver, sender, now, tick, depth + 1, tick_interval)


def _receive(link: Link, receiver: Endpoint, sender: Endpoint, now: float,
             tick: int, depth: int, tick_interval: float) -> None:
    """接收端同步收包、记收发拍，并按角色应答/补发。"""
    for _ in range(_MAX_DRAIN):
        if receiver.sock is None:
            return
        try:
            data, _addr = receiver.sock.recvfrom(_BUFSIZE)
        except (socket.timeout, OSError):
            return
        try:
            payload = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            continue
        receiver.rx_count += 1
        _record_tick(receiver.rx_ticks, tick)
        receiver.last_rx_at = now
        receiver.last_rx_expires_at = now + sender.ttl
        sender_sys = payload.get("system_id")
        sender_key = payload.get("agg_key")
        partner_sys = payload.get("partner_system_id")
        partner_key = payload.get("partner_agg_key")
        receiver.last_rx_sender_system_id = sender_sys
        receiver.last_rx_sender_agg_key = sender_key
        receiver.last_rx_partner_system_id = partner_sys
        receiver.last_rx_partner_agg_key = partner_key
        link.add_audit({"at": now, "tick": tick, "side": receiver.side, "kind": "rx",
                        "action": "rx", "from_side": payload.get("from_side"),
                        "system_id": sender_sys, "agg_key": sender_key,
                        "partner_system_id": partner_sys,
                        "partner_agg_key": partner_key})
        # 学习/更新对端身份（对端当前系统 ID 与聚合键）
        learned = (receiver.partner_system_id != sender_sys
                   or receiver.partner_agg_key != sender_key)
        receiver.partner_system_id = sender_sys
        receiver.partner_agg_key = sender_key
        if learned:
            receiver.partner_learned_at = now
        if depth >= _MAX_DEPTH:
            continue
        # 被动端：收到才答；主动端：刚学到对端身份且开启即时补发时，当拍补发带身份的通告
        if receiver.role == "passive":
            _transmit(link, receiver, sender, now, tick, "reply", depth, tick_interval)
        elif receiver.role == "active" and learned and link.immediate_partner_update:
            _transmit(link, receiver, sender, now, tick, "partner_update", depth, tick_interval)


def step_link(link: Link, t_start: float, t_end: float, tick_interval: float) -> None:
    """把链路推进到 t_end：按虚拟时刻触发主动端的周期通告（含同步应答）。"""
    guard = 0
    while guard < _MAX_EVENTS:
        guard += 1
        pending = [ep for ep in link.endpoints
                   if ep.role == "active" and not ep.tx_paused
                   and ep.next_tx_at is not None and ep.next_tx_at <= t_end + _EPS]
        if not pending:
            break
        ep = min(pending, key=lambda e: (e.next_tx_at, 0 if e.side == "local" else 1))
        t = max(ep.next_tx_at, t_start)
        if t > t_end + _EPS:
            break
        _transmit(link, ep, link.other(ep), t, tick_of(t, tick_interval),
                  "periodic", 0, tick_interval)
        ep.next_tx_at = t + ep.period
    # 暂停/恢复只改变可否发送，不影响已收到的通告按各自有效期自然过期。


def set_paused(link: Link, side: Side, paused: bool, now: float,
               tick_interval: float) -> None:
    """暂停或恢复某一方向的通告；恢复后主动端立即补发一条，重新参与协商。"""
    ep = link.local if side == "local" else link.peer
    if ep.tx_paused == paused:
        return
    ep.tx_paused = paused
    link.add_audit({"at": now, "tick": tick_of(now, tick_interval), "side": side,
                    "kind": "pause" if paused else "resume",
                    "action": "paused" if paused else "resumed"})
    if paused:
        return
    # 恢复后让本端或仍活跃的对端立刻发一条，避免等下一周期才恢复资格
    kicker = ep if ep.role == "active" else link.other(ep)
    if kicker.role == "active" and not kicker.tx_paused:
        _transmit(link, kicker, link.other(kicker), now, tick_of(now, tick_interval),
                  "resume", 0, tick_interval)
        kicker.next_tx_at = now + kicker.period


def endpoint_view(ep: Endpoint, other: Endpoint, now: float) -> dict:
    ok, reasons = Link._direction_check(ep, other, now)
    return {
        "side": ep.side,
        "role": ep.role,
        "tx_paused": ep.tx_paused,
        "system_id": ep.system_id,
        "agg_key": ep.agg_key,
        "period": ep.period,
        "valid_ttl_seconds": ep.ttl,
        "next_tx_at": ep.next_tx_at if ep.role == "active" and not ep.tx_paused else None,
        "tx_count": ep.tx_count,
        "rx_count": ep.rx_count,
        "tx_ticks": list(ep.tx_ticks),
        "rx_ticks": list(ep.rx_ticks),
        "last_tx_at": ep.last_tx_at,
        "last_rx_at": ep.last_rx_at,
        "last_rx_expires_at": ep.last_rx_expires_at,
        "learned_partner": {
            "system_id": ep.partner_system_id,
            "agg_key": ep.partner_agg_key,
            "learned_at": ep.partner_learned_at,
        },
        "received": {
            "sender_system_id": ep.last_rx_sender_system_id,
            "sender_agg_key": ep.last_rx_sender_agg_key,
            "partner_system_id": ep.last_rx_partner_system_id,
            "partner_agg_key": ep.last_rx_partner_agg_key,
        },
        "negotiated": ok,
        "reasons": reasons,
    }


def link_view(link: Link, now: float) -> dict:
    qualified, local_reasons, peer_reasons = link.qualified(now)
    return {
        "port": link.port,
        "now": now,
        "qualified": qualified,
        "local": endpoint_view(link.local, link.peer, now),
        "peer": endpoint_view(link.peer, link.local, now),
        "immediate_partner_update": link.immediate_partner_update,
        "probe_host": link.probe_host,
        "probe_port": link.probe_port,
        "recent_audit": list(link.audit[-20:]),
    }
