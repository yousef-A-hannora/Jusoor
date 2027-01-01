import duckdb
from fastapi import APIRouter, HTTPException

from shared.config import get_settings
from shared.db.duckdb_repository import DuckDBLeadRepository
from shared.db.lead_repository import LeadRepository


def _open_lead_repository(db_path: str):
    if db_path.startswith("postgresql://"):          # the collector's live database, as in the workflow
        from shared.db.collector_repository import CollectorLeadRepository
        try:
            return CollectorLeadRepository(db_path)
        except Exception as exc:                     # never show the DSN: it holds the password
            raise HTTPException(status_code=503, detail="Collector database unavailable") from exc
    if db_path.endswith(".duckdb"):
        return DuckDBLeadRepository(db_path=db_path)
    return LeadRepository(db_path=db_path)

route = APIRouter()


@route.get("/health/live")
def check_health():
    return {"status": "process is up"}

@route.get("/leads/stats")
def get_leads_stats():
    settings = get_settings()
    try:
        repo = _open_lead_repository(settings.leads_db_path)
    except (duckdb.IOException, FileNotFoundError, OSError) as exc:
        raise HTTPException(
            status_code=503,
            detail="Leads database unavailable",
        ) from exc
    try:
        return {"db_path": repo.db_path, "counts": repo.count_by_tier()}
    finally:
        repo.close()
