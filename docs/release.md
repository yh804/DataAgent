# v0.2.0 发布基线

## 受验版本

| 项目 | 值 |
|---|---|
| 受验代码基线 | `12cdcd106d89872bbbb8846e2b9b22bae64c24e8` |
| 分支 | `main` |
| 验收日期 | 2026-11-30 |
| 验收执行 | TraeCode（Kimi-K3.1-Pro），本机用户：潜龙 |

## 环境指纹

| 项目 | 值 |
|---|---|
| 操作系统 | Microsoft Windows 11 家庭版 中文版，`10.0.26200.0` |
| 系统 Python | 3.13.9 |
| 虚拟环境 Python | 3.13.14 |
| 依赖快照 | `.venv\Scripts\python.exe -m pip freeze` 原始 stdout 字节的 SHA-256：`7943724faed166971965976c483c89718269907b83edffe98a11f0c1162f9fc9`（94 个包） |
| LLM_MODEL | `deepseek-chat` |
| LLM_BASE_URL | `https://api.deepseek.com` |
| Docker Client / Server | 29.8.2 / 29.8.2（Docker Desktop 4.94.0，Engine API 1.56） |
| 沙箱镜像 | `data-agent-sandbox:py311` |
| 镜像 ID | `sha256:f1e9e9b8f7b8524294784a3409b89ef04265b863e8086a9c1e73ba88336e7a6a` |
| 镜像 digest | `sha256:f1e9e9b8f7b8524294784a3409b89ef04265b863e8086a9c1e73ba88336e7a6a` |

> 本文不记录 API key、Token 或其他凭据。依赖哈希用于比对同一份 `pip freeze` 原始输出；换行或包版本变化都会改变哈希。
