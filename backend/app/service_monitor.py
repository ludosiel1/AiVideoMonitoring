from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib import error, request

from pydantic import BaseModel, Field, HttpUrl

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_PATH = BASE_DIR / "monitoring_targets.json"
RESULTS_LOG_PATH = Path(os.getenv("SERVICE_MONITOR_LOG_PATH", BASE_DIR / "service_monitor_results.jsonl"))

CheckType = Literal["browser", "http", "tcp", "ping", "api"]
CheckStatus = Literal["ok", "failed", "warning"]
TargetState = Literal["unknown", "ok", "failed", "warning"]
HttpMethod = Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"]


class BrowserAuth(BaseModel):
    login_url: HttpUrl | None = None
    username_env: str | None = None
    password_env: str | None = None
    username_selector: str | None = None
    password_selector: str | None = None
    submit_selector: str | None = None
    success_selector: str | None = None


class ServiceTarget(BaseModel):
    id: str = Field(pattern=r"^[a-zA-Z0-9_.:-]+$")
    name: str
    type: CheckType
    enabled: bool = True
    url: HttpUrl | None = None
    host: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    method: HttpMethod = "GET"
    headers: dict[str, str] = Field(default_factory=dict)
    body: dict[str, Any] | list[Any] | str | None = None
    expected_status: int | None = Field(default=None, ge=100, le=599)
    expected_text: str | None = None
    critical_selectors: list[str] = Field(default_factory=list)
    timeout_seconds: int = Field(default=15, ge=1, le=120)
    interval_seconds: int = Field(default=86_400, ge=60)
    auth: BrowserAuth | None = None


class MonitorConfig(BaseModel):
    check_interval_seconds: int = Field(default=86_400, ge=60)
    timeout_seconds: int = Field(default=15, ge=1, le=120)
    telegram_bot_token_env: str = "TELEGRAM_BOT_TOKEN"
    telegram_chat_id_env: str = "TELEGRAM_CHAT_ID"
    targets: list[ServiceTarget] = Field(default_factory=list)


class CheckResult(BaseModel):
    target_id: str
    target_name: str
    type: CheckType
    status: CheckStatus
    checked_at: str
    duration_ms: int
    message: str
    details: dict[str, Any] = Field(default_factory=dict)
    js_errors: list[str] = Field(default_factory=list)


class MonitorSummary(BaseModel):
    total: int
    ok: int
    failed: int
    warning: int
    checked_at: str | None


class TargetStatus(BaseModel):
    target: ServiceTarget
    last_result: CheckResult | None = None
    state: TargetState = "unknown"
    last_changed_at: str | None = None


@dataclass
class StateTransition:
    previous: TargetState
    current: TargetState


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def default_monitor_config() -> MonitorConfig:
    return MonitorConfig(
        targets=[
            ServiceTarget(
                id="aegis-dashboard",
                name="Aegis AI dashboard",
                type="browser",
                url="http://localhost:8000/",
                critical_selectors=["#root"],
                timeout_seconds=20,
            ),
            ServiceTarget(
                id="backend-health",
                name="Backend health endpoint",
                type="http",
                url="http://localhost:8000/healthz",
                expected_status=200,
                expected_text="ok",
                timeout_seconds=10,
            ),
            ServiceTarget(
                id="backend-api-cameras",
                name="Camera API",
                type="api",
                url="http://localhost:8000/api/cameras",
                expected_status=200,
                expected_text="Hypermarket",
                timeout_seconds=10,
            ),
            ServiceTarget(
                id="backend-tcp",
                name="Backend TCP port",
                type="tcp",
                host="127.0.0.1",
                port=8000,
                timeout_seconds=5,
            ),
        ]
    )


def ensure_config_exists(path: Path = DEFAULT_CONFIG_PATH) -> None:
    if path.exists():
        return
    path.write_text(default_monitor_config().model_dump_json(indent=2), encoding="utf-8")


def load_monitor_config(path: Path = DEFAULT_CONFIG_PATH) -> MonitorConfig:
    ensure_config_exists(path)
    return MonitorConfig.model_validate_json(path.read_text(encoding="utf-8"))


def save_monitor_config(config: MonitorConfig, path: Path = DEFAULT_CONFIG_PATH) -> MonitorConfig:
    path.write_text(config.model_dump_json(indent=2), encoding="utf-8")
    return config


def init_monitor_db(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS service_check_results (
            id TEXT PRIMARY KEY,
            target_id TEXT NOT NULL,
            target_name TEXT NOT NULL,
            type TEXT NOT NULL,
            status TEXT NOT NULL,
            checked_at TEXT NOT NULL,
            duration_ms INTEGER NOT NULL,
            message TEXT NOT NULL,
            details TEXT NOT NULL,
            js_errors TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS service_target_state (
            target_id TEXT PRIMARY KEY,
            state TEXT NOT NULL,
            last_changed_at TEXT NOT NULL,
            last_checked_at TEXT NOT NULL
        )
        """
    )


def _target_timeout(target: ServiceTarget, config: MonitorConfig) -> int:
    return target.timeout_seconds or config.timeout_seconds


def _expected_status(target: ServiceTarget) -> int:
    return target.expected_status or 200


def _record_duration(started_at: float) -> int:
    return int((time.perf_counter() - started_at) * 1000)


def _success_result(target: ServiceTarget, started_at: float, message: str, details: dict[str, Any] | None = None) -> CheckResult:
    return CheckResult(
        target_id=target.id,
        target_name=target.name,
        type=target.type,
        status="ok",
        checked_at=utc_now(),
        duration_ms=_record_duration(started_at),
        message=message,
        details=details or {},
    )


def _failure_result(
    target: ServiceTarget,
    started_at: float,
    message: str,
    details: dict[str, Any] | None = None,
    js_errors: list[str] | None = None,
) -> CheckResult:
    return CheckResult(
        target_id=target.id,
        target_name=target.name,
        type=target.type,
        status="failed",
        checked_at=utc_now(),
        duration_ms=_record_duration(started_at),
        message=message,
        details=details or {},
        js_errors=js_errors or [],
    )


def _check_http(target: ServiceTarget, config: MonitorConfig) -> CheckResult:
    started_at = time.perf_counter()
    if target.url is None:
        return _failure_result(target, started_at, "URL is not configured")
    data: bytes | None = None
    if target.body is not None:
        data = json.dumps(target.body).encode("utf-8") if not isinstance(target.body, str) else target.body.encode("utf-8")
    headers = {"User-Agent": "AegisServiceMonitor/1.0", **target.headers}
    if data is not None:
        headers.setdefault("Content-Type", "application/json")
    req = request.Request(str(target.url), data=data, headers=headers, method=target.method)
    try:
        with request.urlopen(req, timeout=_target_timeout(target, config)) as response:
            body = response.read(500_000).decode("utf-8", errors="replace")
            details = {"status_code": response.status, "content_length": len(body)}
            if response.status != _expected_status(target):
                return _failure_result(target, started_at, f"HTTP {response.status}, expected {_expected_status(target)}", details)
            if target.expected_text and target.expected_text not in body:
                return _failure_result(target, started_at, f"Expected text not found: {target.expected_text}", details)
            return _success_result(target, started_at, f"HTTP {response.status}", details)
    except error.HTTPError as exc:
        details = {"status_code": exc.code}
        return _failure_result(target, started_at, f"HTTP error {exc.code}", details)
    except (OSError, TimeoutError) as exc:
        return _failure_result(target, started_at, str(exc))


def _check_tcp(target: ServiceTarget, config: MonitorConfig) -> CheckResult:
    started_at = time.perf_counter()
    if target.host is None or target.port is None:
        return _failure_result(target, started_at, "Host or port is not configured")
    try:
        with socket.create_connection((target.host, target.port), timeout=_target_timeout(target, config)):
            return _success_result(target, started_at, f"TCP port {target.host}:{target.port} is reachable")
    except (OSError, TimeoutError) as exc:
        return _failure_result(target, started_at, str(exc), {"host": target.host, "port": target.port})


def _check_ping(target: ServiceTarget, config: MonitorConfig) -> CheckResult:
    started_at = time.perf_counter()
    host = target.host
    if host is None and target.url is not None:
        host = target.url.host
    if host is None:
        return _failure_result(target, started_at, "Host is not configured")
    timeout = str(max(1, min(_target_timeout(target, config), 10)))
    completed = subprocess.run(
        ["ping", "-c", "1", "-W", timeout, host],
        capture_output=True,
        text=True,
        check=False,
    )
    details = {"returncode": completed.returncode}
    if completed.returncode == 0:
        return _success_result(target, started_at, f"Ping to {host} succeeded", details)
    message = completed.stderr.strip() or completed.stdout.strip() or f"Ping to {host} failed"
    return _failure_result(target, started_at, message[:500], details)


async def _check_browser(target: ServiceTarget, config: MonitorConfig) -> CheckResult:
    started_at = time.perf_counter()
    if target.url is None:
        return _failure_result(target, started_at, "URL is not configured")
    try:
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError
        from playwright.async_api import async_playwright
    except ImportError as exc:
        return _failure_result(target, started_at, f"Playwright is not installed: {exc}")

    js_errors: list[str] = []
    try:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            page = await browser.new_page()
            page.on("pageerror", lambda exc: js_errors.append(str(exc)))
            page.on(
                "console",
                lambda msg: js_errors.append(msg.text)
                if msg.type == "error" and "Failed to load resource" not in msg.text
                else None,
            )
            timeout_ms = _target_timeout(target, config) * 1000
            if target.auth and target.auth.login_url:
                await page.goto(str(target.auth.login_url), wait_until="networkidle", timeout=timeout_ms)
                if target.auth.username_selector and target.auth.username_env:
                    await page.fill(target.auth.username_selector, os.getenv(target.auth.username_env, ""))
                if target.auth.password_selector and target.auth.password_env:
                    await page.fill(target.auth.password_selector, os.getenv(target.auth.password_env, ""))
                if target.auth.submit_selector:
                    await page.click(target.auth.submit_selector)
                if target.auth.success_selector:
                    await page.wait_for_selector(target.auth.success_selector, timeout=timeout_ms)
            response = await page.goto(str(target.url), wait_until="networkidle", timeout=timeout_ms)
            status_code = response.status if response else None
            if status_code is not None and status_code >= 400:
                await browser.close()
                return _failure_result(target, started_at, f"Browser received HTTP {status_code}", {"status_code": status_code}, js_errors)
            for selector in target.critical_selectors:
                await page.wait_for_selector(selector, timeout=timeout_ms)
            if target.expected_text:
                body_text = await page.locator("body").inner_text(timeout=timeout_ms)
                if target.expected_text not in body_text:
                    await browser.close()
                    return _failure_result(target, started_at, f"Expected text not found: {target.expected_text}", {"status_code": status_code}, js_errors)
            await browser.close()
            if js_errors:
                return CheckResult(
                    target_id=target.id,
                    target_name=target.name,
                    type=target.type,
                    status="warning",
                    checked_at=utc_now(),
                    duration_ms=_record_duration(started_at),
                    message=f"Page loaded with {len(js_errors)} JavaScript error(s)",
                    details={"status_code": status_code, "critical_selectors": target.critical_selectors},
                    js_errors=js_errors[:10],
                )
            return _success_result(target, started_at, "Page loaded and critical elements are present", {"status_code": status_code})
    except PlaywrightTimeoutError as exc:
        return _failure_result(target, started_at, f"Browser timeout: {exc}", js_errors=js_errors)
    except Exception as exc:
        logger.exception("Browser check failed for %s", target.id)
        return _failure_result(target, started_at, str(exc), js_errors=js_errors)


async def run_target_check(target: ServiceTarget, config: MonitorConfig | None = None) -> CheckResult:
    config = config or load_monitor_config()
    if target.type == "browser":
        return await _check_browser(target, config)
    if target.type in {"http", "api"}:
        return await asyncio.to_thread(_check_http, target, config)
    if target.type == "tcp":
        return await asyncio.to_thread(_check_tcp, target, config)
    if target.type == "ping":
        return await asyncio.to_thread(_check_ping, target, config)
    started_at = time.perf_counter()
    return _failure_result(target, started_at, f"Unsupported check type: {target.type}")


async def run_monitoring_checks(config: MonitorConfig | None = None) -> list[CheckResult]:
    config = config or load_monitor_config()
    enabled_targets = [target for target in config.targets if target.enabled]
    return await asyncio.gather(*(run_target_check(target, config) for target in enabled_targets))


def append_jsonl_results(results: list[CheckResult], path: Path = RESULTS_LOG_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as output:
        for result in results:
            output.write(result.model_dump_json() + "\n")


def save_check_results(connection: sqlite3.Connection, results: list[CheckResult]) -> list[StateTransition]:
    transitions: list[StateTransition] = []
    for result in results:
        previous_row = connection.execute(
            "SELECT state FROM service_target_state WHERE target_id = ?",
            (result.target_id,),
        ).fetchone()
        previous: TargetState = previous_row["state"] if previous_row else "unknown"
        current: TargetState = result.status
        if previous != current:
            transitions.append(StateTransition(previous=previous, current=current))
        connection.execute(
            """
            INSERT INTO service_check_results (
                id, target_id, target_name, type, status, checked_at, duration_ms,
                message, details, js_errors
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"{result.target_id}:{result.checked_at}",
                result.target_id,
                result.target_name,
                result.type,
                result.status,
                result.checked_at,
                result.duration_ms,
                result.message,
                json.dumps(result.details, ensure_ascii=False),
                json.dumps(result.js_errors, ensure_ascii=False),
            ),
        )
        connection.execute(
            """
            INSERT INTO service_target_state (target_id, state, last_changed_at, last_checked_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(target_id) DO UPDATE SET
                state = excluded.state,
                last_changed_at = CASE
                    WHEN service_target_state.state = excluded.state THEN service_target_state.last_changed_at
                    ELSE excluded.last_changed_at
                END,
                last_checked_at = excluded.last_checked_at
            """,
            (result.target_id, current, result.checked_at, result.checked_at),
        )
    connection.commit()
    append_jsonl_results(results)
    return transitions


def save_check_results_with_transitions(connection: sqlite3.Connection, results: list[CheckResult]) -> list[tuple[CheckResult, StateTransition]]:
    transitions: list[tuple[CheckResult, StateTransition]] = []
    for result in results:
        previous_row = connection.execute(
            "SELECT state FROM service_target_state WHERE target_id = ?",
            (result.target_id,),
        ).fetchone()
        previous: TargetState = previous_row["state"] if previous_row else "unknown"
        current: TargetState = result.status
        if previous != current:
            transitions.append((result, StateTransition(previous=previous, current=current)))
        connection.execute(
            """
            INSERT INTO service_check_results (
                id, target_id, target_name, type, status, checked_at, duration_ms,
                message, details, js_errors
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"{result.target_id}:{result.checked_at}",
                result.target_id,
                result.target_name,
                result.type,
                result.status,
                result.checked_at,
                result.duration_ms,
                result.message,
                json.dumps(result.details, ensure_ascii=False),
                json.dumps(result.js_errors, ensure_ascii=False),
            ),
        )
        connection.execute(
            """
            INSERT INTO service_target_state (target_id, state, last_changed_at, last_checked_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(target_id) DO UPDATE SET
                state = excluded.state,
                last_changed_at = CASE
                    WHEN service_target_state.state = excluded.state THEN service_target_state.last_changed_at
                    ELSE excluded.last_changed_at
                END,
                last_checked_at = excluded.last_checked_at
            """,
            (result.target_id, current, result.checked_at, result.checked_at),
        )
    connection.commit()
    append_jsonl_results(results)
    return transitions


def row_to_result(row: sqlite3.Row) -> CheckResult:
    return CheckResult(
        target_id=row["target_id"],
        target_name=row["target_name"],
        type=row["type"],
        status=row["status"],
        checked_at=row["checked_at"],
        duration_ms=row["duration_ms"],
        message=row["message"],
        details=json.loads(row["details"]),
        js_errors=json.loads(row["js_errors"]),
    )


def list_check_results(connection: sqlite3.Connection, limit: int = 100, target_id: str | None = None) -> list[CheckResult]:
    query = "SELECT * FROM service_check_results"
    params: list[Any] = []
    if target_id is not None:
        query += " WHERE target_id = ?"
        params.append(target_id)
    query += " ORDER BY checked_at DESC LIMIT ?"
    params.append(limit)
    rows = connection.execute(query, params).fetchall()
    return [row_to_result(row) for row in rows]


def build_monitor_summary(results: list[CheckResult]) -> MonitorSummary:
    checked_at = max((result.checked_at for result in results), default=None)
    return MonitorSummary(
        total=len(results),
        ok=len([result for result in results if result.status == "ok"]),
        failed=len([result for result in results if result.status == "failed"]),
        warning=len([result for result in results if result.status == "warning"]),
        checked_at=checked_at,
    )


def get_target_statuses(connection: sqlite3.Connection, config: MonitorConfig | None = None) -> list[TargetStatus]:
    config = config or load_monitor_config()
    statuses: list[TargetStatus] = []
    for target in config.targets:
        result_row = connection.execute(
            "SELECT * FROM service_check_results WHERE target_id = ? ORDER BY checked_at DESC LIMIT 1",
            (target.id,),
        ).fetchone()
        state_row = connection.execute(
            "SELECT * FROM service_target_state WHERE target_id = ?",
            (target.id,),
        ).fetchone()
        statuses.append(
            TargetStatus(
                target=target,
                last_result=row_to_result(result_row) if result_row else None,
                state=state_row["state"] if state_row else "unknown",
                last_changed_at=state_row["last_changed_at"] if state_row else None,
            )
        )
    return statuses
