# 园区分时电价试算台（Flask + SQLite + Docker Compose）

园区由统一电价切换为分时电价前，能耗员用**同一个自然月**的抄表数据试算新旧两套方案，
逐表列出旧费用、新费用与差额（新 − 旧），找出换价后费用上涨的电表；
缺报小时的表只统计漏报小时数、不参与费用试算。

## 功能与业务规则

- **CSV 导入 SQLite**：三列——表号、北京时间小时起点、非负整数 Wh。
  表头兼容 `表号/电表号/meter_id`、`时间/小时起点/hour_start/timestamp`、
  `电量(Wh)/电量/wh/energy_wh` 等常见写法；文件支持 UTF-8（含 BOM）与 GBK。
- **整批校验、原子生效**：先在内存中解析并校验全部行；只要有一行无效
  （负数/小数电量、无法识别或非整点时间、月份不一致、文件内同键冲突等），
  整批退回并在页面列出“CSV 行号 + 原因”，**读数表不发生任何写入，试算继续使用旧数据**；
  被退回的批次也会在“最近导入记录”留痕。
- **按（表号, 时刻）补报/更正**：有效批次在一个事务内 upsert。
  新时刻 = 补报，已有时刻且 Wh 不同 = 更正，完全相同 = 无变化；首页与导入提示分别统计。
- **新旧方案网页表单**：每套方案填写 24 个小时单价（元/kWh，按小时起点 00–23 对应）、
  月用电门槛（kWh）、超额附加单价（元/kWh）。提交后方案持久化到 SQLite，刷新仍在。
  页面提供“填入内置示例”按钮，内置一套旧的单一电价与一套新的分时电价。
- **计费口径**（Decimal 精确计算）：
  ```
  小时电费 = Σ_h (该小时 Wh / 1000) × 该小时单价[h]
  超额电量 = max(0, 月总 kWh − 月门槛)
  总费用   = 小时电费 + 超额电量 × 超额附加单价
  ```
  金额页面按四舍五入到分显示，差额按未舍入值计算后再显示。
- **缺报判定**：一个自然月应有 `天数 × 24` 个整点小时（2026-11 为 720）。
  某表实报小时数少于应报数即标记“缺报”，结果表只显示应报/实报/漏报小时数，
  旧/新费用与差额均为“—”，合计也只汇总完整表。
- **同一份生效读数**：每次试算在**一次只读查询**中取出该月全部分组读数，
  旧方案与新方案、完整/缺报判定都由这同一份快照计算。改价格重新试算只读取 SQLite
  中已生效的读数，不会重新解析或要求重新上传 CSV；导入的原子事务保证“生效读数”
  只在整批校验通过后整体更新。
- **样表随仓库提供且可在网页直接下载上传**（`samples/`）：
  | 文件 | 内容 | 用途 |
  |---|---|---|
  | `sample_readings_2026-11.csv` | 5016 行：M001–M006 全月 720h 完整，M007 缺 2026-11-15 全天 24h | 主样表，直接上传 |
  | `supplement_2026-11.csv` | M007 缺失的 24 行 | 演示“补报”后 M007 转为完整并可计费 |
  | `correction_2026-11.csv` | M001 的 3 个时刻更正值 | 演示“更正”（upsert） |
  | `invalid_example.csv` | 含 1 行负电量（第 5 数据行） | 演示整批退回、旧数据不变 |

  样表由 `scripts/generate_sample.py` 用固定随机种子确定性生成，可随时重新生成。
  样表表号与场景的对应：M001 综合办公楼（白天负荷）、M002 学生宿舍（晚间夜间）、
  M003 生产车间（大电量白天）、M004 数据机房（24h 平稳）、M005 食堂（午晚高峰）、
  M006 冷链仓库（深夜谷段为主）、M007 维修间（缺一天）。

## 目录结构

```
.
├── app/
│   ├── __init__.py        # Flask 工厂、模板过滤器
│   ├── config.py          # 路径、北京时区、内置示例方案
│   ├── db.py              # SQLite 连接与表结构
│   ├── importing.py       # CSV 解析/校验/整批事务导入/退回留痕
│   ├── pricing.py         # 方案校验、计费引擎、缺报判定、汇总
│   ├── routes.py          # 页面路由 + JSON API + 样表/导出下载
│   ├── templates/        # base / index / trial（中文页面）
│   └── static/style.css
├── samples/               # 可下载上传的样表（见上表）
├── scripts/
│   ├── generate_sample.py # 重新生成样表
│   └── smoke_e2e.sh       # 对运行中的服务做 14 组关键操作冒烟（含并发分角色保存）
├── tests/
│   ├── test_trial.py              # 12 个契约/引擎用例（Test Client + 直算引擎）
│   └── test_consistency_fix.py    # 9 个本轮一致性/并发/失败回滚回归用例
├── VERIFICATION.md        # 本轮修复的交付核对报告（不进入 Docker 镜像）
├── wsgi.py                # Gunicorn / 直接运行入口（app = create_app()）
├── requirements.txt       # Flask + gunicorn
├── requirements-dev.txt   # 额外 pytest
├── Dockerfile
├── docker-compose.yml
└── README.md
```

## 用 Docker Compose 启动（交付方式）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

- 容器内 Gunicorn 监听 `0.0.0.0:8000`，宿主机映射 `8000:8000`；
- SQLite 放在容器内 `/data/energy.db`，由命名卷 `energy-data` 持久化，
  重建容器不丢数据；
- 内置 `HEALTHCHECK` 访问 `/healthz`；
- 停止：`docker compose down`；连同数据卷清空：`docker compose down -v`。

## 本地直接运行

```bash
python3 -m pip install -r requirements.txt   # 建议在虚拟环境中
python3 wsgi.py                              # 或：gunicorn -b 0.0.0.0:8000 wsgi:app
# 打开 http://localhost:8000
```

数据库路径可用环境变量 `DB_PATH` 覆盖（默认 `./data/energy.db`，自动建表）。
运行测试：

```bash
pip install -r requirements-dev.txt
pytest -q
```

端到端冒烟（先启动服务，另开终端）：

```bash
bash scripts/smoke_e2e.sh            # 默认 BASE_URL=http://127.0.0.1:8000
```

## 网页操作流程

1. 首页“① 导入抄表”：可先点“下载可上传样表”，选择 `sample_readings_2026-11.csv`；
   “数据月份”可留空（按时间自动识别），也可用月份选择器指定 `2026-11`。
   导入成功后自动跳转到该月试算页。
2. 试算页顶部可切换月份；左右两张卡片分别填写旧/新方案的 24 个小时单价、门槛、附加单价，
   点“🧮 开始试算（新 − 旧）”。
3. 结果区给出汇总卡片（完整表/缺报表数、新旧合计、合计差额、上涨/下降/持平数）、
   上涨/下降电表 chips 与逐表明细表；缺报表单独高亮、只显示漏报小时数。
4. 可“⬇ 导出结果 CSV”（带 BOM，Excel 直接打开中文不乱码）。
5. 想验证回滚：下载“无效样例”上传，页面返回 400 并列出第 5 行负电量错误，
   首页记录表中出现“整批退回”，原读数与试算结果不变。
6. 再依次上传 `correction_2026-11.csv`、`supplement_2026-11.csv`，
   可看到更正计数、M007 由缺报转为完整并出费用。

## JSON API（便于脚本/核验）

- `GET /healthz` → `{"status":"ok"}`
- `GET /api/months` → 各月表数/读数行数/完整表数
- `POST /api/import`：`multipart` 字段 `file`，可选表单字段 `month=YYYY-MM`；
  成功返回 `{ok:true, stats:{...}}`，失败返回 400 与逐条 `errors`
- `POST /api/trial`：
  ```json
  {
    "month": "2026-11",
    "old": {"prices": ["0.55"] × 24, "threshold_kwh": "3000", "surcharge": "0.05"},
    "new": {"prices": ["0.30", "...共24个..."], "threshold_kwh": "2000", "surcharge": "0.15"},
    "save": false
  }
  ```
  省略 `old/new` 时使用已保存方案或内置默认；返回每表状态、漏报小时、
  kWh、旧/新费用与差额（Decimal 字符串，避免浮点歧义）。请求与响应字段格式保持不变。

  **保存与快照语义（2026-12-03 修复后）**：
  - `save` 缺省或为 `false`：只试算、不写库。请求里给出的 `old/new` 仅作为本次试算的覆盖值；
    省略的角色从数据库中**已提交的方案快照**读取。
  - `save: true`：**只写请求中实际给出的方案角色**。例如两人分别用
    `{"save": true, "old": ...}` 与 `{"save": true, "new": ...}` 保存，两个请求各自只
    upsert `schemes` 表中自己的那一行，后生效的请求不会再把另一套改回旧值。同一请求携带的
    多个角色在**一个事务**内写入；写入失败（如数据库错误）返回 HTTP 500 与
    `{"error": "方案保存失败…"}`，本请求的全部写入回滚，此前已生效的两套方案保持不变。
  - 任何试算路径（GET `/trial`、网页 POST、导出 CSV、JSON API）都在**同一个只读事务**里
    读取“生效方案 + 当月读数分组”，因此未指定的电价与读数来自同一份已提交快照，不会把
    刚换掉的电价和另一时刻的补报读数混算。SQLite WAL 下该只读快照不阻塞写入，试算期间
    的 CSV 补报仍可正常入库。

## 本轮修复：并发分角色保存与试算快照一致性（2026-12-03）

### 修复的缺陷

1. **`save: true` 整对覆盖导致跨角色丢失更新（任务主场景）**。
   旧 `POST /api/trial` 在请求开始时读出 `(saved_old, saved_new)`，即使请求只带
   `old`，保存时也调用 `save_schemes(conn, old, new)` 把**两套**方案一起写回；
   两人分别保存旧/新电价且请求交叠时，后提交的请求会用自己加载的陈旧 counterpart
   把另一套改回原值，而两个请求都返回成功。已用确定性交错脚本复现：基线代码下
   old-only 与 new-only 两个并发保存后，`new` 被后写的整对覆盖回 `0.90`（应为 `2.22`）。
2. **只试算时电价与读数可能来自不同提交时刻**。旧路径先 `SELECT * FROM schemes`、
   再在 `compute_trial` 里另开查询读读数，两条语句各自的快照之间若发生保存/补报，
   就可能把“刚换掉的电价”和“另一时刻的读数（含刚补报）”拼在一起计算。
3. **写入失败缺少契约化处理**。保存异常会直接冒泡成 500 页/异常，且需要明确保证
   此前已生效方案不被半写破坏。
4. **多 worker 首启竞态加固**。Compose 镜像 CMD 用 2 个 Gunicorn worker，全新命名卷
   上两个 worker 同时把空库切到 WAL 时观测到一次 `database is locked` 启动失败
   （后台任务沙箱中复现）；已在 `db.connect()` 对 WAL 切换加退避重试，并把镜像
   CMD 改为 `--preload`（app 与建表/WAL 在 master fork 前完成一次）。

### 修复方式（改动文件）

- `app/pricing.py`
  - 新增 `save_roles(conn, schemes, now_text)`：**只 upsert 传入的角色**，所有角色
    共用一个 `with conn` 事务，任一失败整体回滚；`save_schemes(old, new)` 变为其
    “两套一起存”的兼容包装（网页表单始终两套齐全）。
  - 新增 `read_snapshot()` 与 `load_trial_snapshot(conn, month)`：在**一个显式只读
    事务**内依次读取两套方案与当月读数分组，得到跨表一致快照；WAL 下不阻塞写。
  - `compute_trial(..., grouped=None)` 可复用该快照的读数分组；不传时行为不变。
- `app/routes.py`
  - `GET /trial`、`POST /trial`（网页一次保存两套）、`GET /trial/export`、
    `POST /api/trial` 全部改为经 `load_trial_snapshot` 取数/算费。
  - API：先解析并校验请求中实际给出的 `old/new`（缺省为 `None`）；`save` 为真时
    只把给出的角色交给 `save_roles`；捕获 `sqlite3.Error` 返回 **HTTP 500** 与
    `{"error": "方案保存失败，本次写入未生效，此前已保存的方案保持不变：…"}`；
    随后用快照中的已提交方案补全未指定角色，再与同快照读数一起计算。
  - 网页 POST：两套方案在同一事务保存；保存失败返回 500 并在页面显示错误条、
    保留用户输入与此前已保存方案；成功后按读回的生效方案 + 快照读数渲染。
  - **API 请求/响应字段格式完全不变**（`_serialize_result` 未改）。
- `app/db.py`：WAL 模式切换的 OperationalError 退避重试（最多 10 次）。
- `Dockerfile`：CMD 增加 `--preload`（仍是 `gunicorn -b 0.0.0.0:8000 -w 2 … wsgi:app`）。
- `scripts/smoke_e2e.sh`：新增**第 14 组**——两个 curl 并发分别 `save:true` 只带
  old / 只带 new，直接查 SQLite 断言两套标记值都存活。
- `tests/test_consistency_fix.py`（新增 9 个用例）：部分保存不碰另一角色（含
  updated_at）、顺序双角色保存、屏障强制交叠的线程并发保存、无 save 不写库且
  合并结果与引擎同快照一致、`save:false` 不写、只读快照固定视图且不阻塞另一连接
  补报、触发器注入写入失败时 API/网页均报错且旧方案完整保留、非法方案仍 400。
- `app/templates/trial.html`：更新试算条与结果基准说明，明示快照与补报不阻塞语义。

## 交付前实测结果（本沙箱，2026-12-03）

> 环境为非 root Linux 沙箱：**无 docker/podman 二进制与 daemon、无 root/sudo、
> 无 newuidmap/rootlesskit**，因此无法在此实际执行 `docker compose build/up`。
> 验证用依赖（Flask 3.0.3 / gunicorn 23.0.0 / pytest 8.3.3 / PyYAML）经 pip wheel
> 安装到仓库内已被 `.gitignore`/`.dockerignore` 排除的 `.pydeps/`；容器内仍按
> `requirements.txt` 由 Docker 正常安装。

1. **自动化测试：`PYTHONPATH=.pydeps python3 -m pytest tests/ -q` → `21 passed`**
   （原 `test_trial.py` 12 个全部保持通过，新增 `test_consistency_fix.py` 9 个）。
2. **缺陷复现→修复对照**：修复前用屏障强制两个并发部分保存交叠，确定性复现
   “另一套被改回原值”（最终 new p0=`0.90`，期望 `2.22`，脚本退出码 2）；
   修复后同一交错脚本与 pytest 并发用例均通过（最终 old=`1.11/500/0.2`、
   new=`2.22/700/0.3`）。
3. **以更新后的 Dockerfile 同一 CMD 真实启动双 worker**：
   `DB_PATH=/tmp/verify/live.db PYTHONPATH=.pydeps python3 -m gunicorn -b 127.0.0.1:8000 -w 2 --preload --timeout 60 wsgi:app`
   （与镜像 CMD 逐字等价；全新数据库约 1 秒后 `/healthz` 200），随后运行
   `DB_PATH=/tmp/verify/live.db bash scripts/smoke_e2e.sh` →
   **`SMOKE RESULT: ALL CHECKS PASSED`（14 组）**。第 7 组在主样表 + 内置示例
   方案下复现历史数字：合计旧 ¥12,897.64、新 ¥16,145.02、差额 +¥3,247.38
   （M001 +745.14、M002 +354.50、M003 +1562.37、M004 +274.75、M005 +337.02、
   M006 −26.39；M007 漏报 24h 不计费）；无效批次 400 且读数仍 5016 行、
   M901=0；更正 `updated=3`（M001 指定时刻=1500）；补报后 5040 行、7 表完整。
4. **新增关键场景的真实 HTTP 核验（`/tmp/verify/live_extra.py`，对双 worker 服务）**：
   - 月份选择：`GET /trial?month=2026-12` 200 且显示“2026-12 还没有读数”；
     `GET /trial` 默认渲染 2026-11 结果；非法月份回退到有效月；导出 CSV 正常。
   - 线程并发 old-only/new-only `save:true`（客户端屏障对齐）→ 两个 200，
     SQLite 中 old=`3.3333/600/0.25`、new=`4.4444/800/0.35` 同时存活。
   - 在数据库上安装 `BEFORE UPDATE` 失败触发器注入写入故障：双角色保存返回
     **HTTP 500** 且错误体含“方案保存失败”，此前 `3.3333/4.4444` 两套方案原样保留
     （含先执行的 old upsert 被整事务回滚）；删除触发器后 old-only 保存恢复 200，
     new 仍为 `4.4444`。
   - API 响应顶层键与 summary/meters 结构不变；补报后 `reading_rows=5040`、
     `meter_count=7/complete=7/missing=0`，金额仍为 Decimal 字符串。
5. **静态核对**：所有 Python 文件 `py_compile` 通过；`smoke_e2e.sh` `bash -n`
   通过；`docker-compose.yml` 经 YAML 解析通过（service `energy-trial`、端口
   `8000:8000`、`DB_PATH=/data/energy.db`、命名卷 `energy-data`、healthcheck 齐全）。

## 未完成项 / 已知限制

- **未能在本沙箱实际执行 `docker compose build/up`**：环境无 Docker CLI/守护进程、
  无 root/sudo 与 rootless 容器运行时。已用与 Dockerfile 完全相同的 Gunicorn
  命令（含 `--preload -w 2`）、同版本依赖、相同的 WAL/SQLite 与 Compose 同款
  环境变量在本机真实跑通 14 组冒烟与额外并发/故障场景；但镜像构建与 Compose
  编排（命名卷挂载、healthcheck、端口映射）仍建议在有 Docker 的环境执行一次
  `docker compose up --build` 做最终确认（预期 `http://localhost:8000/healthz`
  返回 `{"status":"ok"}`，数据持久化于 `energy-data` 卷）。
- 沙箱内无浏览器，未做真实浏览器点击/截图；网页行为由 Flask Test Client、
  curl 冒烟与模板渲染断言覆盖（月份下拉/可选月份、表单回显、错误条均有断言）。
- 无登录/权限与多用户隔离，定位为能耗员单机/内网工具；生产部署请设置 `SECRET_KEY`
  （Compose 已支持环境变量）并按需加反向代理/HTTPS。本次的并发正确性针对
  SQLite + 单库多 worker/多请求场景；若将来换成多实例共享数据库需另行评估。
- 表号来自导入数据，没有独立“电表台账”：从未出现在任何 CSV 中的表无法被列出；
  “缺报”指已出现的表在目标月缺少整点小时。
- 方案配置是全局保存的（不按月份绑定）；试算始终对当前所选月份的读数执行。
- CSV 时间只接受整点小时起点（分/秒非 0 即判无效），这是需求口径；
  不支持 15/30 分钟粒度。
- 仓库 git 索引在归档解压后处于“已暂存删除 + 工作区未跟踪”状态，本轮未执行
  git commit（按约定仅在用户要求时提交）；所有改动均在工作区文件中。
