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

from .models import AdvanceIn, ConfigIn, LinkIn, LinkPatchIn, PortReportIn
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
    title="LACP 双端协商验收 API",
    description=(
        "模拟新交换机以 LACP 接入后能否自行建组。每个成员口可配置一条双端协商链路："
        "按成员口设置模拟对端的系统 ID/聚合键、本端与对端的**主动/被动**角色，"
        "以及各自的通告周期与有效期；通告经本地 UDP 回环按虚拟时钟收发。"
        "本端主动则周期发报，被动对端收到才答；**双被动保持静默**。主动端学到对端身份后"
        "可当拍补发带对端身份的通告，也可等下一周期。两个方向收到的通告都未过期、"
        "且各自认对对方**当前**系统 ID 与聚合键，该口才算合格成员，随后参与成组、选唯一启用组"
        "与下一拍 UDP 试发。也可暂停任一方向的通告；失去协商资格的口不能执行已排队试发，"
        "恢复通告后可重新参与成组。未被配置为协商链路的口仍可手填通告参与判定。"
    ),
    version="2.0.0",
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


@app.put("/links/{name}", summary="按成员口配置双端协商：对端身份、主被动角色、通告周期与有效期")
def put_link(name: str, body: LinkIn) -> dict:
    try:
        return store.put_link(name, body.model_dump())
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.patch("/links/{name}", summary="暂停/恢复某一方向的通告，或切换即时补发策略")
def patch_link(name: str, body: LinkPatchIn) -> dict:
    try:
        return store.patch_link(name, body.model_dump())
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/links", summary="双端协商视图：每口的收发拍、对端身份、两个方向的协商状态")
def list_links() -> List[dict]:
    try:
        return store.snapshot()["links"]
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/links/{name}", summary="查看单个口的双端协商状态")
def get_link(name: str) -> dict:
    try:
        snap = store.snapshot()
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    for link in snap["links"]:
        if link["port"] == name:
            return link
    raise HTTPException(status_code=404, detail=f"口 {name} 未配置双端协商")


@app.get("/ports", summary="查看所有成员口的实时判定（自动协商口含两端状态）")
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
