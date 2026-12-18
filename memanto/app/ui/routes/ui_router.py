"""
MEMANTO Web UI Router

Serves the Web UI static files and provides UI-specific API endpoints.
"""

import asyncio
import ipaddress
import json
import os
import re
import signal
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Request,
    Response,
)
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from memanto.app.clients.agent_conflict import (
    CANCELLED_MESSAGE,
    conflict_progress_step,
    describe_conflict_progress,
)
from memanto.app.clients.backend import Backend
from memanto.app.config import settings
from memanto.app.routes.auth_deps import (
    SESSION_COOKIE_NAME,
    _has_forwarded_non_loopback,
    _is_cross_site_browser_request,
    _is_loopback_host_header,
    clear_session_cookie,
    set_session_cookie,
)
from memanto.app.services.session_service import get_session_service
from memanto.app.utils.errors import MemoryOperationError, redact_sensitive_text
from memanto.app.utils.temporal_helpers import utc_date_str
from memanto.app.utils.validation import validate_safe_id
from memanto.cli.client.direct_client import DirectClient
from memanto.cli.config.manager import ConfigManager, _validate_server_port
from memanto.cli.connect.agent_registry import AGENT_REGISTRY, list_agents
from memanto.cli.connect.engine import install_agent, remove_agent

router = APIRouter()

# Shared ConfigManager instance (reads from ~/.memanto/)
_config_manager = ConfigManager()

# Path to the static directory
STATIC_DIR = Path(__file__).parent.parent / "static"
_SAFE_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Upper bound on the activity window a caller can request. Matches the log's
# own retention, so a larger value could only ever scan empty days.
ACTIVITY_MAX_DAYS = 30


def _validate_agent_id(agent_id: str) -> None:
    """Reject agent identifiers that cannot be safely embedded in file paths."""
    try:
        validate_safe_id(agent_id, "agent_id")
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid agent identifier")


def _resolve_ui_agent_id(
    *,
    body_agent_id: str | None = None,
    query_agent_id: str | None = None,
    request: Request | None = None,
) -> str:
    """Resolve agent for UI routes: explicit id, session marker, then browser cookie."""
    for candidate in (body_agent_id, query_agent_id):
        if candidate and str(candidate).strip():
            return str(candidate).strip()

    aid, _token = _config_manager.get_active_session()
    if aid:
        return aid

    if request is not None:
        cookie = request.cookies.get(SESSION_COOKIE_NAME)
        if cookie:
            try:
                session_service = get_session_service()
                payload = session_service.validate_session(cookie)
                session = session_service.get_session(payload.agent_id)
                if session and session.is_active():
                    return session.agent_id
            except Exception:
                pass

    raise HTTPException(status_code=400, detail="No active agent")


def _validate_summary_key(agent_id: str, date: str) -> None:
    """Validate the agent/date pair before building summary or conflict paths."""
    if not _SAFE_DATE_RE.fullmatch(date):
        raise HTTPException(status_code=400, detail="Invalid summary identifier")
    _validate_agent_id(agent_id)


def _is_loopback(host: str | None) -> bool:
    """Return True if *host* is any loopback address (IPv4, IPv6, or IPv4-mapped IPv6)."""
    if host is None:
        return False
    try:
        addr = ipaddress.ip_address(host)
        if addr.is_loopback:
            return True
        # ::ffff:127.0.0.1 – IPv4-mapped IPv6 – is_loopback returns False
        ipv4_mapped = getattr(addr, "ipv4_mapped", None)
        return ipv4_mapped is not None and ipv4_mapped.is_loopback
    except ValueError:
        return False


async def _require_local(request: Request) -> None:
    """Reject requests that do not originate from the loopback interface.

    UI management endpoints (shutdown, browse, config update, API key update)
    are designed for local desktop use only.  Allowing them from arbitrary
    network addresses would let any reachable host kill the server, enumerate
    the filesystem, or replace API credentials without authentication.
    """
    # MEM-01: a browser page on any other origin can drive fetches to
    # 127.0.0.1 (DNS rebinding / localhost XSS). Reject non-whitelisted
    # browser origins before the loopback check so admin endpoints stay
    # unreadable from arbitrary web pages.
    from memanto.app.routes.auth_deps import _require_allowed_origin

    _require_allowed_origin(request)

    client_host = request.client.host if request.client else None
    if not _is_loopback(client_host) or _has_forwarded_non_loopback(request):
        raise HTTPException(
            status_code=403,
            detail=(
                "UI management endpoints are only accessible from localhost. "
                f"Request origin: {client_host}"
            ),
        )

    if _is_cross_site_browser_request(request):
        raise HTTPException(
            status_code=403,
            detail="UI management endpoints reject cross-site browser requests.",
        )

    # A loopback TCP peer is necessary but not sufficient: a DNS-rebinding
    # page on an attacker domain makes the server see a 127.0.0.1 client
    # while the Host header names the attacker origin. The Host header is
    # the only signal that distinguishes "local UI on localhost" from
    # "attacker domain bound to loopback", so require it to name loopback.
    if not _is_loopback_host_header(request.headers.get("host")):
        raise HTTPException(
            status_code=403,
            detail=(
                "UI management endpoints must be requested with a loopback Host header."
            ),
        )


def _build_ui_direct_client() -> DirectClient | None:
    """Build a ``DirectClient`` for UI routes with the active session restored.

    On on-prem we pass an ``"on-prem"`` placeholder — the underlying
    ``OnPremClient`` ignores it and talks to the local stack. On cloud we
    require a real Memanto API key; returns ``None`` when one isn't
    configured so callers can choose their own error shape (HTTP 400 vs
    graceful empty payload).
    """
    if _config_manager.get_backend() == Backend.ON_PREM:
        api_key: str = "on-prem"
    else:
        cfg_key = _config_manager.get_api_key()
        if not cfg_key:
            return None
        api_key = cfg_key
    client = DirectClient(api_key)
    active_agent_id, token = _config_manager.get_active_session()
    if token:
        client.session_token = token
    if active_agent_id:
        client.agent_id = active_agent_id
    return client


@router.get("/api/ui/config")
async def get_ui_config(
    request: Request, response: Response, _: None = Depends(_require_local)
):
    """
    Get current MEMANTO configuration for the Web UI.

    Returns non-sensitive configuration: API key status (masked),
    server URL, active agent, session settings, CLI settings.
    """
    api_key = _config_manager.get_api_key()
    server_cfg = _config_manager.get_server_config()
    session_cfg = _config_manager.get_session_config()
    cli_cfg = _config_manager.get_cli_config()
    answer_cfg = _config_manager.get_answer_config()
    recall_cfg = _config_manager.get_recall_config()
    conflict_cfg = _config_manager.get_conflict_config()
    schedule_time = _config_manager.get_schedule_time()
    active_agent_id, active_session_token = _config_manager.get_active_session()
    backend = _config_manager.get_backend().value
    onprem_cfg = _config_manager.get_onprem_config()
    if active_session_token:
        set_session_cookie(response, active_session_token, request)
    else:
        clear_session_cookie(response)

    return {
        "api_key_configured": bool(api_key),
        "api_key_preview": f"........{api_key[-6:]}"
        if api_key and len(api_key) > 6
        else ("***" if api_key else None),
        "backend": backend,
        "on_prem": {
            "url": onprem_cfg.get("url", "http://localhost:8080"),
            "embedding_provider": onprem_cfg.get("embedding_provider", ""),
            "embedding_model": onprem_cfg.get("embedding_model", ""),
            "llm_provider": onprem_cfg.get("llm_provider", ""),
            "llm_model": onprem_cfg.get("llm_model", ""),
        },
        "data_dir": str(_config_manager.get_data_dir()),
        "server": {
            "url": server_cfg.get("url", "localhost"),
            "port": server_cfg.get("port", 8000),
            "auto_start": server_cfg.get("auto_start", False),
        },
        "session": session_cfg,
        "cli": cli_cfg,
        "answer": answer_cfg,
        "recall": recall_cfg,
        "conflicts": conflict_cfg,
        "schedule_time": schedule_time,
        "active_agent_id": active_agent_id,
        "has_active_session": bool(active_session_token),
        "ui_mode": settings.MEMANTO_UI_MODE,
    }


@router.patch("/api/ui/config")
async def update_ui_config(updates: dict, _: None = Depends(_require_local)):
    """
    Update non-sensitive MEMANTO configuration from the Web UI.

    Accepts: schedule_time, session settings, CLI settings, answer settings, recall settings.
    Does NOT allow updating API key or active session through this endpoint.
    """
    allowed_keys = {
        "schedule_time",
        "session",
        "cli",
        "server",
        "answer",
        "recall",
        "conflicts",
    }
    rejected = set(updates.keys()) - allowed_keys
    if rejected:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot update keys: {', '.join(rejected)}. Allowed: {', '.join(allowed_keys)}",
        )

    if "server" in updates and isinstance(updates["server"], dict):
        server_updates = updates["server"]
        if "port" in server_updates:
            try:
                server_updates["port"] = _validate_server_port(server_updates["port"])
            except ValueError as exc:
                raise HTTPException(
                    status_code=400, detail=redact_sensitive_text(str(exc))
                ) from exc

    if "schedule_time" in updates:
        try:
            _config_manager.set_schedule_time(updates["schedule_time"])
        except ValueError as e:
            raise HTTPException(
                status_code=400, detail=redact_sensitive_text(str(e))
            ) from e

    if "session" in updates:
        if not isinstance(updates["session"], dict):
            raise HTTPException(status_code=400, detail="session must be an object")
        try:
            _config_manager.set_session_config(updates["session"])
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=redact_sensitive_text(str(exc))
            ) from exc

        # config.yaml is overlaid onto settings at process start, so apply the
        # session toggle to the running server too - otherwise flipping it in
        # the UI would not take effect until the next restart.
        _toggle = updates["session"].get("auto_activate_enabled")
        if isinstance(_toggle, bool):
            settings.SESSION_AUTO_ACTIVATE_ENABLED = _toggle

    if "cli" in updates and isinstance(updates["cli"], dict):
        data = _config_manager.load_yaml()
        if "cli" not in data:
            data["cli"] = {}
        data["cli"].update(updates["cli"])
        _config_manager.save_yaml(data)

    if "server" in updates and isinstance(updates["server"], dict):
        data = _config_manager.load_yaml()
        if "server" not in data:
            data["server"] = {}
        data["server"].update(updates["server"])
        _config_manager.save_yaml(data)

    if "answer" in updates and isinstance(updates["answer"], dict):
        ans = updates["answer"]
        # On-prem: the Answer panel is provider/model/api_key only — temperature
        # etc. are cloud-only knobs. Persist into state.json (provider/model)
        # and ~/.moorcheh/config.json (full block) without touching the shared
        # cloud yaml's ``answer.*`` namespace.
        if _config_manager.get_backend() == Backend.ON_PREM:
            _update_onprem_answer(ans)
        else:
            try:
                _config_manager.set_answer_config(
                    model=ans.get("model"),
                    temperature=ans.get("temperature"),
                    answer_limit=ans.get("answer_limit"),
                    threshold=ans.get("threshold"),
                    kiosk_mode=ans.get("kiosk_mode") if "kiosk_mode" in ans else None,
                )
            except ValueError as exc:
                raise HTTPException(
                    status_code=400, detail=redact_sensitive_text(str(exc))
                ) from exc

    if "recall" in updates and isinstance(updates["recall"], dict):
        rec = updates["recall"]
        _config_manager.set_recall_config(
            limit=int(rec["limit"]) if "limit" in rec else None,
            min_similarity=float(rec["min_similarity"])
            if "min_similarity" in rec and rec["min_similarity"] is not None
            else None,
        )

    if "conflicts" in updates and isinstance(updates["conflicts"], dict):
        conf = updates["conflicts"]
        if "memory_types" in conf:
            try:
                _config_manager.set_conflict_config(memory_types=conf["memory_types"])
            except ValueError as exc:
                raise HTTPException(
                    status_code=400, detail=redact_sensitive_text(str(exc))
                ) from exc

    return {"status": "updated", "updated_keys": list(updates.keys())}


_ONPREM_LLM_PROVIDERS = {"ollama", "openai", "cohere"}


def _update_onprem_answer(ans: dict) -> None:
    """Persist on-prem LLM config: state.json (provider/model) + ``~/.moorcheh/config.json``.

    Does NOT restart the server — the ``/api/ui/onprem/restart`` endpoint owns
    that. Provider/model are required; ``api_key`` is optional for paid
    providers (falls back to whatever is currently in
    ``~/.moorcheh/config.json``) and ignored for ollama.
    """
    from memanto.cli.commands.core import _recover_moorcheh_api_key

    state = _config_manager.get_onprem_state()
    embedding_provider = state.get("embedding_provider")
    embedding_model = state.get("embedding_model")
    if not embedding_provider or not embedding_model:
        raise HTTPException(
            status_code=400,
            detail="On-prem not onboarded — run `memanto use on-prem` first.",
        )

    # Provider may be omitted (model-only change); reuse the currently
    # configured provider in that case.
    provider = (ans.get("provider") or state.get("llm_provider") or "").strip().lower()
    model = (ans.get("model") or "").strip()
    api_key = (ans.get("api_key") or "").strip()

    if not provider or not model:
        raise HTTPException(status_code=400, detail="Provider and model are required.")
    if provider not in _ONPREM_LLM_PROVIDERS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported on-prem LLM provider: {provider}. "
            f"Allowed: {', '.join(sorted(_ONPREM_LLM_PROVIDERS))}.",
        )

    if provider == "ollama":
        api_key = ""
    elif not api_key:
        # User left the field blank: keep whatever key is already in
        # ~/.moorcheh/config.json (typical case: changing model only).
        api_key = _recover_moorcheh_api_key("llm", provider)
        if not api_key:
            raise HTTPException(
                status_code=400,
                detail=f"{provider} requires an API key — none provided and "
                "none found in ~/.moorcheh/config.json. Enter one and save again.",
            )

    embedding_key = _recover_moorcheh_api_key("embedding", embedding_provider)
    try:
        # moorcheh-client 0.1.5 moved user_config into the cli subpackage;
        # try the new path first and fall back so 0.1.3-0.1.5 all work.
        try:
            from moorcheh.cli.user_config import (  # type: ignore[import-not-found,import-untyped]
                EmbeddingConfig,
                LlmConfig,
                default_base_url,
                save_runtime_config,
            )
        except ImportError:
            from moorcheh.user_config import (  # type: ignore[import-not-found,import-untyped]
                EmbeddingConfig,
                LlmConfig,
                default_base_url,
                save_runtime_config,
            )

        save_runtime_config(
            EmbeddingConfig(
                provider=embedding_provider,
                model=embedding_model,
                api_key=embedding_key or None,
                base_url=default_base_url(embedding_provider),
            ),
            LlmConfig(
                provider=provider,
                model=model,
                api_key=api_key or None,
                base_url=default_base_url(provider),
            ),
        )
    except ImportError as e:
        raise HTTPException(
            status_code=500,
            detail=redact_sensitive_text(f"moorcheh-client not installed: {e}"),
        )
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=redact_sensitive_text(f"Failed to persist LLM config: {e}"),
        )

    _config_manager.set_onprem_state(llm_provider=provider, llm_model=model)


_restart_lock: "asyncio.Lock | None" = None


def _get_restart_lock() -> "asyncio.Lock":
    """Return (creating lazily) the module-level restart serialisation lock."""
    global _restart_lock

    if _restart_lock is None:
        _restart_lock = asyncio.Lock()
    return _restart_lock


@router.post("/api/ui/onprem/restart")
async def restart_onprem_backend(_: None = Depends(_require_local)):
    """Bounce the on-prem moorcheh stack so it re-reads ``~/.moorcheh/config.json``.

    ``moorcheh down`` + ``moorcheh up`` (with embedding flags recovered from
    state.json / config.json). Waits up to ~6 minutes total (5min for
    ``up``, 60s for ``/health``).

    A module-level async lock prevents concurrent restart requests from
    interleaving ``down``/``up`` calls against the same Moorcheh stack,
    which can leave the backend in an inconsistent state.
    """
    import asyncio as _asyncio
    import subprocess

    import httpx as _httpx

    async with _get_restart_lock():
        # Schedule the restart as an independent task so that if this handler
        # is cancelled (e.g. request timeout), the lock is not released while
        # moorcheh down/up is still running in the worker thread.
        # asyncio.shield() lets the inner task survive the handler's cancellation;
        # the except block then waits for the subprocess to finish before the
        # lock context-manager releases, keeping the serialisation guarantee.
        inner = _asyncio.ensure_future(
            _do_restart_onprem_backend(_asyncio, subprocess, _httpx)
        )
        try:
            return await _asyncio.shield(inner)
        except _asyncio.CancelledError:
            try:
                await inner
            except Exception:
                # Intentionally suppress secondary errors: the request was
                # cancelled and we must re-raise CancelledError after waiting
                # for the restart task to settle so the lock is released.
                pass
            raise


async def _do_restart_onprem_backend(_asyncio, subprocess, _httpx):
    """Execute the actual restart sequence (called under the restart lock)."""
    if _config_manager.get_backend() != Backend.ON_PREM:
        raise HTTPException(status_code=400, detail="Active backend is not on-prem.")

    from memanto.cli.commands.core import _recover_moorcheh_api_key

    state = _config_manager.get_onprem_state()
    embedding_provider = state.get("embedding_provider")
    embedding_model = state.get("embedding_model")
    if not embedding_provider or not embedding_model:
        raise HTTPException(
            status_code=400,
            detail="On-prem not onboarded — run `memanto use on-prem` first.",
        )
    embedding_key = _recover_moorcheh_api_key("embedding", embedding_provider)

    # `moorcheh down` is best-effort: if the stack isn't running, that's fine —
    # we still want to try `up` after.
    # Use asyncio.to_thread so subprocess.run doesn't block the event loop.
    try:
        await _asyncio.to_thread(
            subprocess.run,
            ["moorcheh", "down"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=60,
            check=False,
        )
    except FileNotFoundError:
        raise HTTPException(status_code=500, detail="`moorcheh` CLI not found on PATH.")
    except subprocess.TimeoutExpired:
        raise HTTPException(
            status_code=500, detail="`moorcheh down` timed out after 60s."
        )

    up_args = [
        "moorcheh",
        "up",
        "--embedding-provider",
        embedding_provider,
        "--embedding-model",
        embedding_model,
    ]
    if embedding_key:
        up_args.extend(["--embedding-api-key", embedding_key])
    try:
        await _asyncio.to_thread(subprocess.run, up_args, check=True, timeout=300)
    except subprocess.CalledProcessError as e:
        raise HTTPException(
            status_code=500,
            detail=redact_sensitive_text(f"`moorcheh up` failed: {e}"),
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(
            status_code=500, detail="`moorcheh up` timed out after 5 minutes."
        )

    health_url = (state.get("url") or "http://localhost:8080").rstrip("/") + "/health"
    deadline = time.time() + 60
    async with _httpx.AsyncClient() as http:
        while time.time() < deadline:
            try:
                resp = await http.get(health_url, timeout=2.0)
                if resp.status_code == 200:
                    return {"status": "ok", "message": "Server restarted"}
            except Exception:
                # During restart warm-up, transient network/connection
                # failures are expected; keep retrying until the deadline.
                pass
            await _asyncio.sleep(1.0)
    raise HTTPException(
        status_code=500,
        detail=f"Server did not become healthy at {health_url} within 60s.",
    )


@router.put("/api/ui/api-key")
async def update_api_key(body: dict, _: None = Depends(_require_local)):
    """
    Update the Moorcheh API key from the Web UI.
    Expects: {"api_key": "new-key-value", "current_key": "existing-key"}

    When a key is already configured, the caller must supply the correct
    current_key to authorize the replacement.  This prevents a loopback
    attacker (e.g. via DNS rebinding) from silently swapping credentials.
    """
    import secrets as _secrets

    new_key = body.get("api_key", "").strip()
    if not new_key:
        raise HTTPException(status_code=400, detail="API key cannot be empty")

    existing = (_config_manager.get_api_key() or "").strip()
    if existing:
        presented = body.get("current_key", "").strip()
        if not presented:
            raise HTTPException(
                status_code=403,
                detail="current_key is required to replace an existing API key.",
            )
        if not _secrets.compare_digest(presented, existing):
            raise HTTPException(
                status_code=403,
                detail="current_key does not match the configured API key.",
            )

    _config_manager.set_api_key(new_key)
    preview = f"••••••••{new_key[-6:]}" if len(new_key) > 6 else "***"
    return {"status": "updated", "api_key_preview": preview}


@router.get("/api/ui/conflicts")
async def list_conflicts(
    request: Request,
    agent_id: str | None = None,
    date: str | None = None,
    _: None = Depends(_require_local),
):
    """
    List unresolved conflicts for an agent.
    Uses DirectClient.list_conflicts under the hood.
    """
    try:
        agent_id = _resolve_ui_agent_id(query_agent_id=agent_id, request=request)
    except HTTPException:
        return {"conflicts": [], "count": 0, "message": "No active agent"}
    if not date:
        date = utc_date_str()
    _validate_summary_key(str(agent_id), str(date))

    try:
        client = _build_ui_direct_client()
        if client is None:
            return {"conflicts": [], "count": 0, "message": "No API key configured"}
        conflicts = client.list_conflicts(agent_id=agent_id, date=date)
        return {
            "conflicts": conflicts,
            "count": len(conflicts),
            "agent_id": agent_id,
            "date": date,
        }
    except Exception as e:
        return {"conflicts": [], "count": 0, "error": str(e)}


@router.get("/api/ui/conflict-scans")
async def list_conflict_scans(
    agent_id: str | None = None, _: None = Depends(_require_local)
):
    """
    Return, per day, when the conflict scan last ran for an agent.

    The scan time is the mtime of the per-day conflicts JSON, which is
    (re)written on every scan and every resolution. The UI uses this to flag
    days whose memories were stored after the last scan (possibly unreviewed).
    """
    import json
    import re
    from datetime import datetime as dt

    if not agent_id:
        aid, _session_token = _config_manager.get_active_session()
        if not aid:
            return {"scans": {}, "agent_id": None}
        agent_id = aid
    _validate_agent_id(str(agent_id))

    from memanto.app.config import get_conflicts_dir

    conflicts_dir = get_conflicts_dir()
    scans: dict[str, dict] = {}
    if conflicts_dir.exists():
        suffix = "_conflicts.json"
        date_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")
        for path in conflicts_dir.glob(f"{agent_id}_*{suffix}"):
            # The date is the 10 chars before the fixed suffix — robust to
            # underscores inside agent_id.
            date = path.name[: -len(suffix)][-10:]
            if not date_re.match(date):
                continue
            try:
                with open(path, encoding="utf-8") as f:
                    conflicts = json.load(f)
            except (json.JSONDecodeError, OSError):
                continue
            if not isinstance(conflicts, list):
                conflicts = []
            # astimezone() stamps the local offset so the browser compares it
            # as an absolute instant against memory created_at (no TZ skew).
            scanned_at = dt.fromtimestamp(path.stat().st_mtime).astimezone().isoformat()
            scans[date] = {
                "scanned_at": scanned_at,
                "conflict_count": len(conflicts),
                "unresolved_count": sum(
                    1 for c in conflicts if not c.get("resolved", False)
                ),
            }
    return {"scans": scans, "agent_id": agent_id}


@router.get("/api/ui/daily-summary")
async def read_daily_summary(
    agent_id: str | None = None,
    date: str | None = None,
    _: None = Depends(_require_local),
):
    """
    Return the existing daily summary for an agent/date if one was already
    generated. Does NOT trigger generation — that's the POST endpoint.

    Response: {exists, agent_id, date, path, content}
    """
    from memanto.app.config import get_data_dir

    if not agent_id:
        aid, _session_token = _config_manager.get_active_session()
        if not aid:
            return {"exists": False, "message": "No active agent"}
        agent_id = aid
    if not date:
        date = utc_date_str()

    _validate_summary_key(str(agent_id), str(date))
    path = get_data_dir() / "summaries" / f"{agent_id}_{date}.md"
    if not path.exists():
        return {
            "exists": False,
            "agent_id": agent_id,
            "date": date,
            "path": str(path),
        }
    try:
        content = path.read_text(encoding="utf-8")
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=redact_sensitive_text(f"Failed to read summary: {e}"),
        )
    return {
        "exists": True,
        "agent_id": agent_id,
        "date": date,
        "path": str(path),
        "content": content,
    }


@router.post("/api/ui/daily-summary")
async def generate_daily_summary(
    request: Request,
    body: dict | None = None,
    _: None = Depends(_require_local),
):
    """
    Trigger an on-demand daily summary for the active agent.
    Expects (optional): {"agent_id": "...", "date": "YYYY-MM-DD"}
    """
    body = body or {}
    agent_id = _resolve_ui_agent_id(body_agent_id=body.get("agent_id"), request=request)
    date = body.get("date") or utc_date_str()
    _validate_summary_key(str(agent_id), str(date))

    client = _build_ui_direct_client()
    if client is None:
        raise HTTPException(status_code=400, detail="No API key configured")

    try:
        result = client.generate_daily_summary(
            agent_id=str(agent_id), date=str(date), output_path=None
        )
        return {"agent_id": agent_id, "date": date, **result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=redact_sensitive_text(str(e)))


@router.post("/api/ui/conflicts/generate")
async def generate_conflict_report(
    request: Request,
    body: dict | None = None,
    _: None = Depends(_require_local),
):
    """
    Trigger an on-demand conflict report for the active agent. This is the
    same work the scheduled task performs.
    Expects (optional): {"agent_id": "...", "date": "YYYY-MM-DD"}
    """
    body = body or {}
    agent_id = _resolve_ui_agent_id(body_agent_id=body.get("agent_id"), request=request)
    date = body.get("date") or utc_date_str()
    _validate_summary_key(str(agent_id), str(date))
    memory_types = body.get("memory_types")
    if memory_types is not None:
        from memanto.cli.config.manager import _validate_conflict_memory_types

        try:
            memory_types = _validate_conflict_memory_types(memory_types)
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=redact_sensitive_text(str(exc))
            ) from exc

    client = _build_ui_direct_client()
    if client is None:
        raise HTTPException(status_code=400, detail="No API key configured")

    try:
        call_kwargs: dict[str, Any] = {"agent_id": str(agent_id), "date": str(date)}
        if memory_types is not None:
            call_kwargs["memory_types"] = memory_types
        result = client.generate_conflict_report(**call_kwargs)
        return {"agent_id": agent_id, "date": date, **result}
    except Exception as e:
        raise HTTPException(status_code=500, detail=redact_sensitive_text(str(e)))


@router.post(
    "/api/ui/conflicts/generate/stream",
    response_class=StreamingResponse,
    responses={
        200: {
            "description": (
                "SSE stream of conflict-detection progress and terminal payloads. "
                "Events: `progress` (status updates with optional `message`, `step`, "
                "and `detail`), `result` (final report JSON), `error` (failure message), "
                "and `done` (stream end). Comment lines `: keepalive` are sent during "
                "long waits."
            ),
            "content": {
                "text/event-stream": {
                    "schema": {
                        "type": "string",
                        "format": "event-stream",
                    }
                }
            },
        },
        400: {
            "description": "No API key configured",
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": {"detail": {"type": "string"}},
                        "required": ["detail"],
                    }
                }
            },
        },
    },
)
async def generate_conflict_report_stream(
    request: Request,
    body: dict | None = None,
    _: None = Depends(_require_local),
):
    """Stream conflict-detection progress from Moorche agent/run as SSE."""
    body = body or {}
    agent_id = _resolve_ui_agent_id(body_agent_id=body.get("agent_id"), request=request)
    date = body.get("date") or utc_date_str()
    _validate_summary_key(str(agent_id), str(date))
    memory_types = body.get("memory_types")
    if memory_types is not None:
        from memanto.cli.config.manager import _validate_conflict_memory_types

        try:
            memory_types = _validate_conflict_memory_types(memory_types)
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail=redact_sensitive_text(str(exc))
            ) from exc

    client = _build_ui_direct_client()
    if client is None:
        raise HTTPException(status_code=400, detail="No API key configured")

    async def event_generator():
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[tuple[str, str | None, Any]] = asyncio.Queue()
        cancel_event = threading.Event()
        active = True

        def safe_put(item: tuple[str, str | None, Any]) -> None:
            if active:
                loop.call_soon_threadsafe(queue.put_nowait, item)

        def on_event(event_name: str, data: dict[str, Any]) -> None:
            if cancel_event.is_set():
                return
            safe_put(("progress", event_name, data))

        def worker() -> None:
            try:
                call_kwargs: dict[str, Any] = {
                    "agent_id": str(agent_id),
                    "date": str(date),
                    "on_progress": on_event,
                    "cancel_event": cancel_event,
                }
                if memory_types is not None:
                    call_kwargs["memory_types"] = memory_types
                result = client.generate_conflict_report(**call_kwargs)
                if cancel_event.is_set():
                    return
                safe_put(
                    (
                        "result",
                        None,
                        {"agent_id": agent_id, "date": date, **result},
                    )
                )
            except MemoryOperationError as exc:
                if str(exc) == CANCELLED_MESSAGE:
                    return
                safe_put(("error", None, str(exc)))
            except Exception as exc:
                safe_put(("error", None, str(exc)))

        worker_future = loop.run_in_executor(None, worker)

        try:
            yield (
                "event: progress\n"
                f"data: {json.dumps({'event': 'started', 'message': 'Connecting to conflict detection…', 'step': 'start'})}\n\n"
            )

            while True:
                try:
                    kind, event_name, payload = await asyncio.wait_for(
                        queue.get(), timeout=15.0
                    )
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                if kind == "progress":
                    data = payload if isinstance(payload, dict) else {}
                    message = describe_conflict_progress(str(event_name), data)
                    step = conflict_progress_step(str(event_name), data)
                    if message or step:
                        yield (
                            "event: progress\n"
                            f"data: {json.dumps({'event': event_name, 'message': message, 'step': step, 'detail': data}, default=str)}\n\n"
                        )
                elif kind == "result":
                    yield f"event: result\ndata: {json.dumps(payload, default=str)}\n\n"
                    yield "event: done\ndata: {}\n\n"
                    break
                elif kind == "error":
                    yield f"event: error\ndata: {json.dumps({'message': payload})}\n\n"
                    yield "event: done\ndata: {}\n\n"
                    break
        finally:
            active = False
            cancel_event.set()
            worker_future.cancel()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/api/ui/conflicts/resolve")
async def resolve_conflict(body: dict, _: None = Depends(_require_local)):
    """
    Resolve a single conflict.
    Expects: {"agent_id": "...", "date": "...", "conflict_index": 0, "action": "keep_old"|"keep_new"|"keep_both"|"remove_both"|"manual", "manual_content": "..."}
    """
    agent_id = str(body.get("agent_id", ""))
    date = str(body.get("date", ""))
    conflict_index = body.get("conflict_index")
    action = str(body.get("action", ""))
    manual_content = body.get("manual_content")
    if manual_content is not None:
        manual_content = str(manual_content)
    manual_type = body.get("manual_type")
    if manual_type is not None:
        manual_type = str(manual_type)

    if not all([agent_id, date, action]) or conflict_index is None:
        raise HTTPException(
            status_code=400,
            detail="agent_id, date, conflict_index, and action are required",
        )
    _validate_summary_key(agent_id, date)

    try:
        client = _build_ui_direct_client()
        if client is None:
            raise HTTPException(status_code=400, detail="No API key configured")
        result = client.resolve_conflict(
            agent_id=agent_id,
            date=date,
            conflict_index=int(conflict_index),
            action=action,
            manual_content=manual_content,
            manual_type=manual_type,
        )
        return result
    except ValueError as e:
        raise HTTPException(status_code=400, detail=redact_sensitive_text(str(e)))
    except Exception as e:
        raise HTTPException(status_code=500, detail=redact_sensitive_text(str(e)))


@router.get("/api/ui/connections")
async def get_connections(_: None = Depends(_require_local)):
    """List all supported agents merged with the local connections registry.

    Returns the agent catalog from `agent_registry`, each enriched with what's
    been installed (per registry at `~/.memanto/connections.json`).
    """
    registry = _config_manager.load_connections()
    items: list[dict] = []
    for agent in list_agents():
        entry = registry.get(agent.name, {})
        raw_projects = entry.get("projects", []) if isinstance(entry, dict) else []
        projects = []
        for p in raw_projects:
            path_obj = Path(p)
            projects.append(
                {
                    "path": p,
                    "name": path_obj.name or p,
                    "exists": path_obj.exists() and path_obj.is_dir(),
                }
            )
        items.append(
            {
                "name": agent.name,
                "display_name": agent.display_name,
                "instruction_local_file": agent.instruction_local_file,
                "instruction_global_file": agent.instruction_global_file,
                "skill_local_template": (
                    f"{agent.skill_local_dir}/memanto"
                    if agent.skill_local_dir
                    else ".agents/skills/memanto"
                ),
                "skill_global_path": (
                    f"{agent.skill_global_dir}/memanto"
                    if agent.skill_global_dir
                    else "~/.agents/skills/memanto"
                ),
                "supports_hooks": agent.supports_hooks,
                "installed_global": bool(entry.get("installed_global"))
                if isinstance(entry, dict)
                else False,
                "projects": projects,
            }
        )
    return {"cwd": str(Path.cwd()), "connections": items}


@router.get("/api/ui/sessions")
async def get_sessions(days: int = 7, _: None = Depends(_require_local)):
    """MEMANTO sessions with the tools that took part, plus per-tool liveness.

    Complements `/api/ui/connections`, which reports where MEMANTO is
    *installed*. This reports what has actually been running.
    """
    from memanto.app.services.activity_service import get_activity_service

    days = max(1, min(int(days), ACTIVITY_MAX_DAYS))
    service = get_activity_service()
    tools = service.live_tools(days)
    return {
        "days": days,
        "sessions": service.list_sessions(days),
        "tools": tools,
        "live_count": sum(1 for t in tools if t["live"]),
    }


@router.get("/api/ui/sessions/{session_id}")
async def get_session_detail(
    session_id: str, days: int = 30, _: None = Depends(_require_local)
):
    """One MEMANTO session's summary plus its full event timeline."""
    from memanto.app.services.activity_service import get_activity_service

    days = max(1, min(int(days), ACTIVITY_MAX_DAYS))
    detail = get_activity_service().get_session(session_id, days)
    if detail["session"] is None:
        raise HTTPException(status_code=404, detail=f"Unknown session: {session_id}")
    return detail


@router.get("/api/ui/browse")
async def browse_path(
    path: str | None = None,
    _: None = Depends(_require_local),
):
    """List subdirectories of a given path (server-side folder picker).

    Defaults to the user's home directory when ``path`` is missing or invalid.
    Returns child directories only (alphabetical), plus a few quick-path
    shortcuts and the parent path so the UI can build a breadcrumb / up-nav.
    """
    home = Path.home()
    target = Path(path).expanduser() if path else home
    try:
        target = target.resolve()
    except (OSError, RuntimeError):
        target = home

    if not target.exists() or not target.is_dir():
        target = home

    children: list[dict] = []
    try:
        for entry in sorted(target.iterdir(), key=lambda p: p.name.lower()):
            try:
                if entry.is_dir():
                    children.append(
                        {"name": entry.name, "path": str(entry), "is_dir": True}
                    )
            except OSError:
                continue
    except PermissionError:
        children = []
    except OSError:
        children = []

    quick: list[dict] = []
    for label, p in [
        ("Home", home),
        ("Desktop", home / "Desktop"),
        ("Documents", home / "Documents"),
        ("CWD", Path.cwd()),
    ]:
        if p.exists() and p.is_dir():
            quick.append({"label": label, "path": str(p)})

    try:
        parent = str(target.parent) if target.parent != target else None
    except OSError:
        parent = None

    return {
        "path": str(target),
        "parent": parent,
        "exists": True,
        "is_dir": True,
        "children": children,
        "quick_paths": quick,
    }


@router.get("/api/ui/template-status")
async def get_template_status(_: None = Depends(_require_local)):
    """Check if agent instructions are outdated."""
    from memanto.cli.connect.templates import TEMPLATE_VERSION
    from memanto.cli.connect.updater import check_for_updates

    try:
        # Check both local and global installations
        status = check_for_updates(project_dir=".")
        return status
    except Exception as e:
        return {"outdated": False, "error": str(e), "latest_version": TEMPLATE_VERSION}


@router.get("/api/ui/template-status/dismissed")
async def get_template_status_dismissed(_: None = Depends(_require_local)):
    """Get the currently dismissed instruction version."""
    dismissed = _config_manager.get("cli.dismissed_template_version", "")
    return {"version": dismissed}


@router.post("/api/ui/template-status/dismiss")
async def dismiss_template_status(_: None = Depends(_require_local)):
    """Dismiss the instruction update warning for the current version."""
    from memanto.cli.connect.templates import TEMPLATE_VERSION

    _config_manager.set("cli.dismissed_template_version", TEMPLATE_VERSION)
    return {"status": "success", "dismissed_version": TEMPLATE_VERSION}


class AchievementsState(BaseModel):
    """UI achievement progress: milestone id -> earned-at ISO timestamp,
    metrics already observed once, and the best value seen per metric."""

    earned: dict[str, str] = {}
    seen: dict[str, bool] = {}
    best: dict[str, int] = {}


# Serializes reads and writes of achievements.json within this process, so a
# read never races the os.replace() of a concurrent write.
_achievements_lock = threading.Lock()


def _achievements_path() -> Path:
    from memanto.app.config import get_data_dir

    return get_data_dir() / "achievements.json"


@router.get("/api/ui/achievements")
async def get_achievements(_: None = Depends(_require_local)):
    """Return stored achievement progress. ``exists`` is False until the
    first save, so the UI can migrate progress kept in older browser storage."""
    path = _achievements_path()
    with _achievements_lock:
        if not path.exists():
            return {"exists": False, "state": AchievementsState().model_dump()}
        state = AchievementsState.model_validate_json(path.read_text(encoding="utf-8"))
    return {"exists": True, "state": state.model_dump()}


@router.put("/api/ui/achievements")
async def put_achievements(state: AchievementsState, _: None = Depends(_require_local)):
    """Replace stored achievement progress."""
    path = _achievements_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    with _achievements_lock:
        tmp.write_text(state.model_dump_json(indent=2), encoding="utf-8")
        os.replace(tmp, path)
    return {"status": "success"}


@router.post("/api/ui/template-status/update")
async def apply_template_update(_: None = Depends(_require_local)):
    """Update all active Memanto agent instructions in the workspace and globally."""
    from memanto.cli.connect.updater import update_all_agents

    try:
        messages = update_all_agents(
            project_dir=".", update_global=True, update_local=True
        )

        has_success = any("Successfully updated" in m for m in messages)
        if has_success:
            messages = [
                m for m in messages if "No active Memanto integrations found" not in m
            ]

        # Deduplicate while preserving order
        seen = set()
        deduped = []
        for m in messages:
            if m not in seen:
                seen.add(m)
                deduped.append(m)

        return {"status": "success", "messages": deduped}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/api/ui/connections/install")
async def connections_install(body: dict, _: None = Depends(_require_local)):
    """Install MEMANTO integration for one or more agents at a given location.

    Body: {"agents": ["claude-code", ...], "project_dir": "/abs/path", "is_global": false, "mcp_agent_id": "optional-id"}
    """
    agents = body.get("agents") or []
    if not isinstance(agents, list) or not agents:
        raise HTTPException(status_code=400, detail="`agents` must be a non-empty list")
    is_global = bool(body.get("is_global", False))
    project_dir = body.get("project_dir") or "."
    mcp_agent_id = body.get("mcp_agent_id")

    unknown = [a for a in agents if a not in AGENT_REGISTRY]
    if unknown:
        raise HTTPException(
            status_code=400, detail=f"Unknown agent(s): {', '.join(unknown)}"
        )

    if not is_global:
        if not project_dir:
            raise HTTPException(
                status_code=400, detail="`project_dir` is required when not global"
            )
        path_obj = Path(project_dir).expanduser()
        if not path_obj.exists() or not path_obj.is_dir():
            raise HTTPException(
                status_code=400,
                detail=f"project_dir does not exist or is not a directory: {project_dir}",
            )

        project_dir = str(path_obj.resolve())

        # Prevent treating the user's home directory as a local project
        if path_obj.resolve() == Path.home().resolve():
            raise HTTPException(
                status_code=400,
                detail="Cannot install as a local project in the home directory. Please use 'Install Globally' instead.",
            )

    results = [
        install_agent(name, project_dir, is_global, mcp_agent_id=mcp_agent_id)
        for name in agents
    ]
    return {"results": results}


@router.post("/api/ui/connections/uninstall")
async def connections_uninstall(body: dict, _: None = Depends(_require_local)):
    """Remove MEMANTO integration for a single agent at a given location.

    Body: {"agent": "claude-code", "project_dir": "/abs/path", "is_global": false}

    Stale entries (project_dir gone) are handled registry-only.
    """
    agent_name = body.get("agent")
    if not agent_name or agent_name not in AGENT_REGISTRY:
        raise HTTPException(status_code=400, detail=f"Unknown agent: {agent_name}")
    is_global = bool(body.get("is_global", False))
    project_dir = body.get("project_dir")

    if not is_global:
        if not project_dir:
            raise HTTPException(
                status_code=400, detail="`project_dir` is required when not global"
            )
        path_obj = Path(project_dir).expanduser()
        if not path_obj.exists():
            # Stale registry entry — clean it up without touching disk.
            _config_manager.remove_connection(
                agent_name, str(path_obj), is_global=False
            )
            return {
                "result": {
                    "agent": agent_name,
                    "steps": ["Untracked stale entry (folder no longer exists)"],
                    "errors": [],
                }
            }
        project_dir = str(path_obj.resolve())

    result = remove_agent(agent_name, project_dir or ".", is_global)
    return {"result": result}


@router.post("/api/ui/shutdown")
async def shutdown_server(
    background_tasks: BackgroundTasks,
    _: None = Depends(_require_local),
):
    """
    Gracefully shutdown the MEMANTO server.
    Called by the UI when the browser tab is closed.
    """
    if not settings.MEMANTO_UI_MODE:
        return {"status": "ignored", "reason": "Not in UI mode"}

    def kill_server():
        time.sleep(0.5)  # Allow the response to send before killing
        try:
            os.kill(os.getpid(), signal.SIGINT)
        except Exception:
            os._exit(0)

    background_tasks.add_task(kill_server)
    return {"status": "shutting down"}


_MIGRATE_PROVIDERS = (
    "mem0",
    "letta",
    "supermemory",
    "zep",
    "hindsight",
    "okf",
    "langfuse",
)

# Providers with no cost/latency baseline to benchmark Memanto against: OKF is
# a portable local format, Langfuse is an observability backend, not a memory
# store being migrated off, and Zep/Hindsight have no compare module yet. The
# UI hides the savings tiles when the savings object comes back empty.
_NO_SAVINGS_PROVIDERS = ("okf", "langfuse", "zep", "hindsight")


def _migrate_compact_metrics(provider: str, metrics: dict) -> dict:
    """Strip the savings-metrics dict down to the few numbers the UI shows.

    Provider compare modules ship rich dicts with cost, latency, storage
    breakdowns. The UI only needs the headline numbers — pull them out
    uniformly so the JS doesn't need provider-specific code paths.
    """
    volume = metrics.get("volume", {}) or {}
    ingestion = metrics.get("ingestion_tax", {}) or {}
    storage = metrics.get("storage", {}) or {}
    latency = metrics.get("latency", {}) or {}

    cost_key = next(
        (
            k
            for k in (
                f"{provider}_extraction_cost_usd",
                "mem0_extraction_cost_usd",
                "letta_extraction_cost_usd",
                "supermemory_extraction_cost_usd",
            )
            if k in ingestion
        ),
        None,
    )
    read_ms_key = next(
        (
            k
            for k in (
                f"{provider}_read_ms",
                "mem0_read_ms",
                "letta_read_ms",
                "supermemory_read_ms",
            )
            if k in latency
        ),
        None,
    )

    return {
        "tokens_saved": ingestion.get("tokens_saved", 0),
        "extraction_cost_usd": ingestion.get(cost_key) if cost_key else 0.0,
        "storage_saved_human": storage.get("saved_human", "—"),
        "storage_compression_ratio": storage.get("compression_ratio", 0),
        "read_ms_source": latency.get(read_ms_key) if read_ms_key else 0,
        "read_ms_memanto": latency.get("memanto_read_ms", 0),
        "latency_speedup_x": latency.get("speedup_x", 0),
        "estimated_content_tokens": volume.get("estimated_content_tokens", 0),
    }


def _langfuse_project_key(options: dict) -> str:
    """Identify which Langfuse project this request is about."""
    from memanto.cli.migrate.langfuse_config import project_key

    return project_key(
        project_id=options.get("project_id"), api_key=options.get("api_key")
    )


def _migrate_langfuse_ledger(
    options: dict, agent_id: str = "preview"
) -> tuple[Path, str, dict]:
    """The Langfuse sync ledger, its path, and this request's scope.

    Langfuse is a repeatable sync rather than a one-shot import, so the tile
    must reconcile against the same ledger the CLI uses — otherwise every
    click would rewrite every signature. The ledger is scoped by project and
    destination agent so two projects, or two agents, never shadow each other.
    """
    from memanto.cli.migrate.langfuse_state import load_state, scope_key, state_path

    path = state_path(_config_manager.get_migrate_dir("langfuse"))
    scope = scope_key(_langfuse_project_key(options), agent_id)
    return path, scope, load_state(path, scope)


def _migrate_langfuse_config(options: dict) -> Any:
    """Build the tile's ``CaptureConfig`` from stored settings plus this request.

    Stored per-project settings are the baseline so the tile matches whatever
    the CLI was configured with; fields present on the request override them.
    Applied to file replays as well as live pulls, so the capture checkboxes
    mean the same thing either way.
    """
    from memanto.cli.migrate.langfuse_config import (
        ProjectConfig,
        ScoreRuleError,
        config_path,
        load_project,
        parse_score_rule,
    )
    from memanto.cli.migrate.langfuse_rules import CaptureConfig, parse_capture_modes

    base_dir = _config_manager.get_migrate_dir("langfuse")
    stored = load_project(config_path(base_dir), _langfuse_project_key(options))

    def rules(key: str, fallback: list) -> list:
        raw = options.get(key)
        if not raw:
            return fallback
        try:
            return [parse_score_rule(str(item)) for item in raw]
        except ScoreRuleError as exc:
            raise HTTPException(status_code=400, detail=redact_sensitive_text(str(exc)))

    def number(key: str, fallback: float | None) -> float | None:
        if options.get(key) in (None, ""):
            return fallback
        try:
            return float(options[key])
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail=f"'{key}' must be a number.")

    try:
        merged = ProjectConfig(
            capture=(
                parse_capture_modes(options["capture"])
                if options.get("capture")
                else stored.capture
            ),
            score_fail_rules=rules("score_fail_rules", stored.score_fail_rules),
            score_pass_rules=rules("score_pass_rules", stored.score_pass_rules),
            latency_ms=number("latency_ms", stored.latency_ms),
            latency_percentile=number("latency_percentile", stored.latency_percentile),
            cost_usd=number("cost_usd", stored.cost_usd),
            cost_percentile=number("cost_percentile", stored.cost_percentile),
            group_by=options.get("group_by") or stored.group_by,
        )
        return CaptureConfig.from_project(merged)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=redact_sensitive_text(str(exc)))


def _migrate_langfuse_export(api_key: str, options: dict) -> tuple[str, dict]:
    """Pull a live Langfuse export using the tile's capture settings."""
    from memanto.cli.analyze.langfuse_export import (
        normalize_host,
        run_langfuse_export,
    )
    from memanto.cli.migrate.langfuse_state import last_synced_at

    config = _migrate_langfuse_config(options)
    discover = bool(options.get("discover"))

    since_days = options.get("since_days")
    since: datetime | None
    if since_days:
        since = datetime.now(timezone.utc) - timedelta(days=int(since_days))
    elif discover:
        since = None
    else:
        _path, _scope, state = _migrate_langfuse_ledger(
            options, str(options.get("agent_id") or "preview")
        )
        since = last_synced_at(state)

    stamp = time.strftime("%Y%m%d_%H%M%S")
    dest = _config_manager.get_migrate_dir("langfuse") / stamp
    dest.mkdir(parents=True, exist_ok=True)
    try:
        export_path, export = run_langfuse_export(
            api_key.strip(),
            dest,
            host=normalize_host(
                options.get("host") or _config_manager.get_langfuse_host()
            ),
            since=since,
            capture=set(config.modes),
            config=config,
            discover=discover,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=redact_sensitive_text(str(exc)))
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=redact_sensitive_text(f"Langfuse export failed: {exc}"),
        )
    return str(export_path), export


def _migrate_savings(provider: str, export: dict) -> dict:
    """Compact savings metrics, or ``{}`` for providers with no baseline."""
    if provider in _NO_SAVINGS_PROVIDERS:
        return {}
    return _migrate_compact_metrics(provider, _migrate_get_metrics_fn(provider)(export))


def _safe_migrate_source_path(file_path: str, provider: str) -> Path:
    """Resolve a caller-supplied migration ``file`` inside the migrate dir.

    Migration endpoints accepted an arbitrary server-side ``file`` path, which
    let a caller read any ``.md``/JSON document the server process can open —
    the parsed content is reflected straight back in the dry-run/discover
    response. Confining the source to the provider's own migrate directory
    (where legitimate exports are written) removes the read primitive while
    keeping the documented workflow intact.
    """
    base_dir = _config_manager.get_migrate_dir(provider).resolve()
    candidate = Path(file_path).expanduser()
    if not candidate.is_absolute():
        candidate = base_dir / candidate
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError):
        raise HTTPException(status_code=400, detail="Invalid `file` path")

    try:
        resolved.relative_to(base_dir)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=(
                "`file` must live inside the migrate directory for this "
                "provider. Absolute paths outside it are not allowed."
            ),
        )
    return resolved


def _migrate_load_or_export(
    provider: str,
    file_path: str | None,
    api_key: str | None,
    options: dict | None = None,
) -> tuple[str, dict]:
    """Either load a JSON export from disk or pull one live with the API key.

    Returns ``(source_label, export_dict)``. ``source_label`` is what the UI
    shows under "Source" — either the file path or "live export".

    OKF is filesystem-only (a directory of markdown files, not a hosted
    provider), so it has no ``api_key`` branch — ``file`` is required and
    points at a bundle directory or a single ``.md`` file.
    """
    from memanto.cli.analyze.hindsight_export import run_hindsight_export
    from memanto.cli.analyze.letta_export import run_letta_export
    from memanto.cli.analyze.mem0_export import run_mem0_export
    from memanto.cli.analyze.supermemory_export import run_supermemory_export
    from memanto.cli.analyze.zep_export import run_zep_export
    from memanto.cli.migrate.okf_loader import load_okf_bundle
    from memanto.cli.migrate.runner import load_export

    if provider == "okf":
        if not file_path:
            raise HTTPException(
                status_code=400,
                detail="`file` (path to an OKF bundle directory or .md file inside the migrate directory) is required for OKF.",
            )
        path = _safe_migrate_source_path(file_path, provider)
        if not path.exists():
            raise HTTPException(
                status_code=400, detail=f"OKF bundle not found: {file_path}"
            )
        return str(path), load_okf_bundle(path)

    if file_path:
        path = _safe_migrate_source_path(file_path, provider)
        if not path.exists() or not path.is_file():
            raise HTTPException(
                status_code=400, detail=f"Export file not found: {file_path}"
            )
        try:
            return str(path), load_export(path)
        except (json.JSONDecodeError, OSError, ValueError) as exc:
            raise HTTPException(
                status_code=400,
                detail=redact_sensitive_text(
                    f"Export file is not valid JSON: {file_path} ({exc})"
                ),
            )

    if not api_key or not api_key.strip():
        raise HTTPException(
            status_code=400,
            detail="Either `file` (server-side path) or `api_key` is required.",
        )

    # Langfuse takes capture modes and thresholds the other exporters don't.
    if provider == "langfuse":
        return _migrate_langfuse_export(api_key, options or {})

    exporters: dict[str, Any] = {
        "mem0": run_mem0_export,
        "letta": run_letta_export,
        "supermemory": run_supermemory_export,
        "zep": run_zep_export,
        "hindsight": run_hindsight_export,
    }
    exporter = exporters[provider]
    # Hindsight is often self-hosted; ``host`` points at that server.
    exporter_kwargs: dict[str, Any] = {}
    if provider == "hindsight":
        exporter_kwargs["base_url"] = (options or {}).get(
            "host"
        ) or _config_manager.get_hindsight_base_url()
    stamp = time.strftime("%Y%m%d_%H%M%S")
    dest = _config_manager.get_migrate_dir(provider) / stamp
    dest.mkdir(parents=True, exist_ok=True)
    try:
        export_path, export = exporter(api_key.strip(), dest, **exporter_kwargs)
    except Exception as e:
        raise HTTPException(
            status_code=502,
            detail=redact_sensitive_text(f"{provider} export failed: {e}"),
        )
    return str(export_path), export


def _migrate_get_metrics_fn(provider: str):
    if provider == "mem0":
        from memanto.cli.analyze.mem0_compare import compute_metrics

        return compute_metrics
    if provider == "letta":
        from memanto.cli.analyze.letta_compare import compute_metrics

        return compute_metrics
    from memanto.cli.analyze.supermemory_compare import compute_metrics

    return compute_metrics


@router.post("/api/ui/migrate/dry-run")
async def migrate_dry_run(body: dict, _: None = Depends(_require_local)):
    """Preview a migration without writing.

    Body: ``{provider, file?, api_key?}``. Returns the mapped row count,
    type breakdown, compact savings metrics, and a small sample of the
    mapped payloads so the UI can preview what would be imported.
    """
    from memanto.cli.migrate.runner import map_export, source_count

    provider = (body.get("provider") or "").strip().lower()
    if provider not in _MIGRATE_PROVIDERS:
        raise HTTPException(
            status_code=400,
            detail=f"provider must be one of: {', '.join(_MIGRATE_PROVIDERS)}",
        )

    # Validated before the (possibly slow) export so a bad mode fails fast.
    langfuse_config = _migrate_langfuse_config(body) if provider == "langfuse" else None

    source_label, export = _migrate_load_or_export(
        provider, body.get("file"), body.get("api_key"), body
    )

    if langfuse_config is not None:
        from memanto.cli.migrate.langfuse_rules import build_rows

        rows = build_rows(export, langfuse_config)
    else:
        rows = map_export(provider, export)
    src_count = source_count(provider, export)

    type_counts: dict[str, int] = {}
    for row in rows:
        key = row.get("type") or "auto"
        type_counts[key] = type_counts.get(key, 0) + 1

    savings = _migrate_savings(provider, export)

    # Langfuse reconciles against a ledger, so the preview must answer "what
    # would change", not "what would be written" — a re-sync is mostly no-ops.
    plan_counts: dict[str, int] = {}
    warnings: list[str] = []
    if provider == "langfuse":
        from memanto.cli.migrate.langfuse_state import reconcile
        from memanto.cli.migrate.runner import langfuse_warnings

        _path, _scope, state = _migrate_langfuse_ledger(
            body, str(body.get("agent_id") or "preview")
        )
        plan = reconcile(rows, state)
        plan_counts = {
            "new": len(plan.new_rows),
            "changed": len(plan.updates),
            "unchanged": plan.unchanged,
        }
        matched = sum(int(row.get("occurrences") or 0) for row in rows)
        warnings = langfuse_warnings(export, rows, matched, langfuse_config)

    sample = []
    for row in rows[:5]:
        created = row.get("created_at")
        sample.append(
            {
                "title": row.get("title"),
                "type": row.get("type") or "auto",
                "tags": row.get("tags") or [],
                "source_ref": row.get("source_ref"),
                "created_at": created.isoformat() if created else None,
            }
        )

    return {
        "provider": provider,
        "source_label": source_label,
        "source_count": src_count,
        "mapped_count": len(rows),
        "skipped": max(0, src_count - len(rows)),
        "type_counts": type_counts,
        "sample": sample,
        "savings": savings,
        "batch_count": (len(rows) + 99) // 100,
        "plan": plan_counts,
        "warnings": warnings,
    }


@router.post("/api/ui/migrate/langfuse/discover")
async def migrate_langfuse_discover(body: dict, _: None = Depends(_require_local)):
    """Report what is actually in a Langfuse project, so the user can configure it.

    Score names, value ranges, and per-operation latency/cost are all
    project-specific, so the tile shows the user their own data rather than
    asking them to guess at thresholds. Writes nothing.
    """
    from memanto.cli.migrate.langfuse_discover import discover

    source_label, export = _migrate_load_or_export(
        "langfuse", body.get("file"), body.get("api_key"), {**body, "discover": True}
    )
    report = discover(export)
    report["source_label"] = source_label
    return report


@router.post("/api/ui/migrate/langfuse/config")
async def migrate_langfuse_config(body: dict, _: None = Depends(_require_local)):
    """Read or persist per-project Langfuse capture settings.

    ``{"action": "save", ...}`` stores the supplied settings for the project
    the credential belongs to; anything else just reads them back.
    """
    from memanto.cli.migrate.langfuse_config import (
        ProjectConfig,
        config_path,
        load_project,
        save_project,
    )

    base_dir = _config_manager.get_migrate_dir("langfuse")
    path = config_path(base_dir)
    key = _langfuse_project_key(body)

    if str(body.get("action") or "").lower() == "save":
        config = _migrate_langfuse_config(body)
        save_project(
            path,
            key,
            ProjectConfig(
                capture=config.modes,
                score_fail_rules=list(config.score_fail_rules),
                score_pass_rules=list(config.score_pass_rules),
                latency_ms=config.latency_ms,
                latency_percentile=config.latency_percentile,
                cost_usd=config.cost_usd,
                cost_percentile=config.cost_percentile,
                group_by=config.group_by,
            ),
        )

    stored = load_project(path, key)
    return {
        "project_key": key,
        "config": stored.as_dict(),
        "unconfigured": stored.unconfigured_modes(),
        "path": str(path),
    }


@router.post("/api/ui/migrate/import")
async def migrate_import(body: dict, _: None = Depends(_require_local)):
    """Run an end-to-end migration.

    Body: ``{provider, file?, api_key?, agent_id?}``. Loads-or-exports,
    maps, chunks at 100/req, and writes via ``DirectClient.batch_remember``.
    Returns numeric summary only — no LLM narrative.
    """
    from memanto.cli.migrate.runner import run_langfuse_sync, run_migration

    provider = (body.get("provider") or "").strip().lower()
    if provider not in _MIGRATE_PROVIDERS:
        raise HTTPException(
            status_code=400,
            detail=f"provider must be one of: {', '.join(_MIGRATE_PROVIDERS)}",
        )

    agent_id = body.get("agent_id") or _config_manager.get_active_session()[0]
    if not agent_id:
        raise HTTPException(
            status_code=400,
            detail="No --agent supplied and no active agent. Activate an agent first.",
        )

    client = _build_ui_direct_client()
    if client is None:
        raise HTTPException(status_code=400, detail="No Memanto API key configured.")

    langfuse_config = _migrate_langfuse_config(body) if provider == "langfuse" else None

    source_label, export = _migrate_load_or_export(
        provider, body.get("file"), body.get("api_key"), body
    )

    started = time.perf_counter()
    # Either a LangfuseSyncSummary or a MigrationSummary — both expose as_dict().
    summary: Any
    try:
        if provider == "langfuse":
            # Ledger-reconciled: re-clicking the tile updates recurring
            # signatures in place instead of duplicating them.
            from memanto.cli.migrate.langfuse_state import save_state

            ledger_path, scope, state = _migrate_langfuse_ledger(body, str(agent_id))
            summary, _rows, _plan = run_langfuse_sync(
                export=export,
                client=client,
                agent_id=str(agent_id),
                state=state,
                dry_run=False,
                config=langfuse_config,
                on_progress=None,
            )
            # Hold the cursor back on failure so the next sync's window still
            # covers the observations that were not stored.
            save_state(ledger_path, state, scope, advance_cursor=summary.failed == 0)
        else:
            summary, _rows = run_migration(
                provider=provider,
                export=export,
                client=client,
                agent_id=str(agent_id),
                dry_run=False,
                on_progress=None,
            )
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=redact_sensitive_text(f"Import failed: {e}"),
        )
    elapsed_ms = round((time.perf_counter() - started) * 1000)

    savings = _migrate_savings(provider, export)

    return {
        "provider": provider,
        "agent_id": agent_id,
        "source_label": source_label,
        "summary": summary.as_dict(),
        "elapsed_ms": elapsed_ms,
        "savings": savings,
    }


# Move this computer's memories to Memanto Cloud (same engine as
# 'memanto migrate to-cloud', so progress is shared and resumable). Works
# before and after switching to Memanto Cloud: the source is the local backend
# in use, or the one used before signing in.

# Reads switch the process-wide storage backend for their duration, so only
# one cloud-move request runs at a time.
_cloud_move_lock = threading.Lock()
# Browser sign-in started from the UI and not yet finished (one at a time).
_pending_sign_in: Any = None


def _cloud_move_source() -> Backend:
    from memanto.cli.migrate import cloud_move

    source = cloud_move.default_source(_config_manager)
    if source is None:
        raise HTTPException(
            status_code=400,
            detail="No Memanto local setup on this computer to move memories from.",
        )
    return Backend(source)


def _cloud_move_local_client(source: Backend):
    from memanto.app.utils.errors import AuthenticationError
    from memanto.cli.client.factory import build_client

    try:
        return build_client(_config_manager, backend=source)
    except AuthenticationError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/api/ui/cloud-move")
def cloud_move_overview(_: None = Depends(_require_local)):
    """What a move to Memanto Cloud would take from this computer.

    Returns the local backend to move from, whether Memanto Cloud is signed
    in and active, and per agent: active and expired memory counts and how
    many were already moved.
    """
    from memanto.app.clients.backend import BACKEND_LABELS
    from memanto.cli.config.manager import MEMANTO_CONSOLE_URL
    from memanto.cli.migrate import cloud_move

    source = _cloud_move_source()
    state = cloud_move.load_state(cloud_move.state_path(_config_manager.config_dir))
    progress = (
        state.get("agents", {}) if state.get("source_backend") == source.value else {}
    )
    agents = []
    with _cloud_move_lock, cloud_move.reading_from(source.value):
        local = _cloud_move_local_client(source)
        try:
            for entry in local.list_agents().get("agents", []):
                agent_id = entry["agent_id"]
                memories = cloud_move.read_local_memories(local, agent_id)
                expired = sum(1 for m in memories if m.get("status") == "expired")
                moved = progress.get(agent_id, {})
                agents.append(
                    {
                        "agent_id": agent_id,
                        "active": len(memories) - expired,
                        "expired": expired,
                        "moved": len(moved.get("moved_ids", [])),
                        "cloud_agent_id": moved.get("cloud_agent_id"),
                    }
                )
        except Exception as e:
            raise HTTPException(
                status_code=502,
                detail=redact_sensitive_text(f"Could not read local memories: {e}"),
            )
    return {
        "backend": source.value,
        "backend_label": BACKEND_LABELS[source],
        "on_cloud": _config_manager.get_backend() == Backend.MEMANTO_CLOUD,
        "signed_in": bool(_config_manager.get_memanto_api_key()),
        "console_url": MEMANTO_CONSOLE_URL,
        "agents": agents,
    }


@router.post("/api/ui/cloud-move/sign-in")
def cloud_move_sign_in_start(_: None = Depends(_require_local)):
    """Start browser sign-in to Memanto Cloud, as 'memanto login' does.

    Returns the console approval link and code; the page opens the link and
    polls ``/api/ui/cloud-move/sign-in/poll``. New accounts can sign up on
    the same page. Only when not signed in yet, so a page on loopback cannot
    swap the account an existing sign-in points at. Does not switch backend.
    """
    global _pending_sign_in
    from memanto.cli.client.device_auth import DeviceLogin, DeviceLoginError

    if _config_manager.get_memanto_api_key():
        raise HTTPException(
            status_code=409,
            detail="Already signed in to Memanto Cloud. To change account run: "
            "memanto logout, then memanto login",
        )
    login = DeviceLogin(_config_manager.get_memanto_api_url())
    try:
        code = login.start()
    except DeviceLoginError as e:
        login.close()
        raise HTTPException(status_code=502, detail=str(e))
    if _pending_sign_in is not None:
        _pending_sign_in.close()
    _pending_sign_in = login
    return {
        "verification_uri_complete": code["verification_uri_complete"],
        "user_code": code["user_code"],
        "interval": login.interval,
    }


@router.post("/api/ui/cloud-move/sign-in/poll")
def cloud_move_sign_in_poll(_: None = Depends(_require_local)):
    """Check the browser sign-in once: ``pending`` or ``signed_in`` (key saved)."""
    global _pending_sign_in
    from memanto.cli.client.device_auth import DeviceLoginError

    login = _pending_sign_in
    if login is None:
        raise HTTPException(status_code=400, detail="No sign-in in progress.")
    try:
        result = login.poll()
    except DeviceLoginError as e:
        login.close()
        _pending_sign_in = None
        raise HTTPException(status_code=400, detail=str(e))
    if result is None:
        return {"status": "pending", "interval": login.interval}
    login.close()
    _pending_sign_in = None
    _config_manager.set_memanto_api_key(result["api_key"])
    return {"status": "signed_in", "email": result.get("user_email")}


# The running (or last) move, read by the progress endpoint. A move can take
# minutes for large agents, so it runs on a thread and the page polls.
_cloud_move_job: dict[str, Any] = {"running": False}


def _run_cloud_move_job(source: Backend, include_expired: bool) -> None:
    from dataclasses import asdict

    from memanto.app.utils.errors import AuthenticationError
    from memanto.cli.client.factory import build_client
    from memanto.cli.migrate import cloud_move

    job = _cloud_move_job

    def on_progress(agent_id: str, done: int, total: int) -> None:
        job["current"] = agent_id
        job["agents"][agent_id] = {"done": done, "total": total}

    try:
        with _cloud_move_lock, cloud_move.reading_from(source.value):
            local = _cloud_move_local_client(source)
            hosted = build_client(_config_manager, backend=Backend.MEMANTO_CLOUD)
            report = cloud_move.move_to_cloud(
                local,
                hosted,
                cloud_move.state_path(_config_manager.config_dir),
                source.value,
                on_progress=on_progress,
                include_expired=include_expired,
            )
        job["report"] = asdict(report)
    except HTTPException as e:
        job["error"] = str(e.detail)
    except AuthenticationError as e:
        job["error"] = str(e)
    except Exception as e:
        job["error"] = redact_sensitive_text(
            f"Move stopped: {e}. Moving again continues where it stopped."
        )
    finally:
        job["running"] = False


@router.post("/api/ui/cloud-move")
def cloud_move_run(body: dict, _: None = Depends(_require_local)):
    """Start moving every agent's memories to Memanto Cloud; resumable, local data kept.

    Body: ``{include_expired?: bool}`` (default: active memories only). Returns
    at once; poll ``GET /api/ui/cloud-move/progress`` for progress and the result.
    """
    global _cloud_move_job

    source = _cloud_move_source()
    if not _config_manager.get_memanto_api_key():
        raise HTTPException(status_code=401, detail="Sign in to Memanto Cloud first.")
    if _cloud_move_job.get("running"):
        raise HTTPException(status_code=409, detail="A move is already running.")
    _cloud_move_job = {
        "running": True,
        "current": None,
        "agents": {},
        "report": None,
        "error": None,
    }
    threading.Thread(
        target=_run_cloud_move_job,
        args=(source, body.get("include_expired") is True),
        daemon=True,
    ).start()
    return {"started": True}


@router.get("/api/ui/cloud-move/progress")
def cloud_move_progress(_: None = Depends(_require_local)):
    """The current or last move: ``running``, per-agent ``{done, total}``,
    the agent being moved, and ``report`` or ``error`` once it finished."""
    job = _cloud_move_job
    return {
        "running": bool(job.get("running")),
        "current": job.get("current"),
        "agents": dict(job.get("agents") or {}),
        "report": job.get("report"),
        "error": job.get("error"),
    }


def get_ui_router():
    """Return the router for inclusion in the main app."""
    return router


def mount_ui_static(app):
    """Mount the static files directory for serving the UI SPA."""
    if STATIC_DIR.exists():
        # Serve index.html for /ui and every /ui/<page>; the SPA picks the page
        # from the URL. Single-segment only, so /ui/static/* still reaches the
        # mount below. No-store so the browser always picks up the latest UI
        # without a hard refresh after upgrades.
        @app.get("/ui", response_class=HTMLResponse, include_in_schema=False)
        @app.get("/ui/{page}", response_class=HTMLResponse, include_in_schema=False)
        async def serve_ui():
            index_path = STATIC_DIR / "index.html"
            if index_path.exists():
                return FileResponse(
                    index_path,
                    headers={
                        "Cache-Control": "no-store, no-cache, must-revalidate",
                        "Pragma": "no-cache",
                    },
                )
            raise HTTPException(status_code=404, detail="UI not found")

        # Mount static assets (CSS, JS, images) under /ui/static
        app.mount(
            "/ui/static", StaticFiles(directory=str(STATIC_DIR)), name="ui_static"
        )
