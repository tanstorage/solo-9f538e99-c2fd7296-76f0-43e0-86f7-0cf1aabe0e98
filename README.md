# LACP 接线验收 API

聚合口的三根上联线可能接到了不同交换机。本服务用 FastAPI 模拟 LACP 接线验收流程：
录入各成员口收到的对端 LACP 通告，按协议要素判定候选口、成组、选出唯一启用组，
并通过「下一拍试发 + 虚拟时钟」机制，用本地 UDP 探针验证届时仍在启用组的口能否实发。

## 一、验收规则（与需求逐条对应）

1. **预置本端身份**：`POST /config` 预置本端系统 ID、本端聚合键、最少成员数与选组策略。
2. **录入对端通告**：`PUT /ports/{name}` 为每个口录入
   对端系统 ID、对端聚合键、**对端记下的本端系统 ID 与聚合键**、同步位、有效期（TTL）。
3. **候选三条件（全部满足）**：
   - 通告未过期（虚拟时钟 `now < received_at + ttl`）；
   - 对端同步位 `synchronized=true`；
   - 对端通告中记下的本端系统 ID 与聚合键与预置完全一致（认对本端）。
4. **成组**：对端系统 ID **且** 对端聚合键都相同的口才可同组（接到不同交换机即拆组）。
5. **启用**：组成员数 ≥ 最少成员数才达标；**同一时刻只启用一组**。
6. **选组策略（多组达标时）**：
   - `stable`（默认）：合格的原启用组保留；原组不达标时选成员最多的达标组；
   - `largest`：总是改用成员最多的达标组；成员数相同按 (对端系统 ID, 键) 字典序决胜，结果可复现。
7. **下一拍试发**：`POST /evaluate` 后，每个口在「当前虚拟时间 + 一拍」处排队（每口至多一条，重复评估顶替并留痕 `ignored`）。
8. **推进时钟实发**：`POST /clock/advance` 推进虚拟时钟；到期条目在**实发前再次核验**——
   只有届时通告仍有效、仍合格、且仍在启用组的口才真正发出本地 UDP 探测，
   其余一律 `blocked` 并给出拦截原因；UDP 无应答同样记为拦截。
9. **结果回报**：实发成功回报模拟对端交换机的实收端标识（`sim-sw-a` 等），失败回报具体原因，见 `GET /results`。

## 二、目录结构

```
app/
  main.py     FastAPI 路由与生命周期（启动 UDP 监听线程）
  models.py   Pydantic 请求模型与字段校验（中文描述展示在 /docs）
  lacp.py     纯领域逻辑：候选判定、成组、选组、排队
  state.py    线程安全内存状态：配置/通告/队列/结果、评估与时钟推进
  probe.py    UDP 探针收发：后台监听多端口模拟多台对端交换机
tests/
  selftest.py 端到端自测（标准库实现，7 组场景 37 项断言）
Dockerfile
docker-compose.yml
requirements.txt
docs/TEST_REPORT.md
```

## 三、Docker Compose 启动

```bash
docker compose up --build
# API 与交互文档： http://localhost:8000/docs  （/ 自动重定向到 /docs）
```

容器内同时监听 4 个 UDP 端口（9101–9104），模拟四台对端交换机，
由环境变量 `PROBE_RX_PORT_SW_A..D` 指定；口录入时用 `probe_port` 指向它实际接到的“交换机”。

## 四、接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/config` | 预置本端系统 ID、聚合键、最少成员数、选组策略、拍长 |
| PUT | `/ports/{name}` | 录入/刷新某口的对端 LACP 通告 |
| DELETE | `/ports/{name}` | 删除某口通告 |
| GET | `/ports` | 各口实时判定（合格与否、原因、是否在启用组） |
| POST | `/evaluate` | 评估候选、成组、选唯一启用组，排下一拍试发队列 |
| GET | `/aggregate` | 聚合视图：口判定 / 候选组 / 启用组 / 队列 |
| POST | `/clock/advance` | 推进虚拟时钟，处理到期试发（实发或拦截） |
| GET | `/results` | 全部试发结果：实收端标识或拦截原因 |
| POST | `/reset` | 清空全部状态 |

## 五、快速手工示例

```bash
# 1) 预置：本端 aa:bb:cc:dd:ee:10 / 键 100，至少 2 口成组
curl -X POST localhost:8000/config -H 'Content-Type: application/json' -d '{
  "local_system_id":"aa:bb:cc:dd:ee:10","local_agg_key":100,
  "min_members":2,"policy":"stable","tick_interval":1}'

# 2) 三口都接到 SW-A(00:...:0a)、对端键 200，且对端正确记下本端
for p in 1 2 3; do
  curl -X PUT localhost:8000/ports/p$p -H 'Content-Type: application/json' -d "{
    \"peer_system_id\":\"00:00:00:00:00:0a\",\"peer_agg_key\":200,
    \"partner_system_id\":\"aa:bb:cc:dd:ee:10\",\"partner_agg_key\":100,
    \"synchronized\":true,\"valid_ttl_seconds\":10,\"probe_port\":910$p}"
done

# 3) 评估并约下一拍；4) 推进一拍实发 UDP 探测
curl -X POST localhost:8000/evaluate
curl -X POST localhost:8000/clock/advance -H 'Content-Type: application/json' -d '{"seconds":1}'
```

## 六、本地（非 Docker）运行与自测

```bash
pip install -r requirements.txt
PROBE_RX_PORT_SW_A=9101 PROBE_RX_PORT_SW_B=9102 \
PROBE_RX_PORT_SW_C=9103 PROBE_RX_PORT_SW_D=9104 \
python3 -m uvicorn app.main:app --port 8000
python3 -I tests/selftest.py     # 需先启动服务；仅用标准库
```

自测场景：S0 前置校验与文档、S1 正确接线三口实发、S2 错接拆组全拦截、
S3 排队期间通告到期、S3b 重评顶替留痕、S4 stable/largest 选组、S5 未同步/认错本端。

## 七、待补项（见 docs/TEST_REPORT.md 末尾）

- 状态仅存内存，重启即失，无持久化与鉴权；
- 未实现真实 LACP 报文（PDU）收发与 actor/partner 全字段，仅取验收所需要素；
- UDP 探针为同机回环模拟，未模拟真实链路时延/乱序/重复；
- 时钟为纯虚拟时钟，未与 wall clock 联动，无后台自动到期任务；
- 未做水平扩展/多副本一致性；
- 当前沙箱无 Docker 守护进程，Compose 配置仅做静态校验，未实机构建运行。
