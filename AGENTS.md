# AGENTS.md

本文件只做指针，不复制规则正文。

## 唯一正本
- 长期规则：`.trae/rules/数据分析agent构建规则.md`（v1.3）。
- 运行时行为：以 `prompts.py` 的系统提示词为准；改提示词后同步更新规则。

## 必须遵守
- 主进程禁止执行 AI 生成代码，只能经 `sandbox.py` 的沙箱，由 `execute_code` 调用。
- 全量数据、密钥、凭据不进 LLM 上下文。
- 数字结论必须能回溯到代码与数据版本；异常显式报告。
- 规则与代码冲突时以规则为准；确认规则过时则先改规则，不在代码里静默绕过。

## 提交前验收
1. `.venv\Scripts\python.exe -m pytest -q`
2. `.venv\Scripts\python.exe scripts\smoke.py`
3. `.venv\Scripts\python.exe eval\run_eval.py`（共 26 条：24 条执行 + 2 条 db 默认 skip，要求 24/24 PASS）
