from shared.config import get_settings
from shared.db.postgres_gold_repository import PostgresGoldIndexer
from shared.embeddings.sovereign_embedder import SovereignEmbedder


def main() -> None:
    settings = get_settings()
    dsn = settings.postgres_dsn or (
        settings.leads_db_path if settings.leads_db_path.startswith("postgresql://") else ""
    )
    if not dsn:
        raise ValueError("Set POSTGRES_DSN in .env before indexing gold.companies.")

    embedder = SovereignEmbedder(
        api_key=settings.sovereigneg_api_key.get_secret_value(),
        base_url=settings.sovereigneg_base_url,
        model=settings.embedding_model,
    )
    indexer = PostgresGoldIndexer(dsn=dsn, embedder=embedder, dims=settings.embedding_dims)
    try:
        stats = indexer.index_missing_or_changed()
        print("Indexed gold.companies embeddings:", stats)
    finally:
        indexer.close()


if __name__ == "__main__":
    main()
