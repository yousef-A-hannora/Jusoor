"""SearXNG search tool with caching, pacing, and engine-suspension handling."""

import hashlib
import json
import sqlite3
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from threading import Lock
from typing import Protocol

import requests

from agents.enricher.rules.urls import resolve


@dataclass
class SearchHit:
    url: str
    title: str
    snippet: str
    engine: str = ""
    provenance: dict = field(default_factory=dict)


@dataclass
class SearchResponse:
    query: str
    hits: list[SearchHit] = field(default_factory=list)
    cached: bool = False
    unavailable: bool = False
    error: str | None = None
    unresolved: list[dict] = field(default_factory=list)
    engine_errors: list = field(default_factory=list)


class QueryCache(Protocol):
    def get(self, key: str) -> list[dict] | None: ...
    def set(self, key: str, query: str, results: list[dict]) -> None: ...


class SqliteQueryCache:
    """Lightweight local query cache so dev/eval never hammers SearXNG."""

    def __init__(self, path: str | Path = "data/enricher/query_cache.sqlite"):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS query_cache (
                cache_key TEXT PRIMARY KEY,
                query TEXT NOT NULL,
                results_json TEXT NOT NULL,
                fetched_at REAL NOT NULL
            )
            """
        )
        self._conn.commit()

    def get(self, key: str) -> list[dict] | None:
        row = self._conn.execute(
            "SELECT results_json FROM query_cache WHERE cache_key = ?", (key,)
        ).fetchone()
        return json.loads(row[0]) if row else None

    def set(self, key: str, query: str, results: list[dict]) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO query_cache (cache_key, query, results_json, fetched_at) VALUES (?, ?, ?, ?)",
            (key, query, json.dumps(results, ensure_ascii=False), time.time()),
        )
        self._conn.commit()


class SearxngSearchTool:
    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8888",
        pause_seconds: float = 1.5,
        timeout: int = 20,
        cache: QueryCache | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self._lock = Lock()
        self.http = requests.Session()
        self.pause_seconds = pause_seconds
        self.timeout = timeout
        self.cache = cache
        self._last_call = 0.0
        self._consecutive_failures = 0

    @staticmethod
    def _cache_key(query: str, language: str | None, page: int) -> str:
        raw = f"startpage-yahoo-bing|{query.strip().lower()}|{language or ''}|{page}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def search(self, query: str, *, language: str | None = None, page: int = 1) -> SearchResponse:
        # One shared pacing clock, connection pool and SQLite connection.
        with self._lock:
            return self._search(query, language, page)

    def _search(self, query: str, language: str | None, page: int) -> SearchResponse:
        key = self._cache_key(query, language, page)
        if self.cache is not None:
            cached = self.cache.get(key)
            if cached is not None:
                hits = [SearchHit(**item) for item in cached]
                return SearchResponse(query=query, hits=hits, cached=True)

        if self._consecutive_failures >= 3:
            if time.monotonic() - self._last_call < 60:
                return SearchResponse(query=query, unavailable=True, error="searxng circuit open")
            self._consecutive_failures = 0

        elapsed = time.monotonic() - self._last_call
        if elapsed < self.pause_seconds:
            time.sleep(self.pause_seconds - elapsed)

        params: dict[str, str | int] = {
            "q": query, "format": "json", "pageno": page, "engines": "startpage,yahoo,bing"
        }
        if language:
            params["language"] = language

        try:
            self._last_call = time.monotonic()
            self.http.cookies.clear()
            resp = self.http.get(f"{self.base_url}/search", params=params, timeout=self.timeout)
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
                raise ValueError("invalid SearXNG response")
        except Exception as exc:
            self._consecutive_failures += 1
            return SearchResponse(query=query, unavailable=True, error=f"{type(exc).__name__}: {exc}")

        self._consecutive_failures = 0
        raw_results = payload.get("results") or []
        errors = payload.get("unresponsive_engines") or []
        hits, unresolved, seen = [], [], set()
        for item in raw_results:
            if not isinstance(item, dict):
                continue
            engine = str(item.get("engine") or "")
            info = resolve(item.get("url"), provider=engine)
            if not info.canonical_url:
                unresolved.append(asdict(info))
                continue
            if info.canonical_url not in seen:
                seen.add(info.canonical_url)
                hits.append(
                    SearchHit(
                        info.canonical_url,
                        str(item.get("title") or "").strip(),
                        str(item.get("content") or "").strip(),
                        engine,
                        asdict(info),
                    )
                )
        if not hits and errors:
            return SearchResponse(
                query,
                unavailable=True,
                error="upstream_unavailable",
                engine_errors=errors,
                unresolved=unresolved,
            )
        if self.cache is not None and not errors and not unresolved:
            self.cache.set(key, query, [asdict(h) for h in hits])

        return SearchResponse(
            query=query, hits=hits, cached=False, unresolved=unresolved, engine_errors=errors
        )
