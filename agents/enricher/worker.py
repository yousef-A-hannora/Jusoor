"""Continuous 24/7 enrichment worker loop with graceful shutdown."""

import logging
import signal
import time

from agents.enricher.pipeline import EnrichmentPipeline
from agents.enricher.queue import PostgresJobQueue

log = logging.getLogger("jusoor.enricher.worker")


class EnrichmentWorker:
    def __init__(
        self,
        queue: PostgresJobQueue,
        pipeline: EnrichmentPipeline,
        *,
        batch_size: int = 2,
        poll_seconds: float = 2.0,
        max_attempts: int = 3,
    ):
        self.queue = queue
        self.pipeline = pipeline
        self.batch_size = batch_size
        self.poll_seconds = poll_seconds
        self.max_attempts = max_attempts
        self._stop = False

    def request_stop(self, *_args) -> None:
        log.info("shutdown requested; finishing current batch")
        self._stop = True

    def run_once(self, limit: int | None = None) -> int:
        jobs = self.queue.claim(limit=limit or self.batch_size)
        processed = 0
        for job in jobs:
            try:
                res = self.pipeline.enrich(job)
                self.queue.complete(job.company_id)
                processed += 1
                log.info(
                    "company_id=%s status=%s level=%s->%s filled=%d seconds=%.2f",
                    job.company_id,
                    res.status,
                    res.previous_level,
                    res.new_level,
                    len(res.filled),
                    res.seconds,
                )
            except Exception as exc:
                log.exception("company_id=%s failed", job.company_id)
                self.queue.fail(job.company_id, f"{type(exc).__name__}: {exc}", max_attempts=self.max_attempts)
        return processed

    def run_forever(self) -> None:
        signal.signal(signal.SIGINT, self.request_stop)
        signal.signal(signal.SIGTERM, self.request_stop)
        log.info("enricher worker started (batch_size=%d)", self.batch_size)
        while not self._stop:
            count = self.run_once()
            if count == 0 and not self._stop:
                time.sleep(self.poll_seconds)
        log.info("enricher worker stopped")
