"""The loop every service runs: claim a job, work on it, save the result and finish the job in one transaction.

A handler is `async def handle(job, service) -> save` where `save(conn)` writes the result and puts the next jobs
(or None: nothing to save). It must not write anything else that matters, because a job can run twice when a worker
dies. No database transaction is open while a handler waits for a website or an LLM.
"""

import asyncio
import logging
import os
import signal
import socket
import time
import uuid

from shared import mq
from shared.db.setup import connect

logger = logging.getLogger("jusoor.service")
IDLE = 1.0            # seconds between two looks at an empty queue
HEARTBEAT = 180.0     # well inside the 10 minute lease
_MANAGED_247_NAMES = {
    "enricher": "enricher",
    "signal-collector": "signal_collector",
    "signal_collector": "signal_collector",
    "embedder": "embedder",
}


class Later(Exception):
    """Not possible now: try again after `seconds`, without counting an attempt."""

    def __init__(self, reason, seconds=3600):
        super().__init__(reason)
        self.seconds = seconds


class Service:
    def __init__(self, name, handlers, on_failed=None, every=None, slots=1, dsn=None):
        """handlers: {kind: handle}. on_failed: {kind: fn(conn, job, error)} when a job is given up.
        every: [(seconds, fn(conn))] housekeeping. slots: jobs at the same time in this process."""
        self.name = name
        self.handlers = handlers
        self.on_failed = on_failed or {}
        self.every = every or []
        self.slots = slots
        self.dsn = dsn
        self.worker = "-".join([name, socket.gethostname()[:20], str(os.getpid()), uuid.uuid4().hex[:6]])
        self.agent_role = _MANAGED_247_NAMES.get(name)
        self.host = socket.gethostname()[:60]
        self.pid = os.getpid()
        self.managed = os.environ.get("JUSOOR_MANAGED_WORKER") == "1"
        self.active_allowed = True
        self.conn = connect(dsn)
        self.lock = asyncio.Lock()
        self.stop = asyncio.Event()

    async def db(self, fn, *args):
        """fn(conn, *args) on this service's one connection, never two at the same time."""
        async with self.lock:
            return await asyncio.to_thread(self._call, fn, args)

    def _call(self, fn, args):
        if self.conn.closed or self.conn.broken:
            self.conn = connect(self.dsn)
        return fn(self.conn, *args)

    async def turn(self, limit):
        """Wait for our turn at an outside service, shared by all instances."""
        wait = await self.db(mq.turn, limit)
        if wait is None:
            raise Later("daily cap of " + limit + " used up")
        await asyncio.sleep(wait)

    async def run_one(self):
        """False when the queue is empty."""
        job = await self.db(mq.claim, self.handlers.keys(), self.worker)
        if job is None:
            return False
        beat = asyncio.create_task(self._heartbeat(job))
        try:
            save = await self.handlers[job["kind"]](job, self)
            await self.db(self._save, job, save)
        except Later as later:
            await self.db(mq.defer, job, later.seconds, str(later))
        except Exception as error:
            logger.warning("%s %s: %r", job["kind"], job["key"], error)
            await self.db(self._failed, job, repr(error))
        finally:
            beat.cancel()
        return True

    @staticmethod
    def _save(conn, job, save):
        with conn.transaction():
            if mq.finish(conn, job) and save:         # lease lost: another worker does it, save nothing
                save(conn)

    def _failed(self, conn, job, error):
        with conn.transaction():
            if mq.retry(conn, job, error) == "failed" and job["kind"] in self.on_failed:
                self.on_failed[job["kind"]](conn, job, error)

    async def _heartbeat(self, job):
        while True:
            await asyncio.sleep(HEARTBEAT)
            try:
                await self.db(mq.extend, job)
            except Exception as error:
                logger.warning("heartbeat: %r", error)

    def _reap(self, conn):
        with conn.transaction():
            for job in mq.reap(conn, self.handlers.keys()):
                if job["kind"] in self.on_failed:
                    self.on_failed[job["kind"]](conn, job, job["error"])
        mq.purge(conn)

    def _sync_control(self, conn):
        if not self.agent_role:
            return
        from shared import admin

        admin.record_heartbeat(
            conn,
            self.worker,
            self.agent_role,
            host=self.host,
            pid=self.pid,
            managed=self.managed,
            state="running" if self.active_allowed else "paused",
        )
        allowed = admin.instance_should_work(conn, self.worker, self.agent_role)
        if allowed != self.active_allowed:
            self.active_allowed = allowed
            admin.record_heartbeat(
                conn,
                self.worker,
                self.agent_role,
                host=self.host,
                pid=self.pid,
                managed=self.managed,
                state="running" if allowed else "paused",
            )

    async def _slot(self):
        while not self.stop.is_set():
            if self.agent_role and not self.active_allowed:
                await asyncio.sleep(2.0)
                continue
            try:
                busy = await self.run_one()
            except Exception as error:                # the database is away: the service waits for it
                logger.warning("%s: %r", self.name, error)
                await asyncio.sleep(5.0)
                continue
            if not busy:
                await asyncio.sleep(IDLE)

    async def _housekeeping(self):
        base = [(60, self._reap)]
        if self.agent_role:
            base.insert(0, (5, self._sync_control))
        tasks = [[seconds, fn, 0.0] for seconds, fn in [*base, *self.every]]
        while not self.stop.is_set():
            for task in tasks:
                if time.monotonic() >= task[2]:
                    if self.agent_role and not self.active_allowed and task[1] not in (self._sync_control, self._reap):
                        task[2] = time.monotonic() + min(task[0], 5.0)
                        continue
                    try:
                        await self.db(task[1])
                    except Exception as error:
                        logger.warning("%s housekeeping: %r", self.name, error)
                    task[2] = time.monotonic() + task[0]
            await asyncio.sleep(1.0)

    async def run(self):
        """Until SIGTERM / Ctrl+C; jobs in progress are finished first."""
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.stop.set)
            except NotImplementedError:               # Windows: Ctrl+C raises KeyboardInterrupt, the lease covers it
                pass
        logger.info("%s started, %d at a time", self.worker, self.slots)
        try:
            await asyncio.gather(self._housekeeping(), *(self._slot() for _ in range(self.slots)))
        finally:
            if self.agent_role:
                try:
                    from shared import admin
                    await self.db(admin.remove_heartbeat, self.worker)
                except Exception:
                    pass

    async def drain(self):
        """Work until the queue is empty (tests and one-off runs)."""
        async def slot():
            while await self.run_one():
                pass
        await asyncio.gather(*(slot() for _ in range(self.slots)))


def start(coroutine):
    """Entry point of a service process."""
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(name)s %(message)s")
    try:
        asyncio.run(coroutine)
    except KeyboardInterrupt:
        pass
