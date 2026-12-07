# 字轮格位检修计数 API（FastAPI + Docker Compose）

馆员要查展柜上循环字轮的**哪些格位该检修**。字轮只能沿“向前”方向转动，每向前
进入一格就给被进入的格记一次。本服务把“录入字轮 → 报停登记（带/不带实际前进
格数）→ 漏报凭回执补记 → 按轮号和检修次数门槛查询应检格位”的流程做成 FastAPI
接口，并在 `/docs` 提供可直接点击的盘点与补记演示。

## 业务规则与实现对应

| 需求 | 实现 |
| --- | --- |
| 录入各轮格数与当前格位 | `POST /api/exhibit/configure` 整行录入；`POST /api/wheels` 追加单轮（也接受数组/`{"wheels":[]}` 批量形态）；格位为 0 基序号 |
| 字轮向前进入一格就给该格记一次 | 报停时按“途经格位”逐格计数：含落点、不含起点；见 `app/core.py:traversed_slots` 与 `report_stop` |
| 允许跨圈，同一格可被多次计数 | 步数可大于一圈格数，按实际步数逐格展开（模格数回绕），同一格每进入一次 +1 |
| 报停可带实际前进格数，到不了所报停位就整笔退回 | `POST /api/stops` 带 `steps` 时校验 `(position+steps) % n == actual_position`；不符抛 `steps_stop_mismatch`(422)，**不产生回执、不改计数、不改格位** |
| 未报格数先按能到实际停位的最少格数记下限 | 不带 `steps` 时取 `(actual_position-position) % n`，回执置 `provisional`（缺报），途经格各记一次并标记缺报 |
| 之后可凭原回执补齐 | `POST /api/backfills` 给 `receipt_id` + 真实 `steps`；撤掉旧的最少格途经、按真实格数重算，回执转 `confirmed` |
| 重复填同一个数只记一次 | 同回执同格数补记返回 `duplicate_backfill`，幂等不重复计数（confirmed 与 provisional 皆然） |
| 填了不同的数就退回 | confirmed 回执改数抛 `count_conflict`(422)；补记格数到不了回执停位抛 `steps_stop_mismatch`(422)，均整笔退回 |
| 旧回执不能给重录或重置后的轮组补记 | 每次整行录入/重置启用新一代（`generation`+1）并清空回执；旧回执补记返回 `receipt_not_found`(404)，同号跨代数另有 `receipt_generation_stale`(409) 防御 |
| 查询填轮号和检修次数，按同一时点给各格次数下限 | `POST /api/inspections`（或 `GET /api/wheels/{id}/inspection?threshold=`），一次快照 `snapshot_at` 内统一计算 |
| 下限已达门槛=应检；低于门槛且还有缺报=待核实；其余=未达 | 分类 `due` / `pending_verification` / `not_due`，并给 `due_slots` 等汇总 |
| 盘点期间照常换字和报停 | `POST /api/inventory` 只切换盘点标记，**不阻断**任何报停/补记；查询视图带 `inventory_active` |

状态保存在进程内存中（线程安全，`RLock` 保护）。`POST /api/reset` 随时回到内置
演示数据；容器重启同样回到演示态。

### “次数下限”为什么是下限

一次报停若没报格数，系统只能确认它至少走了“到达实际停位的最少格数”，真实格数
可能是 `最少格数 + k×整圈`。因此每个格累计的是**可确认的次数下限**；待该回执补记
真实格数后，多转的整圈会把对应格位的计数补上，下限随之抬高。只要某格还被任一
`provisional` 回执途经（`has_missing_report=true`），它就仍有“补记后达到门槛”的
可能，故低于门槛时归为**待核实**而非未达。

## 目录结构

```
.
├── app/
│   ├── main.py        # FastAPI 路由、异常处理、启动载入演示数据
│   ├── core.py        # MaintenanceMachine 状态机：报停计数、补记幂等/冲突、检修分类
│   ├── schemas.py     # Pydantic 入参模型（含 /docs 示例）
│   └── seed.py        # 演示轮组（含漏报、确认与跨圈报停）
├── tests/
│   ├── test_core.py   # 状态机单测（计数/跨圈/退回/补记/分类/盘点/不变量）
│   └── test_api.py    # HTTP 层 TestClient 测试（含 /docs、OpenAPI）
├── scripts/
│   └── e2e_check.py   # 零依赖端到端剧情自检（对任意运行中的服务）
├── requirements.txt
├── Dockerfile
├── docker-compose.yml
└── .dockerignore
```

## 用 Docker Compose 启动（交付方式）

```bash
cd /workspace
docker compose up --build -d
docker compose logs -f
docker compose ps
```

启动后：

- 接口文档（盘点与补记的主入口）：<http://localhost:8000/docs>
- ReDoc：<http://localhost:8000/redoc>
- 健康检查：<http://localhost:8000/healthz>
- 停止：`docker compose down`

容器内服务监听 `0.0.0.0:8000`，宿主机映射 `8000:8000`，带 `/healthz` 健康检查。
启动时自动载入演示轮组（两枚字轮、四张回执）：

| 轮 | 格数 | 初始格位 | 预置报停 |
| --- | --- | --- | --- |
| w1 | 6 | 0 | RCP-0001 停格3 **漏报**（先记最少3格，待补9格）；RCP-0002 停格5 **漏报**（最少2格）；RCP-0003 停格1 带2格确认 |
| w2 | 8 | 2 | RCP-0004 带 **10 格跨圈**确认，停格4，格3/4 各进入两次 |

演示态 w1 各格次数下限为 `[1,2,1,1,1,1]`，格 1..5 有缺报、格 0 无缺报。以门槛 2
查询：格 1 已达门槛为**应检**；格 2..5 低于门槛但能补记为**待核实**；格 0 为
**未达**。

## 在 /docs 演示盘点与补记（推荐剧本）

### 剧本 A：漏报后补记（含跨圈），看应检格位变化

```bash
curl -s -X POST http://localhost:8000/api/reset >/dev/null

# 1) 先看 w1 门槛 2 的检修分类：应检=[1]，待核实=[2,3,4,5]，未达=[0]
curl -s -X POST http://localhost:8000/api/inspections \
  -H 'Content-Type: application/json' \
  -d '{"wheel_id":"w1","threshold":2}' | jq '{due_slots,pending_verification_slots,not_due_slots}'

# 2) 开始盘点（盘点期间不阻断报停/补记）
curl -s -X POST http://localhost:8000/api/inventory \
  -H 'Content-Type: application/json' -d '{"active":true}' | jq .

# 3) 凭漏报回执 RCP-0001 补记真实格数 9（跨一圈半，停位仍是格3）
curl -s -X POST http://localhost:8000/api/backfills \
  -H 'Content-Type: application/json' \
  -d '{"receipt_id":"RCP-0001","steps":9}' | jq '{action,status,traversed_slots}'

# 4) 再查：格 0..5 下限全部达到 2，全部转为应检
curl -s -X POST http://localhost:8000/api/inspections \
  -H 'Content-Type: application/json' \
  -d '{"wheel_id":"w1","threshold":2}' | jq '{due_slots,summary,inventory_active}'

curl -s -X POST http://localhost:8000/api/inventory \
  -H 'Content-Type: application/json' -d '{"active":false}' >/dev/null
```

### 剧本 B：格数冲突退回 + 重复填写幂等

```bash
curl -s -X POST http://localhost:8000/api/reset >/dev/null

# 报停时格数到不了所报停位：w1 在格0，走4格只能到格4，到不了格3 -> 整笔退回
curl -s -X POST http://localhost:8000/api/stops \
  -H 'Content-Type: application/json' \
  -d '{"wheel_id":"w1","actual_position":3,"steps":4}' | jq '.error.code'
# -> "steps_stop_mismatch"，且不产生新回执、计数不变

# 补记成 9 格成功后，重复填 9：幂等只记一次
curl -s -X POST http://localhost:8000/api/backfills -H 'Content-Type: application/json' \
  -d '{"receipt_id":"RCP-0001","steps":9}' | jq '.action'   # backfilled
curl -s -X POST http://localhost:8000/api/backfills -H 'Content-Type: application/json' \
  -d '{"receipt_id":"RCP-0001","steps":9}' | jq '.action'   # duplicate_backfill

# 改填不同的数：冲突整笔退回
curl -s -X POST http://localhost:8000/api/backfills -H 'Content-Type: application/json' \
  -d '{"receipt_id":"RCP-0001","steps":15}' | jq '.error.code'  # count_conflict
```

### 剧本 C：跨圈报停与自定义轮组

```bash
# 录入一枚 8 格轮、当前停在格 2
curl -s -X POST http://localhost:8000/api/exhibit/configure \
  -H 'Content-Type: application/json' \
  -d '{"wheels":[{"wheel_id":"w2","slot_count":8,"position":2}]}' >/dev/null

# 报 10 格（跨一圈 + 2 格），停格4；途经 10 个格，格3/4 各两次
curl -s -X POST http://localhost:8000/api/stops -H 'Content-Type: application/json' \
  -d '{"wheel_id":"w2","actual_position":4,"steps":10}' | jq '.traversed_slots'
# -> [3,4,5,6,7,0,1,2,3,4]

curl -s -X POST http://localhost:8000/api/inspections -H 'Content-Type: application/json' \
  -d '{"wheel_id":"w2","threshold":2}' | jq '.due_slots'   # [3,4]
```

## API 一览

| 方法与路径 | 说明 |
| --- | --- |
| `GET /healthz` | 健康检查（Compose healthcheck 使用） |
| `GET /docs` | Swagger UI，盘点与补记的操作界面 |
| `POST /api/exhibit/configure` | 整行录入轮组（`{wheels:[{wheel_id?,slot_count,position?}]}`），重置运行态、旧回执作废 |
| `POST /api/setup` | 同上别名 |
| `POST /api/wheels` | 单轮对象=追加；`{wheels:[]}` 或裸数组=整行重置录入 |
| `GET /api/wheels` | 各轮格数、当前格位、各格次数下限与缺报标记 |
| `POST /api/stops` | 报停：`{wheel_id, actual_position, steps?}`；不带 steps 记最少格数下限 |
| `POST /api/backfills` | 凭回执补记：`{receipt_id, steps}`；同数幂等、异数/不可达退回 |
| `POST /api/inspections` | 检修查询：`{wheel_id, threshold}`，同一时点快照 + 三分类 |
| `GET /api/wheels/{wheel_id}/inspection?threshold=` | 同上 GET 形态 |
| `POST /api/inventory` | 开始/结束盘点 `{active:bool}`，不阻断写入 |
| `GET /api/receipts` | 回执列表（可 `?wheel_id=` 过滤） |
| `GET /api/receipts/{id}` | 单张回执与补记状态（含所属代数、是否失效） |
| `GET /api/state` | 整机完整状态 |
| `POST /api/reset` | 回到内置演示轮组并预置报停 |

错误响应统一为 `{"error":{"code":...,"message":...,"extra":{...}}}`，常见 code：
`wheel_not_found`(404)、`receipt_not_found`(404)、`receipt_generation_stale`(409)、
`steps_stop_mismatch`(422，报停/补记格数到不了停位)、`count_conflict`(422，已入账
改数)、`actual_position_out_of_range`(422)、`position_out_of_range`(422)、
`bad_slot_count`/`bad_position`/`duplicate_wheel`(422/409)、`no_wheels`(422)、
`threshold_negative`(422)。

## 本地开发与自测（不用 Docker）

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000

# 另开终端：
.venv/bin/python -m pytest tests/ -q
python3 scripts/e2e_check.py http://localhost:8000
```

## 本次交付的验证结果

- **`pytest tests/ -q`：41 passed**（核心状态机 27 个 + HTTP 接口 14 个），覆盖逐格
  计数、最少格数下限、跨圈多次计数、报停格数冲突整笔退回、漏报后凭回执补记、补记
  同数幂等/异数冲突/不可达退回、旧轮组回执失效、检修三分类同一时点快照、盘点不阻断
  写入、录入校验，以及“各格下限恒等于全部在册回执途经次数之和”的计数守恒不变量、
  `/docs` 与 `/openapi.json` 可达。
- 对**真实 uvicorn 进程**运行 `scripts/e2e_check.py`：**28/28 PASS**，完整串起
  跨圈报停、漏报后补记、格数冲突退回、幂等、旧回执失效、盘点期间照常写入与错误路径。
- 依赖按 `requirements.txt` 锁定版本安装（fastapi 0.165.2 / uvicorn 0.55.0 /
  pydantic 2.14.4），`/healthz`、`/docs`、报停、补记、检修查询均实测正常。
- `docker-compose.yml` 已通过 YAML 解析与服务/端口/健康检查字段核对；Dockerfile
  按“先拷 requirements 装依赖、再拷 app、非 root、HEALTHCHECK、uvicorn 启动”编写。

> 说明：当前构建沙箱内**没有 Docker CLI / daemon**（`docker: command not found`，
> 无 `/var/run/docker.sock`），因此未能在本机实际执行 `docker compose build && up`；
> 镜像构建与 Compose 启动需在装有 Docker 的交付环境执行 `docker compose up --build`
> 做最终确认。应用本身已通过等价的本地 uvicorn + HTTP 全剧情验证。

## 余项与边界

1. 状态为进程内存态：多 worker / 多副本不共享状态，容器重启回到演示数据；生产化需
   换 SQLite/Redis 持久化轮组、回执与计数，uvicorn 建议单 worker 或加状态后端。
2. 本服务只建模“报停—计数—补记—检修查询”契约，不直接驱动真实电机；`actual_position`
   由 `/docs` 人工模拟或未来的硬件回报适配器写入。
3. 未加鉴权与限流（内网展柜服务/演示用途）；对外部署应加认证与反向代理。
4. 格位与步数均为非负整数；“向前”方向固定为格位递增、到末尾回绕，不支持倒转。
