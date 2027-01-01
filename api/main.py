"""The web server: the API, the website (folder web/), and optional managed local workers."""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, Request, Response
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from api.admin import route as admin_route
from api.demo import route as demo_route
from api.live import route as live_route
from api.odoo import route as odoo_route
from api.routes import route
from api.tickets import route as tickets_route
from shared import admin as admin_module, agent_manager
from shared.db.setup import connect

load_dotenv()

logger = logging.getLogger("jusoor.api")

_DEFAULT_WORKER_MODULES = (
    "workflow.ticket_worker",
    "agents.scorer.service",
)
_ALLOWED_WORKER_MODULES = frozenset({
    *_DEFAULT_WORKER_MODULES,
    "agents.signal_collector.service",
    "agents.enricher.service",
    "agents.embedder.service",
})
_MAX_WORKER_RESTARTS = 5


def _should_auto_start_workers() -> bool:
    enabled = os.environ.get("JUSOOR_AUTO_WORKERS", "1").strip() == "1"
    has_dsn = bool((os.environ.get("JUSOOR_PG_DSN") or "").strip())
    return enabled and has_dsn


def _worker_modules() -> list[str]:
    raw = (os.environ.get("JUSOOR_AUTO_WORKERS_LIST") or "").strip()
    if not raw:
        return list(_DEFAULT_WORKER_MODULES)
    mods: list[str] = []
    for item in raw.split(","):
        mod = item.strip()
        if mod in _ALLOWED_WORKER_MODULES and mod not in mods:
            mods.append(mod)
        elif mod:
            logger.warning("Ignoring disallowed worker module in JUSOOR_AUTO_WORKERS_LIST: %s", mod)
    return mods


async def _stop_proc(mod: str, proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        await asyncio.to_thread(proc.wait, 5)
    except subprocess.TimeoutExpired:
        logger.warning("Worker %s did not exit in 5s; killing.", mod)
        with suppress(OSError):
            proc.kill()
        with suppress(Exception):
            await asyncio.to_thread(proc.wait, 2)
    except OSError:
        pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    procs: dict[str, subprocess.Popen] = {}
    restarts: dict[str, int] = {}
    supervisor: asyncio.Task | None = None

    if (os.environ.get("JUSOOR_PG_DSN") or "").strip():
        try:
            def _bootstrap_admin() -> None:
                with connect() as conn:
                    admin_module.seed_admin(conn)

            await asyncio.to_thread(_bootstrap_admin)
        except Exception as exc:
            logger.warning("Admin schema/seed bootstrap skipped: %s", exc)

    if _should_auto_start_workers():
        modules = _worker_modules()
        for mod in modules:
            try:
                procs[mod] = subprocess.Popen([sys.executable, "-m", mod])
                restarts[mod] = 0
                logger.info("Auto-started worker %s (pid=%s)", mod, procs[mod].pid)
            except OSError as exc:
                logger.error("Failed to start worker %s: %s", mod, exc)

        async def _supervise() -> None:
            while True:
                await asyncio.sleep(10)
                for mod, proc in list(procs.items()):
                    code = proc.poll()
                    if code is None:
                        continue
                    count = restarts.get(mod, 0)
                    if count >= _MAX_WORKER_RESTARTS:
                        logger.error("Worker %s exited (code=%s); max restarts reached.", mod, code)
                        continue
                    restarts[mod] = count + 1
                    logger.warning(
                        "Worker %s exited (code=%s); restarting (%d/%d).",
                        mod, code, restarts[mod], _MAX_WORKER_RESTARTS,
                    )
                    try:
                        procs[mod] = subprocess.Popen([sys.executable, "-m", mod])
                    except OSError as exc:
                        logger.error("Failed to restart worker %s: %s", mod, exc)

        if procs:
            supervisor = asyncio.create_task(_supervise())

    if agent_manager.spawner_enabled():
        await agent_manager.manager.start()

    try:
        yield
    finally:
        await agent_manager.manager.stop()
        if supervisor is not None:
            supervisor.cancel()
            with suppress(asyncio.CancelledError):
                await supervisor
        for mod, proc in list(procs.items()):
            await _stop_proc(mod, proc)


app = FastAPI(title="Jusoor", lifespan=lifespan)
app.include_router(route)
app.include_router(tickets_route)
app.include_router(live_route)
app.include_router(admin_route)
app.include_router(odoo_route)
app.include_router(demo_route)


@app.get("/metrics", include_in_schema=False)
def metrics(request: Request) -> Response:
    """For Prometheus, inside Docker. Caddy adds X-Forwarded-For to everything from the internet: for that it is not there."""
    if "x-forwarded-for" in request.headers:
        return Response(status_code=404)
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


app.mount("/", StaticFiles(directory=Path(__file__).resolve().parents[1] / "web", html=True), name="web")
