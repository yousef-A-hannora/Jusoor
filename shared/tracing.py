"""OpenAI-compatible clients with optional Langfuse generation tracing.

Tracing is enabled only when both Langfuse project keys are configured. The
application can therefore run without Langfuse credentials or network access.
The Langfuse OpenAI integration records generation inputs and outputs, so only
enable it for projects where that data is approved for the Langfuse project.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
from typing import Any, Callable

from dotenv import load_dotenv

# Load local development credentials before Langfuse's OpenAI wrapper reads
# its configuration. In containers, variables from the environment take priority.
load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)

_configured = bool(
    os.environ.get("LANGFUSE_PUBLIC_KEY", "").strip()
    and os.environ.get("LANGFUSE_SECRET_KEY", "").strip()
)
_enabled = os.environ.get("LANGFUSE_TRACING_ENABLED", "1").strip().lower() not in {
    "0", "false", "no", "off"
}
_current_session_id: ContextVar[str | None] = ContextVar("langfuse_session_id", default=None)
_current_user_id: ContextVar[str | None] = ContextVar("langfuse_user_id", default=None)

# Use the wrapped clients only when tracing is configured. Otherwise preserve
# the standard OpenAI SDK clients and avoid Langfuse initialization overhead.
if _configured and _enabled:
    from langfuse.openai import AsyncOpenAI, OpenAI  # noqa: E402
else:
    from openai import AsyncOpenAI, OpenAI


@contextmanager
def trace_session(session_id: object):
    """Attach one stable Langfuse session ID to model calls in this work unit."""
    normalized = str(session_id or "").strip()
    if not normalized or len(normalized) > 200 or not normalized.isascii():
        yield
        return
    token = _current_session_id.set(normalized)
    try:
        yield
    finally:
        _current_session_id.reset(token)


@contextmanager
def trace_user_id(user_id: object):
    """Attach the application's opaque user UUID to model calls in this work unit."""
    normalized = str(user_id or "").strip()
    if not normalized or len(normalized) > 200 or not normalized.isascii():
        yield
        return
    token = _current_user_id.set(normalized)
    try:
        yield
    finally:
        _current_user_id.reset(token)


def trace_metadata() -> dict[str, str] | None:
    """Langfuse's OpenAI integration reads this reserved metadata key.

    Return None when tracing is inactive so the standard OpenAI client path
    does not send Langfuse-specific metadata to an LLM provider.
    """
    if not (_configured and _enabled):
        return None
    metadata = {}
    session_id = _current_session_id.get()
    user_id = _current_user_id.get()
    if session_id:
        metadata["langfuse_session_id"] = session_id
    if user_id:
        metadata["langfuse_user_id"] = user_id
    return metadata or None


def trace_call(name: str) -> dict[str, Any]:
    """Langfuse's name and session of one model call: `create(**trace_call("score-lead"), ...)`. Empty without
    tracing, because the standard OpenAI client refuses arguments it does not know."""
    return {"name": name, "metadata": trace_metadata()} if tracing_enabled() else {}


def tracing_enabled() -> bool:
    """Whether this process uses the Langfuse OpenAI integration."""
    return _configured and _enabled


def langfuse_prompt_kwargs(prompt: Any) -> dict[str, Any]:
    """Link a managed prompt to its OpenAI generation when tracing is enabled."""
    if prompt is not None and _configured and _enabled:
        return {"langfuse_prompt": prompt}
    return {}


def ticket_trace_session(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Use the ticket ID as a session across ticket-worker stages."""
    @wraps(fn)
    async def wrapped(job, *args, **kwargs):
        service = kwargs.get("service") or (args[0] if args else None)
        user = None
        if service is not None:
            row = await service.db(
                lambda conn: conn.execute(
                    "SELECT user_id FROM app.tickets WHERE ticket_id = %s", (job["key"],)
                ).fetchone()
            )
            user = row["user_id"] if row else None
        with trace_session(f"ticket:{job['key']}"), trace_user_id(user):
            return await fn(job, *args, **kwargs)
    return wrapped


def company_trace_session(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Group model calls that make up one independent company-data job."""
    @wraps(fn)
    async def wrapped(*args, **kwargs):
        job = next((arg for arg in args if isinstance(arg, dict) and "key" in arg), kwargs.get("job"))
        if job is None:
            return await fn(*args, **kwargs)
        with trace_session(f"company:{job['key']}"):
            return await fn(*args, **kwargs)
    return wrapped


__all__ = [
    "AsyncOpenAI", "OpenAI", "company_trace_session", "langfuse_prompt_kwargs", "ticket_trace_session",
    "trace_metadata", "trace_session", "trace_user_id", "tracing_enabled",
]
