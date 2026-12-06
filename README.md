# LACP 双端协商验收 API

新交换机以被动/主动 LACP 接入后，网管需要确认聚合口能否**自行建组**。本服务为每个成员口
建立一条**双端协商链路**：按口配置模拟对端的系统 ID 与聚合键、本端与对端的主动/被动角色，
以及各自的通告周期与有效期；通告经**本机 UDP 回环**发送，由**虚拟时钟**驱动。
两个方向都协商成功后，该口才作为合格成员参与成组、选出唯一启用组，并在下一拍用 UDP 探针试发。

## 一、协商模型（与需求逐条对应）

1. **按成员口配置双端**：`PUT /links/{name}` 设置模拟对端系统 ID/聚合键、`local_role`、
   `peer_role`、`period_seconds`、`valid_ttl_seconds`、`immediate_partner_update`、
   初始暂停开关与试发目标端口。参数字段说明全部展示在 `/docs`。
2. **主被动**：`active` 端按周期发报；`passive` 端**收到才答**；两端都 passive 时
   **完全静默**（无任何收发拍）。
3. **主动端首条与周期**：主动端在建链当拍发出首条通告，之后按 `period_seconds` 周期发送。
4. **学到对端身份后的当拍补发**：主动端从收到的通告中学习对端**当前**系统 ID 与聚合键；
   若 `immediate_partner_update=true`（默认），同一虚拟时刻立刻补发一份带对端身份的
   通告；为 `false` 则等下一周期通告再带上。两种方式都由自测覆盖。
5. **合格成员（双向核验）**：对每个口分别核验两个方向——
   - 该方向收到的**最近一条通告未过期**（虚拟时刻 `now < last_rx + valid_ttl_seconds`）；
   - 通告的**发送端身份**等于对方**当前**系统 ID 与聚合键；
   - 通告的 **partner 字段**认对了接收方自己的系统 ID 与聚合键。
   两个方向都通过，该口才算合格。任何一端身份/键不符或超期都给出具体原因
   （`GET /ports/{name}`/`GET /links/{name}` 的 `reasons`）。
6. **成组**：合格口按其 (对端系统 ID, 对端聚合键) 成组；组员数 ≥ `min_members` 才启用，
   同时只启用一组（`stable`/`largest` 策略见下）。
7. **下一拍试发**：`POST /evaluate` 让每口排队（`send_at = now + tick_interval`）；
   `POST /clock/advance` 推进虚拟时钟——先驱动协商收发，再对到期条目**实发前再次核验**。
8. **暂停/恢复任一方向**：`PATCH /links/{name}` 置 `local_tx_paused` 或 `peer_tx_paused`。
   停报后不再有新通告，该方向收到的旧通告到期即失去协商资格；**失去资格的口即使已排队
   也不能执行试发**（`blocked`）。恢复（`false`）时立即补发一条，重新参与成组。
9. **手填口共存**：未配置 `PUT /links/{name}` 的口仍可用 `PUT /ports/{name}` 手填通告，
   参与同一套成组/选组/试发逻辑；已被手填覆盖的口不再有协商视图（`/links/{name}` → 404）。
10. **接口分别列出两端**：`GET /links`、`GET /links/{name}` 返回每口的
    `local`/`peer` 两个端点视图，含 `tx_count`、`rx_count`、`tx_ticks`、`rx_ticks`
    （收发拍号，从 0 起）、`last_rx_expires_at`、`learned_partner`、`negotiated`、`reasons`，
    另有每口的 `qualified` 与最近 `recent_audit` 收发留痕。
11. **选组策略**：`stable`（默认）保留仍达标的原启用组，原组不达标才切；`largest` 总选
    成员最多的组，等大按组签名字典序决胜，结果可复现。

## 二、目录结构

```
app/
  main.py     FastAPI 路由与生命周期（启动模拟交换机 UDP 监听线程）
  models.py   Pydantic 请求模型与字段校验（中文描述展示在 /docs）
  lacp.py     纯领域逻辑：手填口判定、成组、选组、排队
  sim.py      双端协商引擎：两端状态、虚拟时钟驱动的 UDP 通告收发、暂停/恢复、双向核验
  state.py    线程安全内存状态：配置/手填通告/协商链路/队列/结果
  probe.py    UDP 试发探针与模拟交换机接收端
tests/
  selftest.py 端到端自测（标准库实现，11 组场景 76 项断言）
docs/TEST_REPORT.md
Dockerfile / docker-compose.yml / requirements.txt
```

## 三、Docker Compose 启动

```bash
docker compose up --build
# API 与交互文档： http://localhost:8000/docs （/ 自动重定向到 /docs）
```

容器内监听 4 个 UDP 端口（9101–9104）模拟四台对端交换机（`PROBE_RX_PORT_SW_A..D`），
用于**试发探针**；协商通告走每端自己的临时回环端口，与这些端口无关。

## 四、接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/config` | 预置本端系统 ID、聚合键、最少成员数、选组策略、拍长 |
| PUT | `/links/{name}` | 按成员口配置双端协商（对端身份、主被动、周期、有效期、补发策略） |
| PATCH | `/links/{name}` | 暂停/恢复本端或对端方向的通告；切换即时补发策略 |
| GET | `/links` / `/links/{name}` | 每口两端收发拍与协商状态 |
| PUT | `/ports/{name}` | 手填/刷新某口对端通告（可与协商口共存） |
| DELETE | `/ports/{name}` | 删除某口（手填通告或协商链路） |
| GET | `/ports` | 各口实时判定（自动口含两端视图，手填口含手填要素） |
| POST | `/evaluate` | 评估、成组、选唯一启用组，排下一拍试发 |
| GET | `/aggregate` | 聚合视图：口判定 / 候选组 / 启用组 / 队列 / 协商链路 |
| POST | `/clock/advance` | 推进虚拟时钟：驱动协商收发并处理到期试发 |
| GET | `/results` | 全部试发结果：实收端标识、拦截原因或被顶替留痕 |
| POST | `/reset` | 清空全部状态（关闭所有协商套接字） |

## 五、快速手工示例（本端主动、对端被动）

```bash
# 1) 预置本端身份，至少 2 口成组
curl -X POST localhost:8000/config -H 'Content-Type: application/json' -d '{
  "local_system_id":"aa:bb:cc:dd:ee:10","local_agg_key":100,
  "min_members":2,"policy":"stable","tick_interval":1}'

# 2) 三口接到 SW-A(00:..:0a)，本端主动、对端被动；主动端学到身份后当拍补发
for p in 1 2 3; do
  curl -X PUT localhost:8000/links/p$p -H 'Content-Type: application/json' -d "{
    \"peer_system_id\":\"00:00:00:00:00:0a\",\"peer_agg_key\":200,
    \"local_role\":\"active\",\"peer_role\":\"passive\",
    \"period_seconds\":1,\"valid_ttl_seconds\":3,
    \"immediate_partner_update\":true,\"probe_port\":910$p}"
done

# 3) 查看两端收发拍与协商状态；4) 评估；5) 推进一拍实发
curl localhost:8000/links
curl -X POST localhost:8000/evaluate
curl -X POST localhost:8000/clock/advance -H 'Content-Type: application/json' -d '{"seconds":1}'
```

## 六、本地运行与自测

```bash
pip install -r requirements.txt
PROBE_RX_PORT_SW_A=9101 PROBE_RX_PORT_SW_B=9102 \
PROBE_RX_PORT_SW_C=9103 PROBE_RX_PORT_SW_D=9104 \
python3 -m uvicorn app.main:app --port 8000
python3 -I tests/selftest.py     # 需先启动服务；仅用标准库
```

自测场景：S0–S5 为原手填口验收（前置校验、正确接线、错接、排队到期、重评顶替、选组策略、
同步位/认错本端）；N1 双被动静默；N2 主动建组（首条/周期/当拍补发/关闭补发/对端主动）；
N3 单向停报与恢复；N4 双端身份核验与手填口共存。详见 `docs/TEST_REPORT.md`。
