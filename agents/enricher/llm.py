"""One synchronous provider session shared by the judge and extractor."""
import hashlib
import json
import logging
import sqlite3
import time
from threading import Lock, local
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Any


logger = logging.getLogger("jusoor.enricher.llm")
TIMEOUT = 90             # seconds, as long as the gateway waits for Oracle
SLOW_IN_A_ROW = 3        # so many answers that did not come in time: nobody is there


class ProviderSession:
    def __init__(self, api_key: str, base_url: str | None, model: str):
        self.api_key = api_key
        self.base_url = base_url
        self.model = model
        self.client = None
        self.resume_at = 0.0
        self._slow = 0
        self._local = local()
        self._provider_lock = Lock()
        self.cache_path: Path | None = None
        self.cache_ttl = 0
        self._prune_at = 0.0

    @property
    def usage(self) -> Counter[str]:
        if not hasattr(self._local, "usage"):
            self._local.usage = Counter()
        return self._local.usage

    def cached(self, stage: str, prompt: str, sources: list) -> tuple[str | None, dict | None]:
        """Bind source IDs to the exact ordered inputs. Never persist prompts or keys."""
        if not self.cache_path or self.cache_ttl <= 0:
            return None, None
        data = json.dumps([self.base_url, self.model, stage, prompt, sources], sort_keys=True)
        key = hashlib.sha256(data.encode()).hexdigest()
        try:
            with closing(sqlite3.connect(self.cache_path, timeout=0.5)) as db:
                db.execute("CREATE TABLE IF NOT EXISTS evidence (key TEXT PRIMARY KEY, created REAL, result TEXT)")
                row = db.execute("SELECT result FROM evidence WHERE key=? AND created>?",
                                 (key, time.time() - self.cache_ttl)).fetchone()
                if row:
                    result = json.loads(row[0])
                    if isinstance(result, dict) and result:
                        self.usage[stage + "_cache_hits"] += 1
                        return key, result
        except (sqlite3.Error, ValueError):
            self.usage["cache_errors"] += 1
        return key, None

    def remember(self, key: str | None, result: dict) -> None:
        if not key or not result or not self.cache_path:
            return
        try:
            with closing(sqlite3.connect(self.cache_path, timeout=0.5)) as db:
                now = time.time()
                if now >= self._prune_at:
                    db.execute("DELETE FROM evidence WHERE created <= ?", (now - self.cache_ttl,))
                db.execute("INSERT OR REPLACE INTO evidence VALUES (?, ?, ?)",
                           (key, now, json.dumps(result)))
                db.commit()
                if now >= self._prune_at:
                    self._prune_at = now + 3600
        except sqlite3.Error:
            self.usage["cache_errors"] += 1

    def request(self, stage: str, prompt: str, *, langfuse_prompt=None) -> dict[str, Any]:
        # Serialize calls and recheck cooldown after waiting for an in-flight request.
        with self._provider_lock:
            return self._request(stage, prompt, langfuse_prompt=langfuse_prompt)

    def _request(self, stage: str, prompt: str, *, langfuse_prompt=None) -> dict[str, Any]:
        if time.monotonic() < self.resume_at:
            self.usage["quota_skips"] += 1
            return {}
        from openai import APIConnectionError, APIError, APIStatusError, APITimeoutError, RateLimitError
        from shared.tracing import OpenAI, langfuse_prompt_kwargs, trace_metadata, tracing_enabled

        if self.client is None:
            self.client = OpenAI(api_key=self.api_key, base_url=self.base_url, max_retries=0, timeout=TIMEOUT)
        self.usage[stage + "_calls"] += 1
        try:
            trace_kwargs = {}
            if tracing_enabled():
                trace_kwargs = {
                    "name": f"enrich-{stage}",
                    "metadata": trace_metadata(),
                    **langfuse_prompt_kwargs(langfuse_prompt),
                }
            response = self.client.chat.completions.create(
                **trace_kwargs,
                model=self.model, messages=[{"role": "user", "content": prompt}],
                response_format={"type": "json_object"}, temperature=0.0,
            )
            self._slow = 0
            usage = response.usage
            if usage is not None:
                self.usage["prompt_tokens"] += usage.prompt_tokens
                self.usage["completion_tokens"] += usage.completion_tokens
                details = getattr(usage, "prompt_tokens_details", None)
                cached_tokens = getattr(details, "cached_tokens", None)
                if cached_tokens:
                    self.usage["cached_prompt_tokens"] += cached_tokens
            else:
                self.usage["missing_usage"] += 1
            result = json.loads(response.choices[0].message.content or "")
            if not isinstance(result, dict):
                raise ValueError("Expected a JSON object")
            return result
        except RateLimitError as exc:
            retry = exc.response.headers.get("retry-after", "")
            delay = int(retry) if retry.isdecimal() else 300
            self.resume_at = time.monotonic() + max(1, delay)
            self.usage["rate_limits"] += 1
        except APITimeoutError:
            # One slow answer is one company's problem: it is put off, and the next one asks as usual.
            self._slow += 1
            self.usage["errors"] += 1
            self.usage["rate_limits"] += 1
            logger.warning("the LLM did not answer in %d seconds (%d in a row)", TIMEOUT, self._slow)
            if self._slow >= SLOW_IN_A_ROW:
                self._slow, self.resume_at = 0, time.monotonic() + 300
        except (APIError, ValueError, IndexError, TypeError) as exc:
            self.usage["errors"] += 1
            if isinstance(exc, APIConnectionError) or (isinstance(exc, APIStatusError) and exc.status_code in (401, 402, 403, 500, 502, 503)):
                self.resume_at = time.monotonic() + 300      # nobody there, or no money: the same as a used-up limit
                self.usage["rate_limits"] += 1
        return {}
