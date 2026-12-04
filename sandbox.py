"""沙箱后端：AI 生成代码的唯一执行环境。

设计约束(对应项目红线)：
- 主进程只用 subprocess 拉起容器 / 调用云端 API,绝不 exec / eval AI 代码;
- 所有后端实现统一接口 Sandbox.execute(code) -> dict,返回值结构固定;
- 一切异常(Docker 未启动、镜像缺失、超时、网络失败)都必须结构化返回,
  禁止向调用方抛出让图崩溃的未捕获异常。

后端切换：环境变量 SANDBOX_BACKEND = docker | e2b(默认 docker)。
"""

from __future__ import annotations

import base64
import contextlib
import logging
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

# 产物目录：路径收敛为常量,避免魔法路径散落各处
OUTPUT_DIR = Path("outputs")
# 数据目录默认值：入口可通过 SANDBOX_DATA_DIR 在运行时覆盖(analyze.py 用此机制)
DEFAULT_DATA_DIR = "data/processed"


def get_data_dir() -> Path:
    """返回当前数据目录(每次执行时读取环境变量 SANDBOX_DATA_DIR)。

    为什么不在导入时读取：analyze.py 会在运行期设置该变量,
    模块级常量会捕获导入时的旧值,导致 Docker 挂载的仍是 data/processed。
    """
    return Path(os.getenv("SANDBOX_DATA_DIR") or DEFAULT_DATA_DIR)


# 沙箱配置统一由环境变量驱动,便于在 Docker / E2B 之间切换而不改代码
SANDBOX_BACKEND = os.getenv("SANDBOX_BACKEND", "docker").strip().lower()
SANDBOX_IMAGE = os.getenv("SANDBOX_IMAGE", "data-agent-sandbox:py311")
SANDBOX_TIMEOUT = int(os.getenv("SANDBOX_TIMEOUT", "30"))
# 容器输出按字节截断,避免大输出撑爆内存与 LLM 上下文
STDOUT_LIMIT = 256 * 1024
STDERR_LIMIT = 64 * 1024
# 产物白名单与配额:后缀、文件数、单文件与总字节数同时生效
ALLOWED_OUTPUT_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".svg", ".html", ".csv", ".json", ".md", ".txt", ".xlsx",
}
MAX_OUTPUT_FILES = 30
MAX_OUTPUT_FILE_BYTES = 20 * 1024 * 1024
MAX_OUTPUT_TOTAL_BYTES = 100 * 1024 * 1024
# 图表类产物后缀,用于从本次白名单产物中区分 charts 与普通 files
CHART_SUFFIXES = {".png", ".jpg", ".jpeg", ".svg", ".html"}
STAGING_DIR_NAME = "_staging"
DEFAULT_STAGING_MAX_AGE_SECONDS = 3600

logger = logging.getLogger(__name__)

# 容器内的固定挂载点约定：代码文件 /code.py,数据 /data,产物 /outputs
_CONTAINER_CODE_PATH = "/code.py"
_CONTAINER_DATA_DIR = "/data"
_CONTAINER_OUTPUT_DIR = "/outputs"


def make_result(
    *,
    stdout: str = "",
    stderr: str = "",
    return_value: Any = None,
    charts: list[str] | None = None,
    files: list[str] | None = None,
    duration_ms: int = 0,
    exit_status: str = "error",
    warnings: list[str] | None = None,
) -> dict:
    """统一构造结构化执行结果,输出截断由后端在读取边界完成。

    Args:
        stdout: 标准输出文本(最多 256 KiB,超限标记由后端添加)。
        stderr: 标准错误文本(最多 64 KiB,超限标记由后端添加)。
        return_value: AI 代码的返回值(当前固定为 None)。
        charts: 本次图表产物路径列表(相对 outputs/ 的 posix 路径)。
        files: 本次全部白名单产物路径列表(含 charts)。
        duration_ms: 执行耗时(毫秒)。
        exit_status: 执行状态(可选值 "success" 或 "error")。
        warnings: 产物丢弃或回收警告(默认不加入结果键,保持旧结构兼容)。

    Returns:
        结构化执行结果;有警告时额外包含 warnings 键。
    """
    result = {
        "stdout": stdout,
        "stderr": stderr,
        "return_value": return_value,
        "charts": charts or [],
        "files": files or [],
        "duration_ms": duration_ms,
        "exit_status": exit_status,
    }
    if warnings:
        result["warnings"] = warnings
    return result


class Sandbox(ABC):
    """沙箱统一接口：任何后端都必须实现 execute(code) -> dict。

    返回值结构固定为：
    {stdout, stderr, return_value, charts, files, duration_ms, exit_status}
    """

    @abstractmethod
    def execute(self, code: str) -> dict:
        """在隔离环境中执行 AI 生成的代码并返回结构化结果。

        参数：
            code: 由 LLM 生成的 Python 源码字符串,必须是可独立运行的完整脚本
                  (含 import 语句,不依赖外部变量)。

        返回值结构固定为：
            {stdout, stderr, return_value, charts, files, duration_ms, exit_status}
        """
        raise NotImplementedError


def _docker_host_path(path: Path) -> str:
    """把本地路径转成 docker -v 可用的宿主机路径。

    参数：
        path: 本地文件或目录的 Path 对象(如 /home/user/data)。

    返回：
        可直接用于 docker run -v 参数的绝对路径字符串。
        Windows 上使用原生绝对路径(D:\\...),Docker Desktop 可直接识别;
        Linux/macOS 下 str(resolve()) 即为标准绝对路径,无需额外转换。
    """
    return str(Path(path).resolve())


def _read_captured_output(path: Path, limit: int) -> str:
    """读取捕获文件的前 limit 字节,并用原始文件大小标注截断。

    Args:
        path: stdout 或 stderr 的本地捕获文件路径。
        limit: 最多读取的字节数(字节,必须非负)。

    Returns:
        UTF-8 解码文本;超限时尾部附实际字节数与 truncated 标记。
    """
    actual_size = path.stat().st_size if path.is_file() else 0
    with path.open("rb") as handle:
        data = handle.read(limit)
    text = data.decode("utf-8", errors="replace")
    if actual_size > limit:
        text += f"\n[truncated: 显示前 {limit} 字节，实际 {actual_size} 字节]"
    return text


def _cap_output_text(text: str, limit: int) -> str:
    """按 UTF-8 字节数截断远端后端已经返回的文本。

    Args:
        text: 待截断的标准输出或标准错误文本。
        limit: 最多保留的字节数(字节,必须非负)。

    Returns:
        截断后的文本;超限时尾部附 truncated 标记。
    """
    data = text.encode("utf-8", errors="replace")
    if len(data) <= limit:
        return text
    prefix = data[:limit].decode("utf-8", errors="replace")
    return f"{prefix}\n[truncated: 显示前 {limit} 字节，实际 {len(data)} 字节]"


def _stage_outputs(
    out_dir: Path,
    exec_id: str,
) -> tuple[list[str], list[str], list[str]]:
    """按白名单与配额把本次顶层文件复制到独立 staging 目录。

    Args:
        out_dir: 本次沙箱独有的产物目录(只扫描顶层,不递归)。
        exec_id: 本次执行 ID(uuid4 十六进制,用作 staging 子目录名)。

    Returns:
        (files, charts, warnings);路径相对 outputs/,目录、软链、隐藏文件、
        不支持后缀与超配额文件均丢弃并给出原因。
    """
    files: list[str] = []
    charts: list[str] = []
    warnings: list[str] = []
    if not out_dir.is_dir():
        return files, charts, warnings

    staging_dir = OUTPUT_DIR / STAGING_DIR_NAME / exec_id
    total_bytes = 0
    for item in sorted(out_dir.iterdir(), key=lambda path: path.name):
        name = item.name
        reason = ""
        if name.startswith("."):
            reason = "隐藏文件不回收"
        elif item.is_symlink():
            reason = "符号链接不回收"
        elif item.is_dir():
            reason = "目录不回收"
        elif not item.is_file():
            reason = "非常规文件不回收"
        elif item.suffix.lower() not in ALLOWED_OUTPUT_SUFFIXES:
            reason = f"后缀 {item.suffix or '(无)'} 不在白名单"
        elif len(files) >= MAX_OUTPUT_FILES:
            reason = f"超过单次 {MAX_OUTPUT_FILES} 个文件上限"

        size = 0
        if not reason:
            size = item.stat().st_size
            if size > MAX_OUTPUT_FILE_BYTES:
                reason = f"单文件超过 {MAX_OUTPUT_FILE_BYTES} 字节上限"
            elif total_bytes + size > MAX_OUTPUT_TOTAL_BYTES:
                reason = f"超过产物总量 {MAX_OUTPUT_TOTAL_BYTES} 字节上限"
        if reason:
            warnings.append(f"丢弃产物 {name}: {reason}")
            continue

        staging_dir.mkdir(parents=True, exist_ok=True)
        destination = staging_dir / name
        try:
            shutil.copyfile(item, destination)
        except OSError as exc:
            destination.unlink(missing_ok=True)
            warnings.append(f"丢弃产物 {name}: 复制失败({type(exc).__name__}: {exc})")
            continue

        relative = destination.relative_to(OUTPUT_DIR).as_posix()
        files.append(relative)
        if item.suffix.lower() in CHART_SUFFIXES:
            charts.append(relative)
        total_bytes += size
    return files, charts, warnings


def cleanup_stale_staging(max_age_seconds: int = DEFAULT_STAGING_MAX_AGE_SECONDS) -> None:
    """删除超过指定时间的 staging 条目,中断残留不得进入后续运行。

    Args:
        max_age_seconds: 条目最大保留时间(秒,默认 3600;按 mtime 判断)。

    Returns:
        None;单项删除失败只记录日志,不阻断 Web 启动或新的分析。
    """
    staging_dir = OUTPUT_DIR / STAGING_DIR_NAME
    if staging_dir.is_symlink():
        logger.warning("staging 目录是符号链接,已跳过清理: %s", staging_dir)
        return
    if not staging_dir.is_dir():
        return

    now = time.time()
    for item in staging_dir.iterdir():
        try:
            if now - item.lstat().st_mtime <= max_age_seconds:
                continue
            if item.is_dir() and not item.is_symlink():
                shutil.rmtree(item)
            else:
                item.unlink()
        except OSError as exc:
            logger.warning("清理过期 staging 失败 %s: %s: %s", item, type(exc).__name__, exc)


def _collect_outputs(
    out_dir: Path,
    baseline: dict[str, tuple[int, int]] | None = None,
) -> tuple[list[str], list[str]]:
    """从产物目录收集文件清单,并按后缀区分图表与普通文件。

    参数：
        out_dir: 沙箱执行后存放产物的本地目录 Path 对象。
        baseline: 执行前已存在文件的「相对路径 -> (mtime_ns, size)」快照(可选)。
                  传入后只回收本次新增或本次被改写的文件：同名覆盖(mtime/size
                  变化)也算本次产物,避免把「同名重绘的图表」误判为旧文件。

    返回：
        (files, charts)：files 是本次新增/改写的产物文件相对路径列表(相对于 out_dir),
        charts 是 files 中符合图表后缀(.png / .svg / .html 等)的子集。
        若 out_dir 不存在则返回两个空列表。
    """
    files: list[str] = []
    charts: list[str] = []
    if not out_dir.is_dir():
        return files, charts
    for item in sorted(out_dir.rglob("*")):
        if not item.is_file():
            continue
        relative = item.relative_to(out_dir).as_posix()
        stat = item.stat()
        signature = (stat.st_mtime_ns, stat.st_size)
        # 仅跳过「执行前就存在且本次未改动」的文件;同名覆盖算本次新增
        if baseline is not None and baseline.get(relative) == signature:
            continue
        files.append(relative)
        if item.suffix.lower() in CHART_SUFFIXES:
            charts.append(relative)
    return files, charts


class DockerSandbox(Sandbox):
    """Docker 沙箱后端：python:3.11-slim + 预装 pandas / numpy 的镜像。

    安全边界由容器参数保证：无网络、内存 1g、1 CPU、30s 超时、
    代码文件与数据目录只读挂载、产物写独立可写目录。
    """

    def execute(self, code: str) -> dict:
        """在加固 Docker 容器中执行代码,只回收本次白名单产物。

        Args:
            code: AI 生成的完整 Python 源码字符串(含 import,不依赖外部变量)。

        Returns:
            结构化执行结果;容器只挂载临时 out/,无法访问项目历史 outputs/。
        """
        start = time.perf_counter()

        def elapsed() -> int:
            return int((time.perf_counter() - start) * 1000)

        if shutil.which("docker") is None:
            return make_result(
                stderr=(
                    "DockerError: 未检测到 docker 命令。请安装并启动 Docker Desktop,"
                    "或设置 SANDBOX_BACKEND=e2b 切换云端沙箱。"
                ),
                duration_ms=elapsed(),
            )

        workspace = Path(tempfile.mkdtemp(prefix="agent_sandbox_"))
        exec_id = uuid.uuid4().hex
        container_name = f"agent-sandbox-{exec_id[:8]}"
        try:
            code_file = workspace / "code.py"
            out_dir = workspace / "out"
            stdout_path = workspace / "stdout.bin"
            stderr_path = workspace / "stderr.bin"
            out_dir.mkdir()
            # 容器内以 nobody(65534) 运行，Linux 上挂载目录必须对 other 可写，
            # 否则生成图表时 PermissionError（Ubuntu runner 会暴露，Windows 挂载较宽松）
            with contextlib.suppress(OSError):
                os.chmod(out_dir, 0o777)
            code_file.write_text(code, encoding="utf-8")

            cmd = [
                "docker", "run", "--rm",
                "--name", container_name,
                "--network", "none",
                "--memory", "1g",
                "--cpus", "1",
                "--pids-limit", "128",
                "--ulimit", "fsize=20971520",
                "--ulimit", "nofile=256",
                "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges",
                "--read-only",
                "-e", "HOME=/tmp",
                "-e", "TMPDIR=/tmp",
                "--tmpfs", "/tmp:rw,size=64m",
            ]
            if os.getenv("SANDBOX_RUN_AS_ROOT") == "1":
                logger.warning("已回退：非 root 模式不可用")
            else:
                cmd += ["--user", "65534:65534"]
            cmd += [
                # 代码与数据只读;仅本次临时 out/ 可写,项目 outputs/ 完全不可见
                "-v", f"{_docker_host_path(code_file)}:{_CONTAINER_CODE_PATH}:ro",
                "-v", f"{_docker_host_path(out_dir)}:{_CONTAINER_OUTPUT_DIR}",
                "-w", _CONTAINER_OUTPUT_DIR,
            ]
            data_dir = get_data_dir()
            if data_dir.is_dir():
                cmd += ["-v", f"{_docker_host_path(data_dir)}:{_CONTAINER_DATA_DIR}:ro"]
            cmd += [SANDBOX_IMAGE, "python", _CONTAINER_CODE_PATH]

            try:
                # 容器输出直接写临时文件,不把未经限制的字节流读进主进程内存
                with stdout_path.open("wb") as stdout_handle, stderr_path.open("wb") as stderr_handle:
                    proc = subprocess.run(
                        cmd,
                        stdout=stdout_handle,
                        stderr=stderr_handle,
                        timeout=SANDBOX_TIMEOUT,
                    )
            except subprocess.TimeoutExpired:
                # --rm 只覆盖正常退出;超时先强制删容器,之后不再读取其输出
                cleanup_error = ""
                try:
                    subprocess.run(
                        ["docker", "rm", "-f", container_name],
                        capture_output=True,
                        timeout=10,
                    )
                except Exception as exc:
                    cleanup_error = f" 容器清理失败: {type(exc).__name__}: {exc}"
                files, charts, warnings = _stage_outputs(out_dir, exec_id)
                return make_result(
                    stderr=(
                        f"TimeoutError: 执行超过 {SANDBOX_TIMEOUT}s,容器已强制终止。"
                        f"{cleanup_error}"
                    ),
                    charts=charts,
                    files=files,
                    warnings=warnings,
                    duration_ms=elapsed(),
                )
            except FileNotFoundError:
                return make_result(
                    stderr="DockerError: docker 可执行文件不可用(Docker Desktop 未启动？)",
                    duration_ms=elapsed(),
                )
            except Exception as exc:
                return make_result(
                    stderr=f"SandboxError: {type(exc).__name__}: {exc}",
                    duration_ms=elapsed(),
                )

            stdout = _read_captured_output(stdout_path, STDOUT_LIMIT)
            stderr = _read_captured_output(stderr_path, STDERR_LIMIT)
            files, charts, warnings = _stage_outputs(out_dir, exec_id)

            if proc.returncode == 125:
                return make_result(
                    stdout=stdout,
                    stderr=f"DockerError: Docker 守护进程不可用或参数错误。{stderr.strip()}",
                    files=files,
                    charts=charts,
                    warnings=warnings,
                    duration_ms=elapsed(),
                )
            if proc.returncode in (126, 127):
                return make_result(
                    stdout=stdout,
                    stderr=(
                        f"ImageError: 无法启动镜像 {SANDBOX_IMAGE}。请先执行 "
                        f"`docker build -t {SANDBOX_IMAGE} sandbox/`。{stderr.strip()}"
                    ),
                    files=files,
                    charts=charts,
                    warnings=warnings,
                    duration_ms=elapsed(),
                )
            if proc.returncode != 0:
                return make_result(
                    stdout=stdout,
                    stderr=stderr,
                    files=files,
                    charts=charts,
                    warnings=warnings,
                    duration_ms=elapsed(),
                )
            return make_result(
                stdout=stdout,
                stderr=stderr,
                files=files,
                charts=charts,
                warnings=warnings,
                duration_ms=elapsed(),
                exit_status="success",
            )
        finally:
            shutil.rmtree(workspace, ignore_errors=True)


class E2BSandbox(Sandbox):
    """E2B 云端沙箱后端：接口与 DockerSandbox 完全一致。

    与 Docker 的差异：E2B 是独立远端环境,没有本地挂载,
    因此数据集与代码通过文件 API 上传;产物回传为图表文件。
    """

    def execute(self, code: str) -> dict:
        """在 E2B 云端沙箱中执行 AI 生成的 Python 代码。

        参数：
            code: AI 生成的完整 Python 源码字符串(含 import,不依赖外部变量)。

        与 Docker 的差异：
            E2B 是独立远端环境,没有本地挂载,数据集通过文件 API 上传到 /data,
            代码通过 run_code 执行,图表结果以 base64 形式下载后落盘。
        """
        start = time.perf_counter()

        def elapsed() -> int:
            return int((time.perf_counter() - start) * 1000)

        try:
            # 延迟导入：未安装 E2B 时不影响 docker 后端正常使用
            from e2b_code_interpreter import Sandbox as E2BClient  # type: ignore[import-not-found]
        except ImportError:
            return make_result(
                stderr=(
                    "E2BError: 未安装 e2b-code-interpreter。"
                    "请执行 `pip install e2b-code-interpreter` 并设置 E2B_API_KEY。"
                ),
                duration_ms=elapsed(),
            )

        if not os.getenv("E2B_API_KEY"):
            return make_result(
                stderr="E2BError: 缺少环境变量 E2B_API_KEY。",
                duration_ms=elapsed(),
            )

        workspace = Path(tempfile.mkdtemp(prefix="agent_sandbox_"))
        exec_id = uuid.uuid4().hex
        try:
            with E2BClient.create(timeout=SANDBOX_TIMEOUT) as client:
                data_dir = get_data_dir()
                if data_dir.is_dir():
                    for item in data_dir.glob("*.csv"):
                        client.files.write(
                            f"{_CONTAINER_DATA_DIR}/{item.name}",
                            item.read_bytes(),
                        )
                execution = client.run_code(
                    code,
                    timeout=SANDBOX_TIMEOUT,
                    envs={"DATA_DIR": _CONTAINER_DATA_DIR},
                )

            stdout = _cap_output_text("\n".join(execution.logs.stdout), STDOUT_LIMIT)
            stderr = _cap_output_text("\n".join(execution.logs.stderr), STDERR_LIMIT)
            out_dir = workspace / "out"
            out_dir.mkdir()
            # 下载先落本次临时目录,再与 Docker 共用白名单、配额和 staging 回收逻辑
            for index, item in enumerate(execution.results or []):
                png = getattr(item, "png", None)
                if not png:
                    continue
                chart_file = out_dir / f"e2b_chart_{exec_id}_{index}.png"
                chart_file.write_bytes(base64.b64decode(png))
            files, charts, warnings = _stage_outputs(out_dir, exec_id)

            error = execution.error
            if error:
                stderr = f"{error.name}: {error.value}".strip() or stderr
            return make_result(
                stdout=stdout,
                stderr=_cap_output_text(stderr, STDERR_LIMIT),
                charts=charts,
                files=files,
                warnings=warnings,
                duration_ms=elapsed(),
                exit_status="error" if error else "success",
            )
        except Exception as exc:
            return make_result(
                stderr=f"E2BError: {type(exc).__name__}: {exc}",
                duration_ms=elapsed(),
            )
        finally:
            shutil.rmtree(workspace, ignore_errors=True)


# 后端注册表：新增后端只需在此登记,调用方无需改动
_SANDBOXES: dict[str, type[Sandbox]] = {"docker": DockerSandbox, "e2b": E2BSandbox}


def get_sandbox() -> Sandbox:
    """按 SANDBOX_BACKEND 环境变量返回对应沙箱实例。

    返回：
        Sandbox 实例(DockerSandbox / E2BSandbox),保证一定是可调用的对象;
        若 SANDBOX_BACKEND 配置为未知值,返回一个始终返回 ConfigError 的
        内联错误后端实例,确保调用方零崩溃。
    """
    backend_cls = _SANDBOXES.get(SANDBOX_BACKEND)
    if backend_cls is None:
        # 配置错误也走「实例化一个总能返回结构化 error 的后端」的思路,
        # 但这里属于编程期配置错误,直接抛出更符合「配置即代码」原则;
        # 为保持调用方零崩溃,返回一个内联的错误后端实例
        class _InvalidBackend(Sandbox):
            def execute(self, code: str) -> dict:
                return make_result(
                    stderr=(
                        f"ConfigError: 未知沙箱后端 SANDBOX_BACKEND={SANDBOX_BACKEND},"
                        f"可选值: {sorted(_SANDBOXES)}"
                    )
                )

        return _InvalidBackend()
    return backend_cls()
