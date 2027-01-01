"""Read work.agent_control and publish work.agent_instances heartbeats inside the standalone collector package."""

import json
import os
import socket
import time
import uuid

_CACHE = None
_TTL = 3.0


def make_worker_id(prefix="collector"):
    return "-".join([prefix, socket.gethostname()[:20], str(os.getpid()), uuid.uuid4().hex[:6]])


def invalidate():
    global _CACHE
    _CACHE = None


def get(conn, use_cache=True):
    """Return {enabled, mode, target_country, target_category, instances} from work.agent_control."""
    global _CACHE
    now = time.monotonic()
    if use_cache and _CACHE is not None and now < _CACHE[0]:
        return dict(_CACHE[1])

    default = {
        "enabled": True,
        "mode": "database_enrichment",
        "target_country": None,
        "target_category": None,
        "instances": {},
    }
    try:
        reg = conn.execute("SELECT to_regclass('work.agent_control') AS t").fetchone()
        if not reg or reg["t"] is None:
            _CACHE = (now + _TTL, default)
            return dict(default)
        row = conn.execute("SELECT * FROM work.agent_control WHERE control_id = 1").fetchone()
    except Exception:
        return dict(default)

    if not row:
        _CACHE = (now + _TTL, default)
        return dict(default)

    raw_inst = row.get("instances")
    if isinstance(raw_inst, str):
        try:
            raw_inst = json.loads(raw_inst)
        except ValueError:
            raw_inst = {}

    mode = row.get("mode") or "database_enrichment"
    out = {
        "enabled": bool(row.get("enabled", True)),
        "mode": mode,
        "target_country": row.get("target_country") if mode == "country_enrichment" else None,
        "target_category": row.get("target_category") if mode == "category_enrichment" else None,
        "instances": raw_inst if isinstance(raw_inst, dict) else {},
    }
    _CACHE = (now + _TTL, out)
    return dict(out)


def heartbeat(conn, worker_id, state="running", managed=False):
    try:
        reg = conn.execute("SELECT to_regclass('work.agent_instances') AS t").fetchone()
        if not reg or reg["t"] is None:
            return
        conn.execute(
            """INSERT INTO work.agent_instances (worker_id, agent_name, host, pid, managed, state, heartbeat_at)
               VALUES (%s, 'collector', %s, %s, %s, %s, now())
               ON CONFLICT (worker_id) DO UPDATE
               SET state = EXCLUDED.state, pid = EXCLUDED.pid, heartbeat_at = now()""",
            (worker_id, socket.gethostname()[:60], os.getpid(), bool(managed), state),
        )
    except Exception:
        pass


def remove_heartbeat(conn, worker_id):
    try:
        reg = conn.execute("SELECT to_regclass('work.agent_instances') AS t").fetchone()
        if not reg or reg["t"] is None:
            return
        conn.execute("DELETE FROM work.agent_instances WHERE worker_id = %s", (worker_id,))
    except Exception:
        pass


def set_problem(conn, problem):
    """Show on the admin dashboard what is wrong with the collector; None: nothing is."""
    try:
        if conn.execute("SELECT to_regclass('work.agent_problems') AS t").fetchone()["t"] is None:
            return
        if problem is None:
            conn.execute("DELETE FROM work.agent_problems WHERE agent_name = 'collector'")
        else:
            conn.execute("""INSERT INTO work.agent_problems (agent_name, problem) VALUES ('collector', %s)
                            ON CONFLICT (agent_name) DO UPDATE SET problem = EXCLUDED.problem""", (str(problem)[:300],))
    except Exception:
        pass


def should_work(conn, worker_id):
    ctrl = get(conn, use_cache=False)
    if not ctrl["enabled"]:
        return False
    choice = ctrl["instances"].get("collector", "auto")
    if choice != "auto":
        try:
            target = int(choice)
        except (TypeError, ValueError):
            target = 1
        if target <= 0:
            return False
        try:
            rows = conn.execute(
                """SELECT worker_id FROM work.agent_instances
                   WHERE agent_name = 'collector' AND heartbeat_at >= now() - interval '90 seconds'
                   ORDER BY started_at ASC, worker_id ASC"""
            ).fetchall()
            ids = [r["worker_id"] for r in rows]
            if worker_id in ids and ids.index(worker_id) >= target:
                return False
        except Exception:
            pass
    return True
