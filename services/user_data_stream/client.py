"""User Data Stream REST 客户端：listenKey 生命周期 + 启动/重连账户快照。

安全边界（fail-closed）：
- 仅允许 listenKey 的创建/续期（POST/PUT）与账户/持仓快照只读 GET；
- 方法/路径白名单之外直接拒绝，绝不触碰下单、撤单、划转等写接口；
- 请求接入共享 egress 预算（如配置了 BINANCE_EGRESS_BUDGET_DB）。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlencode

import aiohttp

from .config import UserDataConfig

logger = logging.getLogger(__name__)

_LISTEN_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")


class UserDataRestError(RuntimeError):
    def __init__(self, status: int, code: Optional[int] = None,
                 message: str = ""):
        self.status = status
        self.code = code
        self.message = message
        super().__init__(f"user stream REST error status={status} code={code} "
                         f"{message[:160]}")


class UserDataRestClient:
    def __init__(self, cfg: UserDataConfig):
        self._cfg = cfg
        self._session: Optional[aiohttp.ClientSession] = None
        self._egress = None
        # 方法+路径白名单（fail-closed）：仅允许 listenKey 生命周期与只读快照
        self._allowed_requests = frozenset({
            ("POST", cfg.listen_key_path),
            ("PUT", cfg.listen_key_path),
            ("GET", cfg.account_snapshot_path),
            ("GET", cfg.position_snapshot_path),
        })
        self._init_egress_budget()

    def _init_egress_budget(self) -> None:
        budget_db = os.environ.get("BINANCE_EGRESS_BUDGET_DB", "").strip()
        if not budget_db or not Path(budget_db).exists():
            return
        try:
            from shared import egress_budget
            self._egress = egress_budget
        except Exception as exc:  # 预算模块不可用时降级但不静默错误
            logger.warning("共享预算模块不可用，listenKey 请求将不计入预算: %s", exc)

    async def __aenter__(self) -> "UserDataRestClient":
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=self._cfg.timeout_seconds)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def _admit(self, path: str) -> None:
        if self._egress is None:
            return
        await self._egress.admit(self._egress.weight("listenKey", endpoint=path))

    def _observe(self, status: int, headers: Any, *, limited: bool = False) -> None:
        if self._egress is None:
            return
        try:
            self._egress.observe(status, headers, limited=limited)
        except Exception as exc:
            logger.debug("共享预算回报失败: %s", exc)

    async def _request(self, method: str, path: str, *,
                       signed: bool = False,
                       params: Optional[Dict[str, Any]] = None) -> Any:
        if self._session is None:
            raise RuntimeError("UserDataRestClient 尚未进入上下文")
        if (method.upper(), path) not in self._allowed_requests:
            raise PermissionError(f"拒绝未授权请求: {method} {path}")
        query_params = dict(params or {})
        if signed:
            query_params["timestamp"] = int(time.time() * 1000)
            query_params["recvWindow"] = self._cfg.recv_window_ms
            query = urlencode(query_params)
            signature = hmac.new(
                self._cfg.api_secret.encode("utf-8"), query.encode("utf-8"),
                hashlib.sha256).hexdigest()
            query = f"{query}&signature={signature}"
        else:
            query = urlencode(query_params)
        url = f"{self._cfg.rest_base_url}{path}"
        if query:
            url = f"{url}?{query}"
        await self._admit(path)
        headers = {"X-MBX-APIKEY": self._cfg.api_key}
        async with self._session.request(method, url, headers=headers) as resp:
            text = await resp.text()
            body: Any = {}
            if text.strip():
                try:
                    body = json.loads(text)
                except ValueError:
                    body = {"raw": text[:200]}
            code = body.get("code") if isinstance(body, dict) else None
            limited = resp.status in (418, 429) or str(code) == "-1003"
            self._observe(resp.status, resp.headers, limited=limited)
            if resp.status != 200 or (code is not None and str(code) not in ("0", "200")):
                raise UserDataRestError(
                    resp.status,
                    code if isinstance(code, int) else None,
                    str(body.get("msg", body)) if isinstance(body, dict) else str(body))
            return body

    async def create_listen_key(self) -> str:
        body = await self._request("POST", self._cfg.listen_key_path)
        key = body.get("listenKey") if isinstance(body, dict) else None
        if not isinstance(key, str) or not _LISTEN_KEY_RE.match(key):
            raise UserDataRestError(200, None, "listenKey 缺失或格式非法")
        return key

    async def keepalive_listen_key(self, current_key: str) -> str:
        body = await self._request("PUT", self._cfg.listen_key_path)
        returned = body.get("listenKey") if isinstance(body, dict) else None
        if returned is None:
            return current_key  # 部分账户模式续期响应为空对象，视为已续期
        if not isinstance(returned, str) or not _LISTEN_KEY_RE.match(returned):
            raise UserDataRestError(200, None, "续期返回的 listenKey 格式非法")
        if returned != current_key:
            raise UserDataRestError(200, None, "续期返回的 listenKey 发生变化")
        return returned

    async def fetch_account_snapshot(self) -> Dict[str, Any]:
        account = await self._request(
            "GET", self._cfg.account_snapshot_path, signed=True)
        positions = await self._request(
            "GET", self._cfg.position_snapshot_path, signed=True)
        return {"account": account, "positions": positions}


def build_ws_url(cfg: UserDataConfig, listen_key: str) -> str:
    if not _LISTEN_KEY_RE.match(listen_key):
        raise ValueError("listenKey 格式非法，拒绝拼接 WS 地址")
    prefix = cfg.ws_path_prefix.rstrip("/")
    if not prefix.startswith("/"):
        prefix = "/" + prefix
    return f"{cfg.ws_base_url.rstrip('/')}{prefix}/{listen_key}"
