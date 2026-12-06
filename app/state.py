"""线程安全的内存状态存储：配置、口通告、试发队列、实发结果。"""
from __future__ import annotations

import threading
from typing import Callable, Dict, List, Optional, Tuple

from . import lacp
from .lacp import Config, PortReport, QueueItem

# 实发探测回调：(host, port, payload dict) -> (是否成功, 实收端标识或错误原因)
ProbeSender = Callable[[str, int, dict], Tuple[bool, str]]

_MAX_RESULTS = 1000


class Store:
    """全部 API 共享的单例内存状态（进程重启即清空，属待补项）。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.cfg: Optional[Config] = None
        self.reports: Dict[str, PortReport] = {}
        self.queue: Dict[str, QueueItem] = {}
        self.active_sig: Optional[Tuple[str, int]] = None
        self.active_members: List[str] = []
        self.now: float = 0.0
        self.results: List[dict] = []

    # ---- 基础工具 ------------------------------------------------------

    def _require_cfg(self) -> Config:
        if self.cfg is None:
            raise RuntimeError("尚未预置本端系统 ID 与聚合键，请先 POST /config")
        return self.cfg

    def _add_result(self, entry: dict) -> None:
        self.results.append(entry)
        if len(self.results) > _MAX_RESULTS:
            del self.results[: len(self.results) - _MAX_RESULTS]

    def _port_view(self, name: str, r: PortReport) -> dict:
        eligible, reasons = lacp.check_port(r, self.cfg, self.now)  # type: ignore[arg-type]
        return {
            "name": name,
            "peer_system_id": r.peer_system_id,
            "peer_agg_key": r.peer_agg_key,
            "partner_system_id": r.partner_system_id,
            "partner_agg_key": r.partner_agg_key,
            "synchronized": r.synchronized,
            "now": self.now,
            "expires_at": r.expires_at,
            "expired": self.now >= r.expires_at,
            "eligible": eligible,
            "reasons": reasons,
            "in_active_group": name in self.active_members,
        }

    def snapshot(self) -> dict:
        """聚合视图：/aggregate 与评估响应共用。"""
        with self._lock:
            cfg = self._require_cfg()
            ports = [self._port_view(n, r) for n, r in sorted(self.reports.items())]
            eligible_ports = {p["name"] for p in ports if p["eligible"]}
            groups_raw = lacp.build_groups(
                {n: r for n, r in self.reports.items() if n in eligible_ports}
            )
            groups = [
                {
                    "peer_system_id": sig[0],
                    "peer_agg_key": sig[1],
                    "members": members,
                    "size": len(members),
                    "meets_min": len(members) >= cfg.min_members,
                }
                for sig, members in sorted(groups_raw.items())
            ]
            active = None
            if self.active_sig is not None:
                active = {
                    "peer_system_id": self.active_sig[0],
                    "peer_agg_key": self.active_sig[1],
                    "members": list(self.active_members),
                    "size": len(self.active_members),
                }
            return {
                "now": self.now,
                "config": {
                    "local_system_id": cfg.local_system_id,
                    "local_agg_key": cfg.local_agg_key,
                    "min_members": cfg.min_members,
                    "policy": cfg.policy,
                    "tick_interval": cfg.tick_interval,
                },
                "ports": ports,
                "groups": groups,
                "active_group": active,
                "queue": [
                    {
                        "port": q.port,
                        "send_at": q.send_at,
                        "scheduled_at": q.scheduled_at,
                        "in_active_group_at_schedule": q.group_sig is not None,
                        "probe_host": q.probe_host,
                        "probe_port": q.probe_port,
                    }
                    for q in sorted(self.queue.values(), key=lambda q: q.port)
                ],
            }

    # ---- 配置与录入 ----------------------------------------------------

    def configure(self, data: dict) -> dict:
        with self._lock:
            self.cfg = Config(
                local_system_id=data["local_system_id"],
                local_agg_key=data["local_agg_key"],
                min_members=data["min_members"],
                policy=data["policy"],
                tick_interval=data["tick_interval"],
            )
            return self.snapshot()

    def put_port(self, name: str, data: dict) -> dict:
        with self._lock:
            cfg = self._require_cfg()
            received_at = data["received_at"]
            if received_at is None:
                received_at = self.now
            if received_at > self.now:
                raise RuntimeError("received_at 不能晚于当前虚拟时间")
            report = PortReport(
                name=name,
                peer_system_id=data["peer_system_id"],
                peer_agg_key=data["peer_agg_key"],
                partner_system_id=data["partner_system_id"],
                partner_agg_key=data["partner_agg_key"],
                synchronized=data["synchronized"],
                received_at=received_at,
                expires_at=received_at + data["valid_ttl_seconds"],
                probe_host=data["probe_host"],
                probe_port=data["probe_port"],
            )
            self.reports[name] = report
            return self._port_view(name, report)

    def delete_port(self, name: str) -> None:
        with self._lock:
            self.reports.pop(name, None)

    def reset(self) -> None:
        with self._lock:
            self.cfg = None
            self.reports.clear()
            self.queue.clear()
            self.active_sig = None
            self.active_members = []
            self.now = 0.0
            self.results.clear()

    # ---- 评估与时钟 ----------------------------------------------------

    def evaluate(self) -> dict:
        """按当前通告重新判定候选、成组、选组，并重排下一拍试发队列。"""
        with self._lock:
            cfg = self._require_cfg()
            # 旧排队条目一律被新一轮评估顶替，留痕便于审计
            for q in self.queue.values():
                self._add_result(
                    {
                        "port": q.port,
                        "at": self.now,
                        "status": "ignored",
                        "reason": "重新评估，原下一拍排队条目被顶替",
                        "probe_host": q.probe_host,
                        "probe_port": q.probe_port,
                        "receiver": None,
                        "peer_system_id": q.peer_system_id,
                        "peer_agg_key": q.peer_agg_key,
                        "scheduled_at": q.scheduled_at,
                        "send_at": q.send_at,
                    }
                )
            eligible: Dict[str, PortReport] = {}
            for name, r in self.reports.items():
                ok, _ = lacp.check_port(r, cfg, self.now)
                if ok:
                    eligible[name] = r
            groups = lacp.build_groups(eligible)
            sig = lacp.choose_group(groups, cfg, self.active_sig)
            self.active_sig = sig
            self.active_members = list(groups[sig]) if sig is not None else []
            lacp.schedule_next(
                self.queue, self.reports, cfg, self.now,
                self.active_sig, self.active_members,
            )
            return self.snapshot()

    def advance(self, seconds: float, sender: ProbeSender) -> dict:
        """推进虚拟时钟；到期的排队条目在实发前再次核验，不合格则拦截。"""
        with self._lock:
            cfg = self._require_cfg()
            self.now += seconds
            fired: List[dict] = []
            for item in lacp.due_items(self.queue, self.now):
                self.queue.pop(item.port, None)
                entry = self._fire_one(cfg, item, sender)
                fired.append(entry)
                self._add_result(entry)
            return {"now": self.now, "fired": fired}

    def _fire_one(self, cfg: Config, item: QueueItem, sender: ProbeSender) -> dict:
        """实发时刻的最终核验：只有届时仍在启用组且仍合格的口才实发。"""
        base = {
            "port": item.port,
            "at": self.now,
            "probe_host": item.probe_host,
            "probe_port": item.probe_port,
            "receiver": None,
            "peer_system_id": item.peer_system_id,
            "peer_agg_key": item.peer_agg_key,
            "scheduled_at": item.scheduled_at,
            "send_at": item.send_at,
        }
        report = self.reports.get(item.port)
        if report is None:
            return {**base, "status": "blocked", "reason": "口已被删除，无有效通告"}
        ok, reasons = lacp.check_port(report, cfg, self.now)
        if not ok:
            return {**base, "status": "blocked",
                    "reason": "实发时刻核验失败：" + "、".join(reasons)}
        if self.active_sig is None or item.port not in self.active_members:
            return {**base, "status": "blocked", "reason": "届时已不在启用组，试发被拦截"}
        payload = {
            "port": item.port,
            "local_system_id": cfg.local_system_id,
            "local_agg_key": cfg.local_agg_key,
            "peer_system_id": report.peer_system_id,
            "peer_agg_key": report.peer_agg_key,
            "sent_at": self.now,
        }
        success, detail = sender(item.probe_host, item.probe_port, payload)
        if success:
            return {**base, "status": "sent", "receiver": detail}
        return {**base, "status": "blocked", "reason": f"UDP 探测失败：{detail}"}


store = Store()
