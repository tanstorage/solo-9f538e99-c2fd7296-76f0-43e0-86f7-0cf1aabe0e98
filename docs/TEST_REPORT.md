# 实测报告

- 日期：2026-12-06
- 运行环境：Debian 12（bookworm），Python 3.11.2；FastAPI 0.115.6 / Pydantic 2.10.4 / uvicorn 0.34.0
- 运行方式：沙箱内无 Docker 守护进程，使用本机 uvicorn 启动（与容器同一入口 `app.main:app`，
  同样以环境变量 `PROBE_RX_PORT_SW_A..D=9101..9104` 拉起 4 个 UDP 监听线程模拟四台交换机）；
  自测脚本 `tests/selftest.py` 以 `python3 -I` 运行，仅依赖标准库。
- 结果：**37 项断言全部通过，退出码 0**；服务日志无 ERROR/TRACEBACK。

## 1. 自测场景与结论

| 场景 | 构造 | 预期 | 实测 |
| --- | --- | --- | --- |
| S0 前置校验 | 未 `/config` 直接 `/evaluate`；访问 `/docs`、`/openapi.json` | 400；文档可访问且含中文接口说明 | PASS（4 项） |
| S1 正确接线 | p1/p2/p3 同对端 `00:..:0a`、同键 200，同步且认对本端，min=2 | 单组三口启用，下一拍（t=1.0）三口全部 UDP 实发，回报 sim-sw-a/b/c，队列清空 | PASS（8 项） |
| S2 错接 | p2 对端为另一系统 ID，p3 同系统但不同键 | 三口各自合格但拆成 3 组，无组达 min=2，无启用组；到点全部 `blocked`，原因为“届时已不在启用组” | PASS（5 项） |
| S3 排队期间通告到期 | p1 TTL=0.5，队列发送时刻 t=1.0；先推进 0.3 再推进 0.7 | 0.3 拍不触发；到 1.0 时 p1 因“通告已过期”拦截，p2/p3 正常实发 | PASS（6 项） |
| S3b 重新评估顶替 | 拍点前再次 `/evaluate` | 旧排队条目留痕 `ignored`（原因含“顶替”），新条目到点正常实发 | PASS（3 项） |
| S4 选组策略 | stable：原组失效后切换；两组并存保留原组。largest：2 口组对 3 口组 | stable 保留合格原组、原组不达标才切；largest 改用 3 口组，仅新组成员实发，旧组成员拦截 | PASS（6 项） |
| S5 同步位/认对本端 | 分别构造未同步、认错本端系统 ID、认错本端键 | 三口均不进候选，原因分别正确；无组无启用；全部拦截 | PASS（5 项） |

## 2. 手工补充检查

- 参数校验：非法系统 ID（非 MAC 形式）→ HTTP 422；聚合键 70000（越界）→ HTTP 422。
- 文档：`GET /docs` → 200；`GET /` → 307 重定向到 `/docs`。
- UDP 失败路径：口指向无监听的 127.0.0.1:9999，到点实发超时，结果为
  `status=blocked`、`reason="UDP 探测失败：timed out"`，同组另一口仍正常 `sent`。
- 拦截原因全集（实测出现）：`通告已过期`、`对端未置同步位`、
  `对端记下的本端系统 ID 不符`、`对端记下的本端聚合键不符`、
  `届时已不在启用组，试发被拦截`、`口已被删除，无有效通告`、`UDP 探测失败：...`。

## 3. 关键时序（S3 实测）

```
t=0.0  PUT p1(ttl=0.5) p2/p3(ttl=10) → POST /evaluate
       启用组=[p1,p2,p3]，队列 send_at 均为 1.0
t=0.3  advance(0.3)  → fired=[]（未到拍点，p1 仍在排队，此刻尚未过期）
t=1.0  advance(0.7)  → p1 blocked(通告已过期)；p2、p3 sent
```

说明：评估只负责“约下一拍”，实发资格在时钟推进到点时按**当时**的通告与启用组重新核验，
因此排队期间通告到期不会漏网。

## 4. 交付前改动核对

- `python3 -m compileall app tests` 编译通过；
- `docker-compose.yml` 经 YAML 解析校验通过（服务 `lacp-acceptance`，4 个 UDP 端口映射）；
- 服务端日志扫描 error/traceback/exception 计数为 0；
- 自测后已调用 `/reset` 清空演示状态。

## 5. 待补项 / 局限

1. **Docker 未实机验证**：当前沙箱没有 dockerd，`docker compose up --build` 未能在本机执行，
   仅完成 Dockerfile/Compose 静态校验；需在有 Docker 的环境补一次构建与容器内自测。
2. 状态全部在内存（单进程 + RLock），重启即失；无持久化、无鉴权/多租户隔离。
3. 未实现真实 LACPDU 编解码与 actor 状态机（activity/collecting/distributing 等），
   仅取验收所需要素（系统 ID、键、同步位、TTL、partner 视图）。
4. UDP 探针为同机回环模拟，未模拟真实链路时延、乱序、重复与 MTU 限制。
5. 时钟为纯虚拟时钟，只能由 `/clock/advance` 驱动，无后台自动到期与 wall-clock 对齐。
6. 选组决胜在等大组时按组签名字典序，策略可再按现场运维约定调整。
7. 结果日志仅保留最近 1000 条，无分页/导出。
