"""One synchronous provider session shared by the judge and extractor."""

import hashlib
import json
import random
import sqlite3
import time
from collections import Counter
from contextlib import closing
from pathlib import Path
from threading import Lock, local
from typing import Any
from urllib.parse import urlsplit


class ProviderSession:
    def __init__(self, api_key: str, base_url: str | None, model: str):
        self.api_key = api_key
        self.base_url = base_url
        self.model = model
        self.client = None
        self.resume_at = 0.0
        self._local = local()
        self._provider_lock = Lock()
        self.cache_path: Path | None = None
        self.cache_ttl = 0
        self._prune_at = 0.0
        self.retries = 0
        self.max_calls = 4
        self.failures = 0
        self.fallback = None

    @property
    def calls(self):
        if not hasattr(self._local, "calls"):
            self._local.calls = []
        return self._local.calls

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
                db.execute(
                    "CREATE TABLE IF NOT EXISTS evidence (key TEXT PRIMARY KEY, created REAL, result TEXT)"
                )
                row = db.execute(
                    "SELECT result FROM evidence WHERE key=? AND created>?",
                    (key, time.time() - self.cache_ttl),
                ).fetchone()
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
                db.execute("INSERT OR REPLACE INTO evidence VALUES (?, ?, ?)", (key, now, json.dumps(result)))
                db.commit()
                if now >= self._prune_at:
                    self._prune_at = now + 3600
        except sqlite3.Error:
            self.usage["cache_errors"] += 1

    def request(self, stage: str, prompt: str, *, langfuse_prompt=None) -> dict[str, Any]:
        previous = len(self.calls)
        result = self._attempt(stage, prompt, langfuse_prompt=langfuse_prompt)
        if not self.fallback or result or len(self.calls) >= self.max_calls:
            return result
        if len(self.calls) > previous and not self.calls[-1]["error"]:
            return result
        other = self.fallback
        other.calls.clear()
        other.usage.clear()
        result = other._attempt(
            stage, prompt, limit=self.max_calls - len(self.calls), langfuse_prompt=langfuse_prompt
        )
        self.calls.extend(other.calls)
        self.usage.update(other.usage)
        return result

    def _attempt(self, stage: str, prompt: str, *, limit=None, langfuse_prompt=None) -> dict[str, Any]:
        # Serialize calls and recheck cooldown after waiting for an in-flight request.
        with self._provider_lock:
            for attempt in range(1 + max(0, min(self.retries, 2))):
                if len(self.calls) >= (self.max_calls if limit is None else min(self.max_calls,limit)):
                    self.usage["budget_skips"] += 1
                    return {}
                if time.monotonic() < self.resume_at:
                    self.usage["quota_skips"] += 1
                    return {}
                event = dict(
                    model=self.model,
                    provider=urlsplit(self.base_url or "").hostname,
                    purpose=stage,
                    retry=attempt,
                    prompt=None,
                    completion=None,
                    tokens=None,
                    error=None,
                )
                self.calls.append(event)
                start = time.monotonic()
                result = self._request(stage, prompt, langfuse_prompt=langfuse_prompt)
                event["latency_ms"] = round((time.monotonic() - start) * 1000, 3)
                if not event["error"]:
                    self.failures = 0
                    return result
                self.failures += 1
                if self.failures >= 3:
                    self.resume_at = max(self.resume_at, time.monotonic() + 60)
                    self.failures = 0
                if (
                    event["error"] not in {"timeout", "unavailable", "invalid_json"}
                    or attempt >= self.retries
                ):
                    return {}
                time.sleep(0.4 * 2**attempt + random.uniform(0, 0.25))
            return {}

    def _request(self, stage: str, prompt: str, *, langfuse_prompt=None) -> dict[str, Any]:
        if time.monotonic() < self.resume_at:
            self.usage["quota_skips"] += 1
            return {}
        from openai import APIConnectionError, APIError, RateLimitError
        from shared.tracing import OpenAI, langfuse_prompt_kwargs, trace_call

        if self.client is None:
            try:
                self.client = OpenAI(api_key=self.api_key, base_url=self.base_url, max_retries=0, timeout=30)
            except (TypeError, ValueError, RuntimeError):
                self.calls[-1]["error"]="configuration"
                self.usage["errors"]+=1
                return {}
        self.usage[stage + "_calls"] += 1
        try:
            response = self.client.chat.completions.create(
                **trace_call(f"enrich-{stage}"),
                **langfuse_prompt_kwargs(langfuse_prompt),
                model=self.model,
                messages=[{"role": "user", "content": prompt}],
                response_format={"type": "json_object"},
                temperature=0.0,
            )
            usage = response.usage
            if usage is not None and usage.prompt_tokens is not None and usage.completion_tokens is not None:
                self.calls[-1].update(
                    prompt=usage.prompt_tokens,
                    completion=usage.completion_tokens,
                    tokens=usage.prompt_tokens + usage.completion_tokens,
                )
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
            self.calls[-1]["error"] = "rate_limit"
            retry = exc.response.headers.get("retry-after", "")
            from agents.enricher.integrations.fetcher import retry_after
            delay = retry_after(retry) if retry else 300
            self.resume_at = time.monotonic() + max(1, delay)
            self.usage["rate_limits"] += 1
        except (APIError, ValueError, IndexError, TypeError, AttributeError) as exc:
            code = getattr(exc, "status_code", None)
            self.calls[-1]["error"] = (
                "authentication"
                if code in (401, 403)
                else "context_or_request"
                if code in (400, 413, 422)
                else "timeout"
                if "Timeout" in type(exc).__name__
                else "unavailable"
                if isinstance(exc, APIError)
                else "invalid_json"
            )
            self.usage["errors"] += 1
            if isinstance(exc, APIConnectionError) or code in (401, 402, 403, 500, 502, 503):
                self.resume_at = time.monotonic() + 300
                self.usage["rate_limits"] += 1
        return {}
