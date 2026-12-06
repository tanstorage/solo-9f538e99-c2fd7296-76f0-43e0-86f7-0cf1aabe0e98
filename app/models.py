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
    """单个成员口录入的对端 LACP 通告信息。"""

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


class AdvanceIn(BaseModel):
    """推进虚拟时钟的时长。"""

    seconds: float = Field(gt=0, description="推进的虚拟秒数")
