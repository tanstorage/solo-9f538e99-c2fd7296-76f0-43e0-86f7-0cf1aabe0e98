"""LACP 接线验收 API 路由。

典型流程：
  1. POST /config        预置本端系统 ID、聚合键、最少成员数与选组策略；
  2. PUT  /ports/{name}  为各成员口录入对端通告（系统 ID/键/对端记下的本端/同步位/有效期）；
  3. POST /evaluate      判定候选口、成组、选出唯一启用组，并约下一拍试发；
  4. POST /clock/advance 推进虚拟时钟，到期条目实发 UDP 探测或被拦截；
  5. GET  /results       查看实收端或拦截原因。
"""
from __future__ import annotations

import os
from typing import List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse

from .models import AdvanceIn, ConfigIn, PortReportIn
from .probe import ReceiverManager, send_probe
from .state import store

_PROBE_PREFIX = "PROBE_RX_PORT_"


def _parse_probe_ports() -> dict:
    """从环境变量解析模拟交换机 UDP 监听端口，如 PROBE_RX_PORT_SW_A=9101。"""
    out = {}
    for key, val in os.environ.items():
        if key.startswith(_PROBE_PREFIX) and val.strip():
            label = key[len(_PROBE_PREFIX):].lower().replace("_", "-")
            try:
                out[int(val)] = f"sim-{label}"
            except ValueError:
                continue
    if not out:
        out = {9101: "sim-sw-a", 9102: "sim-sw-b", 9103: "sim-sw-c", 9104: "sim-sw-d"}
    return out


app = FastAPI(
    title="LACP 接线验收 API",
    description=(
        "聚合口三根上联线可能接到不同交换机时的 LACP 接线验收服务。"
        "只把**通告未过期、已同步且认对本端**的口纳入候选；"
        "对端系统 ID 与聚合键都相同的口才可成组；组员达到最少成员数才启用，"
        "且同时只开一组。选端口约在下一拍试发，推进虚拟时钟后，"
        "只有届时仍在启用组的口才实发本地 UDP 探测。"
    ),
    version="1.0.0",
)


@app.on_event("startup")
def _startup() -> None:
    app.state.rx = ReceiverManager(_parse_probe_ports())
    app.state.rx.start()


@app.on_event("shutdown")
def _shutdown() -> None:
    rx: Optional[ReceiverManager] = getattr(app.state, "rx", None)
    if rx is not None:
        rx.stop()


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.post("/config", summary="预置本端系统 ID、聚合键、最少成员数与选组策略")
def configure(body: ConfigIn) -> dict:
    return store.configure(body.model_dump())


@app.put("/ports/{name}", summary="录入/刷新某成员口的对端 LACP 通告")
def put_port(name: str, body: PortReportIn) -> dict:
    try:
        return store.put_port(name, body.model_dump())
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/ports/{name}", summary="删除某成员口的通告")
def delete_port(name: str) -> dict:
    store.delete_port(name)
    return {"deleted": name}


@app.get("/ports", summary="查看所有成员口的实时判定")
def list_ports() -> List[dict]:
    try:
        return store.snapshot()["ports"]
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/evaluate", summary="评估候选口、成组并选出唯一启用组，约下一拍试发")
def evaluate() -> dict:
    try:
        return store.evaluate()
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/aggregate", summary="查看聚合视图（口判定、候选组、启用组、试发队列）")
def aggregate() -> dict:
    try:
        return store.snapshot()
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/clock/advance", summary="推进虚拟时钟，处理到期试发（实发或拦截）")
def advance(body: AdvanceIn) -> dict:
    try:
        return store.advance(body.seconds, send_probe)
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/results", summary="查看 UDP 实发结果：实收端标识或拦截原因")
def results() -> List[dict]:
    return list(store.results)


@app.post("/reset", summary="清空全部状态（含时钟、通告、队列、结果）")
def reset() -> dict:
    store.reset()
    return {"reset": True}
