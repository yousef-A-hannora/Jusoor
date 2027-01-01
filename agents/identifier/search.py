"""Search by meaning: the gold companies closest to each buyer type of a client.

The buyer types become vectors, pgvector finds the nearest companies."""

from agents.embedder.model import MIN_SIMILARITY, NAME, embed_queries, to_sql
from shared.tickets import OPT_OUT_FILTER

MAX_BUYERS = 20


def buyers(plan):
    """What to search for: the LLM's description of the ideal buyer (when there is one), then the buyer types."""
    return [text for text in [plan.get("ideal_buyer"), *plan["categories"]] if text]


def nearest(conn, vector, countries, limit, without=()):
    return conn.execute(
        """SELECT c.company_id, c.company_name, c.industry, 1 - (e.embedding <=> %s::halfvec) AS similarity
           FROM core.company_embeddings e JOIN core.companies c USING (company_id)
           WHERE e.model = %s AND c.data_level = 'gold' AND (%s::text[] = '{}' OR c.country = ANY(%s))
             AND NOT (c.company_id = ANY(%s::int[]))
             """ + OPT_OUT_FILTER + """
           ORDER BY similarity DESC LIMIT %s""", (to_sql(vector), NAME, countries, countries, list(without), limit)).fetchall()


def search(conn, wanted, countries, limit, is_wrong=lambda company: False, without=()):
    """[(company_id, similarity, buyer type)], best first, taking one company per buyer type in turn so that every
    type is represented. without: company IDs the client has already."""
    wanted = [w for w in wanted[:MAX_BUYERS] if w]
    if not wanted or limit <= 0:
        return []
    seen = set()

    def usable(companies):
        for company in companies:
            name = (company.get("company_name") or "").strip().lower()
            if company["similarity"] >= MIN_SIMILARITY and name not in seen and not is_wrong(company):
                seen.add(name)
                yield company

    turns = [(buyer, usable(nearest(conn, vector, countries, 2 * limit, without))) for buyer, vector in zip(wanted, embed_queries(wanted))]
    found = []
    while turns and len(found) < limit:
        for buyer, companies in list(turns):
            company = next(companies, None)
            if company is None:
                turns.remove((buyer, companies))
            elif len(found) < limit:
                found.append((company["company_id"], round(company["similarity"], 3), buyer))
    return found
