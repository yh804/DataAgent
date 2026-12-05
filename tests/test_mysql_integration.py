"""MySQL 真实集成测试:优先使用 MYSQL_TEST_DSN,否则自动启动临时 Docker 容器。

所有用例都连接真实 MySQL 8;测试数据使用独立临时表,结束后删除,不依赖预置演示数据。
"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import time
import uuid
from collections.abc import Iterator
from urllib.parse import unquote, urlparse

import pymysql
import pytest

import db_adapter
from db_adapter import MysqlAdapter, get_adapter

MYSQL_READY_TIMEOUT_SECONDS = 90  # 官方镜像首次初始化可能较慢,轮询上限按任务要求固定 90 秒
DOCKER_INFO_TIMEOUT_SECONDS = 10
DOCKER_RUN_TIMEOUT_SECONDS = 300  # 包含首次拉取 mysql:8.0 镜像的硬上限
EXPECTED_ORDER_IDS = [1, 2, 3]


def _docker_available() -> bool:
    """检查 Docker CLI 与守护进程是否都可用。

    Returns:
        True 表示可启动真实容器;CLI 缺失、守护进程异常或探测超时均为 False。
    """
    if shutil.which("docker") is None:
        return False
    try:
        # 不捕获输出:守护进程未就绪时 docker CLI 会派生助手进程并继承管道,
        # 超时杀掉父进程后仍会卡在管道读取上,因此只关心返回码
        result = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=DOCKER_INFO_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _free_port() -> int:
    """向操作系统申请一个当前空闲的本地 TCP 端口。

    Returns:
        可用于 Docker 端口映射的随机端口;关闭监听套接字后再交给 Docker 使用。
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _start_mysql_container(container_name: str) -> tuple[str, str]:
    """启动 mysql:8.0 临时容器并等待 mysqladmin ping 就绪。

    Args:
        container_name: 本次测试的唯一容器名,供超时后的 finally 强制清理。

    Returns:
        (root 测试 DSN, 容器名);容器使用随机宿主端口,不会占用固定 3306。

    Raises:
        RuntimeError: 镜像拉取、容器启动或 90 秒就绪轮询失败。
    """
    port = _free_port()
    try:
        result = subprocess.run(
            [
                "docker", "run", "-d", "--rm", "--name", container_name,
                "-e", "MYSQL_ROOT_PASSWORD=root",
                "-e", "MYSQL_DATABASE=bizdata",
                "-p", f"127.0.0.1:{port}:3306",
                "mysql:8.0",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=DOCKER_RUN_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(
            f"MySQL 镜像拉取或容器启动超过 {DOCKER_RUN_TIMEOUT_SECONDS} 秒"
        ) from None
    if result.returncode != 0:
        raise RuntimeError(f"MySQL 测试容器启动失败: {result.stderr.strip()}")
    deadline = time.monotonic() + MYSQL_READY_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        ping = subprocess.run(
            [
                "docker", "exec", container_name,
                "mysqladmin", "ping", "-h127.0.0.1", "-uroot", "-proot", "--silent",
            ],
            capture_output=True,
            timeout=DOCKER_INFO_TIMEOUT_SECONDS,
        )
        if ping.returncode == 0:
            return f"mysql://root:root@127.0.0.1:{port}/bizdata", container_name
        time.sleep(1)

    logs = subprocess.run(
        ["docker", "logs", "--tail", "50", container_name],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=DOCKER_INFO_TIMEOUT_SECONDS,
    )
    raise RuntimeError(
        f"MySQL 测试容器 {MYSQL_READY_TIMEOUT_SECONDS} 秒内未就绪: {logs.stderr.strip()}"
    )


def _dsn_config(dsn: str) -> dict:
    """把 mysql:// DSN 解析成适配器运行时配置。

    Args:
        dsn: MySQL DSN(含主机、端口、账号、密码和数据库名)。

    Returns:
        含 host / port / user / password / database 的配置字典。
    """
    parsed = urlparse(dsn)
    return {
        "host": parsed.hostname or "127.0.0.1",
        "port": parsed.port or 3306,
        "user": unquote(parsed.username or ""),
        "password": unquote(parsed.password or ""),
        "database": unquote((parsed.path or "/").lstrip("/")) or "bizdata",
    }


def _raw_connection(config: dict):
    """建立仅用于建表、核对元数据和清理的直连,不经过被测适配器。

    Args:
        config: MySQL 运行时连接配置(含测试账号密码)。

    Returns:
        autocommit=True 的 pymysql 连接。
    """
    return pymysql.connect(
        **config,
        charset="utf8mb4",
        autocommit=True,
        connect_timeout=10,
        read_timeout=10,
        write_timeout=10,
    )


def _drop_tables(config: dict, tables: dict[str, str]) -> None:
    """删除本次集成测试创建的临时表。

    Args:
        config: MySQL 运行时连接配置。
        tables: orders / order_items 逻辑名到实际临时表名的映射。
    """
    connection = _raw_connection(config)
    try:
        with connection.cursor() as cursor:
            cursor.execute(f"DROP TABLE IF EXISTS `{tables['order_items']}`")
            cursor.execute(f"DROP TABLE IF EXISTS `{tables['orders']}`")
    finally:
        connection.close()


def _seed_tables(config: dict) -> dict[str, str]:
    """创建带主键、可空列和精确小数的独立测试表并插入三行订单。

    Args:
        config: MySQL 运行时连接配置。

    Returns:
        orders / order_items 逻辑名到实际临时表名的映射。
    """
    suffix = uuid.uuid4().hex[:12]
    tables = {"orders": f"agent_it_orders_{suffix}", "order_items": f"agent_it_items_{suffix}"}
    try:
        connection = _raw_connection(config)
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"CREATE TABLE `{tables['orders']}` ("
                    "id BIGINT NOT NULL PRIMARY KEY, "
                    "status VARCHAR(20) NOT NULL, "
                    "amount DECIMAL(10,2) NULL)"
                )
                cursor.execute(
                    f"CREATE TABLE `{tables['order_items']}` ("
                    "order_id BIGINT NOT NULL, "
                    "sku VARCHAR(32) NOT NULL, "
                    "quantity INT NOT NULL, "
                    "PRIMARY KEY (order_id, sku))"
                )
                cursor.execute(
                    f"INSERT INTO `{tables['orders']}` (id, status, amount) "
                    "VALUES (1, 'paid', 10.50), (2, 'pending', NULL), (3, 'paid', 20.00)"
                )
                cursor.execute(
                    f"INSERT INTO `{tables['order_items']}` (order_id, sku, quantity) "
                    "VALUES (1, 'A', 2), (3, 'B', 1)"
                )
        finally:
            connection.close()
    except Exception:
        _drop_tables(config, tables)
        raise
    return tables


@pytest.fixture(scope="session")
def mysql_context() -> Iterator[dict]:
    """提供真实 MySQL 配置与临时表,优先 DSN、其次 Docker,最后明确 skip。

    Returns:
        fixture 生成器;yield {"config": 连接配置, "tables": 临时表名映射}。
    """
    dsn = os.getenv("MYSQL_TEST_DSN", "").strip()
    container_id = ""
    tables: dict[str, str] | None = None
    config: dict | None = None
    if not dsn and not _docker_available():
        pytest.skip("无 MYSQL_TEST_DSN 且 Docker 不可用")

    try:
        if not dsn:
            container_id = f"agent-mysql-it-{uuid.uuid4().hex[:12]}"
            dsn, container_id = _start_mysql_container(container_id)
        config = _dsn_config(dsn)
        tables = _seed_tables(config)
        yield {"config": config, "tables": tables}
    finally:
        if config is not None and tables is not None:
            _drop_tables(config, tables)
        if container_id:
            subprocess.run(
                ["docker", "rm", "-f", container_id],
                capture_output=True,
                timeout=DOCKER_INFO_TIMEOUT_SECONDS,
            )


def test_real_mysql_connection_and_list_tables(mysql_context: dict):
    """连接成功,且 list_tables 能列出本次刚创建的两张表。

    Args:
        mysql_context: session 级真实 MySQL 配置与临时表 fixture。

    Returns:
        None;连接版本与表名集合由断言校验。
    """
    adapter = get_adapter("mysql")
    config = mysql_context["config"]

    result = adapter.test(config)
    assert result["ok"] is True
    assert result["version"].startswith("8.")

    names = {table["name"] for table in adapter.list_tables(config)}
    assert set(mysql_context["tables"].values()) <= names


def test_real_mysql_describe_matches_information_schema(mysql_context: dict):
    """列类型、可空性和主键标记逐项与 information_schema 一致。

    Args:
        mysql_context: session 级真实 MySQL 配置与临时表 fixture。

    Returns:
        None;适配器元数据与数据库元数据由断言逐列比较。
    """
    config = mysql_context["config"]
    table_name = mysql_context["tables"]["orders"]
    described = MysqlAdapter().describe_table(config, table_name)

    connection = _raw_connection(config)
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT COLUMN_NAME, DATA_TYPE, IS_NULLABLE, COLUMN_KEY "
                "FROM information_schema.columns "
                "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s ORDER BY ORDINAL_POSITION",
                (config["database"], table_name),
            )
            rows = cursor.fetchall()
    finally:
        connection.close()
    expected = [
        {"name": name, "type": data_type, "nullable": nullable == "YES", "key": key or ""}
        for name, data_type, nullable, key in rows
    ]
    assert described["columns"] == expected
    assert [column["name"] for column in described["columns"]] == ["id", "status", "amount"]
    assert described["columns"][0]["key"] == "PRI"
    assert described["columns"][2]["nullable"] is True


def test_real_mysql_run_select_returns_expected_rows(mysql_context: dict, monkeypatch):
    """真实 SELECT 返回三行,顺序与插入的订单 ID 一致。

    Args:
        mysql_context: session 级真实 MySQL 配置与临时表 fixture。
        monkeypatch: pytest 环境补丁,用于关闭查询缓存。

    Returns:
        None;行数、截断标记与订单 ID 序列由断言校验。
    """
    monkeypatch.setenv("DB_CACHE", "0")
    table_name = mysql_context["tables"]["orders"]

    result = MysqlAdapter().run_select(
        mysql_context["config"],
        f"SELECT id, status, amount FROM `{table_name}` ORDER BY id",
        max_rows=100,
    )

    assert result["row_count"] == 3
    assert result["truncated"] is False
    assert result["dataframe"]["id"].tolist() == EXPECTED_ORDER_IDS


def test_real_mysql_rejects_non_select(mysql_context: dict):
    """UPDATE 在适配器入口被拒绝,不会到达数据库执行。

    Args:
        mysql_context: session 级真实 MySQL 配置与临时表 fixture。

    Returns:
        None;非 SELECT 语句必须抛出 ValueError。
    """
    table_name = mysql_context["tables"]["orders"]
    with pytest.raises(ValueError, match="SELECT / WITH"):
        MysqlAdapter().run_select(
            mysql_context["config"],
            f"UPDATE `{table_name}` SET status = 'cancelled' WHERE id = 1",
            max_rows=100,
        )
    result = MysqlAdapter().run_select(
        mysql_context["config"],
        f"SELECT status FROM `{table_name}` WHERE id = 1",
        max_rows=10,
    )
    assert result["dataframe"].iloc[0]["status"] == "paid"


def test_real_mysql_session_is_read_only(mysql_context: dict):
    """绕过 SQL 门卫直接 INSERT,仍被 SET SESSION TRANSACTION READ ONLY 拒绝。

    Args:
        mysql_context: session 级真实 MySQL 配置与临时表 fixture。

    Returns:
        None;真实驱动必须返回 MySQL 只读事务错误(1290 或 1792)。
    """
    adapter = MysqlAdapter()
    table_name = mysql_context["tables"]["orders"]
    connection = adapter._connect(mysql_context["config"])
    try:
        with connection.cursor() as cursor, pytest.raises(pymysql.MySQLError) as exc_info:
            cursor.execute(
                f"INSERT INTO `{table_name}` (id, status, amount) "
                "VALUES (4, 'blocked', 99.00)"
            )
        assert exc_info.value.args[0] in (1290, 1792)
    finally:
        connection.close()


def test_real_mysql_timeout_is_translated(mysql_context: dict, monkeypatch):
    """1ms 的 MAX_EXECUTION_TIME 触发真实慢查询超时,并映射成中文超时异常。

    用派生表笛卡尔积制造慢查询:MySQL 被 MAX_EXECUTION_TIME 中断时抛 3024,
    由适配器翻译成带「超时」字样的 TimeoutError。
    SLEEP() 不能用于此断言——它被中断时按官方语义返回 1 而不报错。

    Args:
        mysql_context: session 级真实 MySQL 配置与临时表 fixture。
        monkeypatch: pytest 补丁,用于关闭缓存并把本次模块超时上限调为 1ms。

    Returns:
        None;异常类型、「超时」字样与 0.001 秒阈值由断言校验。
    """
    monkeypatch.setenv("DB_CACHE", "0")
    monkeypatch.setattr(db_adapter, "MYSQL_QUERY_TIMEOUT_MS", 1)
    slow_sql = "SELECT COUNT(*) AS cnt FROM " + ", ".join(
        [f"(SELECT 1 AS x UNION ALL SELECT 2) AS d{index}" for index in range(25)]
    )

    with pytest.raises(TimeoutError, match="超时") as exc_info:
        MysqlAdapter().run_select(mysql_context["config"], slow_sql)

    assert "0.001 秒" in str(exc_info.value)


def test_real_mysql_rejects_injection_and_metadata_union(mysql_context: dict):
    """多语句 DROP TABLE 与 UNION 读取 information_schema 都在执行前被拒绝。

    Args:
        mysql_context: session 级真实 MySQL 配置与临时表 fixture。

    Returns:
        None;两类危险 SQL 必须分别抛出 ValueError。
    """
    table_name = mysql_context["tables"]["orders"]
    dangerous_sql = (
        f"SELECT * FROM `{table_name}`; DROP TABLE `{table_name}`",
        f"SELECT id FROM `{table_name}` "
        "UNION SELECT TABLE_NAME FROM information_schema.tables",
    )
    for sql in dangerous_sql:
        with pytest.raises(ValueError):
            MysqlAdapter().run_select(mysql_context["config"], sql, max_rows=100)
    result = MysqlAdapter().run_select(
        mysql_context["config"],
        f"SELECT COUNT(*) AS cnt FROM `{table_name}`",
        max_rows=10,
    )
    assert int(result["dataframe"].iloc[0]["cnt"]) == 3
