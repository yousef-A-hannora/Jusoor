"""Starts and stops workers by free memory (spec 5.5).

Every TICK seconds: read free memory and load; keep RESERVE_MB for PostgreSQL, SearXNG and the OS; start workers
while they fit and there are more sites with work than workers; under pressure stop browser workers first.
HTTP workers share Scrapling MCP clients (HTTP_PER_CLIENT workers per client); a browser worker has its own client.
The pipeline runs in the same process, one writer, every PIPELINE_EVERY seconds."""

import asyncio
import os
import time

import psutil

from harness import config, sources, storage
from harness.collector import control, db, discovery, frontier, pipeline
from harness.collector.worker import Worker
from harness.scrapling_mcp import ScraplingClient

CONFIG = {
    "reserve_mb": float(os.environ.get("JUSOOR_RESERVE_MB", "1300")),
    "tick": float(os.environ.get("JUSOOR_TICK", "30")),
    "pressure_check": 5.0,
    "max_http": int(os.environ.get("JUSOOR_MAX_HTTP", "20")),
    "max_browser": int(os.environ.get("JUSOOR_MAX_BROWSER", "2")),
    "load_cap": 1.8 * max(1, (os.cpu_count() or 2)) / 2,
    "cost_http_mb": 60.0,          # replaced by a measurement once the first client runs
    "cost_browser_mb": 450.0,
    "http_per_client": 4,
    "pipeline_every": 20.0,
}


STOP_WAIT = 90.0          # seconds a stopping worker may take to finish its page
REDISCOVER = float(os.environ.get("JUSOOR_REDISCOVER_SECONDS", "60"))
BUDGET_MARGIN_MB = 20.0  # start no run with less than this left in data/


def plan(avail_mb, load, ready_http, ready_browser, n_http, n_browser, cost_http, cost_browser, cfg=CONFIG):
    """How many workers to add (+) or stop (-): (d_http, d_browser). Pure, tested."""
    free = avail_mb - cfg["reserve_mb"]
    if free < 0:
        if n_browser > 0:
            return 0, -1
        if n_http > 0:
            return -1, 0
        return 0, 0
    if load > cfg["load_cap"]:
        return 0, 0
    add_http = max(0, min(ready_http - n_http, int(free // cost_http), cfg["max_http"] - n_http))
    free -= add_http * cost_http
    add_browser = max(0, min(ready_browser - n_browser, int(free // cost_browser), cfg["max_browser"] - n_browser))
    return add_http, add_browser


def memory_mb():
    return psutil.virtual_memory().available / (1024 * 1024)


def load_avg():
    try:
        return psutil.getloadavg()[0]
    except (AttributeError, OSError):
        return 0.0


def process_tree_mb(pid):
    try:
        proc = psutil.Process(pid)
        total = proc.memory_info().rss
        for child in proc.children(recursive=True):
            total += child.memory_info().rss
        return total / (1024 * 1024)
    except psutil.Error:
        return 0.0


class Supervisor:
    def __init__(self, dsn=None, cfg=CONFIG, log=print):
        self.dsn = dsn
        self.cfg = dict(cfg)
        self.log = log
        self.stats = {}
        self.http = []          # (worker, task, client)
        self.browser = []
        self.clients = []       # [client, users]
        self.holders = {}       # id(client) -> (its task, close event, its process ids)
        self.specs = sources.load_sources()
        self.conn = db.connect(dsn)
        self.timeline = []
        self.worker_id = control.make_worker_id("collector")
        self.managed = os.environ.get("JUSOOR_MANAGED_WORKER") == "1"

    async def _hold_client(self, ready, close):
        """Owns one Scrapling MCP client from start to end in its own task: the MCP stdio context must be entered
        and exited in the same task, and a hang or error while closing must not reach the main loop."""
        try:
            async with ScraplingClient() as client:
                ready.set_result(client)
                await close.wait()
        except BaseException as error:
            if not ready.done():
                ready.set_exception(error)
            if isinstance(error, asyncio.CancelledError):
                raise

    async def new_client(self):
        before = {p.pid for p in psutil.Process().children(recursive=True)}
        ready, close = asyncio.get_running_loop().create_future(), asyncio.Event()
        holder = asyncio.create_task(self._hold_client(ready, close))
        client = await ready
        after = psutil.Process().children(recursive=True)
        new = [p.pid for p in after if p.pid not in before]
        self.holders[id(client)] = (holder, close, new)
        if new and not self.stats.get("client_mb"):
            self.stats["client_mb"] = round(sum(process_tree_mb(pid) for pid in new), 1)
            self.cfg["cost_http_mb"] = max(30.0, self.stats["client_mb"] / self.cfg["http_per_client"] + 20)
        return client

    async def http_client(self):
        for entry in self.clients:
            if entry[1] < self.cfg["http_per_client"]:
                entry[1] += 1
                return entry[0]
        client = await self.new_client()
        self.clients.append([client, 1])
        return client

    async def start(self, browser):
        client = await self.new_client() if browser else await self.http_client()
        conn = await asyncio.to_thread(db.connect, self.dsn)
        pool = self.browser if browser else self.http
        worker = Worker(("b" if browser else "h") + str(len(pool) + 1), conn, client, browser, self.stats, self.specs)
        task = asyncio.create_task(worker.loop())
        pool.append((worker, task, client))

    async def close_client(self, client, wait=10.0):
        """Ask the client's task to close it; the stdio shutdown can hang on Windows, so after `wait` seconds the
        processes this client started are ended and only its own task is cancelled."""
        entry = self.holders.pop(id(client), None)
        if entry is None:
            return
        holder, close, pids = entry
        close.set()
        done, _ = await asyncio.wait({holder}, timeout=wait)
        if not done:
            for pid in pids:
                try:
                    proc = psutil.Process(pid)
                    for child in proc.children(recursive=True):
                        child.kill()
                    proc.kill()
                except psutil.Error:
                    pass
            holder.cancel()
            await asyncio.wait({holder}, timeout=5)
            self.stats["clients_killed"] = self.stats.get("clients_killed", 0) + 1
        if holder.done() and not holder.cancelled():
            holder.exception()                       # read it, so asyncio does not log "never retrieved"

    async def stop_one(self, browser):
        pool = self.browser if browser else self.http
        if not pool:
            return
        worker, task, client = pool.pop()
        worker.stop.set()
        done, _ = await asyncio.wait({task}, timeout=STOP_WAIT)     # finishes its current page first
        if not done:                                 # a page that hangs: give up on it (requeued next run)
            task.cancel()
            await asyncio.wait({task}, timeout=10)
            self.stats["workers_cancelled"] = self.stats.get("workers_cancelled", 0) + 1
        elif not task.cancelled() and task.exception() is not None:
            self.worker_died(task)
        try:
            worker.conn.close()
        except Exception:
            pass
        if browser:
            await self.close_client(client)
        else:
            for entry in self.clients:
                if entry[0] is client:
                    entry[1] -= 1

    def worker_died(self, task):
        self.stats["workers_died"] = self.stats.get("workers_died", 0) + 1
        self.stats["last_worker_error"] = repr(task.exception())[:300]
        self.log("supervisor: a worker stopped with an error: " + self.stats["last_worker_error"])

    async def remove_dead(self):
        """Workers whose task ended (an error) leave the pool, so the plan starts new ones."""
        for pool in (self.http, self.browser):
            for entry in list(pool):
                worker, task, client = entry
                if task.done():
                    pool.remove(entry)
                    if not task.cancelled() and task.exception() is not None:
                        self.worker_died(task)
                    try:
                        worker.conn.close()
                    except Exception:
                        pass
                    if pool is self.http:
                        for c in self.clients:
                            if c[0] is client:
                                c[1] -= 1
                    else:
                        await self.close_client(client)

    async def adjust(self):
        await self.remove_dead()
        allowed = await asyncio.to_thread(control.should_work, self.conn, self.worker_id)
        await asyncio.to_thread(
            control.heartbeat, self.conn, self.worker_id, "running" if allowed else "paused", self.managed
        )
        if not allowed:
            while self.browser:
                await self.stop_one(True)
            while self.http:
                await self.stop_one(False)
            return
        ready_http = await asyncio.to_thread(frontier.ready_count, self.conn, False)
        ready_browser = await asyncio.to_thread(frontier.ready_count, self.conn, True)
        avail, load = memory_mb(), load_avg()
        d_http, d_browser = plan(avail, load, ready_http, ready_browser, len(self.http), len(self.browser),
                                 self.cfg["cost_http_mb"], self.cfg["cost_browser_mb"], self.cfg)
        for _ in range(d_http):
            await self.start(False)
        for _ in range(d_browser):
            await self.start(True)
        if d_browser < 0:
            await self.stop_one(True)
        if d_http < 0:
            await self.stop_one(False)
        snapshot = {"t": round(time.time()), "free_mb": round(avail), "load": round(load, 2),
                    "ready_http": ready_http, "ready_browser": ready_browser,
                    "http": len(self.http), "browser": len(self.browser)}
        self.timeline.append(snapshot)
        self.log("supervisor: " + str(snapshot))

    async def pressure(self):
        if memory_mb() < self.cfg["reserve_mb"]:
            if self.browser:
                await self.stop_one(True)
            elif self.http:
                await self.stop_one(False)
            self.stats["pressure_stops"] = self.stats.get("pressure_stops", 0) + 1

    async def run_pipeline(self):
        counts = await asyncio.to_thread(pipeline.process, self.conn, 5000)
        for key, value in counts.items():
            self.stats["pipeline_" + key] = self.stats.get("pipeline_" + key, 0) + value
        return counts

    def budget_full(self, margin_mb=BUDGET_MARGIN_MB):
        """True (and the reason in stats) when data/ has less than margin_mb left: then no page is fetched."""
        status = storage.budget_status()
        if status["left_mb"] >= margin_mb:
            return False
        self.stats["budget_full"] = ("data budget reached: " + str(status["used_mb"]) + " MB used of "
                                     + str(status["limit_mb"]) + " MB")
        self.log("supervisor: DATA BUDGET FULL, nothing fetched: " + self.stats["budget_full"])
        return True

    async def run(self, minutes, discover=True, discovery_seconds=None, queries=40):
        end = time.time() + minutes * 60
        if discovery_seconds is None:
            discovery_seconds = max(90, min(900, minutes * 60 / 3))
        reset = await asyncio.to_thread(frontier.reset_running, self.conn)
        self.log("supervisor: start, " + str(reset) + " unfinished pages back in the queue")
        if self.budget_full():
            self.conn.close()
            return self.stats
        dconn = None

        async def start_discovery():
            nonlocal dconn
            dconn = await asyncio.to_thread(db.connect, self.dsn)
            deadline = min(end, time.time() + discovery_seconds)
            return asyncio.create_task(asyncio.to_thread(discovery.run, dconn, queries, 200, deadline, self.log))

        discovery_task = await start_discovery() if discover else None
        last_discovery = time.time()
        passes = []
        next_tick = next_pipeline = 0.0
        try:
            while time.time() < end:
                if self.stats.get("budget_full"):        # pages could not be saved: fetching more would waste them
                    self.log("supervisor: DATA BUDGET FULL, run stopped: " + self.stats["budget_full"])
                    break
                now = time.time()
                if now >= next_tick:
                    await self.adjust()
                    next_tick = now + self.cfg["tick"]
                if now >= next_pipeline:
                    await self.run_pipeline()
                    next_pipeline = now + self.cfg["pipeline_every"]
                if discovery_task is not None and discovery_task.done():
                    try:
                        passes.append(discovery_task.result())
                    except Exception as error:
                        passes.append({"error": repr(error)})
                    self.stats["discovery"] = passes[-1] if len(passes) == 1 else passes
                    self.log("discovery: " + str(passes[-1]))
                    discovery_task = None
                    dconn.close()
                    last_discovery = time.time()
                    next_tick = 0.0                      # new sites: plan workers now
                # the queue ran dry: look for more sites (at most every REDISCOVER seconds, not near the end)
                if (discover and discovery_task is None and self.timeline and self.timeline[-1]["ready_http"] == 0
                        and now - last_discovery > REDISCOVER and end - now > 120):
                    discovery_task = await start_discovery()
                await self.pressure()
                await asyncio.sleep(self.cfg["pressure_check"])
        finally:
            while self.browser:
                await self.stop_one(True)
            while self.http:
                await self.stop_one(False)
            for client, _users in self.clients:
                await self.close_client(client)
            if discovery_task is not None:
                self.log("supervisor: waiting for discovery to stop")
                try:
                    passes.append(await discovery_task)
                except Exception as error:
                    passes.append({"error": repr(error)})
                self.stats["discovery"] = passes[-1] if len(passes) == 1 else passes   # every pass, not only the last
                dconn.close()
            await self.run_pipeline()
            await asyncio.to_thread(control.remove_heartbeat, self.conn, self.worker_id)
        self.stats["max_http_workers"] = max([s["http"] for s in self.timeline] or [0])
        self.stats["max_browser_workers"] = max([s["browser"] for s in self.timeline] or [0])
        self.stats["min_free_mb"] = min([s["free_mb"] for s in self.timeline] or [0])
        self.conn.close()
        return self.stats


def status(conn):
    q = conn.execute
    return {
        "companies_by_level": {r["data_level"]: r["n"] for r in q(
            "SELECT data_level, count(*) AS n FROM core.companies GROUP BY 1 ORDER BY 1").fetchall()},
        "new_today_by_level": {r["data_level"]: r["n"] for r in q(
            "SELECT data_level, count(*) AS n FROM core.companies WHERE first_seen_at > now() - interval '1 day' "
            "GROUP BY 1 ORDER BY 1").fetchall()},
        "sites_by_status": {r["status"]: r["n"] for r in q(
            "SELECT status, count(*) AS n FROM crawl.sites GROUP BY 1 ORDER BY 1").fetchall()},
        "frontier_by_state": {r["state"]: r["n"] for r in q(
            "SELECT state, count(*) AS n FROM crawl.frontier GROUP BY 1 ORDER BY 1").fetchall()},
        "staged_results": {r["result"] or "waiting": r["n"] for r in q(
            "SELECT split_part(coalesce(result, ''), ':', 1) AS result, count(*) AS n FROM staging.records "
            "GROUP BY 1 ORDER BY 1").fetchall()},
        "rejected": q("SELECT count(*) AS n FROM meta.rejected_companies").fetchone()["n"],
        "free_memory_mb": round(memory_mb()),
        "delay_seconds": config.DELAY_SECONDS,
    }
