"""LACP 领域逻辑：成员资格判定、成组、选组与下一拍排队。

纯函数 + 数据类，不碰网络与 HTTP，便于自测。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple


@dataclass
class PortReport:
    """某成员口最新一条对端 LACP 通告的本地记录。"""

    name: str
    peer_system_id: str
    peer_agg_key: int
    partner_system_id: str
    partner_agg_key: int
    synchronized: bool
    received_at: float
    expires_at: float
    probe_host: str
    probe_port: int


@dataclass
class Config:
    """本端预置参数与验收策略。"""

    local_system_id: str
    local_agg_key: int
    min_members: int
    policy: str
    tick_interval: float


@dataclass
class QueueItem:
    """下一拍试发队列条目（每个口至多一条，重复排入即顶替）。"""

    port: str
    send_at: float
    group_sig: Optional[Tuple[str, int]]
    peer_system_id: str
    peer_agg_key: int
    probe_host: str
    probe_port: int
    scheduled_at: float


@dataclass
class GroupView:
    """聚合组视图，用于 API 返回。"""

    peer_system_id: str
    peer_agg_key: int
    members: List[str]
    size: int
    meets_min: bool


@dataclass
class PortView:
    """单个口的实时判定视图。"""

    name: str
    peer_system_id: str
    peer_agg_key: int
    partner_system_id: str
    partner_agg_key: int
    synchronized: bool
    now: float
    expires_at: float
    expired: bool
    eligible: bool
    reasons: List[str]
    in_active_group: bool


def check_port(report: PortReport, cfg: Config, now: float) -> Tuple[bool, List[str]]:
    """判定一个口是否满足候选条件。

    候选三条件（全部满足才纳入）：
      1. 通告未过期（now < expires_at）；
      2. 对端同步位为已同步；
      3. 对端记下的本端系统 ID 与聚合键与本端预置完全一致（认对本端）。
    """
    reasons: List[str] = []
    if now >= report.expires_at:
        reasons.append("通告已过期")
    if not report.synchronized:
        reasons.append("对端未置同步位")
    if report.partner_system_id != cfg.local_system_id:
        reasons.append("对端记下的本端系统 ID 不符")
    if report.partner_agg_key != cfg.local_agg_key:
        reasons.append("对端记下的本端聚合键不符")
    return (not reasons), reasons


def build_groups(reports: Dict[str, PortReport]) -> Dict[Tuple[str, int], List[str]]:
    """按 (对端系统 ID, 对端聚合键) 成组：两者都相同的口才可同组。"""
    groups: Dict[Tuple[str, int], List[str]] = {}
    for name in sorted(reports):
        r = reports[name]
        groups.setdefault((r.peer_system_id, r.peer_agg_key), []).append(name)
    return groups


def choose_group(
    groups: Dict[Tuple[str, int], List[str]],
    cfg: Config,
    active_sig: Optional[Tuple[str, int]],
) -> Optional[Tuple[str, int]]:
    """从达标组（成员数 >= min_members）中选出唯一启用组。

    同一时刻只允许启用一组：
      * stable：原启用组仍达标则保留原组；否则在达标组中选成员最多的；
      * largest：总是选成员最多的组（按组签名字典序决胜，结果确定）。
    """
    qualified = {sig: members for sig, members in groups.items()
                 if len(members) >= cfg.min_members}
    if not qualified:
        return None
    if cfg.policy == "stable" and active_sig in qualified:
        return active_sig
    # 成员数降序、签名字典序升序，取第一个 => 最大且可复现
    best = sorted(qualified.items(), key=lambda kv: (-len(kv[1]), kv[0]))[0]
    return best[0]


def next_tick(now: float, tick_interval: float) -> float:
    """下一拍的虚拟时刻。"""
    return now + tick_interval


def schedule_next(
    queue: Dict[str, QueueItem],
    reports: Dict[str, PortReport],
    cfg: Config,
    now: float,
    active_sig: Optional[Tuple[str, int]],
    active_members: List[str],
) -> None:
    """为各口安排/顶替下一拍试发条目。

    选端口约在下一拍试发：每个口只保留最新一条排队记录，
    重复评估时旧条目被新条目顶替（旧条目留痕为 superseded，见 state.evaluate）。
    非启用组成员也排队，但到实发时刻会被拦截并给出原因。
    """
    send_at = next_tick(now, cfg.tick_interval)
    queue.clear()
    member_set = set(active_members)
    for name, r in reports.items():
        queue[name] = QueueItem(
            port=name,
            send_at=send_at,
            group_sig=active_sig if name in member_set else None,
            peer_system_id=r.peer_system_id,
            peer_agg_key=r.peer_agg_key,
            probe_host=r.probe_host,
            probe_port=r.probe_port,
            scheduled_at=now,
        )


def build_groups_from_signatures(
    signatures: Dict[str, Tuple[str, int]],
) -> Dict[Tuple[str, int], List[str]]:
    """按各口的 (对端系统 ID, 对端聚合键) 成组，供自动协商口与手填口统一使用。"""
    groups: Dict[Tuple[str, int], List[str]] = {}
    for name in sorted(signatures):
        groups.setdefault(signatures[name], []).append(name)
    return groups


def schedule_targets(
    queue: Dict[str, QueueItem],
    targets: Dict[str, dict],
    cfg: Config,
    now: float,
    active_sig: Optional[Tuple[str, int]],
    active_members: List[str],
) -> None:
    """为每个口安排/顶替下一拍试发条目（targets 含对端身份与探测目标）。"""
    send_at = next_tick(now, cfg.tick_interval)
    queue.clear()
    member_set = set(active_members)
    for name in sorted(targets):
        t = targets[name]
        queue[name] = QueueItem(
            port=name,
            send_at=send_at,
            group_sig=active_sig if name in member_set else None,
            peer_system_id=t["peer_system_id"],
            peer_agg_key=t["peer_agg_key"],
            probe_host=t["probe_host"],
            probe_port=t["probe_port"],
            scheduled_at=now,
        )


def due_items(queue: Dict[str, QueueItem], now: float) -> List[QueueItem]:
    """取出到达发送时刻的排队条目，按 (时刻, 口名) 排序。"""
    return sorted(
        (q for q in queue.values() if q.send_at <= now),
        key=lambda q: (q.send_at, q.port),
    )
