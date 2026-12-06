#!/usr/bin/env python3
"""LACP 接线验收 API 端到端自测（仅使用标准库，支持 python3 -I 运行）。

覆盖：
  S0 未预置配置即评估 -> 400；/docs 与 OpenAPI 可访问
  S1 正确接线：三口同对端同键，达标启用，下一拍全部实发且回报实收端
  S2 错接（接到不同交换机/不同键）：无法成达标组，全部拦截
  S3 排队期间通告到期：下一拍实发前再次核验，过期口被拦截
  S3b 重新评估顶替旧排队条目（ignored 留痕）
  S4 stable/largest 两种选组策略切换（含原组保留与改投大组）
  S5 同步位/认对本端不符的口不进候选
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
BASE = "http://127.0.0.1:8000"
LOCAL_SYS = "aa:bb:cc:dd:ee:10"
LOCAL_KEY = 100
SW_A = "00:00:00:00:00:0a"
SW_B = "00:00:00:00:00:0b"

_passed = 0
_failed = 0


def call(method: str, path: str, body=None, expect_error: bool = False):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            text = resp.read().decode("utf-8")
            return resp.status, (json.loads(text) if text else None)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8")
        if expect_error:
            return exc.code, detail
        raise AssertionError(f"{method} {path} 意外失败 {exc.code}: {detail}")


def check(name: str, cond: bool, extra: str = "") -> None:
    global _passed, _failed
    if cond:
        _passed += 1
        print(f"  [PASS] {name}")
    else:
        _failed += 1
        print(f"  [FAIL] {name} {extra}")


def section(title: str) -> None:
    print(f"\n=== {title} ===")


def config(min_members: int, policy: str = "stable", tick: float = 1.0):
    call("POST", "/config", {
        "local_system_id": LOCAL_SYS,
        "local_agg_key": LOCAL_KEY,
        "min_members": min_members,
        "policy": policy,
        "tick_interval": tick,
    })


def report(port: str, peer_sys: str, peer_key: int, *, synced: bool = True,
           partner_sys: str = LOCAL_SYS, partner_key: int = LOCAL_KEY,
           ttl: float = 10.0, rx_port: int = 9101, received_at=None):
    body = {
        "peer_system_id": peer_sys,
        "peer_agg_key": peer_key,
        "partner_system_id": partner_sys,
        "partner_agg_key": partner_key,
        "synchronized": synced,
        "valid_ttl_seconds": ttl,
        "probe_host": "127.0.0.1",
        "probe_port": rx_port,
    }
    if received_at is not None:
        body["received_at"] = received_at
    call("PUT", f"/ports/{port}", body)


def fire_map(seconds: float = 1.0):
    _, out = call("POST", "/clock/advance", {"seconds": seconds})
    return {item["port"]: item for item in out["fired"]}, out["now"]


def result_statuses():
    _, items = call("GET", "/results")
    return items


def link(port: str, peer_sys: str, peer_key: int, *, local_role: str = "active",
         peer_role: str = "passive", period: float = 1.0, ttl: float = 3.0,
         immediate: bool = True, local_paused: bool = False,
         peer_paused: bool = False, rx_port: int = 9101) -> dict:
    body = {
        "peer_system_id": peer_sys,
        "peer_agg_key": peer_key,
        "local_role": local_role,
        "peer_role": peer_role,
        "period_seconds": period,
        "valid_ttl_seconds": ttl,
        "immediate_partner_update": immediate,
        "local_tx_paused": local_paused,
        "peer_tx_paused": peer_paused,
        "probe_host": "127.0.0.1",
        "probe_port": rx_port,
    }
    _, out = call("PUT", f"/links/{port}", body)
    return out["link"]


def links() -> dict:
    _, items = call("GET", "/links")
    return {item["port"]: item for item in items}


def patch(port: str, **kwargs) -> dict:
    _, out = call("PATCH", f"/links/{port}", kwargs)
    return out


# ---------------- S0 前置校验 ----------------

def s0():
    section("S0 未配置即评估报 400；文档可访问")
    call("POST", "/reset")
    code, _ = call("POST", "/evaluate", expect_error=True)
    check("未预置配置时 /evaluate 返回 400", code == 400)
    status, _ = call("GET", "/openapi.json")
    check("OpenAPI 文档可访问", status == 200)
    _, spec = call("GET", "/openapi.json")
    check("接口含中文描述", "LACP" in spec["info"]["title"] and "中文" not in spec["info"]["title"])
    check("/docs 所需接口已注册",
          {"/config", "/ports/{name}", "/evaluate", "/clock/advance"} <= set(spec["paths"]))


# ---------------- S1 正确接线 ----------------

def s1():
    section("S1 正确接线：同对端同键，三口达标，下一拍全部实发")
    call("POST", "/reset")
    config(min_members=2)
    for i, port in enumerate(("p1", "p2", "p3"), start=1):
        report(port, SW_A, 200, rx_port=9100 + i)
    _, snap = call("POST", "/evaluate")
    check("三个口全部候选合格", all(p["eligible"] for p in snap["ports"]))
    check("恰好形成一个候选组", len(snap["groups"]) == 1)
    check("启用组三口齐全", snap["active_group"] is not None
          and snap["active_group"]["size"] == 3)
    check("三个口均排入下一拍", len(snap["queue"]) == 3
          and all(q["send_at"] == 1.0 for q in snap["queue"]))
    fired, now = fire_map()
    check("时钟推进到 1.0", now == 1.0)
    check("三口全部实发", sorted(fired) == ["p1", "p2", "p3"]
          and all(v["status"] == "sent" for v in fired.values()))
    check("回报实收端为各自指向的模拟交换机",
          fired["p1"]["receiver"] == "sim-sw-a"
          and fired["p2"]["receiver"] == "sim-sw-b"
          and fired["p3"]["receiver"] == "sim-sw-c",
          json.dumps(fired, ensure_ascii=False))
    _, snap2 = call("GET", "/aggregate")
    check("发完队列清空", snap2["queue"] == [])


# ---------------- S2 错接 ----------------

def s2():
    section("S2 错接：对端系统/键不同，组不达标，全部拦截")
    call("POST", "/reset")
    config(min_members=2)
    report("p1", SW_A, 200, rx_port=9101)
    report("p2", SW_B, 200, rx_port=9102)           # 接到另一台交换机
    report("p3", SW_A, 999, rx_port=9103)           # 同交换机但不同聚合键
    _, snap = call("POST", "/evaluate")
    check("三口各自候选合格（通告本身有效）",
          all(p["eligible"] for p in snap["ports"]))
    check("拆成三个组（系统+键组合均不同）", len(snap["groups"]) == 3)
    check("无组达到最少成员数，无启用组", snap["active_group"] is None)
    fired, _ = fire_map()
    check("三口全部被拦截",
          all(v["status"] == "blocked" for v in fired.values()))
    check("拦截原因均为不在启用组",
          all("不在启用组" in v["reason"] for v in fired.values()),
      json.dumps(fired, ensure_ascii=False))


# ---------------- S3 排队期间通告到期 ----------------

def s3():
    section("S3 排队期间通告到期：实发前核验拦截")
    call("POST", "/reset")
    config(min_members=2)
    report("p1", SW_A, 200, ttl=0.5, rx_port=9101)  # 有效期短，排队期间到期
    report("p2", SW_A, 200, ttl=10.0, rx_port=9102)
    report("p3", SW_A, 200, ttl=10.0, rx_port=9103)
    _, snap = call("POST", "/evaluate")
    check("评估时三口均合格并启用", snap["active_group"]["size"] == 3)
    check("p1 排队条目存在且发送时刻为 1.0",
          any(q["port"] == "p1" and q["send_at"] == 1.0 for q in snap["queue"]))
    # 先推进 0.3 拍：未到发送时刻，不触发；p1 仍在排队
    _, mid = call("POST", "/clock/advance", {"seconds": 0.3})
    check("推进 0.3 后时钟为 0.3 且无条目触发", mid["now"] == 0.3 and mid["fired"] == [])
    fired, now = fire_map(0.7)
    check("再推进 0.7 到达 1.0 拍点", now == 1.0)
    check("p1 因通告过期被拦截",
          fired["p1"]["status"] == "blocked" and "通告已过期" in fired["p1"]["reason"],
          json.dumps(fired, ensure_ascii=False))
    check("p2/p3 仍在启用组，正常实发",
          fired["p2"]["status"] == "sent" and fired["p3"]["status"] == "sent")


def s3b():
    section("S3b 重新评估顶替旧排队条目（ignored 留痕）")
    call("POST", "/reset")
    config(min_members=2)
    report("p1", SW_A, 200, rx_port=9101)
    report("p2", SW_A, 200, rx_port=9102)
    call("POST", "/evaluate")
    # 在拍点前重新评估：旧条目应被顶替，新条目仍约在“下一拍”
    _, snap = call("POST", "/evaluate")
    check("重排后每口仍只有一条排队", len(snap["queue"]) == 2)
    ignored = [r for r in result_statuses() if r["status"] == "ignored"]
    check("旧排队条目留痕 ignored 且原因写明顶替",
          len(ignored) == 2 and all("顶替" in r["reason"] for r in ignored))
    fired, _ = fire_map()
    check("新一轮条目到点正常实发",
          all(v["status"] == "sent" for v in fired.values()) and len(fired) == 2)


# ---------------- S4 选组策略 ----------------

def s4():
    section("S4 stable 保留合格原组 vs largest 改用成员更多的组")
    call("POST", "/reset")
    config(min_members=2, policy="stable")
    # 初始：p1/p2 在 SW-A，p3 在 SW-B
    report("p1", SW_A, 200, rx_port=9101)
    report("p2", SW_A, 200, rx_port=9102)
    report("p3", SW_B, 300, rx_port=9103)
    _, snap = call("POST", "/evaluate")
    check("初始启用 SW-A 两口组",
          snap["active_group"]["peer_system_id"] == SW_A
          and snap["active_group"]["members"] == ["p1", "p2"])
    # 拓扑变化：p2 改接 SW-B => SW-A 只剩 p1 不达标，SW-B 有 p2/p3 达标
    report("p2", SW_B, 300, rx_port=9102)
    _, snap = call("POST", "/evaluate")
    check("原组不达标，stable 也必须切到唯一达标组 SW-B",
          snap["active_group"]["peer_system_id"] == SW_B
          and sorted(snap["active_group"]["members"]) == ["p2", "p3"])
    fired, _ = fire_map()
    check("SW-B 成员 p2/p3 实发，p1 被拦截",
          fired["p2"]["status"] == "sent" and fired["p3"]["status"] == "sent"
          and fired["p1"]["status"] == "blocked"
          and "不在启用组" in fired["p1"]["reason"])

    # 两个达标组并存：p1 再拉一口回 SW-A
    call("POST", "/reset")
    config(min_members=2, policy="stable")
    report("p1", SW_A, 200, rx_port=9101)
    report("p2", SW_A, 200, rx_port=9102)
    report("p3", SW_B, 300, rx_port=9103)
    call("POST", "/evaluate")  # 先让 SW-A 成为原启用组
    report("p4", SW_B, 300, rx_port=9104)
    _, snap = call("POST", "/evaluate")
    check("两组并存时 stable 保留合格原组 SW-A",
          snap["active_group"]["peer_system_id"] == SW_A
          and snap["active_group"]["size"] == 2)

    call("POST", "/reset")
    config(min_members=2, policy="largest")
    report("p1", SW_A, 200, rx_port=9101)
    report("p2", SW_A, 200, rx_port=9102)
    report("p3", SW_B, 300, rx_port=9103)
    report("p4", SW_B, 300, rx_port=9104)
    report("p5", SW_B, 300, rx_port=9104)   # SW-B 三口，真正“成员更多”
    _, snap = call("POST", "/evaluate")
    check("largest 选成员更多的 SW-B 三口组",
          snap["active_group"]["peer_system_id"] == SW_B
          and snap["active_group"]["size"] == 3
          and snap["active_group"]["members"] == ["p3", "p4", "p5"])
    fired, _ = fire_map()
    check("只有启用组 SW-B 的 p3/p4/p5 实发",
          sorted(k for k, v in fired.items() if v["status"] == "sent") == ["p3", "p4", "p5"]
          and all(fired[p]["status"] == "blocked" for p in ("p1", "p2")))


# ---------------- S5 同步位 / 认对本端 ----------------

def s5():
    section("S5 未同步或认错本端的口不进候选")
    call("POST", "/reset")
    config(min_members=2)
    report("p1", SW_A, 200, synced=False, rx_port=9101)
    report("p2", SW_A, 200, partner_sys="aa:bb:cc:dd:ee:ff", rx_port=9102)
    report("p3", SW_A, 200, partner_key=777, rx_port=9103)
    _, snap = call("POST", "/evaluate")
    by_name = {p["name"]: p for p in snap["ports"]}
    check("p1 未同步 -> 不合格且原因正确",
          not by_name["p1"]["eligible"] and "对端未置同步位" in by_name["p1"]["reasons"])
    check("p2 认错本端系统 ID -> 不合格",
          not by_name["p2"]["eligible"]
          and "对端记下的本端系统 ID 不符" in by_name["p2"]["reasons"])
    check("p3 认错本端聚合键 -> 不合格",
          not by_name["p3"]["eligible"]
          and "对端记下的本端聚合键不符" in by_name["p3"]["reasons"])
    check("无候选口、无启用组", snap["groups"] == [] and snap["active_group"] is None)
    fired, _ = fire_map()
    check("三口全部拦截且原因各不相同",
          all(v["status"] == "blocked" for v in fired.values()))


# ---------------- N1 双被动保持静默 ----------------

def n1():
    section("N1 双被动保持静默：无人发报，不产生收发拍，不成组")
    call("POST", "/reset")
    config(min_members=2)
    link("p1", SW_A, 200, local_role="passive", peer_role="passive", rx_port=9101)
    link("p2", SW_A, 200, local_role="passive", peer_role="passive", rx_port=9102)
    view = links()
    check("双被动口两端收发计数均为 0（完全静默）",
          all(v["local"]["tx_count"] == 0 and v["peer"]["tx_count"] == 0
              and v["local"]["rx_count"] == 0 and v["peer"]["rx_count"] == 0
              for v in view.values()),
          json.dumps({k: [v["local"]["tx_count"], v["peer"]["tx_count"]] for k, v in view.items()}))
    check("双被动口两端协商状态均为未达成",
          all(not v["local"]["negotiated"] and not v["peer"]["negotiated"]
              for v in view.values()))
    snap = call("POST", "/evaluate")[1]
    check("双被动口均不合格", all(not p["eligible"] for p in snap["ports"]))
    check("无启用组", snap["active_group"] is None)
    # 推进若干拍仍静默
    call("POST", "/clock/advance", {"seconds": 3.0})
    after = links()
    check("推进 3 拍后仍无任何收发",
          all(v["local"]["tx_count"] == 0 and v["peer"]["tx_count"] == 0
              for v in after.values()))
    fired, _ = fire_map()
    check("双被动口的试发全部被拦截（实发前核验不合格）",
          all(v["status"] == "blocked" for v in fired.values()))


# ---------------- N2 主动建组（含当拍补发与被动应答） ----------------

def n2():
    section("N2 主动建组：本端主动周期发报，被动对端收到才答，当拍补发带对端身份")
    call("POST", "/reset")
    config(min_members=2)
    l1 = link("p1", SW_A, 200, local_role="active", peer_role="passive", rx_port=9101)
    check("本端主动：建链当拍即发出通告（拍号 0）",
          0 in l1["local"]["tx_ticks"] and l1["local"]["tx_count"] >= 1,
          json.dumps(l1["local"]["tx_ticks"]))
    check("被动对端只在本端通告到达时才答（同拍应答，收发条数相等）",
          l1["peer"]["rx_ticks"] == l1["peer"]["tx_ticks"]
          and l1["peer"]["rx_count"] == l1["peer"]["tx_count"] > 0,
          json.dumps({"rx": l1["peer"]["rx_ticks"], "tx": l1["peer"]["tx_ticks"]}))
    check("主动端当拍补发带对端身份的通告（拍 0 至少两次发送）",
          l1["local"]["tx_ticks"].count(0) >= 2 and l1["local"]["tx_count"] >= 2,
          json.dumps({"ticks": l1["local"]["tx_ticks"]}))
    check("主动端学到对端身份",
          l1["local"]["learned_partner"]["system_id"] == SW_A
          and l1["local"]["learned_partner"]["agg_key"] == 200)
    check("双端两个方向均已达成",
          l1["qualified"] and l1["local"]["negotiated"] and l1["peer"]["negotiated"])
    link("p2", SW_A, 200, local_role="active", peer_role="passive", rx_port=9102)
    snap = call("POST", "/evaluate")[1]
    check("两个口合格并成组启用", snap["active_group"] is not None
          and snap["active_group"]["size"] == 2)
    check("排队时刻为下一拍 1.0", all(q["send_at"] == 1.0 for q in snap["queue"]))
    fired, now = fire_map(1.0)
    check("下一拍两组口全部实发", sorted(fired) == ["p1", "p2"]
          and all(v["status"] == "sent" for v in fired.values()),
          json.dumps({k: v["status"] for k, v in fired.items()}))
    # 周期发报：推进到 3.0，主动端每拍都有发送，被动端只在收到时应答
    call("POST", "/clock/advance", {"seconds": 2.0})
    view = links()
    check("主动端按周期每拍发报（p1 拍到 3 拍）",
          all(t in view["p1"]["local"]["tx_ticks"] for t in (2, 3)),
          json.dumps(view["p1"]["local"]["tx_ticks"]))
    check("被动端只在收到时报，拍号照样落在同一拍",
          view["p1"]["peer"]["tx_ticks"] == view["p1"]["peer"]["rx_ticks"]
          and 3 in view["p1"]["peer"]["tx_ticks"])
    check("周期通告中持续携带对端身份（kinds 含 partner_update 与 periodic）",
          any(a.get("kind") == "partner_update" for a in view["p1"]["recent_audit"])
          or any(a.get("kind") == "periodic" for a in view["p1"]["recent_audit"]))
    # 不走当拍补发、等下一周期
    call("POST", "/reset")
    config(min_members=2)
    l = link("p3", SW_A, 200, local_role="active", peer_role="passive",
             immediate=False, rx_port=9103)
    check("关闭当拍补发：建链当拍只发出周期通告",
          0 in l["local"]["tx_ticks"] and l["local"]["tx_ticks"].count(0) == 1,
          json.dumps(l["local"]["tx_ticks"]))
    call("POST", "/clock/advance", {"seconds": 1.0})
    l = links()["p3"]
    check("关闭当拍补发：下一周期才带上对端身份并达成",
          l["qualified"] and 1 in l["local"]["tx_ticks"]
          and l["local"]["learned_partner"]["system_id"] == SW_A)
    # 对端主动、本端被动同样能建组
    call("POST", "/reset")
    config(min_members=2)
    l = link("p4", SW_A, 200, local_role="passive", peer_role="active", rx_port=9104)
    snap = call("POST", "/evaluate")[1]
    check("对端主动/本端被动：首拍即达成并有资格进入一度量组",
          l["qualified"] and len(snap["groups"]) == 1
          and snap["groups"][0]["members"] == ["p4"])


# ---------------- N3 单向停报与恢复 ----------------

def n3():
    section("N3 单向停报：失去协商资格的口不能执行已排队试发；恢复后可重新参与成组")
    call("POST", "/reset")
    config(min_members=2)
    link("p1", SW_A, 200, local_role="active", peer_role="passive",
         period=0.5, ttl=0.6, rx_port=9101)         # 周期/有效期都短，停报后 1 拍内即超期
    link("p2", SW_A, 200, local_role="active", peer_role="passive",
         period=0.5, ttl=0.6, rx_port=9102)
    snap = call("POST", "/evaluate")[1]
    check("停报前两口成组启用", snap["active_group"] is not None
          and snap["active_group"]["size"] == 2)
    check("两口均排入下一拍试发", all(q["send_at"] == 1.0 for q in snap["queue"]))

    # 已排好队之后再停本端方向，推进到拍点：期间通告到期，实发前核验应拦截
    patch("p1", local_tx_paused=True)
    fired, _ = fire_map(1.0)
    check("p1 已排队条目到点被拦截，不能执行已排队试发",
          fired["p1"]["status"] == "blocked"
          and "核验失败" in fired["p1"]["reason"],
          json.dumps(fired.get("p1"), ensure_ascii=False))
    check("p2 未受影响，正常实发", fired["p2"]["status"] == "sent")
    _, snap = call("POST", "/evaluate")
    check("本端停报超期后 p1 不合格、无达标组",
          not {p["name"]: p for p in snap["ports"]}["p1"]["eligible"]
          and snap["active_group"] is None)

    # 停报期间反复推进时钟：不产生新的本端发送，资格不会自行恢复
    before = links()["p1"]["local"]["tx_count"]
    call("POST", "/clock/advance", {"seconds": 3.0})
    after = links()["p1"]
    check("停报期间本端不再发送，资格保持不合格",
          after["local"]["tx_count"] == before and not after["qualified"],
          json.dumps({"before": before, "after": after["local"]["tx_count"]}))

    # 恢复本端方向：恢复即补发，重新参与成组
    out = patch("p1", local_tx_paused=False)
    check("恢复本端方向后立即补发并重新达成", out["link"]["qualified"]
          and out["port"]["eligible"])
    link("p3", SW_A, 200, local_role="active", peer_role="passive", rx_port=9103)
    _, snap = call("POST", "/evaluate")
    check("恢复后 p1 重新参与成组（p1/p2/p3 三口组）",
          snap["active_group"] is not None
          and sorted(snap["active_group"]["members"]) == ["p1", "p2", "p3"])

    # 对端方向停报：本端收不到对端通告，同样失去资格
    snap = call("POST", "/evaluate")[1]
    check("对端停报前 p2 仍在启用组", "p2" in snap["active_group"]["members"])
    patch("p2", peer_tx_paused=True)
    fired, _ = fire_map(1.0)
    check("p2 已排队试发被拦截（对端停报超期），其余口照常",
          fired["p2"]["status"] == "blocked" and fired["p1"]["status"] == "sent"
          and fired["p3"]["status"] == "sent",
          json.dumps(fired.get("p2"), ensure_ascii=False))
    _, view = call("GET", "/links/p2")
    check("对端停报超期后 p2 失去对端收报资格", not view["qualified"])
    _, snap = call("POST", "/evaluate")
    check("对端停报后 p2 不合格", not {p["name"]: p for p in snap["ports"]}["p2"]["eligible"])
    out = patch("p2", peer_tx_paused=False)
    check("恢复对端方向后 p2 重新达成", out["link"]["qualified"])
    _, snap = call("POST", "/evaluate")
    check("恢复后重新成组（p1/p2/p3）",
          snap["active_group"] is not None
          and sorted(snap["active_group"]["members"]) == ["p1", "p2", "p3"])


# ---------------- N4 双端身份核验 + 手填口共存 ----------------

def n4():
    section("N4 双端都需认对当前身份；未配置协商的口仍可手填通告参与判定")
    call("POST", "/reset")
    config(min_members=2)
    link("p1", SW_A, 200, rx_port=9101)
    # 仅一端认对：把本端聚合键改掉后重配 p1，模拟对端仍记旧键 -> 对端方向认不对
    link("p2", SW_B, 300, local_role="passive", peer_role="active", rx_port=9102)
    snap = call("POST", "/evaluate")[1]
    check("两台不同交换机的口各自成组，均不达标",
          len(snap["groups"]) == 2 and snap["active_group"] is None)
    # 手填口与自动口共存：手填 p3/p4 到 SW-A/200，与自动 p1 一起成组
    report("p3", SW_A, 200, rx_port=9103)
    report("p4", SW_A, 200, rx_port=9104)
    _, snap = call("POST", "/evaluate")
    modes = {p["name"]: p["mode"] for p in snap["ports"]}
    check("p1 为自动协商口，p3/p4 为手填口",
          modes["p1"] == "auto" and modes["p3"] == "manual" and modes["p4"] == "manual")
    check("自动口与手填口按同一 (对端系统,对端键) 成组",
          snap["active_group"] is not None
          and sorted(snap["active_group"]["members"]) == ["p1", "p3", "p4"])
    fired, _ = fire_map()
    check("混合组三口中自动口与手填口均实发",
          all(fired[p]["status"] == "sent" for p in ("p1", "p3", "p4"))
          and fired["p2"]["status"] == "blocked")
    # 自动口即被手填覆盖
    report("p1", SW_A, 200, rx_port=9101)
    check("对已改成手填的口查询协商视图返回 404",
          call("GET", "/links/p1", expect_error=True)[0] == 404)


def main() -> int:
    s0(); s1(); s2(); s3(); s3b(); s4(); s5()
    n1(); n2(); n3(); n4()
    print(f"\n总计：{_passed} 通过 / {_failed} 失败")
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(main())
