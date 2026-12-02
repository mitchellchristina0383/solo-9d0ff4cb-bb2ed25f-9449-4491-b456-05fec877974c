# 巡检相机低速链路联调 API

巡检相机图像经低速链路回传时的联调服务：可在一幅图像传输到一半时插入对时帧、修改图像分段上限，接收机仍能按段头拼齐并交付原图。所有时刻与字节都是**确定性模拟**，便于联调复现。

交互式文档：`http://localhost:8000/docs`。

## 启动

```bash
docker compose up --build -d
# 打开 http://localhost:8000/docs，执行 POST /demo/run 即可一键复现联调场景
docker compose down
```

本地（无 Docker）：

```bash
python3 -m pip install -r requirements.txt
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

测试与自测脚本：

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m pytest                                  # 40 项测试
python3 scripts/self_check.py http://127.0.0.1:8000  # 对运行中的实例做实盘自检
```

## 在 /docs 演示重复提交与查图

1. `POST /images` 用**同一段 `content_base64`** 连发 2~3 次（`name` 可不同）。
   每次返回不同的 `image_id`、递增的 `enqueue_order` 与 `queued_position`。
2. `GET /state` 看 `payload_store`：`unique_payloads=1`、`payload_bytes_held`
   只等于该图字节数，`image_references` 等于提交次数。
3. `POST /segment-limit`（如 `{"limit": 12}`）后 `POST /advance`（如 `{"ms": 200}`）
   推到交付；再 `GET /images/{id}`：每幅都有自己的段号/段头与 `delivered_ms`，
   `payload_shared` 相同（同一个 SHA-256 载荷键）。
4. 查图时另起一次 `POST /advance`（如 `{"ms": 12}`）停在半程，`GET /images/{id}`
   的 `data_bytes_assembled` 只累计**已收完的段**，`received_sha256` 是这段前缀的
   SHA-256，`content_base64` 为 `null`；收齐校验通过后才返回整图。
5. `POST /reset` 后再看 `/state`：`unique_payloads=0`、`payload_bytes_held=0`。

## 链路模型

| 规则 | 实现 |
| --- | --- |
| 带宽 | 每模拟毫秒传 1 字节（`BYTES_PER_MS = 1`） |
| 段头 | 每段 2 字节，大端：bit15 = 末段标志，bit14..0 = 零起段序号 |
| 占线上限 | `segment_limit` 计的是**整段**占线字节 = 2 字节段头 + 数据；数据容量 `limit - 2` |
| 下限退回 | `limit < 3`（装不下段头和 1 字节数据）时**不生效**，返回 `applied=false` + `reason`，原值保持不变；`limit > 4096` 同样退回 |
| 正在发的段 | 按开始时的长度照常发完，改上限不截断它 |
| 对时帧 | 无段头；在每个帧边界**优先**发送；同类 FIFO |
| 图像排队 | 图像按入队顺序逐幅发送，同一幅内段号连续；同类 FIFO |
| 改上限生效点 | 下一次**切新段**时；剩余图像字节按新上限续切 |
| 收端交付 | 按实收段头解析段号/末段标志，序号连续且拼齐后校验 SHA-256，一致才 `delivered` |
| 载荷共享 | 原图、已交付整图、历史图段共用**一份**内容寻址载荷；收发中间缓冲为临时对象 |

时钟只在 `POST /advance` 推进；未推进时链路停在当前帧边界，入队/改上限/插入对时帧都不消耗时间。

## 端点

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| POST | `/images` | 送入一幅原图（base64 内容，1..32768 字节），入队 |
| POST | `/sync` | 插入对时帧（base64 内容，1..256 字节），可随时插入 |
| POST | `/segment-limit` | 修改分段上限（含段头，最小 3）；不合法则退回 |
| POST | `/advance` | 推进模拟时钟 `ms` 毫秒 |
| GET | `/state` | 时钟、上限、队列深度、在发帧、计数 |
| GET | `/received` | 每个帧的实收字节数、首/末字节到达时刻、完成时刻；`kind=image|sync` 过滤 |
| GET | `/frames/{id}` | 单帧明细（含段头 hex、对时帧内容） |
| GET | `/images`、`/images/{id}` | 图像状态；单幅含每段明细与已交付内容 |
| POST | `/reset` | 重置链路与接收机 |
| POST | `/demo/run` | 一键演示：中途插对时帧 + 改上限 + 非法上限退回 + 收齐原图 |

统一约定：`wire_bytes = 2 + content_bytes`（对时帧 `wire_bytes = 内容长度`）；`first_byte_arrival_ms`/`last_byte_arrival_ms`/`completed_ms` 都是模拟毫秒；帧 `started_ms` 是它取得线路的时刻。

## 实现要点

- **内容寻址载荷库（`PayloadStore`）** — 每幅图按 SHA-256 作为键存入一个
  `dict[key, bytes]`。相同的字节只保留第一份规范副本；再次提交只增加一个图像
  任务（新的 `image_id`、入队序号、段计数），不再复制载荷。图像任务只保存
  `payload_key + size_bytes`，不持有原始字节。
- **历史图段不复制数据** — `FrameRecord` 只记录 `payload_key`、`offset` 和
  `content_bytes`；段头的字节偏移即该段在载荷中的位置，查询时按需读取。接收端
  从共享载荷按同一偏移切片，只把切片用于增量摘要，不把切片挂到段记录上，收完
  即丢弃。
- **接收端不另存整图** — 收端不再累积 `reassembled` 副本，而是用增量
  `hashlib.sha256()` 对上齐的段做滚动摘要，并维护 `received_bytes`。收齐且
  `received_bytes == original_bytes` 且摘要 == 原图摘要才标记 `delivered`；
  `GET /images/{id}` 的整图内容直接从共享载荷编码返回，所以原图与交付整图只有
  一份。
- **半程查询如实反映已收段** — `data_bytes_assembled = received_bytes`（只累计
  已收完的段），`received_sha256` 是该前缀的真实摘要（已收 0 字节时为 `null`），
  `content_base64` 仅在 `delivered && verified` 后返回。
- **临时缓冲** — 每次从共享载荷切片、base64 编解码都是短生命周期对象；`intern`
  命中已有键时不再保留新缓冲，`reset` 换上新 `PayloadStore` 后旧库连同本轮全部
  载荷一起被回收。
- **计数可观测** — `/state.payload_store` 暴露 `unique_payloads`、
  `payload_bytes_held`、`image_references`，`ImageSummary.payload_shared` 暴露
  内容寻址键，便于在 /docs 直接验证去重。

- `app/simulation.py` — `LinkEngine` 单线路状态机 + `PayloadStore` 内容寻址载荷库。
  `advance` 以帧为粒度推进，帧内按需切分；图像**惰性切段**（`_start_next_frame`
  在段开始那一刻才用当前 `segment_limit` 决定长度），因此改上限只影响剩余字节，
  不需要回滚已发内容。接收端 `_complete_frame` 从**实际段头**解析，而不是读发送端状态。
- `app/main.py` — FastAPI 路由、base64/长度校验、`/demo/run` 场景编排。
- `app/models.py` — Pydantic 请求/响应模型，直接生成 `/docs` 里的交互表单。
- `scripts/self_check.py` — 只用标准库的实盘自检脚本（含重复图、半程查询、重置）。

## 实测结果

`pytest`：40 项全部通过（引擎 28 项 + HTTP 契约 12 项，含参数化用例）。覆盖：1 字节/毫秒计时、段头计入上限、在发段不截断、升/降上限只影响后续段、下限 2 退回且链路继续、上限 3 边界可用、对时帧优先且 FIFO、跨图像 FIFO、到达时刻与字节账目守恒、大幅/碎步推进等价、原有随机/边界用例，以及新增的：**重复图共用一份载荷（原图 + 已交付整图 + 历史图段）**、重复提交各自编号/排队/切段/独立交付、半程查询只反映已收段（长度 + 前缀摘要 + 不下发整图）、`reset` 回收载荷。

**重复图载荷实测**（32 KiB，即 32768 字节上限图，同一份字节提交 N 次后推进到全部交付；统计引擎可达的 `bytes` 对象）：

| 提交份数 N | 旧实现持有 32 KiB 副本 | 旧实现载荷总字节 | 新实现持有 32 KiB 副本 | 新实现载荷总字节 |
| --- | --- | --- | --- | --- |
| 1 | 2（原图 + 拼装整图） | 98322 | 1 | 32786 |
| 4 | 5 | 294984 | 1 | 32840 |
| 8 | 9 | 557200 | 1 | 32912 |

新实现中多出来的几十字节只是较小段的临时切片/段头等零碎对象，与提交份数无关地保持常量：32 KiB 图在 4096 上限下切 9 段（8 × 4094 数据 + 末段 16 数据），持有的是 1 份完整载荷 + 每幅 9 个仅含键/偏移的段记录；`/state.payload_store` 实测：提交 8 份 32 KiB 后 `unique_payloads=1`、`payload_bytes_held=32768`、`image_references=8`，全部交付后仍为 32768，`POST /reset` 后归零。

**重复图各自的交付结果**（实盘，上限 4096，同一 32768 字节图提交 8 次）：8 幅依次在 `delivered_ms = 32786, 65572, 98358, 131144, 163930, 196716, 229502, 262288` 交付，每幅 9 段、`payload_shared` 相同、SHA-256 校验均通过；说明去重不改变排队、切段与占线。

**半程查询实测**（实盘，`self_check.py`，上限 22 改 40 场景）：`t=44ms` 时 `status=transmitting`、`segments_completed=2`、`data_bytes_assembled=40B`、`received_sha256` 恰为前 40 字节的 SHA-256、`content_base64=null`；推进到 377ms 收齐后才返回整图并校验一致。

`scripts/self_check.py`（初始上限 22 → 传输中插 19 字节对时帧 → 上限改 40 → 再试上限 2 被退回）：

```
t=33ms  in-flight segment #2 wire=22 sent=11
sync queued at t=33ms, position=1, wire=19B
limit 22 -> 40 applied=True, effective_from=next_segment_start
limit 2 rejected=True, reason=limit_below_minimum, limit still 40
mid-query at t=44ms: status=transmitting segments_completed=2 data=40B digest=a294753619795a77...

  frame  1 seq= 0 wire=22 data=20 0..22
  frame  2 seq= 1 wire=22 data=20 22..44
  frame  4 seq= 2 wire=40 data=38 63..103
  ...
  frame 11 seq= 9 wire=34 data=32 343..377  LAST
sync frame 3: 44..63 ms, note=inserted mid-image
image delivered at 377 ms (338B image + 39B headers+sync)
repeated identical image submission:
  ids=[1, 2, 3, 4] statuses=['delivered', 'delivered', 'delivered', 'delivered']
  delivered_ms=[346, 692, 1038, 1384]
  payload store after delivery: {'unique_payloads': 1, 'payload_bytes_held': 338, 'image_references': 4}
  payload store after reset: {'unique_payloads': 0, 'payload_bytes_held': 0, 'image_references': 0}
```

解读：改上限时 #2 段已发 11/22 字节，仍按 22 字节发完（22..44）；44 处对时帧插队 19 字节（44..63）；63 起按新上限 40 续切（每段 38 字节数据）；末段 34 字节带末段标志，接收机 377 ms 拼齐 338 字节并通过 SHA-256。23 项自检全 PASS（原有 13 项 + 新增半程查询 3 项 + 重复图 7 项，含重置 2 项）。

`/demo/run` 默认参数结果：`ok=true`，图像 490 字节 + 15 帧，实收 555 字节 = 预计 555 字节，交付时刻 555 ms 与预测一致，段长依次为 22（改动前）/34/40（改动后），非法上限退回；`state.payload_store = {unique_payloads: 1, payload_bytes_held: 490, image_references: 1}`。

## 余项与边界

- **单进程内存态**：`LinkEngine` 是进程内单例，`/demo/run` 与 `/reset` 会清空全部状态；多副本/多 worker 不共享。如需持久或多实例，需外置状态与加锁（引擎已用 `RLock`）。
- **载荷只在轮次内共享、重置时回收**：唯一载荷在本轮内长期保留一份，而非在最后一幅图交付后立刻释放——这样历史图段与已交付整图始终可查，也避免重复图再次提交时重新持有。代价是不同字节的图像各行保留一份，本轮总量 = 所有**不同**图字节之和；`/reset` 一次性回收。
- **去重仅按完整字节相等**：键是整幅图的 SHA-256，不支持子段/近似去重；同一内容的对时帧仍各自保留（对时帧 ≤256 字节，不参与图像载荷库）。
- **接收端校验依赖共享载荷**：收端按段头校验序号、滚动摘要与字节数，并不单独保存一份收到的字节；如未来要模拟“线路误码”，需单独注入错误的段数据（当前抽象链路无噪声）。
- **无真实网卡/波特率**：按题设“每毫秒 1 字节”的抽象模型；未做串口、时钟漂移、误码与重传。
- **分段上限范围为 3..4096**、图像 ≤ 32768 字节（段号 15 位）、对时帧 ≤ 256 字节；超范围请求返回 422。
- **对时帧无段头**：按题面只有图像分段带 2 字节段头；对时帧整帧占线。
- **未提交 Docker 实跑记录**：本沙箱无 Docker 守护进程（`docker` 命令不存在），Dockerfile/Compose 按标准镜像验证过依赖安装与启动路径（在干净目录用 `requirements.txt` 装依赖后起 uvicorn，`/docs` 与自检均通过），但 `docker compose up` 本身未在此环境执行，需在具备 Docker 的机器上复核。
- 未做鉴权、限流、跨进程通知；`/demo/run` 会重置状态，属演示专用接口。
