from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from hear.auth import AuthSettings, EnvReader, verify_token
from hear.config import ConfigManager
from hear.db import (
    EventRecord,
    HearDB,
    ProfileAlreadyExistsError,
    ProfileNotFoundError,
    ProfileRecord,
)
from hear.debug import RuntimeDebugProvider
from hear.gemini import GeminiClient
from hear.geo import GeoSearchUnavailableError, GeoService
from hear.logging_utils import (
    EventLogger,
    bind_event_context,
    configure_logging,
    get_logger,
    set_event_session_id,
)
from hear.models.api import (
    ChatRequest,
    ChatResponse,
    ClientEventsRequest,
    ClientEventsResponse,
    ConfigResponse,
    CreateProfileRequest,
    GeoSearchResponse,
    NarrateRequest,
    NarrateResponse,
    PingRequest,
    PingResponse,
    ProfilesResponse,
    ProfileSummary,
    ResetSessionResponse,
    StateResponse,
    UpdateConfigResponse,
)
from hear.models.config import AppConfig
from hear.models.events import BackendEventType, EventLevel, EventSource
from hear.models.session import CurrentLocation, TriggerCause
from hear.paths import AppPaths
from hear.session import (
    PhaseCallback,
    SessionBusyError,
    SessionManager,
    WalkSession,
    make_owner_id,
    sanitize_device_id,
    sanitize_profile_id,
)
from hear.weather import WeatherService

logger = get_logger(__name__)


@dataclass(frozen=True)
class RequestIdentity:
    device_id: str
    profile_id: str | None
    requested_profile_id: str | None
    owner_id: str


@dataclass
class AppContainer:
    """Explicit runtime dependencies for a single Hear FastAPI application instance."""

    paths: AppPaths
    env: EnvReader
    auth: AuthSettings
    db: HearDB
    events: EventLogger
    config_manager: ConfigManager
    geo: GeoService
    weather: WeatherService
    gemini: GeminiClient
    session_manager: SessionManager
    debug: RuntimeDebugProvider


def build_container(
    *,
    paths: AppPaths | None = None,
    data_dir: Path | str | None = None,
    config_path: Path | str | None = None,
    env: EnvReader | None = None,
    auth_token: str | None = None,
    allow_unauthenticated: bool | None = None,
    gemini_api_key: str | None = None,
    geo: GeoService | None = None,
    weather: WeatherService | None = None,
    gemini: GeminiClient | None = None,
) -> AppContainer:
    if paths is not None:
        resolved_paths = paths
        resolved_env = env if env is not None else EnvReader(dotenv_path=resolved_paths.dotenv_path)
    else:
        resolved_env = (
            env if env is not None else EnvReader(dotenv_path=Path.cwd().resolve() / ".env")
        )
        resolved_paths = AppPaths.from_env(
            data_dir=data_dir,
            config_path=config_path,
            env=resolved_env,
        )
    resolved_paths.ensure_dirs()
    auth = AuthSettings(
        resolved_env,
        auth_token=auth_token,
        allow_unauthenticated=allow_unauthenticated,
    )
    store = HearDB(resolved_paths.db_path)
    events = EventLogger(store=store)
    cfg_mgr = ConfigManager(resolved_paths.config_path, store=store)
    geo_svc = geo or GeoService(event_logger=events)
    weather_svc = weather or WeatherService()
    gemini_client = gemini or GeminiClient(
        audio_dir=resolved_paths.audio_dir,
        api_key=gemini_api_key,
        env=resolved_env,
        event_logger=events,
    )
    sessions = SessionManager(
        store=store,
        audio_dir=resolved_paths.audio_dir,
        gemini=gemini_client,
        event_logger=events,
    )
    debug = RuntimeDebugProvider(resolved_paths, resolved_env)
    return AppContainer(
        paths=resolved_paths,
        env=resolved_env,
        auth=auth,
        db=store,
        events=events,
        config_manager=cfg_mgr,
        geo=geo_svc,
        weather=weather_svc,
        gemini=gemini_client,
        session_manager=sessions,
        debug=debug,
    )


def _extract_device_id(conn: HTTPConnection) -> str:
    raw_id = conn.headers.get("x-hear-client-id")
    if not raw_id:
        cookie_id = conn.cookies.get("hear_client_id")
        raw_id = unquote(cookie_id) if cookie_id else None
    return sanitize_device_id(raw_id)


def _extract_requested_profile_id(conn: HTTPConnection) -> str | None:
    raw_profile = conn.headers.get("x-hear-profile")
    if not raw_profile:
        cookie_profile = conn.cookies.get("hear_profile")
        raw_profile = unquote(cookie_profile) if cookie_profile else None
    return sanitize_profile_id(raw_profile)


def _resolve_identity(conn: HTTPConnection, db: HearDB) -> RequestIdentity:
    device_id = _extract_device_id(conn)
    requested = _extract_requested_profile_id(conn)
    active_profile = requested if (requested is not None and db.profile_exists(requested)) else None
    owner_id = make_owner_id(profile_id=active_profile, device_id=device_id)
    return RequestIdentity(
        device_id=device_id,
        profile_id=active_profile,
        requested_profile_id=requested,
        owner_id=owner_id,
    )


def _to_profile_summary(rec: ProfileRecord) -> ProfileSummary:
    return ProfileSummary(
        profile_id=rec.profile_id,
        has_custom_config=rec.has_custom_config,
        created_at=rec.created_at,
        updated_at=rec.updated_at,
    )


def _require_editable_profile(identity: RequestIdentity, *, anonymous_detail: str) -> str:
    if identity.profile_id is None:
        if identity.requested_profile_id is not None:
            raise HTTPException(
                status_code=404,
                detail=f"Profile '{identity.requested_profile_id}' not found.",
            )
        raise HTTPException(status_code=403, detail=anonymous_detail)
    return identity.profile_id


async def _acquire_generation_turn_handle(session: WalkSession) -> Callable[[], None]:
    try:
        return await session.acquire_generation_turn()
    except SessionBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _wants_event_stream(conn: HTTPConnection) -> bool:
    return "text/event-stream" in conn.headers.get("accept", "").lower()


def _format_sse(payload: dict[str, Any]) -> bytes:
    return f"data: {json.dumps(payload, separators=(',', ':'))}\n\n".encode()


class _GZipNonSseMiddleware:
    """Apply GZip compression except for Server-Sent Events streams."""

    def __init__(self, app: ASGIApp, *, minimum_size: int = 500) -> None:
        self.app = app
        self.gzip = GZipMiddleware(app, minimum_size=minimum_size)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and _wants_event_stream(HTTPConnection(scope)):
            await self.app(scope, receive, send)
            return
        await self.gzip(scope, receive, send)


class _AuthMiddleware:
    """Pure ASGI auth middleware so request ContextVars stay in the same task."""

    def __init__(self, app: ASGIApp, auth: AuthSettings) -> None:
        self.app = app
        self.auth = auth

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        conn = HTTPConnection(scope)
        if not conn.url.path.startswith("/api/"):
            await self.app(scope, receive, send)
            return

        expected = self.auth.expected_token()
        if not expected:
            if self.auth.is_unauthenticated_allowed():
                await self.app(scope, receive, send)
                return
            resp = JSONResponse(
                {
                    "detail": (
                        "Server authentication is not configured. "
                        "Set HEAR_AUTH_TOKEN (or HEAR_ALLOW_UNAUTHENTICATED=1 for local dev)."
                    )
                },
                status_code=503,
            )
            await resp(scope, receive, send)
            return

        provided = conn.headers.get("x-hear-token")
        if not provided:
            cookie_token = conn.cookies.get("hear_token")
            provided = unquote(cookie_token) if cookie_token else ""
        if not verify_token(provided, expected):
            resp = JSONResponse({"detail": "Unauthorized"}, status_code=401)
            await resp(scope, receive, send)
            return

        await self.app(scope, receive, send)


class _RequestLoggingMiddleware:
    """Pure ASGI request logger that shares ContextVar state with downstream handlers."""

    def __init__(self, app: ASGIApp, events: EventLogger, db: HearDB) -> None:
        self.app = app
        self.events = events
        self.db = db

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        t0 = time.monotonic()
        conn = HTTPConnection(scope)
        path = conn.url.path
        method = str(scope.get("method", ""))
        is_api = path.startswith("/api/")
        identity = await asyncio.to_thread(_resolve_identity, conn, self.db) if is_api else None
        if identity is not None:
            scope.setdefault("state", {})["identity"] = identity
        status_code: int | None = None

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
            await send(message)

        with bind_event_context(
            owner_id=identity.owner_id if identity else None,
            profile_id=identity.profile_id if identity else None,
            device_id=identity.device_id if identity else None,
        ):
            try:
                await self.app(scope, receive, send_wrapper)
            except Exception as exc:
                latency_ms = int((time.monotonic() - t0) * 1000)
                await self.events.log_async(
                    BackendEventType.HTTP_UNHANDLED_ERROR,
                    level=EventLevel.ERROR,
                    method=method,
                    path=path,
                    latency_ms=latency_ms,
                    error=str(exc),
                    error_type=type(exc).__name__,
                )
                raise

            if is_api and status_code is not None:
                latency_ms = int((time.monotonic() - t0) * 1000)
                # Persist authenticated API errors to SQLite; keep 401/503 probes and 2xx in stdout
                if status_code >= 400:
                    await self.events.log_async(
                        BackendEventType.HTTP_ERROR,
                        level=EventLevel.ERROR if status_code >= 500 else EventLevel.WARN,
                        persist=status_code not in {401, 503},
                        method=method,
                        path=path,
                        status_code=status_code,
                        latency_ms=latency_ms,
                    )
                elif path != "/api/events":
                    extra_fields: dict[str, Any] = {}
                    if path in {"/api/narrate", "/api/chat"}:
                        extra_fields["mode"] = "sse" if _wants_event_stream(conn) else "json"
                    self.events.log(
                        BackendEventType.HTTP_REQUEST,
                        level=EventLevel.INFO,
                        persist=False,
                        method=method,
                        path=path,
                        status_code=status_code,
                        latency_ms=latency_ms,
                        **extra_fields,
                    )


class _StaticRevalidateMiddleware:
    """Ensure HTML/JS/CSS assets always revalidate ETag so deploys never mix stale JS & HTML."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path", ""))
        if path != "/" and not path.startswith("/static/"):
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                if not any(k.lower() == b"cache-control" for k, _ in headers):
                    headers.append((b"cache-control", b"no-cache"))
                    message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_wrapper)


def create_app(
    *,
    container: AppContainer | None = None,
    paths: AppPaths | None = None,
    data_dir: Path | str | None = None,
    config_path: Path | str | None = None,
    env: EnvReader | None = None,
    auth_token: str | None = None,
    allow_unauthenticated: bool | None = None,
    gemini_api_key: str | None = None,
    configure_logs: bool = True,
) -> FastAPI:
    if configure_logs:
        configure_logging()

    c = container or build_container(
        paths=paths,
        data_dir=data_dir,
        config_path=config_path,
        env=env,
        auth_token=auth_token,
        allow_unauthenticated=allow_unauthenticated,
        gemini_api_key=gemini_api_key,
    )

    active_tasks: set[asyncio.Task[Any]] = set()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        await asyncio.to_thread(c.db.init)
        await asyncio.to_thread(c.config_manager.get_default)
        pruned = await asyncio.to_thread(c.db.prune_old_events, 30)
        await c.events.log_async(
            BackendEventType.SERVER_STARTED,
            persist=True,
            pruned_events=pruned,
            db_path=str(c.db.path),
        )
        try:
            yield
        finally:
            if active_tasks:
                for task in list(active_tasks):
                    task.cancel()
                await asyncio.gather(*active_tasks, return_exceptions=True)
            try:
                await c.geo.close()
            except Exception as exc:  # noqa: BLE001
                logger.warning("shutdown_close_failed", component="geo", error=str(exc))
            try:
                await c.weather.close()
            except Exception as exc:  # noqa: BLE001
                logger.warning("shutdown_close_failed", component="weather", error=str(exc))
            try:
                await c.gemini.close()
            except Exception as exc:  # noqa: BLE001
                logger.warning("shutdown_close_failed", component="gemini", error=str(exc))
            try:
                await asyncio.to_thread(c.db.close)
            except Exception as exc:  # noqa: BLE001
                logger.warning("shutdown_close_failed", component="db", error=str(exc))

    app = FastAPI(title="Hear — Historical Walking Companion", lifespan=lifespan)
    app.state.container = c
    app.mount("/static", StaticFiles(directory=c.paths.static_dir), name="static")

    async def _get_identity(request: Request) -> RequestIdentity:
        cached = getattr(request.state, "identity", None)
        if isinstance(cached, RequestIdentity):
            return cached
        identity = await asyncio.to_thread(_resolve_identity, request, c.db)
        request.state.identity = identity
        return identity

    async def _get_session_and_identity(request: Request) -> tuple[WalkSession, RequestIdentity]:
        identity = await _get_identity(request)
        session = await c.session_manager.get_async(
            identity.owner_id, profile_id=identity.profile_id
        )
        set_event_session_id(session.session_id)
        return session, identity

    app.add_middleware(_AuthMiddleware, auth=c.auth)
    app.add_middleware(_RequestLoggingMiddleware, events=c.events, db=c.db)
    app.add_middleware(_StaticRevalidateMiddleware)
    app.add_middleware(_GZipNonSseMiddleware, minimum_size=500)

    @app.get("/", response_model=None)
    async def index() -> Response:
        index_file = c.paths.static_dir / "index.html"
        if not index_file.exists():
            return HTMLResponse("<h1>static/index.html not found</h1>", status_code=404)
        return FileResponse(index_file, media_type="text/html")

    @app.get("/favicon.ico", response_model=None, include_in_schema=False)
    async def favicon() -> Response:
        favicon_file = c.paths.static_dir / "favicon.png"
        if not favicon_file.exists():
            raise HTTPException(status_code=404, detail="Favicon not found")
        return FileResponse(favicon_file, media_type="image/png")

    @app.get("/api/geo/search")
    async def search_places(
        q: str = Query(min_length=1, max_length=200),
        limit: int = Query(default=5, ge=1, le=8),
    ) -> GeoSearchResponse:
        try:
            results = await c.geo.search_places(q, limit=limit)
        except GeoSearchUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return GeoSearchResponse(results=results)

    @app.get("/api/profiles")
    async def list_profiles() -> ProfilesResponse:
        records = await asyncio.to_thread(c.db.list_profiles)
        return ProfilesResponse(profiles=[_to_profile_summary(r) for r in records])

    @app.post("/api/profiles", status_code=201)
    async def create_profile(req: CreateProfileRequest) -> ProfileSummary:
        clean_id = sanitize_profile_id(req.profile_id)
        if clean_id is None:
            raise HTTPException(
                status_code=400,
                detail="Profile name must contain at least one letter, number, '-' or '_'.",
            )
        clean_clone: str | None = None
        if req.clone_from is not None:
            clean_clone = sanitize_profile_id(req.clone_from)
            if clean_clone is None:
                raise HTTPException(status_code=400, detail="Invalid clone_from profile name.")

        try:
            rec = await asyncio.to_thread(c.db.create_profile, clean_id, clone_from=clean_clone)
        except ProfileAlreadyExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ProfileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        await c.events.log_async(
            BackendEventType.PROFILE_CREATED,
            profile_id=rec.profile_id,
            clone_from=clean_clone,
        )
        return _to_profile_summary(rec)

    @app.get("/api/state")
    async def get_state(request: Request, auto_trigger_enabled: bool = False) -> StateResponse:
        session, identity = await _get_session_and_identity(request)
        session.set_device_auto_trigger(identity.device_id, auto_trigger_enabled)
        cfg, has_custom = await asyncio.to_thread(
            c.config_manager.get_with_meta, identity.profile_id
        )
        profiles = await asyncio.to_thread(c.db.list_profiles)
        return StateResponse(
            session_id=session.session_id,
            active_profile=identity.profile_id,
            device_id=identity.device_id,
            owner_id=identity.owner_id,
            has_api_key=c.gemini.has_api_key(),
            current_location=session.current_location,
            last_trigger_location=session.last_trigger_location,
            messages=session.ui_messages,
            trigger_status=session.compute_trigger_status(
                cfg,
                auto_trigger_enabled=auto_trigger_enabled,
                device_id=identity.device_id,
            ),
            config=cfg,
            config_editable=identity.profile_id is not None,
            has_custom_config=has_custom,
            profiles=[_to_profile_summary(r) for r in profiles],
            debug_info=c.debug.get_info(),
        )

    @app.post("/api/ping")
    async def ping_location(req: PingRequest, request: Request) -> PingResponse:
        session, identity = await _get_session_and_identity(request)
        cfg = await asyncio.to_thread(c.config_manager.get, identity.profile_id)

        audio_ended_updated = session.update_audio_state(
            lat=req.lat,
            lon=req.lon,
            is_playing_audio=req.is_playing_audio,
            is_paused_audio=req.is_paused_audio,
            audio_just_ended=req.audio_just_ended,
            auto_trigger_enabled=req.auto_trigger_enabled,
            device_id=identity.device_id,
        )
        if audio_ended_updated:
            await session.persist_last_audio_ended_at()

        geo = await c.geo.reverse_geocode(req.lat, req.lon)
        cur_loc = CurrentLocation(
            lat=req.lat,
            lon=req.lon,
            accuracy=req.accuracy,
            heading=req.heading,
            speed=req.speed,
            short_label=geo.short_label,
            full_address=geo.full_address,
            timestamp=time.time(),
        )
        session.update_device_location(cur_loc, device_id=identity.device_id)
        await session.record_location_sample_if_needed(cur_loc, device_id=identity.device_id)

        status = session.compute_trigger_status(
            cfg,
            auto_trigger_enabled=req.auto_trigger_enabled,
            device_id=identity.device_id,
        )
        if req.audio_just_ended:
            await c.events.log_async(
                BackendEventType.AUDIO_ENDED_PING,
                short_label=cur_loc.short_label,
            )
        if status.should_trigger:
            await c.events.log_async(
                BackendEventType.AUTO_TRIGGER_READY,
                reason=status.trigger_cause.reason if status.trigger_cause else None,
                reason_detail=status.trigger_cause.detail if status.trigger_cause else None,
                distance_moved_m=status.distance_moved_m,
                silence_elapsed_s=status.silence_elapsed_s,
                short_label=cur_loc.short_label,
            )

        return PingResponse(
            location=cur_loc,
            trigger_status=status,
        )

    def _start_sse_turn(
        *,
        path: str,
        identity: RequestIdentity,
        session: WalkSession,
        release: Callable[[], None],
        runner: Callable[[PhaseCallback], Awaitable[dict[str, Any]]],
    ) -> StreamingResponse:
        queue: asyncio.Queue[bytes | None] = asyncio.Queue()

        async def emit(phase: str, extra: dict[str, Any]) -> None:
            queue.put_nowait(_format_sse({"phase": phase, **extra}))

        async def _worker() -> None:
            t0 = time.monotonic()
            with bind_event_context(
                owner_id=identity.owner_id,
                profile_id=identity.profile_id,
                device_id=identity.device_id,
                session_id=session.session_id,
            ):
                try:
                    result_payload = await runner(emit)
                    await emit("done", result_payload)
                except HTTPException as exc:
                    latency_ms = int((time.monotonic() - t0) * 1000)
                    await c.events.log_async(
                        BackendEventType.HTTP_ERROR,
                        level=EventLevel.ERROR if exc.status_code >= 500 else EventLevel.WARN,
                        persist=True,
                        method="POST",
                        path=path,
                        mode="sse",
                        status_code=exc.status_code,
                        latency_ms=latency_ms,
                        detail=str(exc.detail),
                    )
                    await emit("error", {"detail": str(exc.detail), "status_code": exc.status_code})
                except Exception as exc:  # noqa: BLE001
                    latency_ms = int((time.monotonic() - t0) * 1000)
                    await c.events.log_async(
                        BackendEventType.HTTP_UNHANDLED_ERROR,
                        level=EventLevel.ERROR,
                        method="POST",
                        path=path,
                        mode="sse",
                        latency_ms=latency_ms,
                        error=str(exc),
                        error_type=type(exc).__name__,
                    )
                    await emit("error", {"detail": str(exc), "status_code": 500})
                finally:
                    release()
                    queue.put_nowait(None)

        task = asyncio.create_task(_worker())
        active_tasks.add(task)
        task.add_done_callback(active_tasks.discard)

        async def _event_stream() -> AsyncGenerator[bytes]:
            while True:
                chunk = await queue.get()
                if chunk is None:
                    break
                yield chunk

        return StreamingResponse(
            _event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/narrate", response_model=None)
    async def trigger_narration(
        req: NarrateRequest, request: Request
    ) -> NarrateResponse | StreamingResponse:
        session, identity = await _get_session_and_identity(request)
        release = await _acquire_generation_turn_handle(session)
        try:
            lat, lon, heading = session.resolve_coords(
                req.lat, req.lon, req.heading, device_id=identity.device_id
            )
            if lat is None or lon is None:
                raise HTTPException(status_code=400, detail="No GPS coordinates available yet.")
        except BaseException:
            release()
            raise

        stream = _wants_event_stream(request)

        async def _run(on_phase: PhaseCallback | None) -> NarrateResponse:
            cfg = await asyncio.to_thread(c.config_manager.get, identity.profile_id)
            logger.debug(
                "narration_started",
                reason=req.reason,
                mode="sse" if stream else "json",
                lat=round(lat, 5),
                lon=round(lon, 5),
            )
            if on_phase is not None:
                await on_phase("geocoding", {})
            trigger_cause = TriggerCause(reason=req.reason, detail=req.reason_detail)
            projected = session.compute_projected_location(
                lat,
                lon,
                heading,
                reason=trigger_cause.reason,
                device_id=identity.device_id,
            )
            if projected is not None:
                geo, projected_geo, weather_ctx = await asyncio.gather(
                    c.geo.reverse_geocode(lat, lon),
                    c.geo.reverse_geocode(projected.lat, projected.lon),
                    c.weather.get_weather(projected.lat, projected.lon),
                )
                projected = replace(projected, geo=projected_geo)
            else:
                geo, weather_ctx = await asyncio.gather(
                    c.geo.reverse_geocode(lat, lon),
                    c.weather.get_weather(lat, lon),
                )
            msg_record = await session.execute_narration_turn(
                config=cfg,
                lat=lat,
                lon=lon,
                heading=heading,
                geo=geo,
                trigger_cause=trigger_cause,
                device_id=identity.device_id,
                on_phase=on_phase,
                projected=projected,
                weather=weather_ctx,
            )
            return NarrateResponse(
                message=msg_record,
                trigger_status=session.compute_trigger_status(cfg, device_id=identity.device_id),
            )

        if stream:

            async def _sse_runner(emit: PhaseCallback) -> dict[str, Any]:
                resp = await _run(emit)
                return resp.model_dump(mode="json")

            return _start_sse_turn(
                path="/api/narrate",
                identity=identity,
                session=session,
                release=release,
                runner=_sse_runner,
            )

        try:
            return await _run(None)
        finally:
            release()

    @app.post("/api/chat", response_model=None)
    async def steer_chat(req: ChatRequest, request: Request) -> ChatResponse | StreamingResponse:
        cleaned_message = req.message.strip()
        if not cleaned_message:
            raise HTTPException(status_code=400, detail="Empty message.")

        session, identity = await _get_session_and_identity(request)
        release = await _acquire_generation_turn_handle(session)
        lat, lon, _ = session.resolve_coords(req.lat, req.lon, device_id=identity.device_id)
        stream = _wants_event_stream(request)

        async def _run(on_phase: PhaseCallback | None) -> ChatResponse:
            cfg = await asyncio.to_thread(c.config_manager.get, identity.profile_id)
            logger.debug(
                "chat_started",
                chars=len(cleaned_message),
                mode="sse" if stream else "json",
                has_coords=lat is not None and lon is not None,
            )

            short_label: str | None = None
            if lat is not None and lon is not None:
                if on_phase is not None:
                    await on_phase("geocoding", {})
                geo = await c.geo.reverse_geocode(lat, lon)
                short_label = geo.short_label

            user_msg_ui, assistant_msg_ui = await session.execute_chat_turn(
                config=cfg,
                cleaned_message=cleaned_message,
                lat=lat,
                lon=lon,
                short_label=short_label,
                device_id=identity.device_id,
                on_phase=on_phase,
            )
            return ChatResponse(
                user_message=user_msg_ui,
                assistant_message=assistant_msg_ui,
                trigger_status=session.compute_trigger_status(cfg, device_id=identity.device_id),
            )

        if stream:

            async def _sse_runner(emit: PhaseCallback) -> dict[str, Any]:
                resp = await _run(emit)
                return resp.model_dump(mode="json")

            return _start_sse_turn(
                path="/api/chat",
                identity=identity,
                session=session,
                release=release,
                runner=_sse_runner,
            )

        try:
            return await _run(None)
        finally:
            release()

    @app.post("/api/events")
    async def ingest_client_events(
        req: ClientEventsRequest, request: Request
    ) -> ClientEventsResponse:
        session, identity = await _get_session_and_identity(request)
        if not req.events:
            return ClientEventsResponse(accepted=0)

        items = [
            EventRecord(
                ts=ev.ts,
                source=EventSource.FRONTEND,
                level=ev.level,
                session_id=ev.session_id or session.session_id,
                owner_id=identity.owner_id,
                profile_id=identity.profile_id,
                device_id=identity.device_id,
                event_type=ev.event_type,
                payload=ev.payload,
            )
            for ev in req.events
        ]
        accepted = await asyncio.to_thread(c.db.record_events_batch, items)
        return ClientEventsResponse(accepted=accepted)

    @app.get("/api/audio/{filename}")
    async def get_audio(filename: str) -> FileResponse:
        safe_name = Path(filename).name
        file_path = c.paths.audio_dir / safe_name
        if not file_path.is_file():
            raise HTTPException(status_code=404, detail="Audio file not found")
        media_types = {
            ".ogg": "audio/ogg",
            ".opus": "audio/ogg",
            ".wav": "audio/wav",
            ".mp3": "audio/mpeg",
        }
        media_type = media_types.get(file_path.suffix.lower(), "application/octet-stream")
        return FileResponse(
            file_path,
            media_type=media_type,
            headers={"Cache-Control": "private, max-age=86400, immutable"},
        )

    @app.get("/api/config")
    async def get_config(request: Request) -> ConfigResponse:
        identity = await _get_identity(request)
        cfg, has_custom = await asyncio.to_thread(
            c.config_manager.get_with_meta, identity.profile_id
        )
        return ConfigResponse(
            config=cfg,
            active_profile=identity.profile_id,
            is_editable=identity.profile_id is not None,
            has_custom_config=has_custom,
        )

    @app.put("/api/config")
    async def update_config(new_config: AppConfig, request: Request) -> UpdateConfigResponse:
        session, identity = await _get_session_and_identity(request)
        profile_id = _require_editable_profile(
            identity,
            anonymous_detail=(
                "Select or create a profile to customize configuration. "
                "Server defaults are read-only."
            ),
        )
        try:
            saved = await asyncio.to_thread(
                c.config_manager.save_for_profile, profile_id, new_config
            )
        except ProfileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        await c.events.log_async(
            BackendEventType.CONFIG_UPDATED,
            model=saved.gemini.model,
            lens_count=len(saved.lenses),
        )
        return UpdateConfigResponse(
            config=saved,
            active_profile=profile_id,
            has_custom_config=True,
            trigger_status=session.compute_trigger_status(saved, device_id=identity.device_id),
        )

    @app.delete("/api/config")
    async def reset_config(request: Request) -> UpdateConfigResponse:
        session, identity = await _get_session_and_identity(request)
        profile_id = _require_editable_profile(
            identity,
            anonymous_detail="Select a profile to reset its configuration.",
        )
        try:
            default_cfg = await asyncio.to_thread(c.config_manager.reset_for_profile, profile_id)
        except ProfileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        await c.events.log_async(BackendEventType.CONFIG_RESET)
        return UpdateConfigResponse(
            config=default_cfg,
            active_profile=profile_id,
            has_custom_config=False,
            trigger_status=session.compute_trigger_status(
                default_cfg, device_id=identity.device_id
            ),
        )

    @app.post("/api/session/reset")
    async def reset_session(request: Request) -> ResetSessionResponse:
        session, identity = await _get_session_and_identity(request)
        async with session.lock:
            previous_id = await session.reset_async()
            set_event_session_id(session.session_id)
            cfg = await asyncio.to_thread(c.config_manager.get, identity.profile_id)
            await c.events.log_async(
                BackendEventType.SESSION_RESET,
                previous_session_id=previous_id,
            )
            return ResetSessionResponse(
                session_id=session.session_id,
                trigger_status=session.compute_trigger_status(cfg, device_id=identity.device_id),
            )

    return app


def main() -> None:
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    reload_enabled = os.environ.get("HEAR_NO_RELOAD", "").lower() not in {"1", "true"}
    uvicorn.run(
        "hear.app:create_app",
        host=host,
        port=port,
        reload=reload_enabled,
        access_log=False,
        factory=True,
    )
