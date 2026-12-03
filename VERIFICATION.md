# 修复交付核对报告：/api/trial 并发保存与试算一致性

日期：2026-12-03（沙箱环境，非 root Linux）

## 1. 任务要求与对应修复

| 任务描述 | 修复 |
|---|---|
| 两人分别用 `/api/trial` 保存旧/新电价，都收到成功回执，后生效请求把另一套改回原值 | `POST /api/trial` 在 `save:true` 时**只写请求中给出的角色**：新增 `pricing.save_roles()`，按 `schemes` 表的 `role` 主键逐行 upsert；只带 `old` 的请求不再重写 `new` 行（反之亦然）。同一请求的多个角色在**一个事务**内写入。 |
| 只试算时可能把已换掉的电价和刚补报的读数放在一起算 | 新增 `pricing.read_snapshot()` / `load_trial_snapshot()`：GET `/trial`、POST `/trial`、`/trial/export`、`/api/trial` 全部在**一个只读事务**内读取两套生效方案与当月读数分组；`compute_trial(grouped=...)` 复用该快照。未指定的电价取快照中的已保存方案，与读数同源。 |
| 费用和缺报状态按保存生效时的两套电价和读数计算；网页一次保存两套也一样 | 网页表单始终提交两套，`save_schemes()` 在单事务内原子保存两套，随后读回生效方案 + 同一读数快照计算；API 部分保存后用“请求值 + 快照中另一角色”的生效对计算。新旧费用与缺报判定始终基于同一份读数分组。 |
| 写入失败要报错，保留此前已生效的方案 | 保存包裹 `try/except sqlite3.Error`：API 返回 **500** `{"error":"方案保存失败，本次写入未生效，此前已保存的方案保持不变：…"}`；网页返回 **500** 错误条并回显表单。`save_roles` 的 `with conn` 事务保证中途失败整体回滚（测试用触发器在第二角色 UPDATE 上注入 ABORT，验证先执行的第一角色写入也被回滚）。 |
| 打开试算页/API 只试算不保存时，未指定电价和读数来自同一份已提交数据；期间补报仍能入库 | 同一张量快照保证跨表一致；WAL 只读事务不阻塞写，专门测试证明快照打开期间另一连接的补报可提交且快照视图不变、提交后新快照可见。网页渲染后不持有事务。 |
| API 请求和响应格式不变 | 请求字段（`month`/`old`/`new`/`save` 及价格字段别名）与响应 `_serialize_result` 结构、Decimal 字符串、400 错误体均未改动；21 个测试与冒烟第 7/10/13 组持续断言。 |
| Docker Compose 启动；网页可选月份试算 | `docker-compose.yml` 未改（`energy-trial` 服务、`8000:8000`、`DB_PATH=/data/energy.db`、`energy-data` 卷、healthcheck）；Dockerfile CMD 增加 `--preload` 消除双 worker 全新卷首启 WAL 锁竞争，`db.connect()` 增加 WAL 切换重试。月份下拉/`?month=YYYY-MM` 已支持并经实测（含无读数月份与非法月份回退）。 |

## 2. 改动清单

- `app/pricing.py`：新增 `SCHEME_UPSERT_SQL`、`_upsert_scheme()`、`save_roles()`（角色级原子写，返回保存角色）；`save_schemes()` 改为两套的兼容包装；新增 `read_snapshot()`、`load_trial_snapshot()`；`compute_trial()` 增加可选 `grouped` 参数；模块文档补充一致性约定。
- `app/routes.py`：移除未使用的 `json` 导入、新增 `sqlite3` 与 `load_trial_snapshot/save_roles` 导入；四个试算入口统一快照；`api_trial()` 重写为“解析覆盖值 → 角色级保存（失败 500）→ 快照合并 → 计算”；`trial_calc()` 增加保存失败 500 渲染；`trial_export()` 改用快照；成功提示文案更新。
- `app/db.py`：`connect()` 对 `PRAGMA journal_mode=WAL` 增加 10 次退避重试。
- `Dockerfile`：CMD 改为 `gunicorn -b 0.0.0.0:8000 -w 2 --preload --timeout 60 wsgi:app`。
- `app/templates/trial.html`：试算提交提示与结果基准说明更新（中文文案，无结构/字段名变化）。
- `scripts/smoke_e2e.sh`：新增第 14 组并发分角色保存 E2E 断言（总数 13 → 14 组）。
- `tests/test_consistency_fix.py`：**新增 9 个回归测试**。
- `README.md`：更新 API 保存/快照语义、目录结构与本轮实测报告。
- `VERIFICATION.md`：本文件。

未改动：`app/importing.py`、`app/config.py`、`app/__init__.py`、`app/db.py` 以外的 schema、`wsgi.py`、`docker-compose.yml`、样例 CSV、既有 12 个测试。

## 3. 实测结果

环境无 Docker CLI/daemon 与 root（无法 `docker compose up`，见第 5 节）；
Flask 3.0.3 / gunicorn 23.0.0 / pytest 8.3.3 安装在仓库内 gitignore 的 `.pydeps/`。

1. `PYTHONPATH=/workspace/.pydeps python3 -m pytest tests/ -q`
   → **21 passed**（原 12 + 新 9）。
2. 修复前用屏障强制两个并发部分保存交叠，确定性复现主缺陷：最终 `new` 被覆盖回
   `0.90`（期望 `2.22`）；修复后同一脚本与 pytest 并发用例均 PASS。
3. 以与 Dockerfile 逐字等价的命令启动双 worker（含 `--preload`），全新 SQLite：
   - `/healthz` 约 1 秒返回 200；
   - `bash scripts/smoke_e2e.sh` → **SMOKE RESULT: ALL CHECKS PASSED（14 组）**；
     第 14 组两个并发 curl（old-only 标记 `1.2345/500/0.20`、new-only 标记
     `2.3456/700/0.30`）后直接查库，两套标记均存活；
   - 主样表数字与基线一致：补报前合计旧 ¥12,897.64 / 新 ¥16,145.02 /
     差额 +¥3,247.38（M007 缺 24h 不计费）；无效批次 400 且读数保持 5016 行；
     更正 `updated=3`；补报后 5040 行、7 表完整。
4. 额外真实 HTTP 场景（`/tmp/verify/live_extra.py`，全部 PASS）：
   - `?month=2026-12` 空月渲染、默认月 2026-11 结果、非法月份回退、导出 CSV；
   - 线程屏障对齐的跨 worker 并发部分保存 → old `3.3333/600/0.25`、
     new `4.4444/800/0.35` 同时持久化，两请求均 200；
   - 触发器注入写失败 → API 500 + 错误信封，旧方案完整保留，删触发器后恢复；
   - API 响应结构不变，补报后 `5040/7/7/0`，金额为字符串 Decimal。
5. `python3 -m py_compile app/*.py wsgi.py` 通过；`bash -n scripts/smoke_e2e.sh`
   通过；`docker-compose.yml` YAML 解析通过（服务/端口/卷/healthcheck 齐全）。

复现实验脚本（沙箱临时目录，不在仓库内）：`/tmp/verify/repro_bug.py`（基线复现）、
`/tmp/verify/verify_fix.py`（修复后强制交叠）、`/tmp/verify/run_live.sh`
（启动等价 CMD + 冒烟 + 额外场景驱动）、`/tmp/verify/live_extra.py`。

## 4. 建议的交付后确认（有 Docker 的环境）

```bash
cd /workspace
docker compose up --build        # 或 docker compose build && docker compose up -d
curl -s http://localhost:8000/healthz
bash scripts/smoke_e2e.sh        # 注意：脚本内直查 SQLite 的断言默认读 ./data/energy.db；
                                 # Compose 把库放在容器卷 /data/energy.db，如需在宿主机
                                 # 跑带 DB 断言的冒烟，可用 DB_PATH 指向对应库或改用 API 断言。
```

## 5. 未完成项 / 限制

- 本沙箱没有 Docker 运行时（无 `docker`/`podman`、无 daemon、无 root/sudo、
  无 rootless 容器工具），**未实际执行 `docker compose build/up`**；已用同版本
  依赖与逐字等价的 Gunicorn 双 worker 命令完成全量功能/并发/故障验证，Compose
  编排与镜像构建需在 Docker 环境做最后确认。
- 无浏览器，未做真实前端点击；页面逻辑由 Test Client、curl 与模板断言覆盖。
- 未执行 git commit（用户未要求）；归档解压导致 git 索引为“暂存删除 + 工作区
  未跟踪”状态，改动均在工作区。
- 既有产品限制保持不变：无登录/多用户隔离；方案全局保存不按月份绑定；
  CSV 仅接受整点小时；无独立电表台账。
