"""
Autonomous AI & Technology Persona News Publisher.

FastAPI application providing:
- Web Dashboard interface at / and /dashboard (connected to central API base URL)
- GET /api/agents: List all active autonomous agents (up to 5) with real-time status and configured window duration
- POST /api/agent/init: Initialize autonomous persona with name & domain (enforcing MAX_AGENTS=5)
- GET /api/agent/feed: Fetch reverse-chronological feed with rationale and sources
- GET /api/agent/status: Real-time window, leader, candidate count, and publication status
- GET /health and GET /healthz: Lightweight health check endpoints
- ~35-Minute background discovery with ±5-min jitter and configuration-driven publishing window scheduling via APScheduler
"""

import asyncio
import logging
import os
import re
import time
import uuid
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

try:
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
except ImportError:
    class AsyncIOScheduler:
        def start(self): pass
        def shutdown(self): pass
        def add_job(self, *args, **kwargs): pass

try:
    from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
    from fastapi import Path as PathParam
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import FileResponse
    from fastapi.staticfiles import StaticFiles
    from pydantic import BaseModel, ConfigDict, Field, field_validator
    from starlette.responses import JSONResponse
    HAS_FASTAPI = True
except ImportError:
    HAS_FASTAPI = False
    class FastAPI:
        def __init__(self, **kwargs): pass
        def get(self, *args, **kwargs): return lambda f: f
        def post(self, *args, **kwargs): return lambda f: f
        def delete(self, *args, **kwargs): return lambda f: f
        def mount(self, *args, **kwargs): pass
        def add_middleware(self, *args, **kwargs): pass
    class BaseModel:
        def __init__(self, **kwargs):
            for k, v in kwargs.items():
                setattr(self, k, v)
        def dict(self, *args, **kwargs):
            return self.__dict__
    def Field(*args, **kwargs): return None
    def Query(*args, **kwargs): return None
    def Header(*args, **kwargs): return None
    def Depends(*args, **kwargs): return None
    def ConfigDict(**kwargs): return None
    def PathParam(*args, **kwargs): return None
    def field_validator(*args, **kwargs): return lambda f: f
    class HTTPException(Exception): pass
    class Request: pass
    class CORSMiddleware: pass
    class FileResponse: pass
    class StaticFiles:
        def __init__(self, *args, **kwargs): pass
    class JSONResponse: pass

from config.settings import settings
from services.autonomous_publisher import publisher_service
from services.memory import memory_store
from utils.logging import (
    configure_logging,
    request_id_ctx,
    set_request_id,
)
from utils.rate_limiter import RateLimitMiddleware, rate_limiter_registry

# Configure production structured JSON logging
configure_logging(level=logging.INFO)
logger = logging.getLogger(__name__)

# Global background scheduler
scheduler = AsyncIOScheduler()

# Global concurrency lock for agent creation
agent_creation_lock = asyncio.Lock()

# Track active background discovery tasks per agent_id so cancellation stops in-flight work
active_agent_tasks: dict[str, asyncio.Task[Any]] = {}

# Rate limiter for state mutation endpoints (POST/DELETE)
class MutationRateLimiter:
    """In-memory sliding-window rate limiter for state-mutating endpoints."""
    def __init__(self, default_limit_per_minute: int = 30):
        self.limit = default_limit_per_minute
        self.requests: dict[str, list[float]] = defaultdict(list)
        self.lock = asyncio.Lock()

    async def check(self, request: Request):
        if os.getenv("TESTING") == "1":
            return

        client_ip = request.headers.get("X-Forwarded-For")
        if client_ip:
            client_ip = client_ip.split(",")[0].strip()
        else:
            client_ip = request.client.host if request.client else "127.0.0.1"

        now = time.time()
        window_start = now - 60.0

        async with self.lock:
            timestamps = self.requests[client_ip]
            while timestamps and timestamps[0] < window_start:
                timestamps.pop(0)

            if len(timestamps) >= self.limit:
                retry_after = int(60.0 - (now - timestamps[0])) + 1
                raise HTTPException(
                    status_code=429,
                    detail=f"Rate limit exceeded. Maximum {self.limit} mutations allowed per minute.",
                    headers={"Retry-After": str(max(1, retry_after))}
                )
            timestamps.append(now)


mutation_limiter = MutationRateLimiter(default_limit_per_minute=getattr(settings, "mutation_rate_limit", 30))

# Validation regex patterns
PERSONA_NAME_REGEX = re.compile(r"^[a-zA-Z0-9 -]+$")
PERSONA_DOMAIN_REGEX = re.compile(r"^[a-zA-Z0-9 &/\(\),\.\-]+$")
CONTROL_CHARS_REGEX = re.compile(r"[\x00-\x1f\x7f-\x9f]")
AGENT_ID_REGEX = r"^[a-zA-Z0-9_\-]+$"


def validate_persona_name(v: str | None) -> str | None:
    """Validate persona name against length and character constraints."""
    if v is None:
        return None
    s = v.strip()
    if len(s) < 2 or len(s) > 40:
        raise ValueError("persona name must be between 2 and 40 characters")
    if not PERSONA_NAME_REGEX.match(s):
        raise ValueError("persona name must contain only alphanumeric characters, spaces, and hyphens")
    return s


def validate_persona_domain(v: str | None) -> str | None:
    """Validate persona domain against length and prompt-injection delimiter constraints."""
    if v is None:
        return None
    s = v.strip()
    if len(s) < 3 or len(s) > 80:
        raise ValueError("persona domain must be between 3 and 80 characters")
    if any(c in s for c in ("\n", "\r", "\t")):
        raise ValueError("persona domain must not contain newlines or control characters")
    if CONTROL_CHARS_REGEX.search(s):
        raise ValueError("persona domain must not contain control characters")
    if not PERSONA_DOMAIN_REGEX.match(s):
        raise ValueError("persona domain contains invalid characters or delimiters")
    return s


# Request / Response Schemas for Hackathon API Specification
class PersonaInitPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(None, max_length=100, description="Human-readable agent persona identity (e.g. 'Ada')")
    domain: str | None = Field(None, max_length=100, description="Technical domain specialization (e.g. 'AI Security')")

    @field_validator("name", mode="after")
    @classmethod
    def check_name(cls, v: str | None) -> str | None:
        return validate_persona_name(v)

    @field_validator("domain", mode="after")
    @classmethod
    def check_domain(cls, v: str | None) -> str | None:
        return validate_persona_domain(v)


class AgentInitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    persona: PersonaInitPayload | None = None
    name: str | None = Field(None, max_length=100)
    domain: str | None = Field(None, max_length=100)
    agent_name: str | None = Field(None, max_length=100)

    @field_validator("name", "agent_name", mode="after")
    @classmethod
    def check_name_fields(cls, v: str | None) -> str | None:
        return validate_persona_name(v)

    @field_validator("domain", mode="after")
    @classmethod
    def check_domain_fields(cls, v: str | None) -> str | None:
        return validate_persona_domain(v)


class AgentInitResponse(BaseModel):
    agentId: str = Field(..., description="Unique machine identifier for the agent (e.g. 'agent-8a1b2c3d')")


class AgentListItem(BaseModel):
    agentId: str
    name: str
    domain: str
    createdAt: str
    isActive: bool = False
    status: dict[str, Any] = {}


class AgentListResponse(BaseModel):
    agents: list[AgentListItem]
    count: int
    maxAgents: int = 5
    publishWindowMinutes: int = 120


class FeedPostItem(BaseModel):
    id: str
    createdAt: str
    text: str
    rationale: str
    sources: list[str]


class FeedResponse(BaseModel):
    posts: list[FeedPostItem]
    nextCursor: str | None = None


class WindowStatus(BaseModel):
    windowId: str | None = None
    status: str
    startedAt: str | None = None
    endsAt: str | None = None
    candidateCount: int = 0


class LeaderStatus(BaseModel):
    candidateId: str | None = None
    title: str | None = None
    score: float | None = None
    summary: str | None = None


class AgentStatusResponse(BaseModel):
    agentId: str
    window: WindowStatus
    currentLeader: LeaderStatus | None = None
    lastPublishedAt: str | None = None
    lastPublicationStatus: str | None = None
    nextWindow: str | None = None


async def ping_render_keep_alive() -> None:
    """Send a lightweight self-ping to public URL to reset Render's 15-minute inactivity sleep timer."""
    public_url = (
        os.getenv("RENDER_EXTERNAL_URL")
        or getattr(settings, "api_base_url", "")
    ).strip().rstrip("/")
    if not public_url or not public_url.startswith("http"):
        return

    target = f"{public_url}/healthz"
    try:
        import httpx
        timeout = httpx.Timeout(15.0, connect=5.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(target)
            logger.info(f"[KEEP_ALIVE] Public keep-alive ping to {target} returned HTTP {resp.status_code}")
    except Exception as exc:
        logger.debug(f"[KEEP_ALIVE] Public keep-alive ping to {target} failed: {exc}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage application startup and shutdown with zero-failure guarantee."""
    logger.info("[APP] Starting Autonomous AI Persona News Publisher...")

    # Validate presence of required LLM API credentials with actionable startup logs
    _, key_diagnostics = settings.validate_api_keys()
    for diag in key_diagnostics:
        if "CRITICAL" in diag:
            logger.error(f"[CONFIG] {diag}")
        elif "WARNING" in diag:
            logger.warning(f"[CONFIG] {diag}")
        else:
            logger.info(f"[CONFIG] {diag}")

    # Start the background task scheduler (skipped during automated testing)
    if not scheduler.running and os.getenv("TESTING") != "1":
        # Schedule periodic background discovery and evaluation loop (~35 min + jitter)
        # Governed by publishing windows in AutonomousPublisherService
        # HIGH-002: max_instances=1 and coalesce=True prevents overlapping job execution
        # Jitter adds ±N seconds of randomized offset to each cycle to prevent
        # API spiking and simulate a natural publishing cadence.
        jitter = settings.discovery_jitter_seconds  # default: 300s (±5 min)
        scheduler.add_job(
            publisher_service.run_all_agents_cycle,
            "interval",
            minutes=settings.discovery_interval_minutes,
            jitter=jitter,
            id="autonomous_publishing_cycle",
            max_instances=1,
            coalesce=True,
            misfire_grace_time=120
        )

        # Schedule keep-alive self-ping loop to prevent Render free-tier sleep
        if getattr(settings, "keep_alive_enabled", True):
            keep_alive_minutes = getattr(settings, "keep_alive_interval_minutes", 10)
            scheduler.add_job(
                ping_render_keep_alive,
                "interval",
                minutes=keep_alive_minutes,
                id="render_keep_alive_ping",
                max_instances=1,
                coalesce=True,
                misfire_grace_time=60
            )
            logger.info(f"[APP] Render keep-alive self-ping registered (every {keep_alive_minutes} min).")

        scheduler.start()
        logger.info(
            f"[APP] Background autonomous discovery scheduler started "
            f"(interval: {settings.discovery_interval_minutes} min, "
            f"jitter: ±{jitter}s, "
            f"window: {settings.publish_window_minutes} min)."
        )

    yield

    # Shutdown
    logger.info("[APP] Shutting down application (SIGTERM / graceful stop)...")
    if scheduler.running:
        scheduler.shutdown(wait=False)
        logger.info("[APP] Background scheduler stopped.")
    for task in list(active_agent_tasks.values()):
        if not task.done():
            task.cancel()
    active_agent_tasks.clear()
    try:
        memory_store.checkpoint_wal()
    except Exception as e:
        logger.warning(f"[APP] WAL checkpoint during shutdown: {e}")
    logger.info("[APP] Application shutdown complete.")


class RequestSizeLimitMiddleware:
    """ASGI middleware rejecting oversized request bodies (> 32KB) on mutating endpoints."""

    def __init__(self, app: Any, max_bytes: int = 32768) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "GET").upper()
        if method in {"POST", "PUT", "PATCH", "DELETE"}:
            for name, value in scope.get("headers", []):
                if name.lower() == b"content-length":
                    try:
                        content_length = int(value.decode("latin1"))
                        if content_length > self.max_bytes:
                            response = JSONResponse(
                                status_code=413,
                                content={
                                    "detail": f"Payload Too Large: Request body exceeds maximum allowed size of {self.max_bytes} bytes."
                                },
                            )
                            await response(scope, receive, send)
                            return
                    except (ValueError, TypeError):
                        pass
                    break

        await self.app(scope, receive, send)


class SecurityHeadersMiddleware:
    """ASGI middleware injecting hardened HTTP security headers on all responses."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self.security_headers = [
            (b"x-content-type-options", b"nosniff"),
            (b"x-frame-options", b"DENY"),
            (b"referrer-policy", b"strict-origin-when-cross-origin"),
            (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
            (
                b"content-security-policy",
                b"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; img-src 'self' data: https:; connect-src 'self' https:; frame-ancestors 'none';",
            ),
        ]

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                existing = message.get("headers", [])
                existing_names = {k.lower() for k, _ in existing}
                new_headers = list(existing)
                for k, v in self.security_headers:
                    if k not in existing_names:
                        new_headers.append((k, v))
                message["headers"] = new_headers
            await send(message)

        await self.app(scope, receive, send_with_headers)


REQUEST_ID_REGEX = re.compile(r"^[a-zA-Z0-9\-]{1,64}$")


class RequestCorrelationMiddleware:
    """ASGI middleware ensuring request_id correlation propagation and HTTP telemetry logging."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        raw_req_id = None
        for name, value in scope.get("headers", []):
            if name.lower() == b"x-request-id":
                try:
                    raw_req_id = value.decode("latin1").strip()
                except Exception:
                    pass
                break

        if raw_req_id and REQUEST_ID_REGEX.match(raw_req_id):
            request_id = raw_req_id
        else:
            request_id = str(uuid.uuid4())

        token = set_request_id(request_id)
        start_time = time.perf_counter()
        status_code = 200

        async def send_wrapper(message: dict[str, Any]) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message.get("status", 200)
                headers = list(message.get("headers", []))
                req_id_bytes = request_id.encode("latin1")
                has_req_id = False
                for idx, (h_name, _) in enumerate(headers):
                    if h_name.lower() == b"x-request-id":
                        headers[idx] = (b"x-request-id", req_id_bytes)
                        has_req_id = True
                        break
                if not has_req_id:
                    headers.append((b"x-request-id", req_id_bytes))
                message["headers"] = headers
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            duration_ms = round((time.perf_counter() - start_time) * 1000, 2)
            method = scope.get("method", "GET").upper()
            path = scope.get("path", "")
            logger.info(
                f"HTTP {method} {path} status={status_code} duration_ms={duration_ms}",
                extra={
                    "http_method": method,
                    "http_path": path,
                    "http_status": status_code,
                    "duration_ms": duration_ms,
                    "request_id": request_id,
                }
            )
            request_id_ctx.reset(token)


# Documentation endpoints gated by ENABLE_DOCS environment flag
docs_url = "/docs" if settings.enable_docs else None
redoc_url = "/redoc" if settings.enable_docs else None
openapi_url = "/openapi.json" if settings.enable_docs else None

app = FastAPI(
    title="Autonomous AI & Technology Persona News Publisher",
    description="Quality-driven autonomous news publisher with ~35-min discovery loops (±5-min jitter) and configuration-driven publishing windows",
    version="3.0.0",
    lifespan=lifespan,
    docs_url=docs_url,
    redoc_url=redoc_url,
    openapi_url=openapi_url
)

# Security and traffic protection middleware stack (applied in reverse execution order)
app.add_middleware(RequestSizeLimitMiddleware, max_bytes=32768)
app.add_middleware(RateLimitMiddleware, registry=rate_limiter_registry)

cors_allow_credentials = True
if "*" in settings.cors_origins:
    cors_allow_credentials = False

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=cors_allow_credentials,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(RequestCorrelationMiddleware)

# Mount static web frontend assets
static_dir = Path(__file__).parent / "static"
if static_dir.exists():
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")


@app.get("/", include_in_schema=False)
@app.get("/dashboard", include_in_schema=False)
async def serve_dashboard():
    """Serve the web dashboard interface."""
    index_file = static_dir / "index.html"
    if index_file.exists():
        return FileResponse(str(index_file))
    return {"message": "EchoMind Autonomous Newsroom Backend", "status": "healthy"}


# ============================================================================
# REQUIRED HACKATHON EVALUATOR & MULTI-AGENT API ENDPOINTS
# ============================================================================

@app.get("/api/agents", response_model=AgentListResponse, status_code=200)
async def list_all_agents(
    activeAgentId: str | None = Query(
        None, max_length=64, pattern=r"^[a-zA-Z0-9_\-]*$", description="Currently active dashboard agent"
    )
):
    """
    List all active autonomous agents (up to MAX_AGENTS=5) with their real-time
    publishing window, candidate count, current leader status, and configured window duration.
    Does NOT expose any secrets or credentials.
    """
    try:
        agents_data = memory_store.get_agents_detailed_status(active_agent_id=activeAgentId or None)
        return AgentListResponse(
            agents=[AgentListItem(**a) for a in agents_data],
            count=len(agents_data),
            maxAgents=settings.max_agents,
            publishWindowMinutes=settings.publish_window_minutes
        )
    except Exception as e:
        logger.error(f"[API] Error listing agents: {e}")
        raise HTTPException(status_code=500, detail="Internal server error listing agents.")


@app.post("/api/agent/init", response_model=AgentInitResponse, status_code=200)
async def init_agent(payload: AgentInitRequest):
    """
    Initialize an autonomous persona with a human-readable name and domain.
    Enforces server-side MAX_AGENTS capacity ceiling cleanly: if 5 agents already exist,
    returns an explicit 409 Conflict.
    Generates a unique machine identifier (agentId), registers in SQLite memory,
    creates the initial publishing window, and triggers background discovery.

    Strictly returns: {"agentId": "abc-123"}
    """
    try:
        # Enforce MAX_AGENTS ceiling cleanly with 409 Conflict
        existing_agents = memory_store.list_agents()
        if len(existing_agents) >= settings.max_agents:
            logger.warning(
                f"[API] Agent initialization rejected: MAX_AGENTS ceiling reached "
                f"({len(existing_agents)}/{settings.max_agents})."
            )
            raise HTTPException(
                status_code=409,
                detail=f"Agent capacity ceiling reached ({settings.max_agents}/{settings.max_agents}). Delete an inactive agent before registering a new one.",
            )

        persona_name = ""
        persona_domain = ""
        if payload.persona:
            persona_name = (payload.persona.name or "").strip()
            persona_domain = (payload.persona.domain or "").strip()
        if not persona_name:
            persona_name = (payload.name or payload.agent_name or "").strip()
        if not persona_domain:
            persona_domain = (payload.domain or "").strip()

        if not persona_name:
            persona_name = "Autonomous Persona"
        if not persona_domain:
            persona_domain = "AI & Technology"

        # Generate unique machine agentId (e.g. agent-8a1b2c3d)
        agent_id = f"agent-{uuid.uuid4().hex[:8]}"

        # Application-level and DB-level concurrency lock for 5-agent limit
        async with agent_creation_lock:
            # Register in SQLite memory store with atomic FIFO 5-agent rotation
            memory_store.register_agent(agent_id, persona_name, persona_domain, max_agents=settings.max_agents)

            # Create initial publishing window (duration driven by settings.publish_window_minutes)
            memory_store.create_window(agent_id, duration_minutes=settings.publish_window_minutes)

        # Trigger initial discovery cycle in background (skipped during automated testing)
        if os.getenv("TESTING") != "1":
            task = asyncio.create_task(publisher_service.run_publishing_cycle(agent_id))
            active_agent_tasks[agent_id] = task
            task.add_done_callback(lambda t, aid=agent_id: active_agent_tasks.pop(aid, None))

        logger.info(f"[API] Initialized agent '{persona_name}' in domain '{persona_domain}' with machine id={agent_id}")
        return AgentInitResponse(agentId=agent_id)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[API] Error in agent initialization: {e}")
        raise HTTPException(status_code=500, detail="Internal server error during agent initialization.")


@app.delete("/api/agent/{agent_id}", status_code=200)
async def delete_single_agent(
    agent_id: str = PathParam(
        ..., min_length=1, max_length=64, pattern=AGENT_ID_REGEX, description="Unique agent identifier"
    )
):
    """Explicitly cancel and remove an agent, stopping any in-flight discovery task and deleting owned data."""
    try:
        if not agent_id or len(agent_id) > 100:
            raise HTTPException(status_code=400, detail="Invalid agent_id parameter.")
        clean_id = agent_id.strip()
        task = active_agent_tasks.pop(clean_id, None)
        if task and not task.done():
            task.cancel()
        deleted = memory_store.delete_agent(clean_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Agent not found.")
        return {"success": True, "deletedAgentId": clean_id}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[API] Error deleting agent {agent_id}: {e}")
        raise HTTPException(status_code=500, detail="Internal server error deleting agent.")


@app.get("/api/agent/feed", response_model=FeedResponse, status_code=200)
@app.get("/api/feed", response_model=FeedResponse, status_code=200, include_in_schema=False)
@app.get("/feed", response_model=FeedResponse, status_code=200, include_in_schema=False)
async def get_agent_feed(
    agentId: str | None = Query(
        None, max_length=64, pattern=AGENT_ID_REGEX, description="The unique agent identifier returned during initialization"
    ),
    limit: int = Query(default=20, ge=1, le=50, description="Number of feed posts to return (1-50)"),
    cursor: str | None = Query(default=None, max_length=128, description="Keyset pagination cursor"),
):
    """
    Get the published feed for a given agent (or all published posts if agentId not provided).
    Supports backward-compatible bounded keyset cursor pagination on (created_at DESC, id DESC).

    Strict API Contract:
    - createdAt MUST be an ISO 8601 UTC string (e.g. '2026-08-07T10:30:00Z')
    - sources MUST be an array of strings
    - Sorted newest first (ORDER BY created_at DESC, id DESC)
    - If DB is empty, MUST return {"posts": [], "nextCursor": null} with status 200 OK
    """
    try:
        clean_id = agentId.strip() if (agentId and isinstance(agentId, str)) else None
        posts, next_cursor = memory_store.get_feed_paginated(agent_id=clean_id, limit=limit, cursor=cursor)
        return FeedResponse(
            posts=[FeedPostItem(**p) for p in posts],
            nextCursor=next_cursor,
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[API] Error retrieving feed for agentId={agentId}: {e}")
        raise HTTPException(status_code=500, detail="Internal server error retrieving feed.")


@app.delete("/api/agent/feed/{post_id}", status_code=200)
@app.delete("/api/feed/{post_id}", status_code=200, include_in_schema=False)
async def delete_feed_post(
    post_id: str = PathParam(
        ..., min_length=1, max_length=64, pattern=AGENT_ID_REGEX, description="Unique feed post identifier"
    )
):
    """Explicitly cancel/remove a single published news story independently of its agent."""
    try:
        clean_id = post_id.strip()
        deleted = memory_store.delete_feed_post(clean_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Feed post not found.")
        return {"success": True, "deletedPostId": clean_id}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[API] Error deleting feed post {post_id}: {e}")
        raise HTTPException(status_code=500, detail="Internal server error deleting feed post.")


@app.get("/api/agent/status", response_model=AgentStatusResponse, status_code=200)
async def get_agent_status(
    agentId: str = Query(
        ..., min_length=1, max_length=64, pattern=AGENT_ID_REGEX, description="The unique agent identifier"
    )
):
    """
    Get the real-time status of an agent including current window, candidate count,
    current leader story, and last publication status.
    """
    try:
        if not agentId or not agentId.strip():
            raise HTTPException(status_code=400, detail="agentId is required.")

        clean_id = agentId.strip()
        agent = memory_store.get_agent(clean_id)
        if not agent:
            raise HTTPException(status_code=404, detail=f"Agent {clean_id} not found.")

        # Get active or latest window
        window = memory_store.get_active_window(clean_id) or memory_store.get_latest_window(clean_id)
        if not window:
            window = memory_store.create_window(clean_id, duration_minutes=settings.publish_window_minutes)

        window_id = window["window_id"]
        candidates = memory_store.get_candidates_for_window(window_id)
        candidate_count = len(candidates)
        leader = memory_store.get_current_leader(window_id, min_score=settings.min_news_score)

        # Get latest feed post
        feed = memory_store.get_feed(clean_id, limit=1)
        last_post_time = feed[0]["createdAt"] if feed else None

        leader_status = None
        if leader:
            leader_status = LeaderStatus(
                candidateId=leader["candidate_id"],
                title=leader["title"],
                score=leader["score"],
                summary=leader.get("summary")
            )

        return AgentStatusResponse(
            agentId=clean_id,
            window=WindowStatus(
                windowId=window["window_id"],
                status=window["status"],
                startedAt=window["started_at"],
                endsAt=window["ends_at"],
                candidateCount=candidate_count
            ),
            currentLeader=leader_status,
            lastPublishedAt=last_post_time,
            lastPublicationStatus=window.get("status", "OPEN"),
            nextWindow=window["ends_at"]
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[API] Error retrieving status for agentId={agentId}: {e}")
        raise HTTPException(status_code=500, detail="Internal server error retrieving status.")


# ============================================================================
# COMPATIBILITY & MONITORING ENDPOINTS
# ============================================================================

@app.get("/healthz", status_code=200)
@app.get("/readyz", status_code=200)
async def healthz():
    """Deep health and liveness check verifying SQLite WAL connectivity, scheduler, and active agent count.

    Returns HTTP 200 with {"status": "ok", "db": "wal", "scheduler": ...} when healthy,
    or HTTP 503 Service Unavailable if database access fails.
    """
    try:
        health_info = memory_store.check_liveness()
        return {
            "status": "ok",
            "db": health_info["db"],
            "scheduler": "running" if scheduler.running else "stopped",
            "active_agents": health_info["agent_count"],
        }
    except Exception as e:
        logger.error(f"[HEALTH] Deep healthz check failed: {e}")
        raise HTTPException(status_code=503, detail="Database health check failed.")


@app.get("/health", status_code=200)
async def health_check():
    """Detailed health check endpoint with comprehensive system status."""
    try:
        health_info = memory_store.check_liveness()
        return {
            "status": "healthy",
            "scheduler_running": scheduler.running,
            "db": health_info["db"],
            "total_posts": memory_store.count_posts(),
            "registered_agents": health_info["agent_count"],
            "discovery_interval_minutes": settings.discovery_interval_minutes,
            "publish_window_minutes": settings.publish_window_minutes,
            "min_news_score": settings.min_news_score,
            "max_agents": settings.max_agents,
            "api_base_url": settings.api_base_url,
            "version": "3.0.0"
        }
    except Exception as e:
        logger.error(f"[HEALTH] Detailed health check failed: {e}")
        raise HTTPException(status_code=503, detail="Database health check failed.")


@app.get("/metrics")
async def metrics():
    """Metrics and statistics for evaluation monitoring."""
    agents = memory_store.list_agents()
    return {
        "agents_count": len(agents),
        "total_posts": memory_store.count_posts(),
        "max_agents": settings.max_agents,
        "publish_window_minutes": settings.publish_window_minutes,
        "discovery_interval_minutes": settings.discovery_interval_minutes,
        "agents": agents
    }


@app.post("/api/agent/cycle")
async def trigger_agent_cycle(
    agentId: str = Query(
        ..., min_length=1, max_length=64, pattern=AGENT_ID_REGEX, description="Agent ID to trigger immediately"
    ),
    x_admin_key: str | None = Header(None, alias="X-Admin-Key")
):
    """Manual cycle trigger endpoint for testing or simulated fast-forwarding."""
    admin_secret = settings.admin_api_key
    if not admin_secret or x_admin_key != admin_secret:
        raise HTTPException(status_code=403, detail="Unauthorized cycle trigger.")

    result = await publisher_service.run_discovery_and_evaluation_cycle(agentId)
    return result


@app.post("/api/agent/close-window")
async def trigger_window_close(
    agentId: str = Query(
        ..., min_length=1, max_length=64, pattern=AGENT_ID_REGEX, description="Agent ID"
    ),
    windowId: str = Query(
        ..., min_length=1, max_length=64, pattern=AGENT_ID_REGEX, description="Window ID to close and evaluate"
    ),
    x_admin_key: str | None = Header(None, alias="X-Admin-Key")
):
    """Manual window close trigger endpoint for testing window evaluation."""
    admin_secret = settings.admin_api_key
    if not admin_secret or x_admin_key != admin_secret:
        raise HTTPException(status_code=403, detail="Unauthorized window close trigger.")

    result = await publisher_service.process_window_close(agentId, windowId)
    return result


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", str(settings.port)))
    uvicorn.run(app, host="0.0.0.0", port=port, workers=1)
