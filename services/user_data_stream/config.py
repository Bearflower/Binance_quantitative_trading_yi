"""User Data Stream 采集器配置加载与校验（非密钥项 YAML，密钥与大头模式走环境变量）。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

import yaml

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_CONFIG = Path(__file__).resolve().parent / "config.yaml"


@dataclass(frozen=True)
class UserDataConfig:
    account_mode: str
    account_id: str
    api_key: str
    api_secret: str
    rest_base_url: str
    listen_key_path: str
    timeout_seconds: float
    recv_window_ms: int
    snapshot_enabled: bool
    account_snapshot_path: str
    position_snapshot_path: str
    ws_base_url: str
    ws_path_prefix: str
    ws_heartbeat_seconds: float
    lease_seconds: float
    keepalive_interval_seconds: float
    keepalive_retry_seconds: float
    connection_max_age_seconds: float
    receive_timeout_seconds: float
    reconnect_initial_seconds: float
    reconnect_max_seconds: float
    db_path: Path
    busy_timeout_ms: int
    retention_hours: float
    heartbeat_interval_seconds: float
    health_max_age_seconds: float

    @property
    def is_pm(self) -> bool:
        return self.account_mode == "pm"


def resolve_base_dir(cli_base_dir: Optional[str] = None) -> Path:
    raw = cli_base_dir or os.environ.get("USER_DATA_BASE_DIR")
    return Path(raw).resolve() if raw else _REPO_ROOT


def _resolve_path(value: str, base_dir: Path) -> Path:
    path = Path(value)
    return path if path.is_absolute() else (base_dir / path).resolve()


def _require_positive(name: str, value: Any) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"配置项 {name} 必须为正数，实际: {value!r}")
    return float(value)


def _account_mode_from_env(default_mode: str) -> str:
    choices = {
        "BINANCE_ACCOUNT_MODE": {"pm": "pm", "classic": "classic"},
        "BINANCE_USE_PM": {"true": "pm", "false": "classic"},
        "USE_UNIFIED_ACCOUNT": {"true": "pm", "false": "classic"},
    }
    values = set()
    for key, mapping in choices.items():
        raw = os.environ.get(key, "").strip().lower()
        if raw:
            if raw not in mapping:
                raise ValueError(f"{key} 配置值无效: {raw!r}")
            values.add(mapping[raw])
    if len(values) > 1:
        raise ValueError("币安账户模式配置不一致")
    return values.pop() if values else default_mode


def _validate(raw: Dict[str, Any]) -> None:
    account, rest, stream, storage = (
        raw["account"], raw["rest"], raw["stream"], raw["storage"])
    if account.get("mode") not in ("classic", "pm"):
        raise ValueError("account.mode 必须为 classic 或 pm")
    if not str(account.get("account_id", "")).strip():
        raise ValueError("account.account_id 不能为空")
    for key in ("classic_base_url", "pm_base_url",
                "classic_listen_key_path", "pm_listen_key_path",
                "classic_account_path", "classic_position_path",
                "pm_account_path", "pm_position_path"):
        if not str(rest.get(key, "")).strip():
            raise ValueError(f"rest.{key} 不能为空")
    _require_positive("rest.timeout_seconds", rest["timeout_seconds"])
    _require_positive("rest.recv_window_ms", rest["recv_window_ms"])
    if rest["recv_window_ms"] > 60000:
        raise ValueError("rest.recv_window_ms 不得大于 60000")
    for key in ("base_url", "classic_path_prefix", "pm_path_prefix"):
        if not str(stream.get(key, "")).strip():
            raise ValueError(f"stream.{key} 不能为空")
    for key in ("heartbeat_seconds", "lease_seconds", "keepalive_interval_seconds",
                "keepalive_retry_seconds", "connection_max_age_seconds",
                "receive_timeout_seconds", "reconnect_initial_seconds",
                "reconnect_max_seconds"):
        _require_positive(f"stream.{key}", stream[key])
    if stream["reconnect_initial_seconds"] > stream["reconnect_max_seconds"]:
        raise ValueError("stream.reconnect_initial_seconds 不得大于 reconnect_max_seconds")
    if stream["keepalive_interval_seconds"] >= stream["lease_seconds"]:
        raise ValueError("stream.keepalive_interval_seconds 必须小于 lease_seconds")
    if not str(storage.get("db_path", "")).strip():
        raise ValueError("storage.db_path 不能为空")
    for key in ("busy_timeout_ms", "retention_hours",
                "heartbeat_interval_seconds", "health_max_age_seconds"):
        _require_positive(f"storage.{key}", storage[key])


def load_config(config_path: Optional[str] = None, base_dir: Optional[str] = None,
                *, require_credentials: bool = True) -> UserDataConfig:
    path = Path(config_path).resolve() if config_path else _DEFAULT_CONFIG
    resolved_base = resolve_base_dir(base_dir)
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    _validate(raw)
    account, rest, stream, storage = (
        raw["account"], raw["rest"], raw["stream"], raw["storage"])
    mode = _account_mode_from_env(str(account["mode"]))
    is_pm = mode == "pm"
    api_key = os.environ.get("BINANCE_API_KEY", "").strip()
    api_secret = os.environ.get("BINANCE_API_SECRET", "").strip()
    if require_credentials and (not api_key or not api_secret):
        raise ValueError("缺少 BINANCE_API_KEY / BINANCE_API_SECRET")
    base_url = (os.environ.get("USER_DATA_REST_BASE_URL")
                or (rest["pm_base_url"] if is_pm else rest["classic_base_url"])).rstrip("/")
    ws_base = (os.environ.get("USER_DATA_WS_BASE_URL")
               or str(stream["base_url"])).rstrip("/")
    db_raw = os.environ.get("USER_DATA_DB_PATH") or str(storage["db_path"])
    return UserDataConfig(
        account_mode=mode,
        account_id=os.environ.get("USER_DATA_ACCOUNT_ID")
        or str(account["account_id"]).strip(),
        api_key=api_key,
        api_secret=api_secret,
        rest_base_url=base_url,
        listen_key_path=str(rest["pm_listen_key_path"] if is_pm
                            else rest["classic_listen_key_path"]),
        timeout_seconds=float(rest["timeout_seconds"]),
        recv_window_ms=int(rest["recv_window_ms"]),
        snapshot_enabled=bool(rest["signed_snapshot_enabled"]),
        account_snapshot_path=str(rest["pm_account_path"] if is_pm
                                  else rest["classic_account_path"]),
        position_snapshot_path=str(rest["pm_position_path"] if is_pm
                                   else rest["classic_position_path"]),
        ws_base_url=ws_base,
        ws_path_prefix=str(stream["pm_path_prefix"] if is_pm
                           else stream["classic_path_prefix"]),
        ws_heartbeat_seconds=float(stream["heartbeat_seconds"]),
        lease_seconds=float(stream["lease_seconds"]),
        keepalive_interval_seconds=float(stream["keepalive_interval_seconds"]),
        keepalive_retry_seconds=float(stream["keepalive_retry_seconds"]),
        connection_max_age_seconds=float(stream["connection_max_age_seconds"]),
        receive_timeout_seconds=float(stream["receive_timeout_seconds"]),
        reconnect_initial_seconds=float(stream["reconnect_initial_seconds"]),
        reconnect_max_seconds=float(stream["reconnect_max_seconds"]),
        db_path=_resolve_path(db_raw, resolved_base),
        busy_timeout_ms=int(storage["busy_timeout_ms"]),
        retention_hours=float(storage["retention_hours"]),
        heartbeat_interval_seconds=float(storage["heartbeat_interval_seconds"]),
        health_max_age_seconds=float(storage["health_max_age_seconds"]),
    )
