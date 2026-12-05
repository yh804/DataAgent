# 配置项说明

> 所有环境变量的默认值均来自代码,表中「出处」列标注了定义默认值的文件与行号。
> 若代码与本文不一致,以代码为准并请提 PR 同步本文。
> `.env.example` 是这些变量的模板;复制为 `.env` 后填写,`.env` 不提交版本控制。

## 约定

- 「—」表示无默认值,必须由 `.env` 或请求头(BYOK)提供,否则对应功能不可用。
- 布尔型用 `1` / `0` 或 `true` / `false` / `yes` / `no`,具体取值见各模块解析逻辑。
- 路径默认相对项目根。

## LLM

| 变量 | 默认值 | 作用 | 影响范围 | 出处 |
|---|---|---|---|---|
| `LLM_BASE_URL` | — | OpenAI 兼容接口地址 | 所有 LLM 调用 | `llm.py:312` |
| `LLM_API_KEY` | — | 接口密钥 | `llm.py` / `web/deps.py`;BYOK 请求头优先 | `llm.py:313` |
| `LLM_MODEL` | `""` | 模型名称(结构化输出选 `deepseek-chat`) | `llm.py` / `web/deps.py` | `llm.py:314` |
| `LLM_TIMEOUT` | `60` | 单次 LLM 请求超时秒数 | `llm.py` | `llm.py:315` |
| `LLM_MAX_RETRIES` | `1` | LLM 请求失败重试次数 | `llm.py` | `llm.py:316` |

## 沙箱

| 变量 | 默认值 | 作用 | 影响范围 | 出处 |
|---|---|---|---|---|
| `SANDBOX_BACKEND` | `docker` | 沙箱后端:`docker` / `e2b` | `sandbox.py` | `sandbox.py:42` |
| `SANDBOX_IMAGE` | `data-agent-sandbox:py311` | 沙箱镜像名(docker 后端) | `sandbox.py` | `sandbox.py:43` |
| `SANDBOX_TIMEOUT` | `30` | 单次沙箱执行超时秒数 | `sandbox.py` | `sandbox.py:44` |
| `SANDBOX_RUN_AS_ROOT` | 未设即关 | 仅当值为 `1` 时容器内以 root 运行 | `sandbox.py` | `sandbox.py:367` |
| `SANDBOX_DATA_DIR` | `data/processed` | 沙箱只读挂载的数据目录 | `sandbox.py` / `tools.py` / `archive.py` / `web/routers/databases.py` | `archive.py:76` |
| `E2B_API_KEY` | — | E2B 后端必填密钥 | `sandbox.py` | `sandbox.py:505` |

## 检查点

| 变量 | 默认值 | 作用 | 影响范围 | 出处 |
|---|---|---|---|---|
| `CHECKPOINT_BACKEND` | `sqlite` | 检查点后端:`sqlite`(跨进程持久化)/ `memory` | `checkpoint.py` / `web/app.py` | `checkpoint.py:46` |
| `CHECKPOINT_PATH` | `outputs/checkpoints.sqlite` | SQLite 检查点文件路径 | `checkpoint.py` | `checkpoint.py:28` |

## 数据库

| 变量 | 默认值 | 作用 | 影响范围 | 出处 |
|---|---|---|---|---|
| `DB_QUERY_TIMEOUT_SECONDS` | `30` | SQLite 连接级查询超时秒数 | `db.py`(直查 SQLite) | `db.py:27` / `db.py:38` |
| `DB_QUERY_TIMEOUT_SECONDS` | `120` | Web 侧单条查询硬超时秒数(超即取消) | `web/app.py` | `web/app.py:131` / `web/app.py:143` |
| `DB_GUARD_TIMEOUT_SECONDS` | `120` | guard 判定 block 并重写后,那次执行的超时秒数 | `web/app.py` | `web/app.py:107` / `web/app.py:119` |
| `MYSQL_QUERY_TIMEOUT_MS` | `30000` | MySQL 单条 SQL 超时毫秒数(允许 1000~300000;socket 读超时自动 +5 秒) | `db_adapter.py` | `db_adapter.py:38` / `db_adapter.py:50` |
| `DB_CACHE` | `1` | 只读查询结果缓存开关;`0` 时读写均关闭 | `db_cache.py` | `db_cache.py:74` |
| `DB_CACHE_TTL_SECONDS` | `600` | 缓存有效期秒数 | `db_cache.py` | `db_cache.py:24` / `db_cache.py:84` |
| `DB_CACHE_MAX_MB` | `200` | 缓存目录总量上限 MB,超限按旧到新清理 | `scripts/db_cache_admin.py` | `db_cache_admin.py:31` / `db_cache_admin.py:83` |

> 注意:`DB_QUERY_TIMEOUT_SECONDS` 被两个模块读取且默认值不同(`db.py` 30s 是 SQLite 连接超时,`web/app.py` 120s 是 Web 侧取消查询的硬超时)。语义不同,设置时请确认想改的是哪一层。

## 领域包 / 评估 / 汇总 / 可观测

| 变量 | 默认值 | 作用 | 影响范围 | 出处 |
|---|---|---|---|---|
| `DOMAIN_PACK` | `""` | 启用领域包(如 `ecommerce`),空或非法值=关闭 | `domains/loader.py` → planner / code_analyst / summarize prompt | `loader.py:88` |
| `EVAL_CASE_TIMEOUT` | `240` | 单条 eval 用例超时秒数(子进程隔离) | `eval/run_eval.py` | `run_eval.py:76` / `run_eval.py:85` |
| `SUMMARY_ENABLED` | `true` | 是否调 LLM 生成结论汇总;`false` 走模板降级 | `nodes/summarize.py` | `summarize.py:86` |
| `SESSION_TOKEN_BUDGET` | `0` | 单会话 token 预算(0=不限) | `common.py` | `common.py:134` / `common.py:140` |
| `APPROVAL_POLICY` | `risk` | 审批分级:`risk` / `confirm` / `auto` | `web/approval_policy.py` | `approval_policy.py:48` |
| `TRACE_ENABLED` | `true` | 是否写 `outputs/traces/*.json` | `trace.py` | `trace.py:43` |

## Web 鉴权

| 变量 | 默认值 | 作用 | 影响范围 | 出处 |
|---|---|---|---|---|
| `WEB_AUTH_TOKEN` | `""`(关闭) | 单令牌鉴权;非空时除 `GET /api/health` 外都要求 `Authorization: Bearer <token>`,比较使用 `hmac.compare_digest` | `web/auth.py` 中间件 → 全部 HTTP 路由 | `web/auth.py:27` / `web/auth.py:34` |

## 复现

```bash
cp .env.example .env          # 按需填入 LLM_API_KEY 等
# 默认值即上表「默认值」列;留空的变量走代码默认
```
