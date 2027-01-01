"""Service `embedder`: checks every gold company (agents/checker), then keeps a vector for the good ones
(core.company_embeddings). A company whose data is wrong and cannot be cured becomes silver and gets no vector.

    python -m agents.embedder.service        (JUSOOR_PG_DSN, EMBED_API_KEY, OPENROUTER_API_KEY for the check)
"""

import asyncio
import hashlib
import logging

from openai import OpenAIError

from agents.checker import reviewer, store
from agents.checker.run import run as check_all
from agents.embedder import model
from shared import admin, llm, mq
from shared.db.setup import connect
from shared.service import Later, Service, start
from shared.tracing import company_trace_session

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
    """Embed every checked gold company that has no vector of this model yet (honoring active admin focus mode)."""
    total = 0
    with connect(dsn) as conn:
        while True:
            ctrl = admin.get_agent_control(conn, use_cache=False)
            if not ctrl["enabled"]:
                return total
            focus_where, focus_params = admin.scope_sql_filter(
                ctrl["mode"], ctrl["target_country"], ctrl["target_category"], alias="c"
            )
            extra = f"AND {focus_where}" if focus_where else ""
            companies = conn.execute(
                f"""SELECT c.* FROM core.companies c JOIN core.quality_checks q USING (company_id)
                   LEFT JOIN core.company_embeddings e ON e.company_id = c.company_id AND e.model = %(model_name)s
                   WHERE c.data_level = 'gold' AND e.company_id IS NULL {extra}
                   ORDER BY length(c.description) LIMIT %(batch_limit)s""",
                {"model_name": model.NAME, "batch_limit": BATCH, **focus_params},
            ).fetchall()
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
    """(the gold company with its vector's hash or None, already checked?, earlier decisions)."""
    company = conn.execute(
        """SELECT c.*, e.text_hash FROM core.companies c
           LEFT JOIN core.company_embeddings e ON e.company_id = c.company_id AND e.model = %s
           WHERE c.company_id = %s AND c.data_level = 'gold'""", (model.NAME, company_id)).fetchone()
    if company is None:
        return None, False, {}
    return company, store.is_checked(conn, company), store.known(conn, company_id)


@company_trace_session
async def handle(job, service):
    """One company became gold or changed its text: check it, new vector, then look for clients it fits."""
    company, checked, known = await service.db(load, int(job["key"]))
    if company is None:
        return None
    changes = []
    if not checked:
        try:
            changes = await reviewer.check(company, known=known)
        except KeyError:
            if llm.available():
                raise
            raise Later("no OPENROUTER_API_KEY: this company needs the LLM check") from None
    after, failed = store.changed(company, changes)
    if failed:
        return lambda conn: store.save(conn, company, changes) or mq.put(conn, "embed", company["company_id"])
    text, vector = model.company_text(after), None
    if company["text_hash"] != digest(text):
        try:
            vector = (await asyncio.to_thread(model.embed_companies, [text]))[0]
        except OpenAIError as problem:                       # no money or nobody there: the vector can wait, the check is kept
            if checked:
                raise Later(f"the embedding API does not answer ({type(problem).__name__})", 1800) from None

            def save_check(conn):
                store.save(conn, company, changes)
                mq.put(conn, "embed", company["company_id"])
            return save_check

    def save(conn):
        if not checked and store.save(conn, company, changes) is None:
            mq.put(conn, "embed", company["company_id"])     # changed while we were working: check it again
            return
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
    if llm.available():
        await check_all()
    try:
        await asyncio.to_thread(fill_missing)
    except OpenAIError as problem:                           # the checks go on; the jobs wait for the vectors
        logger.warning("the embedding API does not answer (%s): vectors are made later", problem)
    await make_service().run()


if __name__ == "__main__":
    start(main())
