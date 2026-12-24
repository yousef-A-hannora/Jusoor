import hashlib
import os

from dotenv import load_dotenv
from openai import AsyncOpenAI, OpenAI

from shared.schemas.output_schemas import CompanyProfile

load_dotenv()


def build_company_document(
    company_name: str,
    industry: str | None = None,
    country: str | None = None,
    city: str | None = None,
    description: str | None = None,
    buying_signals: list[str] | None = None,
) -> str:
    """Build a compact semantic text representation of a gold.companies row."""
    parts = [company_name.strip()]
    if industry:
        parts.append(f"Industry: {industry.strip()}")
    loc = ", ".join(p.strip() for p in (city, country) if p and p.strip())
    if loc:
        parts.append(f"Location: {loc}")
    if description:
        parts.append(description.strip()[:600])
    if buying_signals:
        parts.append("Signals: " + "; ".join(buying_signals[:4]))
    return " | ".join(parts)


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def build_search_query(
    profile: CompanyProfile,
    target_categories: list[str],
    priority_keywords: list[str],
) -> str:
    """Build a semantic RAG query describing ideal B2B buyers for the supplier profile."""
    offerings_str = ", ".join(
        f"{o.name} ({o.category})" for o in profile.offerings[:6] if o.name
    )
    cats_str = ", ".join(target_categories[:10])
    kw_str = ", ".join(priority_keywords[:20])
    geo_str = ", ".join(
        ([profile.country] if profile.country else []) + profile.geography_served
    )
    parts = [
        f"B2B buyers and commercial customers for {profile.primary_domain} ({profile.business_model})."
    ]
    if offerings_str:
        parts.append(f"Supplier offerings: {offerings_str}.")
    if cats_str:
        parts.append(f"Target buyer industries: {cats_str}.")
    if kw_str:
        parts.append(f"Keywords: {kw_str}.")
    if geo_str:
        parts.append(f"Target regions: {geo_str}.")
    return " ".join(parts)


class SovereignEmbedder:
    """OpenAI-compatible embedding client for SovereignEG (`SovereignEG/embeddinggemma-300m`)."""

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
    ):
        self.api_key = api_key if api_key is not None else os.getenv("SOVEREIGNEG_API_KEY", "")
        self.base_url = base_url or os.getenv("SOVEREIGNEG_BASE_URL") or "https://backend.sovereigneg.com/v1"
        self.model = model or os.getenv("EMBEDDING_MODEL") or "SovereignEG/embeddinggemma-300m"
        self._sync_client: OpenAI | None = None
        self._async_client: AsyncOpenAI | None = None

    def is_configured(self) -> bool:
        return bool(self.api_key and self.api_key.strip())

    def _get_sync_client(self) -> OpenAI:
        if not self.api_key:
            raise ValueError("SOVEREIGNEG_API_KEY is missing.")
        if self._sync_client is None:
            self._sync_client = OpenAI(
                api_key=self.api_key,
                base_url=self.base_url,
                timeout=30.0,
            )
        return self._sync_client

    def _get_async_client(self) -> AsyncOpenAI:
        if not self.api_key:
            raise ValueError("SOVEREIGNEG_API_KEY is missing.")
        if self._async_client is None:
            self._async_client = AsyncOpenAI(
                api_key=self.api_key,
                base_url=self.base_url,
                timeout=30.0,
            )
        return self._async_client

    async def embed_query(self, text: str) -> list[float]:
        if not self.api_key:
            raise ValueError("SOVEREIGNEG_API_KEY is missing.")
        async with AsyncOpenAI(
            api_key=self.api_key,
            base_url=self.base_url,
            timeout=30.0,
        ) as client:
            resp = await client.embeddings.create(model=self.model, input=text)
            return list(resp.data[0].embedding)

    def embed_texts(self, texts: list[str], batch_size: int = 32) -> list[list[float]]:
        if not texts:
            return []
        client = self._get_sync_client()
        vectors: list[list[float]] = []
        for i in range(0, len(texts), batch_size):
            batch = texts[i : i + batch_size]
            resp = client.embeddings.create(model=self.model, input=batch)
            # Preserve input order using index
            ordered = sorted(resp.data, key=lambda d: d.index)
            vectors.extend(list(item.embedding) for item in ordered)
        return vectors
