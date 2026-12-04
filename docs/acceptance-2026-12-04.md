# v0.2.1 验收报告（2026-12-04）

## 发布指纹

| 项目 | 值 |
|---|---|
| 受验代码基线 | `510a7f3`（`main`） |
| 分支 | `main` |
| 验收日期 | 2026-12-04 |
| 模型 | `deepseek-chat`（Base URL：`https://api.deepseek.com`） |
| Python | 3.13.14（`.venv`） |
| 沙箱镜像 | `data-agent-sandbox:py311`，digest `sha256:f1e9e9b8f7b8524294784a3409b89ef04265b863e8086a9c1e73ba88336e7a6a` |
| 依赖口径 | `requirements.txt` / `requirements-dev.txt`（ruff 0.17.3） |

完整环境口径与历史基线见 [release.md](release.md)。本报告不记录 API key 或其他凭据。

## 结果总览

| 步骤 | 命令 / 操作 | 结果 | 备注 |
|---|---|---|---|
| 单元测试 | `.venv\Scripts\python.exe -m pytest -q` | **330 passed / 3 skipped** | 29.41s；3 个 skip 均为 `MYSQL_TEST_DSN` 未设置的 MySQL 集成用例 |
| 冒烟 | `.venv\Scripts\python.exe scripts\smoke.py` | **全部通过** | import 链、结果结构、DB 校验、编码检测、检查点 |
| 回归 | `.venv\Scripts\python.exe eval\run_eval.py` | **24 PASS / 0 FAIL / 2 SKIP** | 报告 `outputs/eval/eval_report_20261204_214545.json`（采集于 `54dc841`） |
| Lint | `.venv\Scripts\ruff.exe check .` | **All checks passed** | 配置见根目录 `ruff.toml` |
| CI | GitHub Actions run `47350713849` | **success** | lint（ruff + node --check）与 test（docker build + pytest + smoke）均通过 |

## 本轮修复与变更

1. **沙箱产物隔离**：每次执行使用独立临时目录，只把 `out/` 挂进容器；产物按白名单（图片/表格/文本）回收到 `outputs/_staging/<exec_id>/`，`cleanup_stale_staging` 定期清理。容器不再能读写 `outputs/` 内的检查点、凭据与审计日志。
2. **沙箱加固**：`--pids-limit 128`、`--ulimit fsize=20971520`、`--cap-drop ALL`、`--read-only`、`tmpfs /tmp 64m`、`--user 65534`；stdout 截断 256KB、stderr 64KB；超时强制 `docker rm -f`。
3. **CI 暴露并修复的跨平台问题**：容器内以 nobody 运行时，Linux 上临时输出目录不可写（`PermissionError: /outputs/chart_x.png`），已在挂载前 `chmod 0o777`（`510a7f3`），Ubuntu runner 复跑通过。
4. **eval 覆盖扩展**：26 条用例（24 条执行 + 2 条 db 默认 skip）；修正 `num_aov` 口径描述（禁止额外排除金额为 0 的订单），黄金值与容差未放宽。
5. **ruff 门禁**：新增 `ruff.toml`（收窄 select、按文件忽略、`E402` 因 dotenv 导入顺序豁免），CI lint job 强制 `ruff check .`。
6. **文档同步**：新增 `Dockerfile`、`compose.yml`、`docs/backlog.md`、`docs/configuration.md`，并修正 README 中的测试与 eval 数字。

## 已知限制

- 3 个 MySQL 集成用例与 2 条 db eval 用例默认跳过（未提供测试库 DSN）；MySQL 适配器仅由 mock/单元测试覆盖。
- eval 报告采集于 `54dc841`；其后 `510a7f3` 仅修改沙箱临时目录权限，已由 330 条单测与 CI 覆盖，未重跑完整 eval。
- 跨平台差异由 Ubuntu CI 兜底；Windows 本机路径/编码行为不再单独作为证据。

## 复现

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe scripts\smoke.py
.\.venv\Scripts\python.exe eval\run_eval.py
.\.venv\Scripts\ruff.exe check .
```
