"""可选的单令牌 Web 鉴权(默认关闭)。

规则:
    - 环境变量 WEB_AUTH_TOKEN 为空 = 不鉴权,本地单机体验与默认行为不变;
    - 非空 = 除 /api/health 外的所有请求都必须携带该令牌;
    - 令牌校验只用 hmac.compare_digest,禁止普通 == 比较;
    - 令牌只从环境变量读取,绝不写入日志 / trace / 响应体。

令牌来源:
    - API / 前端 fetch: Authorization: Bearer <token>;
    - 浏览器直接打开首页与静态资源: 登录页写入的同名 Cookie(导航无法带自定义头)。

未通过校验时:
    - /api/* 返回 401 JSON;
    - 其他路径(首页 / 静态资源)返回 401 极简登录页。
"""

from __future__ import annotations

import hmac
import os
from urllib.parse import unquote

from starlette.datastructures import Headers
from starlette.responses import HTMLResponse, JSONResponse

AUTH_ENV = "WEB_AUTH_TOKEN"
COOKIE_NAME = "web_auth_token"
# 健康检查必须免鉴权:前端在登录前也要能判断服务是否存活
PUBLIC_PATHS = frozenset({"/api/health"})
_BEARER_PREFIX = "bearer "


def get_configured_token() -> str:
    """读取当前配置的访问令牌。

    Returns:
        去除首尾空白后的令牌;空字符串表示鉴权关闭。
    """
    return (os.getenv(AUTH_ENV) or "").strip()


def auth_enabled() -> bool:
    """鉴权是否开启(每次按环境变量实时判断,便于测试与热改配置)。"""
    return bool(get_configured_token())


def is_public_path(path: str) -> bool:
    """该路径是否免鉴权。

    Args:
        path: 请求路径(不含查询串)。

    Returns:
        True = 免鉴权(/api/health);False = 需要令牌。
    """
    return path in PUBLIC_PATHS


def _cookie_token(cookie_header: str) -> str:
    """从 Cookie 头中取出鉴权 Cookie 的值。

    Args:
        cookie_header: 原始 Cookie 请求头。

    Returns:
        解码后的令牌;Cookie 缺失或为空时返回 ""。
    """
    for part in (cookie_header or "").split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name == COOKIE_NAME:
            return unquote(value.strip())
    return ""


def extract_token(authorization: str, cookie_header: str) -> str:
    """从请求头中提取客户端令牌。

    Args:
        authorization: 原始 Authorization 请求头。
        cookie_header: 原始 Cookie 请求头。

    Returns:
        优先返回 Bearer 令牌;没有 Bearer 头时回落到 Cookie;都没有返回 ""。
    """
    value = (authorization or "").strip()
    if value[: len(_BEARER_PREFIX)].lower() == _BEARER_PREFIX:
        return value[len(_BEARER_PREFIX) :].strip()
    return _cookie_token(cookie_header)


def token_matches(candidate: str, configured: str | None = None) -> bool:
    """用常量时间比较校验令牌。

    Args:
        candidate: 客户端提交的令牌。
        configured: 期望令牌;None 表示现场读取环境变量。

    Returns:
        True = 校验通过(或鉴权未开启);False = 不匹配。
    """
    expected = get_configured_token() if configured is None else configured
    if not expected:
        return True
    return hmac.compare_digest(candidate or "", expected)


# 登录页完全内联(样式 / 脚本),不依赖 /static,避免未登录时静态资源也 401 的死锁。
_LOGIN_PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>需要访问令牌</title>
<style>
  body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
       background:#f1f5f9;font-family:system-ui,-apple-system,"Segoe UI",sans-serif;color:#0f172a}
  form{width:min(360px,calc(100vw - 48px));background:#fff;border:1px solid #e2e8f0;border-radius:12px;
       padding:24px;box-shadow:0 10px 30px rgba(15,23,42,.08)}
  h1{margin:0 0 8px;font-size:18px}
  p{margin:0 0 14px;font-size:13px;color:#64748b;line-height:1.5}
  input{width:100%;box-sizing:border-box;padding:9px 11px;border:1px solid #cbd5e1;border-radius:8px;font-size:14px}
  button{margin-top:14px;width:100%;padding:9px 11px;border:0;border-radius:8px;background:#2563eb;color:#fff;
         font-size:14px;cursor:pointer}
  #err{min-height:18px;margin:10px 0 0;color:#dc2626;font-size:12px}
</style>
</head>
<body>
<form id="f">
  <h1>需要访问令牌</h1>
  <p>该部署已开启单令牌鉴权,请输入部署时设置的 WEB_AUTH_TOKEN。</p>
  <input id="t" type="password" placeholder="访问令牌" autocomplete="current-password" autofocus>
  <button type="submit">进入</button>
  <p id="err" role="alert"></p>
</form>
<script>
(function () {
  var KEY = "da_auth_token";
  var form = document.getElementById("f");
  var input = document.getElementById("t");
  var err = document.getElementById("err");
  form.addEventListener("submit", function (event) {
    event.preventDefault();
    var token = input.value.trim();
    err.textContent = "";
    if (!token) { err.textContent = "请输入访问令牌"; return; }
    fetch("/api/datasets", { headers: { Authorization: "Bearer " + token } })
      .then(function (resp) {
        if (!resp.ok) { err.textContent = "令牌无效"; return; }
        localStorage.setItem(KEY, token);
        document.cookie = "web_auth_token=" + encodeURIComponent(token) + "; Path=/; SameSite=Strict";
        location.reload();
      })
      .catch(function () { err.textContent = "网络错误,请重试"; });
  });
})();
</script>
</body>
</html>
"""


class AuthMiddleware:
    """纯 ASGI 鉴权中间件:不缓冲响应,保证 SSE 流式事件照常下发。

    Args:
        app: 下游 ASGI 应用(FastAPI 实例)。
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        """处理一次 ASGI 调用:鉴权通过则透传,否则直接返回 401。"""
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        token = get_configured_token()
        path = scope.get("path", "")
        if not token or is_public_path(path):
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        candidate = extract_token(
            headers.get("authorization", ""), headers.get("cookie", "")
        )
        if token_matches(candidate, token):
            await self.app(scope, receive, send)
            return

        if path.startswith("/api/"):
            response = JSONResponse({"detail": "未授权"}, status_code=401)
        else:
            response = HTMLResponse(
                _LOGIN_PAGE,
                status_code=401,
                headers={"Cache-Control": "no-store"},
            )
        await response(scope, receive, send)
