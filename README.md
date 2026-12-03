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
│   └── smoke_e2e.sh       # 对运行中的服务做 13 组关键操作冒烟
├── tests/test_trial.py    # 12 个 pytest 用例（Test Client + 直算引擎）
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
  kWh、旧/新费用与差额（Decimal 字符串，避免浮点歧义）。

## 交付前实测结果（本沙箱，2026-12-03）

> 本环境为非 root 的 Linux 沙箱：无 docker/podman 命令与 daemon、无系统 pip/venv。
> 我用 get-pip 引导后把 Flask 3.0.3 / gunicorn 23.0.0 / pytest 8.3.3 装到
> 仓库外的本地目标目录 `.pydeps/`（已被 `.gitignore`/`.dockerignore` 排除）用于验证；
> 容器内则按 `requirements.txt` 正常安装。

1. **单元/契约测试：`pytest tests/ -q` → `12 passed`**，覆盖：
   样表导入行数与 M007 缺 24h、无效批次整批回滚且旧数据不变、退回留痕、
   更正 upsert 与重复上传幂等、补报后转完整、CSV 各类非法行/时区偏移/多月份/
   文件内冲突重复、手算计费公式（744h×1kWh 的两套方案精确值）、
   HTML 表单与 JSON API 一致性、方案持久化与非法方案 400、改价前后读数快照不变、
   样表下载白名单、导出 CSV。
2. **以 Dockerfile 中的同一命令启动 Gunicorn**
   （`python -m gunicorn -b 127.0.0.1:8000 -w 2 wsgi:app`，等价于镜像 CMD），
   运行 `bash scripts/smoke_e2e.sh` → **`SMOKE RESULT: ALL CHECKS PASSED`**（13 组）。
   关键实测数字（主样表 + 内置示例方案，补报/更正之前）：

   | 表号 | 月电量 kWh | 旧费用 元 | 新费用 元 | 差额(新−旧) 元 | 判定 |
   |---|---:|---:|---:|---:|---|
   | M001 | 4206.07 | 2373.64 | 3118.78 | **+745.14** | 上涨 |
   | M002 | 2603.61 | 1431.98 | 1786.48 | **+354.50** | 上涨 |
   | M003 | 8608.54 | 5015.12 | 6577.49 | **+1562.37** | 上涨 |
   | M004 | 3200.01 | 1770.00 | 2044.76 | **+274.75** | 上涨 |
   | M005 | 1801.10 | 990.60 | 1327.62 | **+337.02** | 上涨 |
   | M006 | 2393.25 | 1316.29 | 1289.89 | **−26.39** | 下降 |
   | M007 | — | — | — | 漏报 24 小时 | 缺报，不试算 |

   合计（仅 6 张完整表）：旧 ¥12,897.64、新 ¥16,145.02、差额 **+¥3,247.38**，
   上涨 5 表 / 下降 1 表。无效样例上传返回 400，SQLite 读数仍为 5016 行、
   混入的 M901 为 0 行、`import_batches` 增加一条 rejected；
   更正后 M001 指定时刻 Wh=1500（批次 `updated=3`）；
   补报后读数 5040 行、7 表全部完整；导出 CSV 与页面一致；
   用极端价格再次试算，`reading_rows` 始终为同一份快照。
3. **静态校验**：所有 Python 文件 `py_compile` 通过；`smoke_e2e.sh` `bash -n` 通过；
   `docker-compose.yml` 经 YAML 解析通过（service `energy-trial` + 命名卷 `energy-data`）。

## 未完成项 / 已知限制

- **未能在本沙箱实际执行 `docker compose build/up`**：环境中没有 Docker CLI/守护进程，
  且当前用户无 root/sudo。Dockerfile 基于标准 `python:3.11-slim`、仅安装
  Flask/Gunicorn 两个纯 Python 依赖，且镜像的启动命令已在本地用同版本 Gunicorn
  真实跑通；但镜像构建与 Compose 编排需在有 Docker 的环境中做最后一次确认。
- 无登录/权限与多用户隔离，定位为能耗员单机/内网工具；生产部署请设置 `SECRET_KEY`
  （Compose 已支持环境变量）并按需加反向代理/HTTPS。
- 表号来自导入数据，没有独立“电表台账”：从未出现在任何 CSV 中的表无法被列出；
  “缺报”指已出现的表在目标月缺少整点小时。
- 方案配置是全局保存的（不按月份绑定）；试算始终对当前所选月份的读数执行。
- CSV 时间只接受整点小时起点（分/秒非 0 即判无效），这是需求口径；
  不支持 15/30 分钟粒度。
- 沙箱内无浏览器，未做真实浏览器截图/前端点击测试；页面行为由 Flask Test Client、
  curl 冒烟与模板渲染断言覆盖。
