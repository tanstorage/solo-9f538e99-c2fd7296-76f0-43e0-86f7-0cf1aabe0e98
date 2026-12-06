"""Pydantic 请求模型与字段校验。

LACP 系统 ID 为 6 字节 MAC 形式，聚合键为 16 bit 无符号整数。
字段描述均为中文，会直接展示在 FastAPI 的 /docs 页面上。
"""
from __future__ import annotations

import re
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

_SYSTEM_ID_RE = re.compile(
    r"^[0-9a-fA-F]{2}(?:[:-][0-9a-fA-F]{2}){5}$"
)


def normalize_system_id(value: str) -> str:
    """校验并归一化系统 ID：统一小写、冒号分隔。"""
    if not isinstance(value, str) or not _SYSTEM_ID_RE.match(value.strip()):
        raise ValueError("系统 ID 必须为 6 字节 MAC 形式，如 aa:bb:cc:dd:ee:01")
    return value.strip().lower().replace("-", ":")


class ConfigIn(BaseModel):
    """预置本端 LACP 参数与验收策略。"""

    local_system_id: str = Field(description="本端系统 ID（MAC 形式），对端必须原样认对")
    local_agg_key: int = Field(ge=0, le=65535, description="本端聚合键（0-65535），对端必须原样认对")
    min_members: int = Field(ge=1, description="启用聚合组所需的最少合格成员数，在 /docs 可调")
    policy: Literal["stable", "largest"] = Field(
        default="stable",
        description="多组达标时的选组策略：stable=保留合格原组，largest=改用成员更多的组",
    )
    tick_interval: float = Field(default=1.0, gt=0, description="虚拟时钟一拍的秒数")

    @field_validator("local_system_id")
    @classmethod
    def _check_local_sys(cls, v: str) -> str:
        return normalize_system_id(v)


class PortReportIn(BaseModel):
    """手动录入单个成员口的对端 LACP 通告信息（未配置双端协商时可用）。"""

    peer_system_id: str = Field(description="对端系统 ID")
    peer_agg_key: int = Field(ge=0, le=65535, description="对端聚合键")
    partner_system_id: str = Field(description="对端通告中记下的本端系统 ID（认对本端用）")
    partner_agg_key: int = Field(ge=0, le=65535, description="对端通告中记下的本端聚合键（认对本端用）")
    synchronized: bool = Field(description="对端同步位：true=已同步，false=未同步")
    valid_ttl_seconds: float = Field(gt=0, description="通告有效期（虚拟秒），到期即失效")
    received_at: Optional[float] = Field(
        default=None, description="通告接收时刻（虚拟时钟），缺省取当前虚拟时间"
    )
    probe_host: str = Field(default="127.0.0.1", description="试发 UDP 探测的目标主机")
    probe_port: int = Field(default=9101, ge=1, le=65535, description="试发 UDP 探测的目标端口")

    @field_validator("peer_system_id", "partner_system_id")
    @classmethod
    def _check_sys_ids(cls, v: str) -> str:
        return normalize_system_id(v)


class LinkIn(BaseModel):
    """配置单个成员口的双端 LACP 协商：本端角色、模拟对端身份、通告周期与有效期。"""

    peer_system_id: str = Field(description="模拟对端的系统 ID（本端学到的对端身份）")
    peer_agg_key: int = Field(ge=0, le=65535, description="模拟对端的聚合键")
    local_role: Literal["active", "passive"] = Field(
        default="active",
        description="本端 LACP 角色：active=周期主动发报；passive=只在对端通告到达时应答",
    )
    peer_role: Literal["active", "passive"] = Field(
        default="passive",
        description="模拟对端角色：active=周期主动发报；passive=收到本端通告才应答；双被动保持静默",
    )
    period_seconds: Optional[float] = Field(
        default=None, gt=0,
        description="本口通告周期（虚拟秒），两个方向共用；缺省取 /config 的 tick_interval",
    )
    valid_ttl_seconds: Optional[float] = Field(
        default=None, gt=0,
        description="通告有效期（虚拟秒），两个方向共用；缺省取 3 倍周期",
    )
    immediate_partner_update: bool = Field(
        default=True,
        description="主动端学到对端身份后，true=当拍补发一份带对端身份的通告；false=等下一周期",
    )
    local_tx_paused: bool = Field(default=False, description="初始即暂停本端方向的通告")
    peer_tx_paused: bool = Field(default=False, description="初始即暂停模拟对端方向的通告")
    probe_host: str = Field(default="127.0.0.1", description="试发 UDP 探测的目标主机")
    probe_port: int = Field(default=9101, ge=1, le=65535, description="试发 UDP 探测的目标端口")

    @field_validator("peer_system_id")
    @classmethod
    def _check_sys_ids(cls, v: str) -> str:
        return normalize_system_id(v)


class LinkPatchIn(BaseModel):
    """对已有双端链路的局部调整：暂停/恢复某一方向的通告、切换即时补发策略。"""

    local_tx_paused: Optional[bool] = Field(
        default=None, description="暂停(true)/恢复(false) 本端方向的通告；恢复后会补发一条"
    )
    peer_tx_paused: Optional[bool] = Field(
        default=None, description="暂停(true)/恢复(false) 模拟对端方向的通告；恢复后会补发一条"
    )
    immediate_partner_update: Optional[bool] = Field(
        default=None, description="主动端学到对端身份后的策略：true=当拍补发，false=等下一周期"
    )


class AdvanceIn(BaseModel):
    """推进虚拟时钟的时长。"""

    seconds: float = Field(gt=0, description="推进的虚拟秒数")
