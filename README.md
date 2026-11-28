# 支路复电 API

机柜停电后，值班员在一条支路的电流上限内逐个恢复服务器。本服务用 FastAPI
维护支路额度：先设置上限，再按插座提交启动峰值/稳态电流，随时查询各插座进度与
支路余量。换装服务器后，还可以让共用记录仪实测一次启动峰值，与申报值核对。

## 额度规则（实现要点）

1. **先设上限**：`PUT /branch/limit`。未设上限时上电请求返回 `409 branch_limit_not_set`。
2. **按峰值占额**：从发起上电（命令发出）那一刻起，立刻按 `peak_amps` 占用支路额度。
3. **回执超时照占**：如果 PDU 上电回执超时/连接中断，而插座仍显示断开，状态为
   `ack_timeout`，峰值额度**继续占用**——命令仍可能执行，不能假设失败。
4. **确认稳定后改计稳态**：仅当 PDU 报告插座已带电且 `stable=true`，且该插座最新
   命令就是本次命令时，才把占用从峰值降为 `steady_amps`，状态变为 `stable`。
5. **确认未执行才全额退回**：仅当 PDU 明确返回命令 `terminal=true` 且
   `executed=false`（包括轮询命令记录后得知）时，释放全部额度，状态
   `released_not_executed`。此状态不占用额度，可重新发起新的上电尝试。
6. **有额度就放行**：只要当前剩余额度够本次峰值，即使前面有插座在
   `waiting_capacity` 排队，或有插座处于 `ack_timeout` / `starting`，也立即上电。
7. **重复申请只回原进度**：插座处于 `waiting_capacity`、`waiting_recorder`、
   `starting`、`ack_timeout` 或 `stable` 时再次提交，返回 `200` 和**原有进度**，
   不重复占额、不重复下发命令。
8. **额度不足时排队**：默认 `wait_for_capacity=true` 进入 `waiting_capacity`（不占额）；
   置 `false` 则立即返回 `409 insufficient_capacity`，且不留任何记录。
9. **上限不能低于已占额度**：返回 `409 limit_below_usage`，避免出现负余量。

## 测峰规则（共用记录仪）

换装服务器后，值班员要拿一次实测结果核对申报的启动峰值。上电申请带
`"measure_peak": true` 即可，结果按上电指令号查询
（`GET /measurements/{command_id}`），并标出是否超过申报值
（`exceeds_declared`）。

1. **两个条件都满足才出令**：测峰命令要等支路余量够**且**共用记录仪空闲才下发；
   等待期间额度、记录仪**都不占**（`waiting_recorder`，`reserved_amps=0`）。
   普通上电仍只看支路余量，记录仪忙不影响它放行。
2. **出令即挂记录仪**：命令发出时记录仪挂到该指令上；回执丢失（`ack_timeout`）
   也照挂，与峰值额度同理——结果未定前不假设仪器空闲。
3. **交接要正向证据**：只有测量会话确认**采样已结束**（`finalizing`/`ready`）、
   **采样被中断**（`interrupted`），或原指令确认**终态且从未执行**，才把记录仪
   交给下一台。插座先报 `stable` 不算数——稳定信号不代表仪器采样完成。
4. **峰值回包可以迟于交接**：记录仪在 `finalizing` 就已放行，峰值回报随后到达时
   仍归原指令号，按指令号查询即可拿到。
5. **采样中断即无有效峰值**：`state=interrupted`、`valid_peak=false`、
   `measured_peak_amps=null`，记录仪立即放行下一台。
6. **不等待就拒绝**：`wait_for_capacity=false` 时若记录仪忙，返回
   `409 recorder_busy`，不留记录。

## 状态机

| 状态 | 含义 | 占用额度 |
| --- | --- | --- |
| `waiting_capacity` | 已受理，额度不足，命令未下发 | 0 |
| `waiting_recorder` | 额度够但记录仪忙，命令未下发 | 0（也不占记录仪） |
| `starting` | 命令已下发，等待回执或等待稳定 | `peak_amps` |
| `ack_timeout` | 回执丢失/超时，结果未定 | `peak_amps` |
| `stable` | PDU 确认带电且稳定 | `steady_amps` |
| `released_not_executed` | PDU 确认终态且未执行 | 0 |

测量进度（`measurement_state`，仅 `measure_peak=true` 时有意义）：

| 状态 | 含义 | 记录仪 |
| --- | --- | --- |
| `pending` | 已受理，等额度或记录仪，命令未下发 | 不占 |
| `unknown` | 命令已发，尚无会话证据（如回执丢失） | 占用 |
| `sampling` | 采样进行中 | 占用 |
| `finalizing` | 采样结束，峰值回报未到达 | 已释放 |
| `ready` | 实测峰值已出（`measured_peak_amps`） | 已释放 |
| `interrupted` | 采样中断，无有效峰值 | 已释放 |
| `not_executed` | 指令终态未执行，从未采样 | 已释放 |

服务内部有后台协调器按 `RECONCILE_INTERVAL_S` 轮询 PDU 插座状态、命令记录与
测量会话；额度释放/降档或记录仪空闲后会自动按先来后到唤醒排队插座。

## API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `PUT` | `/branch/limit` | 设/改支路上限，body `{"limit_amps": 20}` |
| `GET` | `/branch` | 支路汇总：已用、剩余、峰值/稳态占用、排队插座、记录仪占用、全部插座进度 |
| `POST` | `/outlets/{outlet_id}/power-on` | 上电申请，body `{"peak_amps": 9, "steady_amps": 3, "wait_for_capacity": true, "measure_peak": true}` |
| `GET` | `/outlets/{outlet_id}` | 单个插座进度（含测量进度与实测峰值） |
| `GET` | `/outlets` | 所有插座进度 |
| `GET` | `/measurements/{command_id}` | 按上电指令号查测量进度、实测峰值、是否超申报值 |
| `GET` | `/healthz` | 健康检查 |

`POST` 状态码：`202` 新建申请；`200` 重复申请、返回原进度；`409` 未设上限 /
额度不足 / 记录仪忙且不等待 / 上限低于已占额度；`404` 查询不存在的插座或指令号。

交互式文档：服务启动后访问 `http://localhost:8000/docs`。

## 用 Docker Compose 启动

```bash
docker compose up --build -d
docker compose ps
curl -s localhost:8000/healthz      # {"status":"ok"}
curl -s localhost:8001/healthz      # PDU 替身
```

- `restoration`：复电 API，`localhost:8000`
- `pdu-stub`：本地 PDU 替身，`localhost:8001`，可模拟延迟上电、回执丢失、命令被拒、
  峰值采样（可配置样例电流、中断采样、延迟回报峰值）

演示脚本（需要先启动 Compose）：

```bash
python examples/demo.py
```

脚本依次演示：延迟上电（峰值→稳态）、回执丢失但仍占峰值、回执丢失且命令被拒后
全额退回、在别的插座排队/回执超时时并行放行、实测峰值对照申报值、记录仪交接与
迟到的峰值回报、采样中断标为无有效峰值。

手动调用示例见 [examples/API.md](examples/API.md)。

### PDU 替身用法

```bash
# 让 A1 延迟 1.5s 上电，再 0.5s 后稳定
curl -X PUT localhost:8001/pdu/outlets/A1/settings \
  -H 'content-type: application/json' \
  -d '{"mode":"ok","power_on_delay_s":1.5,"stable_delay_s":0.5}'

# 回执丢失（命令仍会执行）
curl -X PUT localhost:8001/pdu/outlets/B1/settings \
  -H 'content-type: application/json' \
  -d '{"mode":"lost_ack","ack_delay_s":30,"power_on_delay_s":2}'

# 回执丢失且命令被拒（终态未执行）
curl -X PUT localhost:8001/pdu/outlets/C1/settings \
  -H 'content-type: application/json' \
  -d '{"mode":"lost_ack_rejected"}'

# 测峰：带电后按 0.15s 间隔回放样例电流，峰值取最大值
curl -X PUT localhost:8001/pdu/outlets/E1/settings \
  -H 'content-type: application/json' \
  -d '{"sample_amps":[1.2,5.1,9.4,6.0,3.1],"sample_interval_s":0.15}'

# 测峰：采样结束后 2s 才回报峰值（峰值回包迟于记录仪交接）
curl -X PUT localhost:8001/pdu/outlets/F1/settings \
  -H 'content-type: application/json' \
  -d '{"sample_amps":[2.0,8.6],"sample_interval_s":0.3,"peak_report_delay_s":2.0}'

# 测峰：回放 2 个样本后中断（无有效峰值）
curl -X PUT localhost:8001/pdu/outlets/H1/settings \
  -H 'content-type: application/json' \
  -d '{"sample_amps":[1.0,8.0,9.0,4.0],"interrupt_after_samples":2}'

# 查看记录仪当前挂在哪台插座 / 某次测量会话
curl -s localhost:8001/pdu/recorder
curl -s localhost:8001/pdu/measurements/<command_id>
```

## 测试与自测

```bash
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

测试用进程内 PDU 替身覆盖：峰值占额与稳态降档、排队与唤醒、重复申请幂等、
回执丢失/拒绝、PDU 不可达时保持峰值、并发申请不超限、外部命令干扰，以及测峰：
实测峰值与超申报标记、记录仪串行交接（等待期间两样都不占）、普通上电不受记录仪
影响、采样中断无有效峰值、回执丢失/插座先报稳定时仍等采样确认、峰值回报迟于交接
仍归原指令、终态未执行释放记录仪。

## 配置（环境变量）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `PDU_BASE_URL` | `http://localhost:8001` | PDU 地址 |
| `PDU_ACK_TIMEOUT_S` | `1.0` | 上电回执等待时间 |
| `PDU_HTTP_TIMEOUT_S` | `2.0` | 状态/命令查询超时 |
| `RECONCILE_INTERVAL_S` | `0.1` | 后台协调周期 |
| `ENABLE_ADMIN_RESET` | 关闭 | 开启 `POST /admin/reset`（仅供演示/测试） |

## 已知限制 / 剩余工作

- 额度、测量结果与记录仪占用只存在内存中，进程重启后丢失；生产需要持久化（并考虑
  多副本下的单写者或分布式锁）。多副本时记录仪归属也需要共享锁，否则两个副本可能
  同时出令（PDU 会以 `recorder_busy` 拒绝后到者，服务会重新排队，但应避免）。
- 当前是“单支路 + 单台记录仪”模型；多支路/多机柜/多台记录仪需要把额度键与记录仪
  键扩展为资源 ID。
- 排队没有超时/取消接口，长期排队的插座需要人工处理；可按需增加 `DELETE`。
- 采样中断后没有重测入口：插座已进入 `stable`，重复申请只回原进度。可按需增加
  “仅重测”的指令类型或允许稳定插座重新申请测峰。
- 记录仪交接依赖 PDU 的测量会话查询（`/pdu/measurements/{command_id}`）；若真实
  仪器不支持会话级查询，服务将一直保守占用记录仪，需要改用仪器空闲信号或人工确认
  作为正向证据。
- 未处理“上电后需人工驳接”的物理确认，只依赖 PDU 的 `stable` 信号。
- 回执超时后的判定依赖 PDU 提供命令级状态查询；若真实 PDU 不支持，需要改用
  电流采样或人工确认作为正向证据。
