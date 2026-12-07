# 展柜字轮换签 API（FastAPI + Docker Compose）

展柜上的循环字轮翻到一半会露出别的字，馆员要等整行换好再揭牌。本服务把这套
“录入字轮 → 提交整行目标 → 逐轮派指令 → 凭指令回报实际停位 → 全部停稳拼出
最新文字才可见展签”的流程做成了 FastAPI 接口，并在 `/docs` 提供可直接点击的
报停模拟。

## 业务规则与实现对应

| 需求 | 实现 |
| --- | --- |
| 录入各轮的循环字序和当前格位 | `POST /api/exhibit/configure` 整行录入；`POST /api/wheels` 追加单个（也接受数组/`{"wheels":[]}` 批量形态）；格位为 0 基序号 |
| 同一个字可出现在一轮多格 | 派步时枚举全部命中格，取循环向前距离 `(idx - position) % n` 最小者；见 `app/core.py:nearest_forward` |
| 提交整行目标文字 | `POST /api/label/target`，第 `i` 个字对应第 `i` 轮；长度必须等于轮数 |
| 每轮一次只派一条指令 | 每轮只有一个 `active_command_id`；在途未回报时 `reconcile` 跳过该轮 |
| 向前转最少几格到目标字就派几格 | 指令记录 `from_position / target_index / steps`，`steps` 即最少格数；已在目标格时 0 步、不派指令 |
| 途中可以改字，已派指令照走 | 新目标立即成为 `latest_text`（版本 +1）；在途指令的目标/步数冻结在指令上，不替换、不取消 |
| 凭指令回报实际停位 | `POST /api/commands/{command_id}/report`，body 给 `actual_position`；省略则按指令目标格做理想停位 |
| 重复回报不得改写格位 | 指令首次回报才写入 `actual_position` 并更新轮位；重复回报返回 `duplicate:true` 与首次回执，状态不变 |
| 后续按实际停位为最新目标算步 | 首次回报后 `wheel.position = actual_position`，并立即对该轮朝最新文字重算、必要时补派下一条 |
| 各轮停稳且拼出最新文字才返回可见展签，其余显示遮挡 | `GET /api/label`：全部轮 `aligned`（无在途指令且当前格字=最新目标字）时 `visible:true` 并返回 `display_text`；否则 `visible:false`、`display_text:null`、`mask:"■■…"`，并给出原因与在途指令 |
| 有字转不出来就退回新目标，继续原来的换签 | 提交时逐字校验对应轮字序；任一缺字则整单 `422` 返回 `accepted:false`、`missing` 明细与被退回文本，`latest_text` 不变；对账逻辑继续为原目标派步 |

状态保存在进程内存中（线程安全，`RLock` 保护）。`POST /api/reset` 随时回到内置
演示展柜并重新派出首批 4 条指令；容器重启同样回到该演示态。

## 目录结构

```
.
├── app/
│   ├── main.py        # FastAPI 路由、异常处理、启动载入演示数据
│   ├── core.py        # WheelMachine 状态机：派步、回报幂等、可见性判定
│   ├── schemas.py     # Pydantic 入参模型（含 /docs 示例）
│   └── seed.py        # 演示展柜“山河锦绣”（含重复字与初始格位）
├── tests/
│   ├── test_core.py   # 状态机单测（派步/幂等/改字/退回/不变量）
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
# 查看启动日志 / 健康状态
docker compose logs -f
docker compose ps
```

启动后：

- 接口文档（模拟报停的主入口）：<http://localhost:8000/docs>
- ReDoc：<http://localhost:8000/redoc>
- 健康检查：<http://localhost:8000/healthz>
- 停止：`docker compose down`

容器内服务监听 `0.0.0.0:8000`，宿主机映射 `8000:8000`，并带
`/healthz` 健康检查。启动时自动载入演示展柜：

| 轮 | 循环字序（格 0→n-1） | 初始格位 | 目标字 | 首批指令 |
| --- | --- | --- | --- | --- |
| w1 | 山 河 风 **山** 云 石 | 1（河） | 山 | `CMD-0001` 向前 2 格 → 格 3（另一个山在格 0，循环距离 5） |
| w2 | 水 河 川 **河** 海 潮 | 4（海） | 河 | `CMD-0002` 向前 3 格 → 格 1（格 3 的河距离 5） |
| w3 | 锦 绣 缎 **锦** 绸 绫 | 5（绫） | 锦 | `CMD-0003` 向前 1 格 → 格 0 |
| w4 | 绣 花 **绣** 纹 丝 锦 | 4（丝） | 绣 | `CMD-0004` 向前 2 格 → 格 0（格 2 的绣距离 4） |

此时 `GET /api/label` 为 `occluded`、`mask:"■■■■"`，4 条指令在途。

## 在 /docs 模拟报停（推荐剧本）

打开 `/docs`，展开 `03-报停模拟` 里的
`POST /api/commands/{command_id}/report`，点 **Try it out**：

1. `command_id` 填 `CMD-0001`，请求体保持 `{}`（或 `{"actual_position": 3}`），
   Execute —— 表示轮子按指令停在目标格。响应里 `duplicate:false`，并带最新
   `label`。
2. 依次对 `CMD-0002`、`CMD-0003`、`CMD-0004` 同样报停。
3. 调 `GET /api/label`（或刷新后看任意报停响应里的 `label`）：
   `visible:true`、`display_text:"山河锦绣"` —— 展签揭牌。

### 剧本 B：停偏、按实际停位续算、重复回报幂等

```bash
# 重置后让 CMD-0001 实际停在格 2（风），比指令格 3 少一格
curl -s -X POST http://localhost:8000/api/reset
curl -s -X POST http://localhost:8000/api/commands/CMD-0001/report \
  -H 'Content-Type: application/json' -d '{"actual_position": 2}' | jq .
# -> wheel_position=2；next_command=CMD-0005：从格2找“山”，1 格到格3

# 同一条指令重复回报、甚至报成别的格位：一律忽略，格位仍是 2
curl -s -X POST http://localhost:8000/api/commands/CMD-0001/report \
  -H 'Content-Type: application/json' -d '{"actual_position": 5}' | jq .
# -> duplicate:true，report.actual_position 仍为 2

# 把续派的 CMD-0005 报停，w1 对齐
curl -s -X POST http://localhost:8000/api/commands/CMD-0005/report \
  -H 'Content-Type: application/json' -d '{}'
```

### 剧本 C：途中改字，旧指令照走

```bash
curl -s -X POST http://localhost:8000/api/reset
# 首批 4 条指令尚在途时提交新目标（四个字都在各轮字序内）
curl -s -X POST http://localhost:8000/api/label/target \
  -H 'Content-Type: application/json' -d '{"text":"风河锦花"}' | jq .
# -> accepted:true, target_version:2, dispatched:[]（旧指令不被替换）

# w1 的旧指令 CMD-0001 照走，模拟停在另一个“山”格 0
curl -s -X POST http://localhost:8000/api/commands/CMD-0001/report \
  -H 'Content-Type: application/json' -d '{"actual_position": 0}' | jq .
# -> next_command=CMD-0005：从实际格0朝“风”，向前 2 格到格2

# 其余旧指令报停（其中 w2 落点恰为新目标“河”、w3 恰为“锦”）
curl -s -X POST http://localhost:8000/api/commands/CMD-0002/report -H 'Content-Type: application/json' -d '{}' >/dev/null
curl -s -X POST http://localhost:8000/api/commands/CMD-0003/report -H 'Content-Type: application/json' -d '{}' >/dev/null
curl -s -X POST http://localhost:8000/api/commands/CMD-0004/report -H 'Content-Type: application/json' -d '{}' | jq '.next_command'
# -> w4 从旧落点格0(绣)朝新目标“花”(格1) 补派 CMD-0006（1 格）

curl -s -X POST http://localhost:8000/api/commands/CMD-0005/report -H 'Content-Type: application/json' -d '{}' >/dev/null
curl -s -X POST http://localhost:8000/api/commands/CMD-0006/report -H 'Content-Type: application/json' -d '{}' >/dev/null
curl -s http://localhost:8000/api/label | jq '{visible, display_text, target_version}'
# -> {"visible": true, "display_text": "风河锦花", "target_version": 2}
```

### 剧本 D：有字转不出来，退回新目标、继续原换签

```bash
curl -s -X POST http://localhost:8000/api/reset
curl -s -X POST http://localhost:8000/api/label/target \
  -H 'Content-Type: application/json' -d '{"text":"山河美玉"}' | jq .
# -> HTTP 422；accepted:false；missing 指出 w3 缺“美”、w4 缺“玉”；
#    effective_text 仍是“山河锦绣”，4 条原指令不变
for c in CMD-0001 CMD-0002 CMD-0003 CMD-0004; do
  curl -s -X POST "http://localhost:8000/api/commands/$c/report" \
    -H 'Content-Type: application/json' -d '{}' >/dev/null
done
curl -s http://localhost:8000/api/label | jq '{visible, display_text}'
# -> {"visible": true, "display_text": "山河锦绣"}
```

自定义展柜的录入示例：

```bash
curl -s -X POST http://localhost:8000/api/exhibit/configure \
  -H 'Content-Type: application/json' -d '{
    "wheels": [
      {"wheel_id": "w1", "chars": ["春","夏","秋","冬"], "position": 0},
      {"wheel_id": "w2", "chars": ["朝","暮","朝","夕"], "position": 3}
    ]}'
curl -s -X POST http://localhost:8000/api/label/target \
  -H 'Content-Type: application/json' -d '{"text":"春朝"}' | jq '.dispatched'
# w1 已在“春”格 -> 无指令；w2 格3(夕) 向前 1 格到格0(朝) -> 一条 1 格指令
```

## API 一览

| 方法与路径 | 说明 |
| --- | --- |
| `GET /healthz` | 健康检查（Compose healthcheck 使用） |
| `GET /docs` | Swagger UI，模拟报停的操作界面 |
| `POST /api/exhibit/configure` | 整行录入轮序（`{wheels:[{wheel_id?,chars,position?}]}`），重置运行态 |
| `POST /api/setup` | 同上别名 |
| `POST /api/wheels` | 单轮对象=追加；`{wheels:[]}` 或裸数组=整行重置录入 |
| `GET /api/wheels` | 各轮配置、当前确认格位/字、对齐状态、在途与最近指令 |
| `POST /api/label/target` | 提交整行目标；成功返回派单与最新展签视图；缺字/长度不符返回 422 |
| `POST /api/target` | 同上别名 |
| `GET /api/label` | 展签视图：`visible/display_text/mask/reason/wheels/active_command_ids` |
| `GET /api/current-label` | 同上别名 |
| `POST /api/commands/{id}/report` | 凭指令报停，body `{actual_position?}`；重复回报幂等 |
| `POST /api/commands/{id}/stop` | 同上别名 |
| `POST /api/report`、`POST /api/commands/report` | 请求体带 `command_id` 的报停兼容入口 |
| `GET /api/commands` | 指令列表（可 `?wheel_id=` 过滤） |
| `GET /api/commands/{id}` | 单指令与回报详情 |
| `GET /api/state` | 整机完整状态 |
| `POST /api/reset` | 回到内置演示展柜并重新派首批指令 |

错误响应统一为 `{"error":{"code":...,"message":...,"extra":{...}}}`，常见 code：
`command_not_found`(404)、`actual_position_out_of_range`(422)、
`target_length_mismatch`(422)、`char_unavailable`(422，退回体另含 `missing`)、
`position_out_of_range`/`bad_char`/`duplicate_wheel`(422/409)、`no_wheels`(409)。

## 本地开发与自测（不用 Docker）

```bash
python3 -m venv .venv          # 若系统缺 ensurepip，可先用 get-pip 引导
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000

# 另开终端：
.venv/bin/python -m pytest tests/ -q          # 30 个用例（核心 18 + HTTP 12）
python3 scripts/e2e_check.py http://localhost:8000   # 29 项 HTTP 剧情断言
```

## 本次交付的验证结果

- `pytest tests/ -q`：**30 passed**（核心状态机 18 个 + HTTP 接口 12 个），覆盖
  重复字最近向前格、0 步不派单、理想/偏停报停、重复回报不改格位、按实际停位
  续算、途中改字旧单照走、缺字整单退回且原换签完成、长度/越界/重复编号校验、
  每轮至多一条在途指令不变量，以及 `/docs`、`/openapi.json` 可达。
- 对真实 uvicorn 进程运行 `scripts/e2e_check.py`：**29/29 PASS**，包含上述
  A/B/C/D 四套完整剧情与错误路径。
- 用仅含 `requirements.txt` 锁定依赖的全新虚拟环境冒烟启动（与 Dockerfile 同
  思路：`python:3.11` 系 + 精确版本 fastapi 0.165.2 / uvicorn 0.55.0 /
  pydantic 2.14.4），`/healthz`、reset、报停均正常。
- `docker-compose.yml` 已通过 YAML 解析与服务/端口/健康检查字段核对；Dockerfile
  按“先拷 requirements 装依赖、再拷 app、非 root、HEALTHCHECK、uvicorn 启动”
  编写。

> 说明：当前构建沙箱内没有 Docker CLI / daemon（`docker: command not found`，
> 无 `/var/run/docker.sock`），因此**未能在本机实际执行 `docker compose build
> && up`**；镜像构建与 Compose 启动需在装有 Docker 的交付环境执行
> `docker compose up --build` 完成最终确认。应用本身已通过等价的本地
> uvicorn + HTTP 全剧情验证。

## 余项与边界

1. 状态为进程内存态：多 worker / 多副本不共享状态，容器重启回到演示数据；
   生产化需换 SQLite/Redis 并把指令持久化，uvicorn 建议单 worker 或加状态后端。
2. 本服务只建模“派单—报停”契约，不直接驱动真实电机；`actual_position` 由
   `/docs` 人工模拟或未来的硬件回报适配器写入。
3. 未加鉴权与限流（内网展柜服务/演示用途）；对外部署应加认证与反向代理。
4. 目标文字按 Python 字符（码位）逐字映射；若未来需要按 grapheme cluster
   （组合字符/emoji）处理，需要额外的字素切分。
