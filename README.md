# 防汛水位 · 封路路段回溯服务（FastAPI + SQLite + Docker Compose）

防汛员把一场洪水的**底图**（格网高程、入水格、路段占格、堤线格边、唯一闸口格边）、
**逐小时实测水位**和**闸口开放时段**接入本服务；服务对每个有实测的小时做四邻淹没核算，
按路段输出「任一占格受淹」的连续小时段，缺测小时单列并断开连续段。闸口时段支持
**整份换报**：换报成功时闸口记录与重算报告在一个 SQLite 事务内一起生效；越界或核算
失败时返回原因，原报告始终可查。

- 技术栈：FastAPI 0.115 + Pydantic v2 + SQLite（WAL）+ Uvicorn
- 规模约束：底图 ≤ 100,000 格；水位档 ≤ 1,000 小时（实测 10 万格 × 1000 小时核算 0.33s，见[第七节](#七自测与实测结果)）
- 交互文档：启动后访问 <http://127.0.0.1:8000/docs>（OpenAPI）

---

## 一、需求实现对照

| 题目要求 | 实现位置 / 方式 |
| --- | --- |
| FastAPI 接收底图、逐小时水位、闸口时段并存入 SQLite | `POST /api/floods` 一次性接入；`app/db.py` 建表，`app/repository.py` 规范化落库（格网/堤边/路段占格/水位/闸口版本/报告共 8 张表） |
| 底图最多十万格，标有高程、入水格、路段占格、堤线格边 | `app/geo.py` 领域模型 + `config.MAX_GRID_CELLS=100000` 校验；高程支持二维矩阵或带 rows/cols 的一维数组；坐标兼容 `[r,c]` / `{"row","col"}` / `{"r","c"}` |
| 水位档最多一千小时，与底图同一高程基准 | `MAX_WATER_HOURS=1000`（记录数与小时跨度都校验）；高程与水位直接按同一数值基准比较，不做换算 |
| 每个有实测小时从入水格沿四邻找受淹格，沿途每格高程 ≤ 当时水位 | `app/flooding.py`：严格规则的瓶颈阈值算法，并用朴素 BFS 做 60 组随机对拍（`tests/test_engine.py`） |
| 堤线上只有一处闸口，开放时才可从这条格边穿过 | 全部堤线格边默认阻挡；唯一 `gate_edge` 仅在开放时段内从阻挡集移除；闸口必须是已登记堤线边，且换报不能移动闸口位置 |
| 按路段列出任一占格受淹的连续小时段 | 报告 `segments[].flood_intervals=[{start_hour,end_hour,duration_hours}]`，闭区间含端点；同时给 `wet_hours` 与逐小时 `wet_segment_ids` |
| 缺测小时另列并断开连续段 | 报告顶层 `missing_hours`；区间压缩遍历整个小时域，缺测/干小时均断段（`compress_intervals`） |
| 闸口时段可整份换报，重算期间原报告照常可查 | `POST /api/floods/{id}/gate-reports`（另有 `PUT/POST /gate-periods` 别名）；报告行不可变、只新增版本，当前指针在事务内切换；读旧报告无需锁 |
| 换报成功时闸口记录与重算报告一起生效 | `repository.switch_gate_report` 单事务：插 active 闸口版本 → 插 ready 报告 → 旧 active 置 superseded → 更新 `flood_events` 当前指针 |
| 时段越出水位档范围或核算失败时说明原因并继续提供原报告 | 统一错误体 `detail={code,message,details}`：`PERIOD_OUT_OF_RANGE`（附 hour_range 与越界时段）、`INVALID_PERIOD`、`COMPUTATION_FAILED`；失败尝试登记为 `rejected` 版本，当前指针不动 |
| Docker Compose 启动 | `Dockerfile` + `docker-compose.yml`（命名卷 `flood-closure-data` 挂 `/data`，含 healthcheck） |
| 附能试跑换报的 API 请求 | `requests/api-requests.http`（REST Client）、`scripts/demo.sh` / `scripts/demo.py`（27 项断言的换报前后对比）、`sample_data/` 全套载荷 |
| 交付前核对改动、自测换报前后供数、写清实现/结果/未完成项 | `tests/` 68 项测试全过；`scripts/demo.py` 实跑 27/27；本文第九、十节 |

---

## 二、目录结构

```
/workspace
├── Dockerfile                 # python:3.11-slim + 锁定依赖 + healthcheck
├── docker-compose.yml         # 一键启动 api:8000，SQLite 命名卷 /data
├── requirements.txt           # 运行时依赖（与自测环境同版本锁定）
├── requirements-dev.txt       # 加 pytest/httpx/PyYAML
├── pytest.ini
├── app/
│   ├── main.py                # FastAPI 工厂、异常处理、/health、/、lifespan 建表
│   ├── config.py              # DB 路径与 10 万格 / 1000 小时上限
│   ├── errors.py              # ApiError（稳定 code + details）
│   ├── schemas.py             # Pydantic 请求模型 + 多种字段/坐标别名兼容
│   ├── geo.py                 # 坐标/格边归一化、紧凑 edge_id、BaseMap 领域模型
│   ├── domain.py              # 语义校验、底图构建、水位/时段/闸口校验
│   ├── flooding.py            # 瓶颈 Dijkstra 阈值引擎、区间压缩、朴素 BFS 参照
│   ├── db.py                  # SQLite schema、WAL、会话
│   ├── repository.py           # 落库、版本原子切换、重建底图、查询组装
│   └── routers/floods.py      # 全部 API 路由与换报流程
├── sample_data/               # 可直接试跑的场景载荷（5×8 手工核对地图）
│   ├── flood_initial.json                 # 接入：初始闸口 [5,6]
│   ├── gate_replace_ok.json               # 合法换报：[2,7]
│   ├── gate_replace_out_of_range.json     # 越界：[0,12]（水位域 [0,9]）
│   ├── gate_replace_bad_order.json        # 倒置：[8,5]
│   └── gate_replace_wrong_edge.json       # 闸口格边不一致
├── requests/api-requests.http # 15 个可逐条 Send 的请求
├── scripts/
│   ├── demo.sh / demo.py       # 换报全流程自动试跑（纯标准库，27 项断言）
│   └── bench_scale.py          # 10 万格 × 1000 小时规模/性能自测
└── tests/                     # 68 个测试（含 60 组随机 BFS 对拍与 API 全流程）
```

---

## 三、计算模型（关键设计）

### 3.1 格网与格边

- 格子坐标 `(row, col)`，从 0 开始；一维索引 `idx = row * cols + col`。
- 每条四邻共享格边用紧凑整数 `eid` 标识（同行边 `r*(cols-1)+min(c)`；同列边
  `rows*(cols-1)+min(r)*cols+c`），堤线边、闸口边、阻挡集合都用 `eid` 运算。
- 堤线是底图中 `levee_edges` 的集合；其中**唯一**一条为闸口（可用
  `"gate": true` 标记，或在 `gate_edge` 中显式给出且必须属于堤线集合）。

### 3.2 为什么不用逐小时 BFS，以及等价性

最坏情况是 1000 小时 × 10 万格，逐小时 BFS 约 4 亿次邻接检查。注意到**整张图
只在唯一闸口边上随时段变化**，因此为每个格子计算两组「最小可达水位阈值」：

- `th_closed[v]`：全部堤线边（含闸口）阻挡时，从任一入水格到 `v` 的路径中
  「路径最大格高程」的最小值（多源最大瓶颈 Dijkstra，起点阈值=入水格自身高程，
  松弛 `nd = max(dist[u], elev[v])`）；
- `th_open[v]`：仅把闸口边移出阻挡集，其余堤线边仍阻挡。

则小时 `h`（水位 `L_h`、闸态 `g`）下格子 `v` 受淹 iff
`th_{g(h)}[v] <= L_h`，与题面的逐小时四邻 BFS 完全等价。路段受淹阈值取其全部
占格阈值的最小值，所以每小时每路段只需一次比较；受淹格数用排序阈值 +
`bisect_right` 得到。

`tests/test_engine.py` 对 60 个随机小地图（随机高程/入水格/堤线/闸口/水位/时段）
逐小时把阈值法结果与**逐字实现题面规则的朴素 BFS** 对拍：受淹格集合大小、每个
路段 wet 结论、压缩区间全部一致。

### 3.3 小时、缺测与连续段

- `hour` 为整数小时序号（示例 0..9；即第 1 个实测小时为 0）。水位记录去重后，
  小时域为 `[min(hour), max(hour)]`；域内没有记录的整数小时即 `missing_hours`。
- 闸口时段 `[start_hour, end_hour]` 为**闭区间**（含两端小时），任一时段覆盖
  该小时则闸开；多时段允许重叠，按并集判定。
- 连续段压缩按小时域逐格推进：遇到缺测小时或该小时为干，就闭合当前 run。
  因此「湿-湿-缺测-湿」会得到两段，符合「缺测断开连续段」。
- 高程与水位共用同一基准数值，比较一律 `<=`（水位恰好等于格高程时受淹）。
  入水格自身高程也参与判定（题面「沿途每格高程须不超过当时水位」包含起点）；
  示例入水格高程 1.0、最低水位 1.0，边界情形按受淹处理。

### 3.4 示例场景与手工预期（随仓库自带，测试锁定）

5×8 地形，左/右两盆被 c3|c4 之间的 5 条堤线边隔开，唯一闸口在 `(2,3)-(2,4)`
（两侧格高程均为 3）；入水格 `(2,0)` 高程 1。水位：

| hour | 0 | 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| level | 1.0 | 2.0 | 2.0 | **缺测** | 3.0 | 3.0 | 2.5 | 3.0 | **缺测** | 3.0 |

初始闸口 `[5,6]`；换报为 `[2,7]`。核算结果（`tests/test_engine.py` 与
`scripts/demo.py` 双重锁定）：

| 路段 | 初始报告（闸 [5,6]） | 换报后（闸 [2,7]） |
| --- | --- | --- |
| S01 左侧沿江路（阈值 1，堤左） | `[0,2] [4,7] [9,9]` | 不变 |
| S02 闸口引道（阈值 2，堤左） | `[1,2] [4,7] [9,9]` | 不变 |
| S03 堤后环路（闸态关时不可达；开时阈值 3） | `[5,5]`（仅 h5：L=3 且闸开；h6 水位 2.5 不够） | `[4,5] [7,7]`（h4、h5 连段；h6 退水断开；h7 复淹） |

换报前后 h=4 的单小时供数实测：旧报告闸关、受淹 16 格（仅堤左高程 ≤3 的格子）、
受淹路段 `[S01,S02]`；新报告闸开、受淹 32 格（全图 40 格中 8 个高程 4 的角格
除外）、受淹路段 `[S01,S02,S03]`。

---

## 四、存储与换报事务

SQLite 文件默认 `data/flood.db`，容器内为 `/data/flood.db`（Compose 命名卷
`flood-closure-data`）。核心表：

- `flood_events`：一场洪水及其当前 `current_gate_version_id / current_report_id` 指针；
- `map_cells`（10 万格以内，逐格高程/入水标记）、`levee_edges`（eid+坐标+is_gate）、
  `road_segments` + `segment_cells`、`water_levels`；
- `gate_versions`：每次提交一行，`version_no`  per flood 递增，状态
  `active / superseded / rejected`，rejected 带 `error_code/error_message`；
- `reports`：与闸口版本同版本号配对，`result_json` 存完整报告，只插入不修改。

换报时序（`app/routers/floods.py` + `repository.switch_gate_report`）：

1. 读洪水/底图/水位与当前指针（只读连接）；
2. 校验闸口一致性与时段范围，执行重算（写事务之外，耗时不影响旧报告可读性）；
3. 校验/核算失败：登记一条 `rejected` 闸口版本（独立短事务），返回 422 与原因，
   当前指针不动；
4. 成功：**一个写事务**内插入新 `active` 闸口版本、插入新 `ready` 报告、
   把旧 `active` 置 `superseded`、移动洪水当前指针；任一失败整体回滚。
5. 进程内另有一把换报串行锁，保证多请求并发时 `version_no` 不竞争；所有查询与
   旧报告读取不经过该锁。

服务以单 Uvicorn worker 运行（本任务规模与 SQLite 单写模型足够；WAL +
`busy_timeout=30s`）。

---

## 五、API 契约（摘要）

完整 schema 见 `/docs` 与 `/openapi.json`。所有错误返回：

```json
{ "detail": { "code": "PERIOD_OUT_OF_RANGE",
              "message": "闸口开放时段超出水位档覆盖的小时范围……",
              "details": { "hour_range": [0, 9], "offending_periods": [] } } }
```

| 方法与路径 | 说明 |
| --- | --- |
| `GET /health` | 健康检查 + SQLite 连通性 |
| `POST /api/floods` | 接入洪水并立即出首报，201 返回 `flood_id/report_id/report` |
| `GET /api/floods` | 洪水列表（版本/报告计数） |
| `GET /api/floods/{id}` | 全貌：格网高程、入水格、堤边、路段、水位、当前闸口/报告、版本历史 |
| `POST /api/floods/{id}/gate-reports` | **整份换报**（推荐），201 返回新报告；失败 422 且原报告不变 |
| `PUT /api/floods/{id}/gate-periods` | 同上（REST 替换别名，200）；`POST .../gate-periods` 也可用 |
| `GET /api/floods/{id}/gate-periods` | 当前生效闸口时段 |
| `GET /api/floods/{id}/gate-reports` | 闸口版本历史（含 rejected 原因与 `is_current`） |
| `GET /api/floods/{id}/reports` | 报告版本列表 |
| `GET /api/floods/{id}/report` | 当前完整报告（路段时段 + 缺测 + 逐小时摘要） |
| `GET /api/reports/{report_id}` | 按版本 ID 取任意历史报告（换报前后都可查） |
| `GET /api/reports/{report_id}/hours/{hour}` | 该报告下某实测小时的全部受淹格坐标明细 |
| `GET /api/floods/{id}/hours/{hour}` | 当前报告下某小时明细；缺测小时 404 `HOUR_NOT_MEASURED` |

`POST /api/floods` 最小载荷（完整示例见 `sample_data/flood_initial.json`）：

```json
{
  "name": "某场洪水",
  "grid": { "rows": 5, "cols": 8,
            "elevations": [ [4,4,3,3,3,3,4,4], "...共 5 行..." ] },
  "entry_cells": [ {"row": 2, "col": 0} ],
  "segments": [
    {"segment_id": "R1", "name": "某路",
     "cells": [ {"row": 2, "col": 6}, [2,7] ]}
  ],
  "levee_edges": [
    {"a": {"row": 2, "col": 3}, "b": {"row": 2, "col": 4}, "gate": true}
  ],
  "gate_edge": {"a": {"row": 2, "col": 3}, "b": {"row": 2, "col": 4}},
  "gate_report": { "periods": [ {"start_hour": 5, "end_hour": 6} ] },
  "water_levels": [ {"hour": 0, "level": 1.0}, {"hour": 1, "level": 2.0} ]
}
```

换报请求体就是「一份完整时段表」（**整份替换，不与旧时段合并**）：

```json
{ "gate_edge": {"a": {"row": 2, "col": 3}, "b": {"row": 2, "col": 4}},
  "periods": [ {"start_hour": 2, "end_hour": 7} ] }
```

主要错误码：`MAP_INVALID / GRID_LIMIT_EXCEEDED / OUT_OF_GRID / NO_ENTRY_CELL /
DUPLICATE_SEGMENT / EMPTY_SEGMENT / GATE_REQUIRED / GATE_NOT_ON_LEVEE /
GATE_EDGE_MISMATCH / MULTIPLE_GATES / WATER_LEVELS_REQUIRED / DUPLICATE_HOUR /
HOUR_LIMIT_EXCEEDED / INVALID_PERIOD / PERIOD_OUT_OF_RANGE / FLOOD_NOT_FOUND /
REPORT_NOT_FOUND / HOUR_NOT_MEASURED / COMPUTATION_FAILED`。

---

## 六、用 Docker Compose 启动（交付主路径）

```bash
cd /workspace
docker compose up --build -d        # 构建并后台启动 api，映射 8000 端口
docker compose ps                    # 等待 healthcheck healthy
curl http://127.0.0.1:8000/health   # {"status":"ok",...}
docker compose logs -f api           # 看日志
```

数据持久化在命名卷 `flood-closure-data`（容器内 `/data/flood.db`）；
`docker compose down` 不删卷，`docker compose down -v` 才清数据。

容器内即可跑换报试跑（脚本用标准库访问 `127.0.0.1:8000`）：

```bash
docker compose exec api python scripts/demo.py http://127.0.0.1:8000
```

主机上对已启动的服务跑：

```bash
bash scripts/demo.sh http://127.0.0.1:8000
# 或：python3 scripts/demo.py
```

也可以用 VS Code REST Client 打开 `requests/api-requests.http` 逐条发送；
纯 curl 等价命令：

```bash
# 接入（返回中取 flood_id 与初始 report_id）
curl -X POST http://127.0.0.1:8000/api/floods \
  -H 'Content-Type: application/json' \
  --data @sample_data/flood_initial.json

# 越界换报（期望 422 PERIOD_OUT_OF_RANGE，原报告不变）
curl -X POST http://127.0.0.1:8000/api/floods/<flood_id>/gate-reports \
  -H 'Content-Type: application/json' \
  --data @sample_data/gate_replace_out_of_range.json

# 合法整份换报（期望 201，S03 由 [[5,5]] 变为 [[4,5],[7,7]]）
curl -X POST http://127.0.0.1:8000/api/floods/<flood_id>/gate-reports \
  -H 'Content-Type: application/json' \
  --data @sample_data/gate_replace_ok.json

# 回查旧报告 / 当前报告 / 版本历史
curl http://127.0.0.1:8000/api/reports/<old_report_id>
curl http://127.0.0.1:8000/api/floods/<flood_id>/report
curl http://127.0.0.1:8000/api/floods/<flood_id>/gate-reports
```

本地不用 Docker 的开发方式（标准 Python 3.11）：

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest tests/ -q
PYTHONPATH=. python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

---

## 七、自测与实测结果

### 7.1 自动化测试（本机 Python 3.11.2 + 锁定依赖，真实执行）

```
$ python3 -m pytest tests/ -q
68 passed, 1 warning in 0.60s
```

覆盖：

- 示例地图的手工期望（三段路段换报前后区间、缺测、h5 受淹格数 32）；
- 时段越界 / 倒置 / 闸口不一致三类校验；
- 区间压缩对缺测与干小时的断段；
- **60 组随机地图**：瓶颈阈值引擎 vs 朴素 BFS 的受淹格数、路段 wet 结论、
  压缩区间全部一致；
- API 全流程：创建→三类失败换报且指针不动→成功换报→旧报告按 ID 可查且内容
  不变→版本状态机（active/superseded/rejected）→报告列表→h=4 前后供数对比→
  缺测小时 404→404 路径；
- 故障注入：monkeypatch 让核算抛异常，换报返回 422 `COMPUTATION_FAILED`、
  原报告仍为当前版本、rejected 留痕；
- 创建侧语义校验（闸口不在堤线、坐标越界、形态错误）。

### 7.2 换报前后供数实跑（真实 uvicorn + SQLite，`scripts/demo.py`）

对 `http://127.0.0.1:8000` 实跑两次（直接 `python3 scripts/demo.py` 与
`bash scripts/demo.sh` 各一次），结果均为：

```
试跑结束：PASS=27  FAIL=0
```

关键实测输出（第一次运行，flood `802ef40e…`）：

- 换报前：`S01 -> [0,2],[4,7],[9,9]`；`S02 -> [1,2],[4,7],[9,9]`；
  `S03 -> [5,5]`；
- 三次失败换报分别得到 `PERIOD_OUT_OF_RANGE / INVALID_PERIOD /
  GATE_EDGE_MISMATCH`，每次后 `GET /api/floods/{id}/report` 的 `report_id`
  始终是初始报告；
- 合法换报 v5 成功：`S03 -> [4,5],[7,7]`，S01/S02 不变；
- 旧报告 `89234169…` 回查 S03 仍为 `[[5,5]]`，闸口版本状态
  `superseded`；历史为 `v5 active / v4 rejected(GATE_EDGE_MISMATCH) /
  v3 rejected(INVALID_PERIOD) / v2 rejected(PERIOD_OUT_OF_RANGE) /
  v1 superseded`；
- h=4 供数对比：旧报告 `gate_open=False, flooded_cell_count=16,
  wet=[S01,S02]`；新报告 `gate_open=True, flooded_cell_count=32,
  wet=[S01,S02,S03]`。

### 7.3 持久化与重启核对

杀掉 uvicorn 进程后重新启动（同一 `data/flood.db`）：`GET /api/floods`
仍能看到该洪水（5 个闸口版本、2 个报告），当前报告 `2468aeec…` 的 S03 仍是
`[[4,5],[7,7]]`、当前时段 `[2,7]` —— 换报结果在进程重启后生效状态不丢。

### 7.4 上限规模性能（`scripts/bench_scale.py`，250×400=100,000 格、1,000 小时、
250 条堤线边、10 路段）

```
[引擎] build_report 总耗时 0.333s（两组瓶颈 Dijkstra + 1000 小时装配 + 区间压缩）
[引擎] 单小时受淹格数 min=1 max=100000；10 路段合计 1495 个连续时段
[HTTP] POST /api/floods（10 万格落库 + 首报）1.757s，响应 279 KB
[HTTP] POST 整份换报（重算 + 事务切换）0.757s
[HTTP] GET 当前报告 0.014s；GET 洪水全貌响应 733 KB
```

### 7.5 交付物可构建性核对

- `docker-compose.yml` 经 PyYAML 解析通过，服务 `api`、端口 `8000`、命名卷
  `flood-data`、healthcheck 齐备；
- `requirements.txt` 在干净目标目录全新安装并导入成功
  （fastapi 0.115.6 / pydantic 2.14.4 / uvicorn 0.34.0）；
- `app/`、`scripts/`、`tests/` 全部 `compileall` 通过；
- OpenAPI 实际由运行中的服务导出，11 个路径与上述契约一致。

> 环境边界（如实说明）：本交付沙箱内**没有 docker / dockerd / 任何容器运行时**
> （无 `/var/run/docker.sock`，无 root 安装能力），因此未能在沙箱内实际执行
> `docker compose up --build`。镜像与 Compose 按标准编写，应用已在与
> `python:3.11-slim-bookworm` 同系的 Python 3.11.2 上用锁定依赖经 Uvicorn 真实
> 启动并完成上述全部 HTTP 自测；在装有 Docker Compose 的评测机上执行
> 第六节命令即可完成最终镜像冒烟。

---

## 八、未完成项与已知限制

1. **未在本沙箱实跑 Docker 构建**（环境无容器运行时）；需在评测环境
   `docker compose up --build` 做一次最终冒烟（应用层已等价验证）。
2. **小时契约为整数序号**（`hour: int`，闭区间），未实现 ISO 8601 时间戳/时区
   映射；若上游给时间字符串，需要先按整点映射为序号（字段别名已兼容
   `h/time/hour_index` 等键名，但值仍需是整数）。
3. **闸口位置是底图事实**：换报只替换开放时段，不允许移动唯一闸口格边
   （`GATE_EDGE_MISMATCH`）；当前也没有底图整图替换接口——若封路记录要基于
   新底图重算，需新建一场洪水。
4. **单实例单 worker + SQLite**：面向防汛内部工具与本题数据规模；未做鉴权、
   多租户、水平扩展与多副本；并发换报由进程锁 + SQLite 事务保证正确性。
5. 报告 JSON 不内嵌每小时受淹格位图（最大可达 10 万×1000），单小时格明细由
   `/hours/{hour}` 按需重算（阈值算法 O(N)，实测单次毫秒级）。
6. 格网限定规则矩形；不支持不规则网格/矢量堤线；堤线格边按共享边建模，
   地图边界上的非共享边会被存储但不参与四邻穿越。
7. 未包含与真实「封路记录台账」的自动比对/导出（如直接产出处置工单）；本服务
   产出的是可与封路记录核对的路段–时段结论，对接台账可在报告 API 之上再加一层。

---

## 九、快速验收路径（给评测/复核）

```bash
cd /workspace
docker compose up --build -d && sleep 5
bash scripts/demo.sh http://127.0.0.1:8000   # 期望末尾 PASS=27 FAIL=0
python3 -m pytest tests/ -q                   # 期望 68 passed（需 requirements-dev）
```

或不使用 Docker：`pip install -r requirements-dev.txt && python -m pytest -q`
后 `PYTHONPATH=. python -m uvicorn app.main:app --port 8000`，再跑
`scripts/demo.sh`。
