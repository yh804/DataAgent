# v0.2.0 验收报告（2026-11-30）

## 发布指纹

- 受验代码基线：`12cdcd106d89872bbbb8846e2b9b22bae64c24e8`（`main`）。
- 模型：`deepseek-chat`，Base URL：`https://api.deepseek.com`。
- 依赖 SHA-256：`7943724faed166971965976c483c89718269907b83edffe98a11f0c1162f9fc9`。
- Docker Client / Server：29.8.2 / 29.8.2。
- 沙箱镜像：`data-agent-sandbox:py311`，ID / digest：`sha256:f1e9e9b8f7b8524294784a3409b89ef04265b863e8086a9c1e73ba88336e7a6a`。
- 完整环境口径见 [release.md](release.md)。本报告不记录 API key 或其他凭据。

## 结果总览

| 步骤 | 命令 / 操作 | 结果 | 耗时 | 备注 |
|---|---|---|---|---|
| 单元测试 | `.venv\Scripts\python.exe -m pytest -q` | **312 passed / 3 skipped** | 65.06s | 无失败；命令墙钟 74.881s |
| 冒烟 | `.venv\Scripts\python.exe scripts\smoke.py` | **全部通过** | 25.071s | import 链、结果结构、DB 校验、编码检测、检查点均 OK |
| 回归 | `.venv\Scripts\python.exe eval\run_eval.py` | **2/9 PASS，7 FAIL** | 31.815s | 原始报告：`outputs/eval/eval_report_20261130_214144.json` |
| Web 手工 | 新建会话 → 附 `demo_sales.csv` → 提问 → 审批 → 运行 | **通过，一次提交成功** | 104.372s | 从发送到结果显示，包含人工审批等待；run_id=`20261130_214613_884a90` |

## 回归逐条结果

| 用例 id | 结果 | 耗时 |
|---|---|---:|
| `case_discover` | FAIL | 2.820s |
| `case_count_rows` | FAIL | 1.087s |
| `case_income_mean` | FAIL | 2.072s |
| `case_group_compare` | FAIL | 1.913s |
| `case_income_distribution_chart` | FAIL | 1.041s |
| `case_missing_file` | PASS | 1.176s |
| `case_clarify` | PASS | 1.597s |
| `case_summary_sections` | FAIL | 1.130s |
| `case_ab_significance` | FAIL | 1.685s |

## 失败用例与原始输出

以下断言和输出片段均取自本次 eval 原始 JSON 报告；未删除用例、未修改断言、未放宽阈值。

| 用例 id | 失败断言 | 原始输出片段 |
|---|---|---|
| `case_discover` | `final_contains 缺失: '测试数据.csv'` | `[code_analyst] 已登记 4 个数据集: ['demo_sales.csv', 'demo_users_pii.csv', 'players.csv', 'players_2.csv']` |
| `case_count_rows` | `final_not_empty=True 但 final_answer 为空`；`summary 检查失败: 找不到运行报告(run_id='')` | `FileNotFoundError: 未登记的数据集: 测试数据.csv,请先调用 list_datasets()`；`final_answer=""`，`run_id=""` |
| `case_income_mean` | `final_not_empty=True 但 final_answer 为空`；`summary 检查失败: 找不到运行报告(run_id='')` | `FileNotFoundError: 未登记的数据集: 测试数据.csv,请先调用 list_datasets()`；`final_answer=""`，`run_id=""` |
| `case_group_compare` | `final_contains 缺失: '测试组'`；`final_contains 缺失: '对照组'`；`final_not_empty=True 但 final_answer 为空` | `FileNotFoundError: 未登记的数据集: 测试数据.csv,请先调用 list_datasets()`；`final_answer=""` |
| `case_income_distribution_chart` | `final_not_empty=True 但 final_answer 为空`；`charts_min=1 但实际生成 0 个图表` | `FileNotFoundError: 未登记的数据集: 测试数据.csv,请先调用 list_datasets()`；`final_answer=""`，`charts=[]` |
| `case_summary_sections` | `final_not_empty=True 但 final_answer 为空`；`report_sections 检查失败: 找不到运行报告(run_id='')` | `FileNotFoundError: 未登记的数据集: 测试数据.csv,请先调用 list_datasets()`；`final_answer=""`，`run_id=""` |
| `case_ab_significance` | `final_not_empty=True 但 final_answer 为空`；`summary 检查失败: 找不到运行报告(run_id='')` | `FileNotFoundError: 未登记的数据集: ab_data.csv,请先调用 list_datasets()`；`final_answer=""`，`run_id=""` |

## Web 手工验收证据

1. 新建会话并附上 `data/processed/demo_sales.csv`，提问「按月看订单金额趋势并画图」。
2. 页面出现审批卡，理由为「首次分析该数据集」；点击「运行」后完成分析。
3. 报告页显示运行 ID `20261130_214613_884a90`、一句话结论、关键发现、建议和局限。
4. 图表页显示 `chart_monthly_amount.png`，图片接口返回 200。
5. Trace 页可见 `route_after_review`、计划审批、代码执行等追踪项，Trace 接口返回 200。
6. 历史页可找到 2026-11-30 21:46 的本次会话与运行记录，状态为成功，沙箱耗时 12236ms。

## 结论

**当前版本不是 9/9，而是 2/9。** 差距是 7 条失败用例：其中 6 条涉及 `测试数据.csv` 缺失（5 条在描述数据集时报未登记，`case_discover` 的实际清单不满足断言），`case_ab_significance` 因 `ab_data.csv` 未登记而失败。Web 真实链路已跑通，但不能抵消回归失败。本次未修改功能逻辑、提示词、沙箱、回归用例或断言。
