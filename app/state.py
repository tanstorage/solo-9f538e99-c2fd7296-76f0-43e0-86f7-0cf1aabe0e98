"""线程安全的内存状态存储：配置、手动通告、双端协商链路、试发队列、实发结果。"""
from __future__ import annotations

import threading
from typing import Callable, Dict, List, Optional, Tuple

from . import lacp, sim
from .lacp import Config, PortReport, QueueItem

# 实发探测回调：(host, port, payload dict) -> (是否成功, 实收端标识或错误原因)
ProbeSender = Callable[[str, int, dict], Tuple[bool, str]]

_MAX_RESULTS = 1000

_DEFAULT_PERIOD_MULTIPLIER = 3.0


class Store:
    """全部 API 共享的单例内存状态（进程重启即清空，属待补项）。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.cfg: Optional[Config] = None
        self.reports: Dict[str, PortReport] = {}
        self.links: Dict[str, sim.Link] = {}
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

    def _check_name(self, name: str) -> Tuple[bool, List[str], Optional[Tuple[str, int]]]:
        """按口的当前模式判定成员资格，并给出其组签名。"""
        link = self.links.get(name)
        if link is not None:
            ok, local_reasons, peer_reasons = link.qualified(self.now)
            reasons = []
            if local_reasons:
                reasons.append("本端收报：" + "、".join(local_reasons))
            if peer_reasons:
                reasons.append("对端收报：" + "、".join(peer_reasons))
            return ok, reasons, (link.peer.system_id, link.peer.agg_key)
        report = self.reports.get(name)
        if report is None:
            return False, ["口不存在"], None
        ok, reasons = lacp.check_port(report, self.cfg, self.now)  # type: ignore[arg-type]
        return ok, reasons, (report.peer_system_id, report.peer_agg_key)

    def _port_view(self, name: str) -> Optional[dict]:
        if self.cfg is None:
            return None
        link = self.links.get(name)
        if link is not None:
            ok, reasons, sig = self._check_name(name)
            return {
                "name": name,
                "mode": "auto",
                "peer_system_id": sig[0] if sig else None,
                "peer_agg_key": sig[1] if sig else None,
                "eligible": ok,
                "reasons": reasons,
                "in_active_group": name in self.active_members,
                "local": sim.endpoint_view(link.local, link.peer, self.now),
                "peer": sim.endpoint_view(link.peer, link.local, self.now),
                "immediate_partner_update": link.immediate_partner_update,
                "probe_host": link.probe_host,
                "probe_port": link.probe_port,
            }
        report = self.reports.get(name)
        if report is None:
            return None
        eligible, reasons = lacp.check_port(report, self.cfg, self.now)
        return {
            "name": name,
            "mode": "manual",
            "peer_system_id": report.peer_system_id,
            "peer_agg_key": report.peer_agg_key,
            "partner_system_id": report.partner_system_id,
            "partner_agg_key": report.partner_agg_key,
            "synchronized": report.synchronized,
            "now": self.now,
            "expires_at": report.expires_at,
            "expired": self.now >= report.expires_at,
            "eligible": eligible,
            "reasons": reasons,
            "in_active_group": name in self.active_members,
        }

    def _all_names(self) -> List[str]:
        return sorted(set(self.reports) | set(self.links))

    def _targets(self) -> Dict[str, dict]:
        """试发目标：自动口取模拟对端身份，手填口取录入时的对端身份。"""
        out: Dict[str, dict] = {}
        for name, link in self.links.items():
            out[name] = {
                "peer_system_id": link.peer.system_id,
                "peer_agg_key": link.peer.agg_key,
                "probe_host": link.probe_host,
                "probe_port": link.probe_port,
            }
        for name, r in self.reports.items():
            if name in self.links:
                continue
            out[name] = {
                "peer_system_id": r.peer_system_id,
                "peer_agg_key": r.peer_agg_key,
                "probe_host": r.probe_host,
                "probe_port": r.probe_port,
            }
        return out

    def snapshot(self) -> dict:
        """聚合视图：/aggregate 与评估响应共用。"""
        with self._lock:
            cfg = self._require_cfg()
            ports = [v for n in self._all_names() if (v := self._port_view(n)) is not None]
            eligible_names = {p["name"] for p in ports if p["eligible"]}
            signatures: Dict[str, Tuple[str, int]] = {}
            for p in ports:
                if p["name"] in eligible_names and p["peer_system_id"] is not None:
                    signatures[p["name"]] = (p["peer_system_id"], p["peer_agg_key"])
            groups_raw = lacp.build_groups_from_signatures(signatures)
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
                "links": [
                    sim.link_view(self.links[name], self.now)
                    for name in sorted(self.links)
                ],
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
        """手动录入一个口：该口退出双端协商模式，改用手填通告参与判定。"""
        with self._lock:
            cfg = self._require_cfg()
            self._drop_link(name)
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
            return self._port_view(name) or {}

    def put_link(self, name: str, data: dict) -> dict:
        """配置一个口的双端协商链路；主动端在建立时立即发出首条通告。"""
        with self._lock:
            cfg = self._require_cfg()
            self._drop_link(name)
            self.reports.pop(name, None)
            period = data.get("period_seconds") or cfg.tick_interval
            local_ttl = data.get("valid_ttl_seconds")
            if local_ttl is None or local_ttl <= 0:
                local_ttl = period * _DEFAULT_PERIOD_MULTIPLIER
            link = sim.create_link(
                port=name,
                local_system_id=cfg.local_system_id,
                local_agg_key=cfg.local_agg_key,
                peer_system_id=data["peer_system_id"],
                peer_agg_key=data["peer_agg_key"],
                local_role=data["local_role"],
                peer_role=data["peer_role"],
                period=period,
                ttl=local_ttl,
                immediate_partner_update=data["immediate_partner_update"],
                local_tx_paused=data["local_tx_paused"],
                peer_tx_paused=data["peer_tx_paused"],
                probe_host=data["probe_host"],
                probe_port=data["probe_port"],
                now=self.now,
                tick_interval=cfg.tick_interval,
            )
            self.links[name] = link
            return {
                "port": self._port_view(name),
                "link": sim.link_view(link, self.now),
            }

    def patch_link(self, name: str, data: dict) -> dict:
        """暂停/恢复某一方向的通告，或切换即时补发策略。"""
        with self._lock:
            cfg = self._require_cfg()
            link = self.links.get(name)
            if link is None:
                raise RuntimeError(f"口 {name} 未配置双端协商，请先 PUT /links/{name}")
            if data.get("immediate_partner_update") is not None:
                link.immediate_partner_update = data["immediate_partner_update"]
            for side, key in (("local", "local_tx_paused"), ("peer", "peer_tx_paused")):
                paused = data.get(key)
                if paused is not None:
                    sim.set_paused(link, side, paused, self.now, cfg.tick_interval)
            return {
                "port": self._port_view(name),
                "link": sim.link_view(link, self.now),
            }

    def _drop_link(self, name: str) -> None:
        link = self.links.pop(name, None)
        if link is not None:
            sim.close_link(link)

    def delete_port(self, name: str) -> None:
        with self._lock:
            self.reports.pop(name, None)
            self._drop_link(name)

    def reset(self) -> None:
        with self._lock:
            for link in self.links.values():
                sim.close_link(link)
            self.links.clear()
            self.cfg = None
            self.reports.clear()
            self.queue.clear()
            self.active_sig = None
            self.active_members = []
            self.now = 0.0
            self.results.clear()

    # ---- 评估与时钟 ----------------------------------------------------

    def evaluate(self) -> dict:
        """按当前通告/协商结果重新判定候选、成组、选组，并重排下一拍试发队列。"""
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
            signatures: Dict[str, Tuple[str, int]] = {}
            for name in self._all_names():
                ok, _, sig = self._check_name(name)
                if ok and sig is not None:
                    signatures[name] = sig
            groups = lacp.build_groups_from_signatures(signatures)
            sig = lacp.choose_group(groups, cfg, self.active_sig)
            self.active_sig = sig
            self.active_members = list(groups[sig]) if sig is not None else []
            lacp.schedule_targets(
                self.queue, self._targets(), cfg, self.now,
                self.active_sig, self.active_members,
            )
            return self.snapshot()

    def advance(self, seconds: float, sender: ProbeSender) -> dict:
        """推进虚拟时钟：先驱动双端通告收发，再处理到期试发（实发前再次核验）。"""
        with self._lock:
            cfg = self._require_cfg()
            t_start = self.now
            self.now += seconds
            for link in self.links.values():
                sim.step_link(link, t_start, self.now, cfg.tick_interval)
            fired: List[dict] = []
            for item in lacp.due_items(self.queue, self.now):
                self.queue.pop(item.port, None)
                entry = self._fire_one(cfg, item, sender)
                fired.append(entry)
                self._add_result(entry)
            return {"now": self.now, "fired": fired}

    def _fire_one(self, cfg: Config, item: QueueItem, sender: ProbeSender) -> dict:
        """实发时刻的最终核验：只有届时仍合格且仍在启用组的口才实发。"""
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
        ok, reasons, _sig = self._check_name(item.port)
        if not ok:
            return {**base, "status": "blocked",
                    "reason": "实发时刻核验失败：" + "、".join(reasons)}
        if self.active_sig is None or item.port not in self.active_members:
            return {**base, "status": "blocked", "reason": "届时已不在启用组，试发被拦截"}
        payload = {
            "port": item.port,
            "local_system_id": cfg.local_system_id,
            "local_agg_key": cfg.local_agg_key,
            "peer_system_id": item.peer_system_id,
            "peer_agg_key": item.peer_agg_key,
            "sent_at": self.now,
        }
        success, detail = sender(item.probe_host, item.probe_port, payload)
        if success:
            return {**base, "status": "sent", "receiver": detail}
        return {**base, "status": "blocked", "reason": f"UDP 探测失败：{detail}"}


store = Store()
