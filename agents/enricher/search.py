"""The web search of the enricher: one function, so the way it works can change without touching the enricher.

Not connected yet (a teammate is building it). Until then the enricher works on the companies whose website is known."""

from dataclasses import dataclass


@dataclass
class SearchResult:
    url: str
    title: str
    snippet: str


async def search_company(name: str, country: str, city: str | None, phone: str | None) -> list[SearchResult]:
    raise NotImplementedError("the company search is not connected yet")
