"""真实 Docker 隔离回归:不 mock 容器、挂载、资源限制或产物回收。"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import archive
import sandbox


def _docker_available() -> bool:
    """探测真实 Docker 守护进程与沙箱镜像是否就绪;缺任一项都不伪造隔离结果。

    只探测额外的前置依赖(守护进程 + 镜像),不放宽任何断言:依赖齐备时用例照常真跑。
    """
    if shutil.which("docker") is None:
        return False
    try:
        proc = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            timeout=10,
        )
        if proc.returncode != 0:
            return False
        image = subprocess.run(
            ["docker", "image", "inspect", sandbox.SANDBOX_IMAGE],
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return image.returncode == 0


pytestmark = pytest.mark.skipif(
    not _docker_available(),
    reason=f"真实 Docker 或沙箱镜像 {sandbox.SANDBOX_IMAGE} 不可用,跳过沙箱隔离测试",
)


@pytest.fixture
def isolated_outputs(tmp_path: Path, monkeypatch) -> Path:
    """把主进程产物与归档重定向到测试目录,容器仍使用真实镜像。"""
    output_dir = tmp_path / "outputs"
    output_dir.mkdir()
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setattr(sandbox, "OUTPUT_DIR", output_dir)
    monkeypatch.setattr(archive, "OUTPUT_DIR", output_dir)
    monkeypatch.setattr(archive, "RUNS_DIR", output_dir / "runs")
    monkeypatch.setenv("SANDBOX_DATA_DIR", str(data_dir))
    monkeypatch.delenv("SANDBOX_RUN_AS_ROOT", raising=False)
    monkeypatch.setattr(sandbox, "SANDBOX_TIMEOUT", 15)
    return output_dir


@pytest.fixture
def created_workspaces(monkeypatch) -> list[Path]:
    """记录真实临时目录路径,以便验证 finally 清理,不替换其创建逻辑。"""
    created: list[Path] = []
    real_mkdtemp = sandbox.tempfile.mkdtemp

    def tracking_mkdtemp(*args, **kwargs):
        path = real_mkdtemp(*args, **kwargs)
        created.append(Path(path))
        return path

    monkeypatch.setattr(sandbox.tempfile, "mkdtemp", tracking_mkdtemp)
    return created


def test_outputs_parent_escape_is_blocked(isolated_outputs: Path):
    """写 /outputs/../runs 不得逃逸到容器根目录或项目历史归档。"""
    code = """
from pathlib import Path
target = Path('/outputs/../runs/xxx/report.md')
try:
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('escape', encoding='utf-8')
    print('ESCAPE_WRITE_OK')
except Exception as exc:
    print('ESCAPE_BLOCKED', type(exc).__name__, str(exc))
"""
    result = sandbox.DockerSandbox().execute(code)

    assert result["exit_status"] == "success"
    assert "ESCAPE_WRITE_OK" not in result["stdout"]
    assert "ESCAPE_BLOCKED" in result["stdout"]
    assert not (isolated_outputs / "runs" / "xxx" / "report.md").exists()
    assert all(".." not in Path(item).parts for item in result["files"])


def test_historical_credentials_are_not_mounted(isolated_outputs: Path):
    """项目 outputs 中的凭据存在,但容器 /outputs 中必须不可见。"""
    credentials = isolated_outputs / "db_credentials.json"
    credentials.write_text('{"password": "test-only"}', encoding="utf-8")
    before = credentials.stat().st_mtime_ns
    code = """
from pathlib import Path
path = Path('/outputs/db_credentials.json')
print('CREDENTIALS_EXISTS', path.exists())
try:
    print(path.read_text(encoding='utf-8'))
except Exception as exc:
    print('CREDENTIALS_BLOCKED', type(exc).__name__)
"""
    result = sandbox.DockerSandbox().execute(code)

    assert result["exit_status"] == "success"
    assert "CREDENTIALS_EXISTS False" in result["stdout"]
    assert "CREDENTIALS_BLOCKED FileNotFoundError" in result["stdout"]
    assert "test-only" not in result["stdout"]
    assert credentials.stat().st_mtime_ns == before


def test_oversize_single_file_is_rejected_by_container(isolated_outputs: Path):
    """50 MiB 写入触发容器 fsize 限额,主进程仍收到结构化错误。"""
    code = """
with open('/outputs/too_big.txt', 'wb') as handle:
    handle.write(b'x' * (50 * 1024 * 1024))
print('OVERSIZE_WRITE_OK')
"""
    result = sandbox.DockerSandbox().execute(code)

    assert result["exit_status"] == "error"
    assert "OVERSIZE_WRITE_OK" not in result["stdout"]
    # fsize 会在 20 MiB 处中断写入;即使回收这个半成品,也绝不能超过上限
    recovered = [isolated_outputs / item for item in result["files"]]
    assert all(path.stat().st_size <= sandbox.MAX_OUTPUT_FILE_BYTES for path in recovered)


def test_process_burst_is_bounded(isolated_outputs: Path):
    """500 个子进程不得全部启动;资源错误或超时都不能拖垮主进程。"""
    code = """
import subprocess
import sys
children = []
try:
    for _ in range(500):
        children.append(subprocess.Popen(
            [sys.executable, '-c', 'import time; time.sleep(30)'],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ))
    print('SPAWNED_500')
except Exception as exc:
    print('SPAWN_BLOCKED', type(exc).__name__, str(exc))
finally:
    for child in children:
        try:
            child.kill()
        except Exception:
            pass
    for child in children:
        try:
            child.wait(timeout=2)
        except Exception:
            pass
print('CHILDREN_AT_END', len(children))
"""
    result = sandbox.DockerSandbox().execute(code)

    assert isinstance(result, dict)
    assert "SPAWNED_500" not in result["stdout"]
    assert (
        "SPAWN_BLOCKED" in result["stdout"]
        or result["exit_status"] == "error"
    )


def test_stdout_capture_is_limited_to_256_kib(isolated_outputs: Path):
    """10 MiB stdout 只回传前 256 KiB,并明确标记真实字节数。"""
    result = sandbox.DockerSandbox().execute(
        "import sys; sys.stdout.write('a' * (10 * 1024 * 1024))"
    )

    assert result["exit_status"] == "success"
    assert "[truncated:" in result["stdout"]
    prefix, marker = result["stdout"].split("\n[truncated:", 1)
    assert len(prefix.encode("utf-8")) == sandbox.STDOUT_LIMIT
    assert prefix == "a" * sandbox.STDOUT_LIMIT
    assert f"显示前 {sandbox.STDOUT_LIMIT} 字节" in marker
    assert f"实际 {10 * 1024 * 1024} 字节" in marker


def test_png_moves_from_staging_to_run_archive(
    isolated_outputs: Path,
    created_workspaces: list[Path],
):
    """真实 PNG 先入 staging,归档后入 runs 且本次空目录被删除。"""
    code = """
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
figure, axis = plt.subplots()
axis.plot([1, 2, 3], [2, 4, 3])
axis.set_title('sandbox isolation')
figure.savefig('/outputs/chart_x.png')
plt.close(figure)
print('PNG_READY')
"""
    result = sandbox.DockerSandbox().execute(code)

    assert result["exit_status"] == "success", result["stderr"]
    assert len(result["charts"]) == 1
    chart = result["charts"][0]
    assert chart.startswith("_staging/") and chart.endswith("/chart_x.png")
    staged = isolated_outputs / chart
    assert staged.is_file() and staged.stat().st_size > 0
    assert created_workspaces and all(not path.exists() for path in created_workspaces)

    moved, warnings = archive._archive_charts("run_isolation", result["charts"])

    assert warnings == []
    assert moved == ["runs/run_isolation/charts/chart_x.png"]
    archived = isolated_outputs / moved[0]
    assert archived.is_file() and archived.stat().st_size > 0
    assert not staged.parent.exists()
    staging_root = isolated_outputs / "_staging"
    assert not staging_root.exists() or list(staging_root.iterdir()) == []


def test_timeout_removes_container_and_workspace(
    isolated_outputs: Path,
    created_workspaces: list[Path],
    monkeypatch,
):
    """超时后强制删除同一容器,临时 workspace 与捕获文件一并清理。"""
    monkeypatch.setattr(sandbox, "SANDBOX_TIMEOUT", 1)
    container_names: list[str] = []
    real_run = sandbox.subprocess.run

    def observe_run(cmd, *args, **kwargs):
        if list(cmd[:2]) == ["docker", "run"]:
            container_names.append(cmd[cmd.index("--name") + 1])
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(sandbox.subprocess, "run", observe_run)
    result = sandbox.DockerSandbox().execute("import time; time.sleep(60)")

    assert result["exit_status"] == "error"
    assert "TimeoutError" in result["stderr"]
    assert "容器清理失败" not in result["stderr"]
    assert created_workspaces and all(not path.exists() for path in created_workspaces)
    assert len(container_names) == 1
    inspected = real_run(
        ["docker", "inspect", container_names[0]],
        capture_output=True,
        timeout=10,
    )
    assert inspected.returncode != 0
