"""数据分析 Agent 一键回归评估脚本（支持分组、单条超时与结构化报告）。

逐条执行 eval/cases.json 中的用例,按 checks 判定 PASS / FAIL / SKIP,输出表格,
并把完整报告落到 outputs/eval/eval_report_<时间戳>.json。
只有确定性断言失败时 exit 1;全部 skip 时 exit 0;judge 结果不参与 exit code。

用法：
    python eval/run_eval.py                          # 跑全部用例
    python eval/run_eval.py --group numeric --group multiturn
    python eval/run_eval.py --case num_gmv           # 只跑指定 id（--only 为旧别名）
    python eval/run_eval.py --verbose                # 失败时打印 final_answer

环境变量：
    EVAL_CASE_TIMEOUT   单条用例超时秒数（默认 240）
    EVAL_DB=1           启用 group=db 的数据库用例（默认 skip）
    MYSQL_TEST_DSN      db 分组使用的真实 MySQL DSN（仅在 EVAL_DB=1 时需要）
    DEEPSEEK_API_KEY    LLM_API_KEY 缺失时的兜底密钥（CI 无 .env 时使用）

前置条件：
    1. .env 已配置 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL；
    2. Docker Desktop 在运行,且已执行 `docker build -t data-agent-sandbox:py311 sandbox/`；
    3. 需要的数据集由用例自动暂存到 data/processed（用后即删）。

支持的检查项（缺省即不检查）：
    - final_contains / final_contains_any / final_not_contains / final_not_empty
      （final_not_contains 是子串匹配,只适合整词或长句;inf/nan 等短词请用
       final_not_contains_re,否则会误命中 infer_unit / infinite 这类标识符）
    - final_not_contains_re（正则 search;如 "\\binf\\b" 只命中独立 inf）
    - error_contains / error_empty
    - charts_min
    - messages_contains
    - max_duration_ms
    - report_sections / summary_contains / summary_contains_any / summary_not_contains
      / summary_contains_aux（辅助信号,命中记 detail,不计入 PASS/FAIL）
    - stdout_contains / stdout_not_contains（只检查沙箱 stdout,不含问题回显）
    - metric_tolerance {metric_id, value, rel_tol}（rel_tol 缺省 0.005）
    - metric_range {metric_id, min, max}
    - run_id_changed（仅多轮用例）
    - dataset_name_equals（仅多轮用例）
    - recovery_path（重试成功或明确报错,二选一）
    - recovery_retry（读 outputs/runs/<run_id>/result.json 的 iteration,要求 >= 2）

用例字段：
    id / question（或 turns 多轮）/ group / checks / note
    datasets（从 domains/<pack>/examples 或 eval/fixtures 暂存）/ fixtures / pack
    skip_unless_env（环境变量未置 1 时记 SKIP）
    db 分组额外使用 sql / timeout_ms,直接经真实 MySQL 适配器执行,不调用 LLM
"""

from __future__ import annotations

import argparse
import json
import math
import multiprocessing as mp
import os
import platform
import queue as queue_module
import re
import shutil
import subprocess
import sys
import time
import traceback
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlparse

# 把项目根目录加入 sys.path,使 `from main import run_agent` 在 eval/ 子目录下可用
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
# eval/ 目录也加入 sys.path,保证 `from judge import judge_report` 在 -m 运行时同样可用
sys.path.insert(0, str(Path(__file__).resolve().parent))


def _apply_deepseek_key_fallback() -> None:
    """LLM_API_KEY 缺失时用 DEEPSEEK_API_KEY 兜底,保证 CI 无 .env 也能跑。

    先加载 .env(与 main 的口径一致),再判断 LLM_API_KEY 是否仍为空:
    .env 或进程环境里已有的密钥优先,只有都缺失时才用 DEEPSEEK_API_KEY 兜底;
    全程不把密钥打印到任何输出。

    Returns:
        None(仅改写当前进程环境变量,子进程经 multiprocessing 继承)。
    """
    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        # 依赖缺失时不阻断评估:CI 走环境变量同样可用
        pass
    if os.getenv("LLM_API_KEY", "").strip():
        return
    fallback = os.getenv("DEEPSEEK_API_KEY", "").strip()
    if fallback:
        os.environ["LLM_API_KEY"] = fallback


# 必须在 import main 之前调用:main 导入时同样 load_dotenv(),且 dotenv 不覆盖已存在的环境变量
_apply_deepseek_key_fallback()

# 引用 main 模块以读取 LAST_TRACE_PATH(本文件也有 main() 函数,故用别名避免遮蔽)
import main as main_module
from main import run_agent

# 评估用例与报告输出路径
CASES_PATH = Path(__file__).resolve().parent / "cases.json"
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
OUTPUT_DIR = PROJECT_ROOT / "outputs"
DATA_DIR = PROJECT_ROOT / "data" / "processed"

# 单条用例默认超时(秒):LLM + Docker 冷启动足够,异常用例不会拖死整轮
CASE_TIMEOUT_DEFAULT = 240
# 报告里 stderr 末 N 行,失败时便于直接定位
STDERR_TAIL_LINES = 20
# metric_tolerance 缺省相对容差
DEFAULT_REL_TOL = 0.005


def _case_timeout() -> int:
    """读取 EVAL_CASE_TIMEOUT,非法值回退默认 240 秒。"""
    raw = os.getenv("EVAL_CASE_TIMEOUT", str(CASE_TIMEOUT_DEFAULT)).strip()
    try:
        value = int(raw)
    except ValueError:
        return CASE_TIMEOUT_DEFAULT
    return value if value > 0 else CASE_TIMEOUT_DEFAULT


def load_cases(
    cases_path: Path | None = None,
    only_id: str | None = None,
    groups: list[str] | None = None,
) -> list[dict]:
    """加载评估用例,支持任意 JSON 路径、单条 id 与分组过滤。

    Args:
        cases_path: 用例文件路径;None 时用默认 eval/cases.json。
        only_id: 仅运行该 id（--case / --only）;None 表示不按 id 过滤。
        groups: 仅运行这些 group（--group 可重复）;None 或空表示全部。

    Returns:
        用例字典列表。

    Raises:
        FileNotFoundError: 用例文件不存在。
        ValueError: 指定 id 或分组没有任何匹配用例。
    """
    path = cases_path or CASES_PATH
    if not path.is_file():
        raise FileNotFoundError(f"评估用例文件不存在: {path}")

    data = json.loads(path.read_text(encoding="utf-8"))
    cases = data.get("cases", [])

    if only_id:
        filtered = [c for c in cases if c.get("id") == only_id]
        if not filtered:
            raise ValueError(f"--case 指定的用例 id 不存在: {only_id}")
        cases = filtered
    if groups:
        wanted = set(groups)
        cases = [c for c in cases if c.get("group", "general") in wanted]
        if not cases:
            raise ValueError(f"--group 未匹配到任何用例: {sorted(wanted)}")
    return cases


def _resolve_case_sources(case: dict, pack_dir: Path | None) -> list[Path]:
    """按用例声明的 datasets / fixtures 找出宿主机源文件。

    Args:
        case: 单条用例;读取 datasets / fixtures / pack 字段。
        pack_dir: 用例文件位于 domains/<name>/eval/ 时的领域包根目录。

    Returns:
        源文件路径候选列表（不保证存在,调用方逐一判断）。
    """
    sources: list[Path] = []
    examples_dirs: list[Path] = []
    if pack_dir is not None:
        examples_dirs.append(pack_dir / "examples")
    pack = case.get("pack")
    if pack:
        examples_dirs.append(PROJECT_ROOT / "domains" / str(pack) / "examples")
    for name in case.get("datasets") or []:
        for directory in examples_dirs:
            sources.append(directory / name)
        sources.append(FIXTURES_DIR / name)
    for name in case.get("fixtures") or []:
        sources.append(FIXTURES_DIR / name)
    return sources


def _stage_case_datasets(case: dict, pack_dir: Path | None) -> list[Path]:
    """把用例引用的数据集复制到 data/processed,仅在目标缺失时复制。

    Args:
        case: 单条用例;读取 datasets / fixtures / pack。
        pack_dir: 领域包根目录;None 表示不是领域包用例。

    Returns:
        本次实际复制进去的目标路径,供评测结束后清理;
        已存在而跳过的文件不在列表里（那是用户自己的数据,绝不动）。
    """
    staged: list[Path] = []
    needed: list[str] = []
    for name in (case.get("datasets") or []) + (case.get("fixtures") or []):
        if name and name not in needed:
            needed.append(name)

    for name in needed:
        # 运行时按 PROJECT_ROOT 解析,便于测试重定向到临时目录
        target = PROJECT_ROOT / "data" / "processed" / name
        if target.exists():
            continue
        for source in _resolve_case_sources(case, pack_dir):
            if source.name != name or not source.is_file():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            staged.append(target)
            break
    return staged


def _cleanup_staged_datasets(staged: list[Path]) -> None:
    """评测结束后删除本次复制进去的数据文件,只删自己复制的。

    Args:
        staged: _stage_case_datasets 返回的路径列表。
    """
    for path in staged:
        try:
            path.unlink()
        except OSError:
            # 文件可能已被用户或上一次运行挪走,清理失败不影响评测结论
            pass


def _messages_text(state: dict) -> str:
    """把 state["messages"] 里所有消息的 content 拼成一段文本。"""
    parts: list[str] = []
    for msg in state.get("messages", []):
        content = getattr(msg, "content", None)
        if content is None and isinstance(msg, dict):
            content = msg.get("content")
        if content:
            parts.append(str(content))
    return "\n".join(parts)


def _report_text(state: dict) -> str:
    """读取本次运行的 report.md 正文;找不到时返回空串。"""
    run_id = state.get("run_id") or ""
    if not run_id:
        return ""
    report_path = OUTPUT_DIR / "runs" / run_id / "report.md"
    if not report_path.is_file():
        return ""
    return report_path.read_text(encoding="utf-8")


def _summary_body(report_text: str) -> str:
    """取报告「## 一句话结论」到「## 图表」之间的汇总正文。"""
    start_marker = "## 一句话结论"
    end_marker = "## 图表"
    start = report_text.find(start_marker)
    if start == -1:
        return ""
    end = report_text.find(end_marker, start)
    if end == -1:
        end = len(report_text)
    return report_text[start:end]


def _run_result(state: dict) -> dict:
    """读取本次运行归档的 result.json(含 iteration 等),找不到返回空字典。

    Args:
        state: 运行状态;读取其中的 run_id 定位归档目录。

    Returns:
        解析后的 result.json 字典;文件缺失或解析失败时返回 {}。
    """
    run_id = state.get("run_id") or ""
    if not run_id:
        return {}
    path = OUTPUT_DIR / "runs" / run_id / "result.json"
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _parse_metric_lines(stdout: str) -> dict[str, float]:
    """从 stdout 解析「METRIC <metric_id>=<数值>」行。

    支持负数、科学计数法与千分位逗号（如 METRIC gmv=1,193,284.77）。

    Args:
        stdout: 沙箱执行结果的标准输出;每行一个指标。

    Returns:
        解析成功的指标字典（float）;格式不符或无法解析的行直接跳过。
    """
    metrics: dict[str, float] = {}
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped.startswith("METRIC "):
            continue
        body = stripped[len("METRIC "):]
        if "=" not in body:
            continue
        metric_id, _, raw_value = body.partition("=")
        metric_id = metric_id.strip()
        if not metric_id:
            continue
        cleaned = raw_value.strip().replace(",", "").replace("，", "")
        try:
            metrics[metric_id] = float(cleaned)
        except ValueError:
            continue
    return metrics


def _fmt_num(value: float) -> str:
    """把数值格式化成人类可读字符串（不用科学计数法,去掉多余零）。"""
    # NaN / ±inf 无法转 int,原样输出,避免断言格式化本身抛异常掩盖真实差异
    if not math.isfinite(value):
        return str(value)
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    return f"{value:.6f}".rstrip("0").rstrip(".")


def _stderr_tail(state: dict, lines: int = STDERR_TAIL_LINES) -> str:
    """取沙箱 stderr 的最后若干行,供失败详情与报告使用。"""
    text = str((state.get("exec_result") or {}).get("stderr") or "")
    tail = text.splitlines()[-lines:]
    return "\n".join(tail)


def _add(asserts: list[dict], name: str, ok: bool, detail: str = "") -> None:
    """追加一条结构化断言;失败时保留期望 / 实际 / 偏差等细节。"""
    asserts.append({"name": name, "ok": bool(ok), "detail": "" if ok else detail})


def check_case(
    case: dict,
    state: dict,
    duration_ms: int,
    meta: dict | None = None,
) -> list[dict]:
    """按用例 checks 逐项校验,返回结构化断言列表。

    Args:
        case: 单条用例字典（含 checks / tolerance）。
        state: 最后一轮 run_agent 返回的最终状态。
        duration_ms: 本用例墙钟耗时（毫秒）。
        meta: 多轮附加信息 {run_ids, dataset_name, turn_count};单轮可为 None。

    Returns:
        [{"name", "ok", "detail"}];detail 仅在失败时非空。
    """
    checks = case.get("checks", {}) or {}
    meta = meta or {}
    asserts: list[dict] = []

    final = state.get("final_answer", "") or ""
    err = state.get("error_analysis", "") or ""
    exec_result = state.get("exec_result") or {}
    stdout = str(exec_result.get("stdout") or "")
    charts = exec_result.get("charts", []) or []
    msgs = _messages_text(state)

    for expected in checks.get("final_contains", []):
        _add(
            asserts,
            f"final_contains:{expected}",
            expected in final,
            f"期望 final_answer 包含 {expected!r}，实际末尾为 {final[-200:]!r}",
        )

    any_expected = checks.get("final_contains_any", [])
    if any_expected:
        hit = [token for token in any_expected if token in final]
        _add(
            asserts,
            "final_contains_any",
            bool(hit),
            f"期望至少出现 {any_expected!r} 之一，实际末尾为 {final[-200:]!r}",
        )

    for forbidden in checks.get("final_not_contains", []):
        _add(
            asserts,
            f"final_not_contains:{forbidden}",
            forbidden not in final,
            f"期望 final_answer 不包含 {forbidden!r}，实际出现",
        )

    # final_not_contains_re:正则 search 语义。用于 inf/nan 等短词,
    # 避免 \binf\b 命中 infer_unit / infinite 这类标识符里的子串。
    for pattern in checks.get("final_not_contains_re", []):
        matched = re.search(pattern, final)
        hit = matched.group(0) if matched else ""
        _add(
            asserts,
            f"final_not_contains_re:{pattern}",
            matched is None,
            f"期望 final_answer 不匹配正则 {pattern!r}，实际命中 {hit!r}",
        )

    if "final_not_empty" in checks:
        want = bool(checks["final_not_empty"])
        _add(
            asserts,
            "final_not_empty",
            bool(final) == want,
            f"期望 final_not_empty={want}，实际 final_answer 长度 {len(final)}",
        )

    for expected in checks.get("error_contains", []):
        _add(
            asserts,
            f"error_contains:{expected}",
            expected in err,
            f"期望 error_analysis 包含 {expected!r}，实际为 {err[-200:]!r}",
        )

    if "error_empty" in checks:
        want = bool(checks["error_empty"])
        _add(
            asserts,
            "error_empty",
            (not err) == want,
            f"期望 error_analysis 为空={want}，实际为 {err[-200:]!r}",
        )

    if "charts_min" in checks:
        _add(
            asserts,
            "charts_min",
            len(charts) >= checks["charts_min"],
            f"期望图表数 >= {checks['charts_min']}，实际 {len(charts)}",
        )

    for expected in checks.get("messages_contains", []):
        _add(
            asserts,
            f"messages_contains:{expected}",
            expected in msgs,
            f"期望 messages 包含 {expected!r}",
        )

    if "max_duration_ms" in checks:
        _add(
            asserts,
            "max_duration_ms",
            duration_ms <= checks["max_duration_ms"],
            f"期望耗时 <= {checks['max_duration_ms']}ms，实际 {duration_ms}ms",
        )

    sections = checks.get("report_sections", [])
    if sections:
        report_text = _report_text(state)
        if not report_text:
            _add(
                asserts,
                "report_sections",
                False,
                f"找不到运行报告（run_id={state.get('run_id')!r}）",
            )
        else:
            for section in sections:
                _add(
                    asserts,
                    f"report_sections:{section}",
                    section in report_text,
                    f"期望 report.md 包含章节 {section!r}",
                )

    need_summary = (
        checks.get("summary_contains")
        or checks.get("summary_contains_any")
        or checks.get("summary_not_contains")
    )
    if need_summary:
        report_text = _report_text(state)
        if not report_text:
            _add(
                asserts,
                "summary",
                False,
                f"找不到运行报告（run_id={state.get('run_id')!r}）",
            )
        else:
            body = _summary_body(report_text)
            if not body:
                _add(
                    asserts,
                    "summary",
                    False,
                    "report.md 缺少「## 一句话结论」汇总正文",
                )
            for expected in checks.get("summary_contains", []):
                _add(
                    asserts,
                    f"summary_contains:{expected}",
                    expected in body,
                    f"期望汇总正文包含 {expected!r}",
                )
            any_summary = checks.get("summary_contains_any", [])
            if any_summary:
                _add(
                    asserts,
                    "summary_contains_any",
                    any(token in body for token in any_summary),
                    f"期望汇总正文至少包含 {any_summary!r} 之一",
                )
            for forbidden in checks.get("summary_not_contains", []):
                _add(
                    asserts,
                    f"summary_not_contains:{forbidden}",
                    forbidden not in body,
                    f"期望汇总正文不包含 {forbidden!r}，实际出现",
                )

    # summary_contains_aux:仅作辅助信号(命中记 detail),不作为 PASS 条件。
    # 用于「结论可能有多种合理措辞」的场景,避免把 LLM 措辞波动当作失败。
    aux_tokens = checks.get("summary_contains_aux", [])
    if aux_tokens:
        report_text = _report_text(state)
        body = _summary_body(report_text) if report_text else ""
        hit = [token for token in aux_tokens if token in body]
        asserts.append(
            {
                "name": "summary_contains_aux",
                "ok": True,
                "detail": f"辅助信号(不计入判定):命中 {hit!r},候选 {aux_tokens!r}",
            }
        )

    for expected in checks.get("stdout_contains", []):
        _add(
            asserts,
            f"stdout_contains:{expected}",
            expected in stdout,
            f"期望沙箱 stdout 包含 {expected!r}，实际末尾为 {stdout[-200:]!r}",
        )

    for forbidden in checks.get("stdout_not_contains", []):
        _add(
            asserts,
            f"stdout_not_contains:{forbidden}",
            forbidden not in stdout,
            f"期望沙箱 stdout 不包含 {forbidden!r}，实际出现",
        )

    # ---- metric_tolerance（数字裁判,失败信息含期望 / 实际 / 偏差）----
    tolerance = checks.get("metric_tolerance") or case.get("tolerance")
    if tolerance:
        metric_id = tolerance.get("metric_id") or tolerance.get("metric") or ""
        expected = tolerance.get("value")
        rel_tol = tolerance.get("rel_tol")
        if rel_tol is None:
            rel_tol = DEFAULT_REL_TOL
        parsed = _parse_metric_lines(stdout)
        if metric_id not in parsed:
            _add(
                asserts,
                f"metric_tolerance:{metric_id}",
                False,
                (
                    f"未输出 METRIC {metric_id} 行（期望 {expected}）;"
                    f"stderr 末 {STDERR_TAIL_LINES} 行:\n{_stderr_tail(state)}"
                ),
            )
        elif expected is not None:
            actual = parsed[metric_id]
            rel_err = abs(actual - expected) / max(abs(expected), 1e-12)
            deviation = (actual - expected) / expected * 100 if expected else float("nan")
            _add(
                asserts,
                f"metric_tolerance:{metric_id}",
                rel_err <= rel_tol,
                (
                    f"{metric_id} 期望 {_fmt_num(expected)}，实际 {_fmt_num(actual)}，"
                    f"偏差 {deviation:+.1f}%（相对误差 {rel_err:.2%}，容差 {rel_tol:.3%}）"
                ),
            )

    # ---- metric_range（如 p 值必须落在 [0.02, 0.04]）----
    metric_range = checks.get("metric_range")
    if metric_range:
        metric_id = metric_range.get("metric_id") or metric_range.get("metric") or ""
        low = metric_range.get("min")
        high = metric_range.get("max")
        parsed = _parse_metric_lines(stdout)
        if metric_id not in parsed:
            _add(
                asserts,
                f"metric_range:{metric_id}",
                False,
                (
                    f"未输出 METRIC {metric_id} 行（期望区间 [{low}, {high}]）;"
                    f"stderr 末 {STDERR_TAIL_LINES} 行:\n{_stderr_tail(state)}"
                ),
            )
        else:
            actual = parsed[metric_id]
            _add(
                asserts,
                f"metric_range:{metric_id}",
                low <= actual <= high,
                f"{metric_id} 期望区间 [{low}, {high}]，实际 {_fmt_num(actual)}",
            )

    # ---- 多轮断言 ----
    run_ids = meta.get("run_ids") or []
    if checks.get("run_id_changed"):
        changed = len(run_ids) >= 2 and all(run_ids) and run_ids[-1] != run_ids[0]
        _add(
            asserts,
            "run_id_changed",
            changed,
            f"期望第二轮 run_id 与首轮不同，实际 run_ids={run_ids!r}",
        )

    if "dataset_name_equals" in checks:
        expected = checks["dataset_name_equals"]
        actual = meta.get("dataset_name", "")
        _add(
            asserts,
            "dataset_name_equals",
            actual == expected,
            f"期望 dataset_name={expected!r}，实际 {actual!r}",
        )

    # ---- 恢复路径：重试后成功,或明确报错且不给假数据 ----
    if checks.get("recovery_path"):
        iteration = int(state.get("iteration", 0) or 0)
        exit_status = exec_result.get("exit_status")
        if exit_status == "success":
            ok = iteration >= 2 and "次失败" in msgs
            detail = (
                f"期望成功前至少失败一次（iteration>=2 且 messages 有失败记录），"
                f"实际 iteration={iteration}，messages 含失败={'次失败' in msgs}"
            )
        else:
            markers = ("不可重试", "失败", "缺少", "无法", "不一致", "不存在")
            ok = bool(final.strip()) and any(
                marker in final or marker in err for marker in markers
            )
            detail = (
                "期望失败时 final_answer 明确写出失败原因（含 "
                f"{markers!r} 之一），实际 final_answer={final[-200:]!r}"
            )
        _add(asserts, "recovery_path", ok, detail)

    # ---- 重试用例:以归档 result.json 的 iteration 为准,不靠措辞判断是否重试 ----
    if checks.get("recovery_retry"):
        result = _run_result(state)
        iteration = int(result.get("iteration", state.get("iteration", 0)) or 0)
        # 成功分支会清空 error_analysis,故「曾经失败过」用 messages 里的
        # 「第 N/3 次失败」记录来佐证;iteration 本身已由 result.json 判定。
        failed_hist = ("次失败" in msgs) or bool(err.strip())
        final_ack = ("修正" in final) or ("重试" in final)
        ok = iteration >= 2 and (failed_hist or final_ack)
        _add(
            asserts,
            "recovery_retry",
            ok,
            (
                "期望触发重试:result.json 的 iteration>=2，且 messages 有失败记录"
                "或 final 提到修正/重试;"
                f"实际 iteration={iteration}, failed_hist={failed_hist}, "
                f"final_ack={final_ack}"
            ),
        )

    return asserts


def _install_first_exec_error() -> None:
    """测试注入:让本进程内第一次 execute_code 调用返回瞬时失败。

    为什么需要注入:该 agent 在生成代码前会先用 describe_dataset 画像,
    看到 object dtype / 抽样值后首版就会写防御性清洗(errors="coerce" 等),
    因此用脏数据几乎无法自然触发「执行报错→反思重试」这条恢复路径。
    注入一次瞬时失败可以稳定覆盖重试链路;断言仍按真实 iteration 判定,
    不改变任何业务代码与提示词。
    """
    import nodes.code_analyst as code_analyst

    class _OneShotFail:
        """包装 execute_code,第一次调用返回失败,之后透传真实工具。"""

        def __init__(self, real):
            self.real = real
            self.fired = False

        def invoke(self, args, config=None):
            if not self.fired:
                self.fired = True
                return {
                    "stdout": "",
                    "stderr": "ParserError: 首次读取时字段解析失败(测试注入的瞬时错误)",
                    "return_value": None,
                    "charts": [],
                    "files": [],
                    "duration_ms": 1,
                    "exit_status": "error",
                }
            return self.real.invoke(args, config=config)

    code_analyst.execute_code = _OneShotFail(code_analyst.execute_code)


def _execute_case(case: dict) -> dict:
    """在子进程中执行一条用例（单轮或多轮）,返回可 JSON 序列化的结果。

    Args:
        case: 用例字典。

    Returns:
        结构化结果 {id, group, status, result, duration_ms, run_id, asserts, ...}。
    """
    case_id = case["id"]
    group = case.get("group", "general")
    start = time.perf_counter()
    turns = case.get("turns") or [case["question"]]
    thread_id = uuid.uuid4().hex
    state: dict = {}
    run_ids: list[str] = []

    if case.get("inject_first_exec_error"):
        _install_first_exec_error()

    try:
        for index, question in enumerate(turns):
            # 同一 thread_id:首轮全新初始化,后续轮续跑以继承 dataset_name 等字段
            state = run_agent(
                question,
                thread_id=thread_id,
                continue_session=index > 0,
                auto_approve=True,
            )
            run_ids.append(str(state.get("run_id") or ""))
    except Exception:  # 图执行或依赖异常：结构化记失败,不吞掉现场
        duration_ms = int((time.perf_counter() - start) * 1000)
        detail = "run_agent 抛出异常:\n" + traceback.format_exc()
        return {
            "id": case_id,
            "group": group,
            "status": "FAIL",
            "result": "FAIL",
            "duration_ms": duration_ms,
            "iteration": None,
            "charts": [],
            "final_answer": "",
            "error_analysis": "",
            "run_id": "",
            "run_ids": run_ids,
            "trace_path": main_module.LAST_TRACE_PATH or "",
            "asserts": [{"name": "case_execution", "ok": False, "detail": detail}],
            "failures": [detail],
            "stderr_tail": "",
        }

    duration_ms = int((time.perf_counter() - start) * 1000)
    meta = {
        "run_ids": run_ids,
        "first_run_id": run_ids[0] if run_ids else "",
        "turn_count": len(turns),
        "dataset_name": str(state.get("dataset_name") or ""),
    }
    asserts = check_case(case, state, duration_ms, meta)
    failures = [
        f"{item['name']}: {item['detail']}" for item in asserts if not item["ok"]
    ]
    return {
        "id": case_id,
        "group": group,
        "status": "PASS" if not failures else "FAIL",
        "result": "PASS" if not failures else "FAIL",
        "duration_ms": duration_ms,
        "iteration": state.get("iteration"),
        "charts": (state.get("exec_result") or {}).get("charts", []) or [],
        "final_answer": state.get("final_answer", "") or "",
        "error_analysis": state.get("error_analysis", "") or "",
        "run_id": state.get("run_id", "") or "",
        "run_ids": run_ids,
        "dataset_name": meta["dataset_name"],
        "trace_path": main_module.LAST_TRACE_PATH or "",
        "asserts": asserts,
        "failures": failures,
        "stderr_tail": _stderr_tail(state),
    }


def _execute_db_case(case: dict) -> dict:
    """通过真实 MySQL 适配器执行 db 用例并复用确定性 checks。

    Args:
        case: 含 sql 与可选 timeout_ms 的 db 用例;DSN 从 MYSQL_TEST_DSN 读取。

    Returns:
        与普通 eval 相同的结构化结果;预期拒绝或超时由 checks 判定 PASS。
    """
    from db_adapter import MysqlAdapter

    started = time.perf_counter()
    state = {
        "final_answer": "",
        "error_analysis": "",
        "messages": [],
        "exec_result": {"stdout": "", "stderr": "", "charts": []},
    }
    try:
        dsn = os.getenv("MYSQL_TEST_DSN", "").strip()
        if not dsn:
            raise ValueError("未设置 MYSQL_TEST_DSN,无法执行真实数据库 eval")
        parsed = urlparse(dsn)
        if parsed.scheme != "mysql":
            raise ValueError("MYSQL_TEST_DSN 必须使用 mysql:// 协议")
        config = {
            "host": parsed.hostname or "127.0.0.1",
            "port": parsed.port or 3306,
            "user": unquote(parsed.username or ""),
            "password": unquote(parsed.password or ""),
            "database": unquote((parsed.path or "/").lstrip("/")) or "bizdata",
        }
        timeout_ms = case.get("timeout_ms")
        timeout_seconds = float(timeout_ms) / 1000 if timeout_ms is not None else None
        adapter = MysqlAdapter()
        adapter.test(config)
        result = adapter.run_select(
            config,
            case["sql"],
            timeout_seconds=timeout_seconds,  # db_timeout 用 1ms 触发真实服务端超时
        )
        message = f"查询成功,返回 {result['row_count']} 行"
        state["final_answer"] = message
        state["exec_result"]["stdout"] = message
    except Exception as exc:
        message = str(exc)
        state["final_answer"] = message
        state["error_analysis"] = message
        state["exec_result"]["stderr"] = message

    duration_ms = int((time.perf_counter() - started) * 1000)
    asserts = check_case(case, state, duration_ms)
    failures = [item["name"] + ": " + item["detail"] for item in asserts if not item["ok"]]
    return {
        "id": case["id"],
        "group": "db",
        "status": "PASS" if not failures else "FAIL",
        "result": "PASS" if not failures else "FAIL",
        "duration_ms": duration_ms,
        "iteration": None,
        "charts": [],
        "final_answer": state["final_answer"],
        "error_analysis": state["error_analysis"],
        "run_id": "",
        "run_ids": [],
        "trace_path": "",
        "asserts": asserts,
        "failures": failures,
        "stderr_tail": state["exec_result"]["stderr"],
    }


def _case_worker(case: dict, result_queue) -> None:
    """子进程入口：执行用例并把结果放回队列,任何异常都转成 FAIL。"""
    try:
        result = _execute_db_case(case) if case.get("group") == "db" else _execute_case(case)
    except BaseException:
        result = {
            "id": case.get("id", ""),
            "group": case.get("group", "general"),
            "status": "FAIL",
            "result": "FAIL",
            "duration_ms": 0,
            "iteration": None,
            "charts": [],
            "final_answer": "",
            "error_analysis": "",
            "run_id": "",
            "run_ids": [],
            "trace_path": "",
            "asserts": [
                {"name": "worker_crash", "ok": False, "detail": traceback.format_exc()}
            ],
            "failures": ["worker_crash: " + traceback.format_exc()],
            "stderr_tail": "",
        }
    result_queue.put(result)


def _timeout_result(case: dict, timeout: int) -> dict:
    """构造超时用例的 FAIL 结果（status=FAIL, 断言名 case_timeout）。"""
    return {
        "id": case.get("id", ""),
        "group": case.get("group", "general"),
        "status": "FAIL",
        "result": "FAIL",
        "duration_ms": timeout * 1000,
        "iteration": None,
        "charts": [],
        "final_answer": "",
        "error_analysis": "",
        "run_id": "",
        "run_ids": [],
        "trace_path": "",
        "asserts": [
            {
                "name": "case_timeout",
                "ok": False,
                "detail": f"单条用例超过 {timeout}s 未完成，子进程已 terminate",
            }
        ],
        "failures": [f"case_timeout: 单条用例超过 {timeout}s 未完成"],
        "stderr_tail": "",
    }


def _crash_result(case: dict, exit_code, duration_ms: int) -> dict:
    """构造子进程异常退出的 FAIL 结果（未拿到队列数据时使用）。"""
    detail = f"子进程异常退出（exitcode={exit_code}），未返回结果"
    return {
        "id": case.get("id", ""),
        "group": case.get("group", "general"),
        "status": "FAIL",
        "result": "FAIL",
        "duration_ms": duration_ms,
        "iteration": None,
        "charts": [],
        "final_answer": "",
        "error_analysis": "",
        "run_id": "",
        "run_ids": [],
        "trace_path": "",
        "asserts": [{"name": "worker_exit", "ok": False, "detail": detail}],
        "failures": [f"worker_exit: {detail}"],
        "stderr_tail": "",
    }


def run_case_isolated(
    case: dict,
    timeout: int,
    worker=_case_worker,
) -> dict:
    """在独立子进程中执行用例,超时 terminate 并返回 FAIL(timeout)。

    Args:
        case: 用例字典（必须可 pickle）。
        timeout: 超时秒数。
        worker: 子进程入口,默认 _case_worker;测试可注入阻塞函数。

    Returns:
        子进程返回的结构化结果,或超时 / 异常退出时构造的 FAIL 结果。
    """
    start = time.perf_counter()
    ctx = mp.get_context("spawn")
    result_queue = ctx.Queue()
    process = ctx.Process(target=worker, args=(case, result_queue))
    process.start()

    # 必须边等子进程边读队列:若先 join 再 get,子进程退出时 flush 队列的
    # feeder 线程会阻塞在写满的管道上(Windows 约 4KB),而父进程在等它退出,
    # 形成死锁,最终被误判为 case_timeout。这里用带截止时间的轮询读取。
    deadline = start + timeout
    result = None
    while True:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            break
        try:
            result = result_queue.get(timeout=min(remaining, 0.5))
            break
        except queue_module.Empty:
            if not process.is_alive():
                # 子进程已退出:数据可能还缓冲在管道里,再做一次短读兜底
                try:
                    result = result_queue.get(timeout=1.0)
                except queue_module.Empty:
                    pass
                break

    if result is not None:
        process.join(5)
        if process.is_alive():
            process.terminate()
            process.join()
        result_queue.close()
        result_queue.join_thread()
        return result

    # 走到这里:要么超时,要么子进程未返回结果就退出
    if process.is_alive():
        process.terminate()
        process.join(5)
        if process.is_alive():
            process.kill()
            process.join()
        result_queue.close()
        result_queue.join_thread()
        return _timeout_result(case, timeout)

    duration_ms = int((time.perf_counter() - start) * 1000)
    result_queue.close()
    result_queue.join_thread()
    return _crash_result(case, process.exitcode, duration_ms)


def _should_skip(case: dict) -> bool:
    """用例声明 skip_unless_env 且该环境变量未置 1 时返回 True。"""
    env_name = case.get("skip_unless_env")
    if not env_name:
        return False
    return str(os.getenv(env_name, "")).strip().lower() not in ("1", "true", "yes")


def _skip_result(case: dict) -> dict:
    """构造 SKIP 结果：不执行、不算失败、不参与 exit code。"""
    reason = f"缺少环境变量 {case.get('skip_unless_env')}=1"
    return {
        "id": case.get("id", ""),
        "group": case.get("group", "general"),
        "status": "SKIP",
        "result": "SKIP",
        "duration_ms": 0,
        "iteration": None,
        "charts": [],
        "final_answer": "",
        "error_analysis": "",
        "run_id": "",
        "run_ids": [],
        "trace_path": "",
        "asserts": [{"name": "skip", "ok": True, "detail": reason}],
        "failures": [],
        "stderr_tail": "",
        "skip_reason": reason,
    }


def _exit_code(results: list[dict]) -> int:
    """只有确定性断言失败返回 1;全部 PASS / SKIP 返回 0。"""
    return 1 if any(r.get("status") == "FAIL" for r in results) else 0


def _git_sha() -> str:
    """读取当前 HEAD sha;失败（非 git 仓库等）返回 "unknown"。"""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    sha = proc.stdout.strip()
    return sha if proc.returncode == 0 and sha else "unknown"


def print_table(results: list[dict]) -> None:
    """打印结果表格：id / 分组 / 结果 / 耗时 / 失败原因。"""
    id_width = max((len(r["id"]) for r in results), default=10)
    group_width = max((len(str(r.get("group", ""))) for r in results), default=5)
    header = (
        f"{'用例 id':<{id_width}}  {'分组':<{group_width}}  {'结果':<6}  "
        f"{'耗时':>8}  失败原因"
    )
    print("\n" + header)
    print("-" * len(header))
    for r in results:
        reason = "; ".join(r["failures"]) if r["failures"] else "-"
        print(
            f"{r['id']:<{id_width}}  {str(r.get('group', '')):<{group_width}}  "
            f"{r['status']:<6}  {r['duration_ms']:>6}ms  {reason}"
        )


def apply_judge(results: list[dict]) -> dict:
    """对每条结果的 report.md 汇总正文打分,返回 {"average", "cases"}。

    Args:
        results: run_one 返回的结果列表（需含 run_id / question）。

    Returns:
        judge 明细;全部失败或报告缺失时 average 为 None。

    为什么单独放在这里:
        判分是「展示性」能力,失败绝不能影响 PASS/FAIL;所有异常都被吞掉。
    """
    try:
        from judge import judge_report
    except Exception as exc:
        print(f"[eval] judge 模块加载失败,跳过判分: {exc}", file=sys.stderr)
        return {"average": None, "cases": {}}

    averages: list[float] = []
    details: dict[str, dict | None] = {}
    for result in results:
        run_id = result.get("run_id") or ""
        report_path = OUTPUT_DIR / "runs" / run_id / "report.md" if run_id else None
        if not report_path or not report_path.is_file():
            details[result["id"]] = None
            continue
        try:
            score = judge_report(
                report_path.read_text(encoding="utf-8"), result.get("question", "")
            )
        except Exception as exc:
            print(f"[eval] 判分异常(已忽略): {type(exc).__name__}: {exc}", file=sys.stderr)
            score = None
        details[result["id"]] = score
        if score:
            averages.append(float(score["average"]))

    average = round(sum(averages) / len(averages), 2) if averages else None
    return {"average": average, "cases": details}


def write_report(
    results: list[dict],
    meta: dict | None = None,
    judge: dict | None = None,
) -> Path:
    """把完整评估报告写到 outputs/eval/eval_report_<时间戳>.json。

    Args:
        results: 全部用例的结果字典列表。
        meta: 运行元信息（git_sha / model / python / started_at / finished_at）。
        judge: --judge 的明细;None 表示未启用。

    Returns:
        报告文件的 Path。
    """
    meta = meta or {}
    eval_dir = OUTPUT_DIR / "eval"
    eval_dir.mkdir(parents=True, exist_ok=True)

    passed = sum(1 for r in results if r.get("status") == "PASS")
    failed = sum(1 for r in results if r.get("status") == "FAIL")
    skipped = sum(1 for r in results if r.get("status") == "SKIP")
    total_duration = sum(int(r.get("duration_ms") or 0) for r in results)

    report = {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "git_sha": meta.get("git_sha", "unknown"),
        "model": meta.get("model", "unknown"),
        "python": meta.get("python", platform.python_version()),
        "started_at": meta.get("started_at", ""),
        "finished_at": meta.get("finished_at", ""),
        "duration_ms": meta.get("duration_ms", total_duration),
        "summary": {
            "passed": passed,
            "failed": failed,
            "skipped": skipped,
            "total": len(results),
            "duration_ms": total_duration,
        },
        # 旧字段保留,便于既有脚本读取
        "total": len(results),
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "judge_average": (judge or {}).get("average"),
        "judge": judge,
        "cases": results,
    }
    report_path = eval_dir / f"eval_report_{datetime.now():%Y%m%d_%H%M%S}.json"
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return report_path


def main() -> int:
    """评估主入口：解析参数、加载用例、逐条执行、输出表格与报告、返回 exit code。

    Returns:
        0 = 全部通过 / 全部跳过;1 = 存在确定性断言失败（供 CI 判断）。
    """
    parser = argparse.ArgumentParser(description="数据分析 Agent 回归评估")
    parser.add_argument("--case", default=None, help="只运行指定 id 的单条用例")
    parser.add_argument("--only", default=None, help="--case 的旧别名")
    parser.add_argument(
        "--group",
        action="append",
        default=None,
        help="只运行指定分组,可重复传（numeric/multiturn/injection/robustness/recovery/db）",
    )
    parser.add_argument(
        "--cases",
        default=None,
        help="用例文件路径,默认 eval/cases.json;可传 domains/ecommerce/eval/cases.json",
    )
    parser.add_argument(
        "--verbose", action="store_true", help="失败时打印 final_answer / error_analysis"
    )
    parser.add_argument(
        "--judge",
        action="store_true",
        help="启用 LLM-as-judge 打分(默认关闭,结果单独写入 report['judge'],不影响 PASS/FAIL)",
    )
    args = parser.parse_args()

    started_at = datetime.now().isoformat(timespec="seconds")
    total_start = time.perf_counter()

    cases_path = Path(args.cases).resolve() if args.cases else None
    case_id = args.case or args.only
    cases = load_cases(cases_path, case_id, args.group)
    if cases_path is None:
        path_display = str(CASES_PATH.relative_to(PROJECT_ROOT))
    else:
        try:
            path_display = str(cases_path.relative_to(PROJECT_ROOT))
        except ValueError:
            path_display = str(cases_path)
    groups_display = sorted({c.get("group", "general") for c in cases})
    print(
        f"[eval] 用例文件: {path_display};共加载 {len(cases)} 条;"
        f"分组: {', '.join(groups_display)}"
    )

    # 领域包用例:cases 文件位于 domains/<name>/eval/,数据在 domains/<name>/examples/
    pack_dir = cases_path.parent.parent if cases_path else None
    timeout = _case_timeout()
    print(f"[eval] 单条超时: {timeout}s;数据目录: {DATA_DIR}")

    results: list[dict] = []
    for index, case in enumerate(cases, 1):
        case_id = case["id"]
        if _should_skip(case):
            result = _skip_result(case)
            results.append(result)
            print(f"[{index}/{len(cases)}] 跳过 {case_id}: {result['skip_reason']}")
            continue

        # 每条用例的数据文件即用即清:用例之间互不残留,缺表负例的前提才成立;
        # 只删本次复制的,用户原有文件绝不动
        staged_files = _stage_case_datasets(case, pack_dir)
        try:
            print(f"[{index}/{len(cases)}] 运行 {case_id}: {case.get('question', case.get('turns'))!r}")
            result = run_case_isolated(case, timeout)
        finally:
            _cleanup_staged_datasets(staged_files)
        results.append(result)
        print(f"    -> {result['status']}  {result['duration_ms']}ms")

        if args.verbose and result["status"] == "FAIL":
            print(f"\n--- [{case_id}] final_answer ---")
            print(result["final_answer"] or "(空)")
            print(f"--- [{case_id}] error_analysis ---")
            print(result["error_analysis"] or "(空)")
            print(f"--- [{case_id}] stderr_tail ---")
            print(result["stderr_tail"] or "(空)")

    print_table(results)

    judge = None
    if args.judge:
        judge = apply_judge(results)
        print(f"[eval] judge 均分: {judge['average'] if judge['average'] is not None else '不可用'}")

    finished_at = datetime.now().isoformat(timespec="seconds")
    meta = {
        "git_sha": _git_sha(),
        "model": os.getenv("LLM_MODEL", "unknown"),
        "python": platform.python_version(),
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_ms": int((time.perf_counter() - total_start) * 1000),
    }
    report_path = write_report(results, meta, judge)

    passed = sum(1 for r in results if r["status"] == "PASS")
    failed = sum(1 for r in results if r["status"] == "FAIL")
    skipped = sum(1 for r in results if r["status"] == "SKIP")
    print(f"\n[eval] 通过 {passed}/{len(results)},失败 {failed},跳过 {skipped}")
    print(f"[eval] 完整报告: {report_path}")

    return _exit_code(results)


if __name__ == "__main__":
    sys.exit(main())
