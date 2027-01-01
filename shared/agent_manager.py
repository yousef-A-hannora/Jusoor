"""Dynamic subprocess manager and resource auto-scaler for the four 24/7 background agents."""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
from contextlib import suppress
from typing import Any

from shared import admin
from shared.config import COLLECTOR_DIR, ROOT
from shared.db.setup import connect

logger = logging.getLogger("jusoor.agent_manager")


def spawner_enabled() -> bool:
    """Whether this API process should spawn/terminate local OS subprocesses for the 24/7 agents."""
    has_dsn = bool((os.environ.get("JUSOOR_PG_DSN") or "").strip())
    if not has_dsn:
        return False
    mode = (os.environ.get("JUSOOR_AGENT_SPAWNER") or "auto").strip().lower()
    if mode in ("0", "false", "off", "no"):
        return False
    if mode in ("1", "true", "on", "yes"):
        return True
    # 'auto': active whenever local auto-workers are enabled (disabled in unit tests & separate-container Docker setups)
    return os.environ.get("JUSOOR_AUTO_WORKERS", "1").strip() == "1"


def _agent_command(agent_name: str, slot_index: int) -> tuple[list[str], str, dict[str, str]]:
    env = dict(os.environ)
    env["JUSOOR_MANAGED_WORKER"] = "1"
    if agent_name == "collector":
        cmd = [sys.executable, "-m", "harness.collector", "run", "--minutes", "1440"]
        if slot_index > 0:
            # Extra collector instances crawl & process staged records in parallel without duplicating SearXNG discovery
            cmd.append("--no-discover")
        existing_pp = env.get("PYTHONPATH", "")
        col_path = str(COLLECTOR_DIR)
        root_path = str(ROOT)
        parts = [col_path, root_path] + ([existing_pp] if existing_pp else [])
        env["PYTHONPATH"] = os.pathsep.join(parts)
        return cmd, col_path, env
    module_map = {
        "enricher": "agents.enricher.service",
        "signal_collector": "agents.signal_collector.service",
        "embedder": "agents.embedder.service",
    }
    return [sys.executable, "-m", module_map[agent_name]], str(ROOT), env


async def _terminate_proc(agent_name: str, proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        await asyncio.to_thread(proc.wait, 5)
    except subprocess.TimeoutExpired:
        logger.warning("Managed %s (pid=%s) did not exit in 5s; killing.", agent_name, proc.pid)
        with suppress(OSError):
            proc.kill()
        with suppress(Exception):
            await asyncio.to_thread(proc.wait, 2)
    except OSError:
        pass


class AgentProcessManager:
    """Reconciles running 24/7 agent subprocesses with work.agent_control and system resources."""

    def __init__(self) -> None:
        self._procs: dict[str, list[subprocess.Popen]] = {name: [] for name in admin.AGENT_NAMES}
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._stopping = False

    def status(self) -> dict[str, Any]:
        processes: dict[str, list[int]] = {}
        for name in admin.AGENT_NAMES:
            alive = [p for p in self._procs[name] if p.poll() is None]
            self._procs[name] = alive
            processes[name] = [p.pid for p in alive]
        return {
            "spawner_enabled": spawner_enabled(),
            "processes": processes,
        }

    async def start(self) -> None:
        self._stopping = False
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stopping = True
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        async with self._lock:
            to_stop = [
                (name, proc)
                for name, plist in self._procs.items()
                for proc in plist
            ]
            for name in admin.AGENT_NAMES:
                self._procs[name] = []
        if to_stop:
            await asyncio.gather(*(_terminate_proc(name, proc) for name, proc in to_stop))

    async def _loop(self) -> None:
        while not self._stopping:
            try:
                await self.reconcile()
            except Exception as exc:
                logger.warning("AgentProcessManager reconcile error: %r", exc)
            await asyncio.sleep(10.0)

    def _read_targets(self) -> tuple[dict[str, int], dict[str, int]]:
        with connect() as conn:
            control = admin.get_agent_control(conn, use_cache=False)
            targets = admin.resolve_target_instances(control)
            active = admin.active_instances_by_agent(conn)
            external = {
                name: sum(1 for w in active.get(name, []) if not w.get("managed"))
                for name in admin.AGENT_NAMES
            }
            return targets, external

    async def reconcile(self) -> dict[str, Any]:
        if not spawner_enabled():
            # Still prune any previously spawned processes if spawner was turned off
            async with self._lock:
                for name in admin.AGENT_NAMES:
                    while self._procs[name]:
                        proc = self._procs[name].pop()
                        await _terminate_proc(name, proc)
            return self.status()

        async with self._lock:
            targets, external = await asyncio.to_thread(self._read_targets)
            for name in admin.AGENT_NAMES:
                # Prune exited subprocesses
                self._procs[name] = [p for p in self._procs[name] if p.poll() is None]
                desired_local = max(0, targets.get(name, 0) - external.get(name, 0))
                current_local = len(self._procs[name])

                # Scale down excess processes
                while len(self._procs[name]) > desired_local:
                    proc = self._procs[name].pop()
                    logger.info("Scaling down %s subprocess (pid=%s)", name, proc.pid)
                    await _terminate_proc(name, proc)

                # Scale up missing processes
                for idx in range(current_local, desired_local):
                    cmd, cwd, env = _agent_command(name, idx)
                    try:
                        proc = subprocess.Popen(cmd, cwd=cwd, env=env)
                        self._procs[name].append(proc)
                        logger.info("Started %s instance #%d (pid=%s)", name, idx + 1, proc.pid)
                    except OSError as exc:
                        logger.error("Failed to start %s instance #%d: %s", name, idx + 1, exc)
                        break
        return self.status()


manager = AgentProcessManager()
