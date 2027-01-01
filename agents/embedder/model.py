"""The embedding model: what text we embed for a company, and how text becomes a vector (through an API).

agents/embedder/compare_models.py measures the models on our own data."""

import os
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

from shared.config import setting
from shared.tracing import OpenAI, trace_call

# Some models expect a prefix that tells a question from a document: (model, before a query, before a company).
MODELS = {
    "bge-m3": ("bge-m3", "", ""),
    "e5-large": ("multilingual-e5-large", "query: ", "passage: "),
    "embeddinggemma": ("SovereignEG/embeddinggemma-300m", "task: search result | query: ", "title: none | text: "),
}
NAME = os.environ.get("EMBED_MODEL", "embeddinggemma")
MIN_SIMILARITY = 0.30     # for embeddinggemma: below it, companies of other kinds start to appear
BATCH, PARALLEL = 64, 4
COUNTRIES = {"EG": "Egypt", "SA": "Saudi Arabia", "AE": "UAE", "KW": "Kuwait"}


def company_text(company):
    """Name, category, description and place: what a company does and where. Contact data does not help a search."""
    category = (company.get("industry") or "").split("=")[-1].replace("_", " ").replace(" > ", ", ")
    place = ", ".join(x for x in (company.get("city"), COUNTRIES.get(company.get("country"))) if x)
    name = company.get("company_name") or ""
    desc = (company.get("description") or "")[:900]
    return f"{name}. Category: {category}. {desc} Location: {place}."


@lru_cache
def client():
    return OpenAI(api_key=setting("EMBED_API_KEY"), max_retries=5, timeout=60,
                  base_url=setting("EMBED_API_URL", "https://backend.sovereigneg.com/v1"))


def embed(texts, model_id):
    if not texts:
        return []
    cli = client()
    batches = [texts[i:i + BATCH] for i in range(0, len(texts), BATCH)]
    traced = trace_call("embed-company-text")      # here: the threads below do not see the session
    with ThreadPoolExecutor(PARALLEL) as pool:
        answers = list(pool.map(
            lambda batch: cli.embeddings.create(
                **traced, model=model_id, input=batch,
            ).data,
            batches,
        ))
    return [item.embedding for answer in answers for item in sorted(answer, key=lambda x: x.index)]


def embed_queries(texts, name=NAME):
    model_id, prefix, _ = MODELS[name]
    return embed([prefix + text for text in texts], model_id)


def embed_companies(texts, name=NAME):
    model_id, _, prefix = MODELS[name]
    return embed([prefix + text for text in texts], model_id)


def to_sql(vector):
    return "[" + ",".join(f"{x:.6f}" for x in vector) + "]"
