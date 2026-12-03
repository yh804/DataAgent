# 指标快照

> 本文件由 `scripts/collect_metrics.py` 生成,请勿手改;数字全部来自真实产物。
> 生成时间: 2026-12-04T00:33:26

## 指标

| 指标 | 数值 | 口径 |
|---|---|---|
| 单元测试 | 331 | `pytest --collect-only -q`(默认采集) |
| 回归评估 | 21/24 (87.5%,2 条 skip) | 最新 eval_report_20261204_003158.json(2026-12-04T00:31:58) |
| 运行总数 / 成功率 | 87 / 100.0% | `outputs/index.jsonl` 的 status(只记录完成归档的运行) |
| 单轮沙箱耗时 | p50 1.7 s / 均值 2.1 s | index.jsonl 的 duration_ms(非空样本 87 条) |
| token 均值 | 7,266 | index.jsonl 的 token_used(跳过 null,样本 87 条) |
| 审批决策 | 40 次:auto 0 (0.0%) / confirm 40 (100.0%) | `outputs/approvals.jsonl` 的 level(auto / confirm)占比 |
| 人工拒绝 | 0 | decided_by=human 且 action=reject |
| 会话数 / 已删除 | 6 / 29 | sessions.jsonl / deletions.jsonl 去重 thread_id |

## 测量口径

- 机器: Windows 11 (AMD64);Python 3.13.14
- Docker: 29.8.2
- 模型: deepseek-chat(通过 OpenAI 兼容接口调用)
- 样本量: runs 87 条 / approvals 40 条 / sessions 6 条 / eval 26 条 / tests 331 条
- 生成方式: `python scripts/collect_metrics.py`(默认采集 pytest 用例数;不调 LLM、不起容器、不联网)

## 复现命令

```bash
python -m pytest -q                     # 离线单元测试
python eval/run_eval.py                 # 端到端回归(需 Docker + LLM)
python scripts/smoke.py                 # 冒烟自检(无需 Docker / LLM)
python scripts/collect_metrics.py
```
