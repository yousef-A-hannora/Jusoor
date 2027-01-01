"""Continuous 24/7 enrichment worker loop with graceful shutdown."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import logging
import signal
import time

from agents.enricher.runtime.queue import PostgresJobQueue
from agents.enricher.workflow.adaptive import AdaptivePipeline
from shared.schemas.enrichment_schemas import EnrichmentJob

log = logging.getLogger("jusoor.enricher.worker")


class EnrichmentWorker:
    def __init__(
        self,
        queue: PostgresJobQueue,
        pipeline: AdaptivePipeline,
        *,
        batch_size: int = 2,
        concurrency: int = 1,
        poll_seconds: float = 2.0,
        max_attempts: int = 3,
    ):
        self.queue = queue
        self.pipeline = pipeline
        if concurrency < 1 or batch_size < 1:
            raise ValueError("concurrency and batch_size must be positive")
        self.concurrency = concurrency
        self.batch_size = batch_size
        self.poll_seconds = poll_seconds
        self.max_attempts = max_attempts
        self._stop = False

    def request_stop(self, *_args) -> None:
        log.info("shutdown requested; finishing current batch")
        self._stop = True

    def _process(self, job: EnrichmentJob) -> int:
        try:
            if self.pipeline.extractor.session.resume_at > time.monotonic():
                self.queue.defer_quota(job.company_id, self.pipeline.extractor.session.resume_at - time.monotonic())
                return 0
            res = self.pipeline.enrich(job)
            if "llm_rate_limited" in res.notes and res.new_level != "gold":
                self.queue.defer_quota(job.company_id, self.pipeline.extractor.session.resume_at - time.monotonic())
                return 0
            self.queue.complete(job.company_id)
            log.info(
                "company_id=%s job_status=done candidate_status=%s candidate_level=%s->%s candidate_fields=%s seconds=%.2f",
                job.company_id,
                res.status,
                res.previous_level,
                res.new_level,
                sorted(res.filled),
                res.seconds,
            )
            return 1
        except Exception as exc:
            log.exception("company_id=%s failed", job.company_id)
            self.queue.fail(job.company_id, f"{type(exc).__name__}: {exc}", max_attempts=self.max_attempts)
            return 0

    def _drain(self, pool: ThreadPoolExecutor, limit: int | None) -> int:
        """Only lease jobs that can start immediately. Drain claims on stop."""
        pending = set()
        processed = 0
        while pending or ((limit is None or limit > 0) and not self._stop):
            slots = min(self.batch_size if limit is None else limit, self.concurrency - len(pending))
            if slots > 0 and not self._stop and self.pipeline.extractor.session.resume_at <= time.monotonic():
                jobs = self.queue.claim(limit=slots)
                if limit is not None:
                    limit = limit - len(jobs) if len(jobs) == slots else 0
                pending.update(pool.submit(self._process, job) for job in jobs)
            if not pending:
                break
            timeout = self.poll_seconds if limit is None and len(pending) < self.concurrency and not self._stop else None
            done, pending = wait(pending, timeout=timeout, return_when=FIRST_COMPLETED)
            processed += sum(task.result() for task in done)
        return processed

    def run_once(self, limit: int | None = None) -> int:
        with ThreadPoolExecutor(max_workers=self.concurrency) as pool:
            return self._drain(pool, self.batch_size if limit is None else limit)

    def run_forever(self) -> None:
        signal.signal(signal.SIGINT, self.request_stop)
        signal.signal(signal.SIGTERM, self.request_stop)
        log.info("enricher worker started (batch_size=%d, concurrency=%d)", self.batch_size, self.concurrency)
        with ThreadPoolExecutor(max_workers=self.concurrency) as pool:
            while not self._stop:
                count = self._drain(pool, None)
                if count == 0 and not self._stop:
                    time.sleep(self.poll_seconds)
        log.info("enricher worker stopped")
