"""eval/run_eval.py 的离线测试:分组过滤、指标解析、超时、exit code 与报告结构。

全部用例不调用 LLM、不启动 Docker,可在默认 CI 中执行。
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "eval"))
# spawn 子进程要按模块名重新导入本文件来反序列化 worker,故把 tests 目录也加入路径
sys.path.insert(0, str(Path(__file__).resolve().parent))

import run_eval  # noqa: E402


def _write_cases(tmp_path: Path, cases: list[dict]) -> Path:
    path = tmp_path / "cases.json"
    path.write_text(json.dumps({"cases": cases}, ensure_ascii=False), encoding="utf-8")
    return path


def test_load_cases_filters_by_group_and_id(tmp_path: Path):
    """--group 可多选,与 --case 叠加时取交集。"""
    path = _write_cases(
        tmp_path,
        [
            {"id": "a", "group": "numeric", "question": "q"},
            {"id": "b", "group": "multiturn", "question": "q"},
            {"id": "c", "question": "q"},
        ],
    )

    assert [c["id"] for c in run_eval.load_cases(path, groups=["numeric"])] == ["a"]
    assert [c["id"] for c in run_eval.load_cases(path, groups=["numeric", "multiturn"])] == ["a", "b"]
    assert [c["id"] for c in run_eval.load_cases(path)] == ["a", "b", "c"]
    assert [c["id"] for c in run_eval.load_cases(path, "c")] == ["c"]
    # 默认分组为 general
    assert [c["id"] for c in run_eval.load_cases(path, groups=["general"])] == ["c"]


def test_parse_metric_lines_supports_negative_scientific_and_thousands():
    """METRIC 行支持负数、科学计数法与千分位逗号。"""
    stdout = (
        "some log\n"
        "METRIC gmv=1,193,284.77\n"
        "METRIC delta=-3.25e+05\n"
        "METRIC p_value=0.024534\n"
        "METRIC broken=abc\n"
        "not a metric line\n"
    )

    metrics = run_eval._parse_metric_lines(stdout)

    assert metrics["gmv"] == 1193284.77
    assert metrics["delta"] == -325000.0
    assert metrics["p_value"] == 0.024534
    assert "broken" not in metrics


def test_metric_tolerance_failure_contains_expected_actual_and_deviation():
    """metric_tolerance 失败详情必须给出期望 / 实际 / 偏差方向。"""
    case = {
        "id": "x",
        "checks": {"metric_tolerance": {"metric_id": "gmv", "value": 1000.0, "rel_tol": 0.01}},
    }
    state = {"exec_result": {"stdout": "METRIC gmv=1200\n", "stderr": "", "charts": []}}

    asserts = run_eval.check_case(case, state, 10, None)

    failure = [item for item in asserts if not item["ok"]]
    assert len(failure) == 1
    detail = failure[0]["detail"]
    assert "期望 1000" in detail
    assert "实际 1200" in detail
    assert "+20.0%" in detail


def test_metric_tolerance_missing_metric_includes_stderr_tail():
    """解析不到 METRIC 时,失败详情要带 stderr 末尾。"""
    case = {
        "id": "x",
        "checks": {"metric_tolerance": {"metric_id": "gmv", "value": 1000.0}},
    }
    state = {"exec_result": {"stdout": "no metric here\n", "stderr": "line1\nline2\n", "charts": []}}

    asserts = run_eval.check_case(case, state, 10, None)

    failure = [item for item in asserts if not item["ok"]]
    assert failure and "stderr 末" in failure[0]["detail"]
    assert "line2" in failure[0]["detail"]


def _blocking_worker(case: dict, result_queue) -> None:
    """测试用子进程入口:一直阻塞,直到父进程 terminate。"""
    time.sleep(60)


def _big_payload_worker(case: dict, result_queue) -> None:
    """测试用子进程入口:返回超过管道缓冲(约 4KB)的结果。"""
    result_queue.put({"id": "big", "status": "PASS", "blob": "x" * 200_000})


def test_run_case_isolated_returns_timeout_failure():
    """超过 timeout 的子进程必须被 terminate,并记为 FAIL(timeout)。"""
    result = run_eval.run_case_isolated(
        {"id": "slow", "group": "general", "question": "q"},
        timeout=1,
        worker=_blocking_worker,
    )

    assert result["status"] == "FAIL"
    assert result["asserts"][0]["name"] == "case_timeout"
    assert "1s" in result["asserts"][0]["detail"]


def test_run_case_isolated_drains_large_result_without_deadlock():
    """大于管道缓冲的结果也要正常取回,不能被误判超时(回归:join 早于 get 死锁)。"""
    result = run_eval.run_case_isolated(
        {"id": "big", "group": "general", "question": "q"},
        timeout=60,
        worker=_big_payload_worker,
    )

    assert result["status"] == "PASS", result.get("asserts")
    assert len(result["blob"]) == 200_000


def test_exit_code_rules():
    """只有确定性 FAIL 返回 1;全 PASS / 全 SKIP 返回 0。"""
    assert run_eval._exit_code([{"status": "PASS"}, {"status": "SKIP"}]) == 0
    assert run_eval._exit_code([{"status": "SKIP"}]) == 0
    assert run_eval._exit_code([{"status": "PASS"}, {"status": "FAIL"}]) == 1


def test_write_report_contains_required_fields(tmp_path: Path, monkeypatch):
    """报告必须包含 git_sha / model / python / 起止时间 / summary 与结构化 cases。"""
    monkeypatch.setattr(run_eval, "OUTPUT_DIR", tmp_path)
    results = [
        {
            "id": "case_x",
            "group": "numeric",
            "status": "PASS",
            "result": "PASS",
            "duration_ms": 12,
            "run_id": "run_1",
            "asserts": [{"name": "metric_tolerance:gmv", "ok": True, "detail": ""}],
            "failures": [],
        }
    ]
    meta = {
        "git_sha": "abc123",
        "model": "deepseek-chat",
        "python": "3.13.0",
        "started_at": "2026-12-01T10:00:00",
        "finished_at": "2026-12-01T10:01:00",
        "duration_ms": 60000,
    }

    path = run_eval.write_report(results, meta, judge=None)
    report = json.loads(path.read_text(encoding="utf-8"))

    assert path.name.startswith("eval_report_")
    assert report["git_sha"] == "abc123"
    assert report["model"] == "deepseek-chat"
    assert report["python"] == "3.13.0"
    assert report["started_at"] and report["finished_at"]
    assert report["summary"] == {
        "passed": 1,
        "failed": 0,
        "skipped": 0,
        "total": 1,
        "duration_ms": 12,
    }
    case = report["cases"][0]
    assert case["id"] == "case_x"
    assert case["group"] == "numeric"
    assert case["run_id"] == "run_1"
    assert case["asserts"][0]["name"] == "metric_tolerance:gmv"
    assert report["judge"] is None


def test_skip_result_is_not_failure():
    """skip_unless_env 未置 1 时记 SKIP,不计入失败。"""
    case = {"id": "db_x", "group": "db", "skip_unless_env": "EVAL_DB", "question": "q"}
    result = run_eval._skip_result(case)

    assert result["status"] == "SKIP"
    assert result["failures"] == []
    assert "EVAL_DB" in result["skip_reason"]
