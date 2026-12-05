# 验收报告（2026-12-05）

## 发布指纹

| 项目 | 值 |
|---|---|
| 受验代码基线 | `62a0d0c`（`main`） |
| 分支 | `main` |
| 验收日期 | 2026-12-05 |
| 模型 | `deepseek-chat`（Base URL：`https://api.deepseek.com`） |
| Python | 3.13.14（`.venv`） |
| 沙箱镜像 | `data-agent-sandbox:py311`，digest `sha256:f1e9e9b8f7b8524294784a3409b89ef04265b863e8086a9c1e73ba88336e7a6a` |
| 依赖口径 | `requirements.txt` / `requirements-dev.txt`（ruff 0.17.3、pytest-cov 7.0.0、coverage 7.18.0） |

完整环境口径与历史基线见 [release.md](release.md)。本报告不记录 API key 或其他凭据。
上一份基线报告保留在 [acceptance-2026-12-04.md](acceptance-2026-12-04.md)。

## 结果总览

| 步骤 | 命令 / 操作 | 结果 | 备注 |
|---|---|---|---|
| 单元测试 | `.venv\Scripts\python.exe -m pytest -q`（设 `MYSQL_TEST_DSN`） | **345 passed / 0 skipped** | 44.33s；MySQL 集成 7 条全部真连本机测试库 |
| 覆盖率 | `... -m pytest -q --cov=. --cov-report=term-missing --cov-fail-under=65` | **67.42%**（门槛 65） | `web/auth.py` 96%；CI 额外上传 `coverage.xml` |
| 冒烟 | `.venv\Scripts\python.exe scripts\smoke.py` | **全部通过** | import 链、结果结构、DB 校验、编码检测、检查点 |
| Lint | `.venv\Scripts\python.exe -m ruff check .` | **All checks passed** | 配置见根目录 `ruff.toml` |
| MySQL 集成 | `tests/test_mysql_integration.py` | **7 passed** | 本机测试库 + CI `mysql:8.0` service |
| CI | GitHub Actions [run #7](https://github.com/yh804/DataAgent/actions/runs/47472108152) | **success** | job 明细见下表 |
| 回归 | `.venv\Scripts\python.exe eval\run_eval.py`（`EVAL_DB=1` + `MYSQL_TEST_DSN`） | **26 PASS / 0 FAIL / 0 SKIP** | 报告 `outputs/eval/eval_report_20261205_165114.json` |

### CI run #7（`62a0d0c`）job 明细

| job | 关键 step | 结论 |
|---|---|---|
| `lint` | 安装依赖 → `ruff check .` → `node --check web/static/app.js` | success |
| `test` | Initialize containers（`mysql:8.0`）→ 安装依赖 → 构建沙箱镜像 → 单元测试与覆盖率门槛 → 上传覆盖率报告（artifact `coverage-xml`）→ smoke → MySQL 真实回归评估 | success |

## 本轮变更

1. **MySQL 真实集成**（`fa57342`）：`tests/test_mysql_integration.py` 改为「DSN 优先 → Docker 临时容器 → 两者都不可用才 skip」，7 条用例全部真连库（连接 / `list_tables` / `describe_table` 对齐 `information_schema` / 行数 / 写操作拒绝 / 只读会话 / 超时映射 / 注入拦截）；`db.py` 拦截 `information_schema`，`db_adapter.py` 超时文案补「查询超时」；`eval` 的 db 用例改走真实适配器，CI 加 `mysql:8.0` service 与 `MYSQL_TEST_DSN`。
2. **覆盖率基线**（`667c6c3`）：`requirements-dev.txt` 锁 `pytest-cov==7.0.0` / `coverage==7.18.0`；新增 `pyproject.toml` 覆盖率配置（`source=["."]`，只 omit `tests/*`、`.venv/*`、`outputs/*`）；实测基线 67.18%，门槛设为 65，CI 上传 `coverage.xml`。
3. **Web 单令牌鉴权**（`62a0d0c`）：新增 `web/auth.py`（`WEB_AUTH_TOKEN` 为空即关闭；非空时除 `/api/health` 外全部要求 `Authorization: Bearer`，`hmac.compare_digest` 校验，令牌不进日志/trace/异常）；前端统一带令牌、401 弹输入框、设置弹窗可退出；补双模式测试与部署说明。
4. **eval 回归门禁**（本次）：新增 `.github/workflows/eval.yml`（`workflow_dispatch` + 每周一 02:00 cron，不挂 push/PR；MySQL service + `EVAL_DB=1`；上传 `eval-report` artifact；失败后打印 total/passed/failed/skipped 与失败 case id）；`eval/run_eval.py` 增加 `DEEPSEEK_API_KEY` → `LLM_API_KEY` 兜底（`.env` 优先），保证 CI 无 `.env` 也能跑。

## 已知限制

- 未设置 `MYSQL_TEST_DSN` 时，7 条 MySQL 集成用例要先靠 Docker 拉起 `mysql:8.0`；本机缺该镜像时会报错而不是 skip，因此本地全绿需要提供 DSN（CI 已固定提供）。
- eval 存在 LLM 文案抖动：同一提交首轮可能有个别 `summary_contains` 断言失败（本日 `case_ab_significance` 出现过一次），单条复跑即 PASS；门禁不做自动重试，失败需人工看 artifact。
- `eval.yml` 依赖仓库密钥 `DEEPSEEK_API_KEY`，未配置时 job 直接失败并提示。
- Web 鉴权是单令牌（默认关闭），没有多用户 / 权限模型。

## 复现

```powershell
$env:MYSQL_TEST_DSN='mysql://<user>:<password>@127.0.0.1:3306/<database>'
$env:EVAL_DB='1'
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe scripts\smoke.py
.\.venv\Scripts\python.exe eval\run_eval.py
.\.venv\Scripts\python.exe -m ruff check .
```
