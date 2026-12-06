# 实测报告

- 日期：2026-12-06
- 运行环境：Debian 12（bookworm），Python 3.11.2；FastAPI 0.115.6 / Pydantic 2.10.4 / uvicorn 0.34.0
- 运行方式：沙箱内无 Docker 守护进程（`docker` 命令不存在），使用本机 uvicorn 启动
  （与容器同一入口 `app.main:app`，同样以环境变量 `PROBE_RX_PORT_SW_A..D=9101..9104`
  拉起 4 个 UDP 试发监听端口模拟四台交换机）；协商通告走每端自己的临时回环 UDP 端口。
  自测脚本 `tests/selftest.py` 以 `python3 -I` 运行，仅依赖标准库。
- 结果：**76 项断言全部通过，退出码 0**；服务日志中 ERROR / Traceback 计数为 0。

## 1. 自测场景与结论

| 场景 | 构造 | 预期 | 实测 |
| --- | --- | --- | --- |
| S0 前置校验 | 未 `/config` 直接 `/evaluate`；访问 `/docs`、`/openapi.json` | 400；文档可访问且含中文接口说明 | PASS（4 项） |
| S1 手填正确接线 | p1/p2/p3 同对端同键，同步且认对本端，min=2 | 单组三口启用，下一拍（t=1.0）全部 UDP 实发并回报 sim-sw-a/b/c，队列清空 | PASS（8 项） |
| S2 手填错接 | p2 对端另一系统 ID，p3 同系统不同键 | 三口合格但拆成 3 组，无启用组；到点全部 `blocked` | PASS（5 项） |
| S3 排队期间到期 | p1 TTL=0.5，队列发送时刻 t=1.0 | 0.3 拍不触发；1.0 时 p1 因“通告已过期”拦截，p2/p3 实发 | PASS（6 项） |
| S3b 重评顶替 | 拍点前再次 `/evaluate` | 旧条目留痕 `ignored`（原因含“顶替”），新条目到点实发 | PASS（3 项） |
| S4 选组策略 | stable 原组保留/失效切换；largest 2 口组对 3 口组 | 按策略选唯一启用组，仅新组实发 | PASS（6 项） |
| S5 同步位/认对本端 | 未同步、认错本端系统 ID、认错本端键 | 三口不进候选，原因分别正确，全部拦截 | PASS（5 项） |
| **N1 双被动静默** | 两个口 `local_role=passive`、`peer_role=passive` | 两端收发计数全 0（无任何收发拍）；推进 3 拍仍静默；均不合格、无启用组；试发全部拦截 | PASS（6 项） |
| **N2 主动建组** | 本端主动/对端被动，及其他三种组合 | 首条通告在建链当拍发出；被动端同拍应答（应答条数=收报条数）；主动端学到身份后**当拍补发**；周期通告每拍发送；关闭 `immediate_partner_update` 时**下一周期**才带身份并达成；对端主动/本端被动也能达成并成组；两口达标启用、下一拍全部实发 | PASS（14 项） |
| **N3 单向停报恢复** | 短周期/短有效期口，先排队再暂停某一方向 | 停报期间不再产生新发送、资格不自行恢复；到点核验失败 → 已排队试发 `blocked`；恢复某一方向立即补发、重新达成并重新参与成组（三口组） | PASS（14 项） |
| **N4 双端核验/手填共存** | 自动口 p1 + 手填口 p3/p4 同组；p2 接另一台交换机 | 两台不同交换机的口各自成组均不达标；自动口与手填口按同一 (对端系统,对端键) 成组并全部实发；手填覆盖自动口后 `/links/{name}` 返回 404 | PASS（5 项） |

分组明细：S0=4、S1=8、S2=5、S3=6、S3b=3、S4=6、S5=5、N1=6、N2=14、N3=14、N4=5，
合计 76 项，失败 0。

## 2. 关键时序（实测）

双被动（N1）：

```
t=0.0  PUT /links/p1、p2（两端均 passive）
       两端 tx_count=0、rx_count=0，无任何收发拍；/evaluate → 无启用组
t=3.0  advance(3) → 两端仍 tx_count=0；试发条目全部 blocked（“何时核验失败：尚未收到对端通告”）
```

本端主动、对端被动、当拍补发（N2，取自 `GET /links/p1`）：

```
t=0.0  PUT /links/p1（active/passive, period=1, ttl=3, immediate=true）
       local.tx_ticks = [0, 0]   # 首条周期通告 + 学到对端身份后的当拍补发
       peer.rx_ticks  = [0, 0]   # 被动端收到两次
       peer.tx_ticks  = [0, 0]   # 被动端收到才答，两次
       local.learned_partner = SW-A / 200；qualified = true
t=1.0  advance(1) → 到期排队条目全部 sent
t=2,3  advance(2) → 主动端周期发报，拍号 2、3 均出现
```

关闭当拍补发（N2）：

```
t=0.0  immediate_partner_update=false → local.tx_ticks.count(0) == 1（仅周期通告）
t=1.0  advance(1) → 拍 1 的周期通告带上对端身份，qualified 转为 true
```

单向停报（N3）：

```
t=0.0  p1(period=0.5, ttl=0.6) 与 p2 合格，/evaluate → 启用组 [p1,p2]，队列 send_at=1.0
       PATCH p1 {local_tx_paused:true}
t=1.0  advance(1) → p1 blocked（“实发时刻核验失败：本端收报：收到的对端通告已过期、
       对端收报：收到的对端通告已过期”），p2 sent
t=4.0  advance(3) → p1 本端 tx_count 不再增加，qualified 保持 false
       PATCH p1 {local_tx_paused:false} → 立即补发，qualified=true
```

## 3. 手工补充检查

- 参数校验：`local_role=both` → 422；非法系统 ID（`zz`）→ 422；聚合键 70000 → 422；
  `valid_ttl_seconds=0` → 422。
- 路由：`PATCH /links/nope` → 400（提示先 `PUT /links/{name}`）；`GET /links/nope` → 404。
- 文档：`GET /docs` → 200；`GET /` → 307 重定向到 `/docs`；OpenAPI 含
  `LinkIn` / `LinkPatchIn` 两个新模型及 `/links`、`/links/{name}` 路径。
- UDP 失败路径（沿用原手填口）：目标无监听 → `status=blocked`、`reason="UDP 探测失败：timed out"`。
- 直接对 `app.sim` 做引擎级检查（不经 HTTP）：双被动 `tx_count=0`；active/passive 首拍
  收发各两次；暂停后 `qualified=false`，恢复后立即 `true`。

## 4. 交付前改动核对

- 新增 `app/sim.py`（双端协商引擎）；改造 `app/state.py`（自动口/手填口混合）、
  `app/lacp.py`（统一签名的成组与排队）、`app/models.py`（`LinkIn`/`LinkPatchIn`）、
  `app/main.py`（`/links` 路由）、`tests/selftest.py`（S0 标题断言适配 + N1–N4）、
  `README.md`、`docker-compose.yml`（镜像 tag 2.0.0）、`app/__init__.py`。
- 旧 37 项手填口验收断言全部保留并通过（仅 S0 的标题字符串断言按新标题更新）。
- `python3 -m compileall app tests` 通过；`docker-compose.yml` 经 PyYAML 解析通过
  （服务 `lacp-acceptance`，HTTP 8000 + 4 个 UDP 端口映射，healthcheck 探 `/openapi.json`）。
- 服务日志扫描 `ERROR|Traceback` 计数为 0；自测后已调用 `/reset` 清空演示状态。

## 5. 待补项 / 局限

1. **Docker 未实机验证**：当前沙箱没有 dockerd，`docker compose up --build` 未能在本机执行，
   仅完成 Dockerfile/Compose 静态校验；需在有 Docker 的环境补一次构建与容器内自测。
   另：本机 Python 3.11 缺 pip/venv，本次验证把依赖临时装在沙箱私有前缀下运行，
   未改动仓库依赖声明。
2. **协商通告的虚拟同步收发**：通告确实经本机 UDP 回环发出，但发送与接收在同一虚拟时刻
   进程内同步完成（`recvfrom` 带短超时），不模拟真实链路时延、乱序、丢包、重复与 MTU。
3. 状态全部在内存（单进程 + RLock），重启即失；无持久化、无鉴权/多租户隔离。
4. 未实现完整 LACPDU 编解码与 actor 状态机（activity/collecting/distributing 等），
   仅取验收所需要素：系统 ID、聚合键、partner 视图、同步位、周期与有效期。
5. 周期/有效期按口统一配置，两端共用同一值（需求只要求“设置通告周期和有效期”，未要求两端分别设）；
   若现场需两端各自设置，可把 `LinkIn` 拆成本端/对端两组字段。
6. 时钟为纯虚拟时钟，仅由 `/clock/advance` 驱动，无后台自动到期与 wall-clock 对齐；
   暂停后资格并非立即消失，而是等已收到的通告按各自有效期过期（这是 LACP 的常规语义），
   自测按短 TTL 覆盖了该过程。
7. 手填口与自动口同组时，“认对本端”的手填条件沿用原契约（partner 字段 + 同步位），
   与自动口的双向核验在字段上等价，但两套代码路径未合并。
8. 结果日志仅保留最近 1000 条；每口协商留痕保留最近 200 条、收发拍号保留最近 64 条。
