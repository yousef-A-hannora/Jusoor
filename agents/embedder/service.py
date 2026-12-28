"""Service `embedder`: keeps a vector for every gold company (core.company_embeddings).

    python -m agents.embedder.service        (JUSOOR_PG_DSN, EMBED_API_KEY)
"""

import asyncio
import hashlib
import logging

from agents.embedder import model
from shared import mq
from shared.db.setup import connect
from shared.service import Service, start

logger = logging.getLogger("jusoor.embedder")
BATCH = 512


def digest(text):
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def save_vector(conn, company_id, text, vector):
    conn.execute("""INSERT INTO core.company_embeddings (company_id, model, text_hash, embedding)
                    VALUES (%s, %s, %s, %s::halfvec) ON CONFLICT (company_id) DO UPDATE
                    SET model = EXCLUDED.model, text_hash = EXCLUDED.text_hash, embedding = EXCLUDED.embedding""",
                 (company_id, model.NAME, digest(text), model.to_sql(vector)))


def fill_missing(dsn=None):
    """Embed every gold company that has no vector of this model yet. Returns how many."""
    total = 0
    with connect(dsn) as conn:
        while True:
            companies = conn.execute(
                """SELECT c.* FROM core.companies c
                   LEFT JOIN core.company_embeddings e ON e.company_id = c.company_id AND e.model = %s
                   WHERE c.data_level = 'gold' AND e.company_id IS NULL
                   ORDER BY length(c.description) LIMIT %s""", (model.NAME, BATCH)).fetchall()
            if not companies:
                return total
            texts = [model.company_text(c) for c in companies]
            vectors = model.embed_companies(texts)
            with conn.transaction():
                for company, text, vector in zip(companies, texts, vectors):
                    save_vector(conn, company["company_id"], text, vector)
            total += len(companies)
            logger.info("embedded %d companies", total)


def load(conn, company_id):
    return conn.execute(
        """SELECT c.*, e.text_hash FROM core.companies c
           LEFT JOIN core.company_embeddings e ON e.company_id = c.company_id AND e.model = %s
           WHERE c.company_id = %s AND c.data_level = 'gold'""", (model.NAME, company_id)).fetchone()


async def handle(job, service):
    """One company became gold or changed its text: new vector, then look for clients it fits."""
    company = await service.db(load, int(job["key"]))
    if company is None:
        return None
    text, vector = model.company_text(company), None
    if company["text_hash"] != digest(text):
        vector = (await asyncio.to_thread(model.embed_companies, [text]))[0]

    def save(conn):
        now = conn.execute("SELECT * FROM core.companies WHERE company_id = %s FOR SHARE",
                           (company["company_id"],)).fetchone()
        if now is None or now["data_level"] != "gold":
            return
        if vector is not None:
            save_vector(conn, company["company_id"], text, vector)
        if model.company_text(now) != text:                  # changed while we were working
            mq.put(conn, "embed", company["company_id"])
        mq.put(conn, "follow_up", company["company_id"])

    return save


def make_service(dsn=None):
    return Service("embedder", {"embed": handle}, dsn=dsn)


async def main():
    await asyncio.to_thread(fill_missing)
    await make_service().run()


if __name__ == "__main__":
    start(main())
