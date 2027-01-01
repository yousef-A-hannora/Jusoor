-- Gold companies as vectors. Needs the pgvector extension: image pgvector/pgvector:pg17-trixie.
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS core.company_embeddings (
    company_id  INTEGER PRIMARY KEY REFERENCES core.companies (company_id) ON DELETE CASCADE,
    model       TEXT NOT NULL,
    text_hash   TEXT NOT NULL,                   -- embed again when the company's text changes
    embedding   halfvec(768) NOT NULL      -- the size of the model in agents/embedder/model.py
);
-- No vector index: comparing with every gold company is exact and takes milliseconds. Add HNSW above ~100,000 rows.
DROP INDEX IF EXISTS core.company_embeddings_hnsw;
