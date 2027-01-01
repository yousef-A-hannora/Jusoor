import duckdb
from fastapi import APIRouter, Depends, HTTPException

from api.tickets import current_user
from api.tickets import database
from shared.api_limits import enforce_user_limit
from shared.schemas.lead_schemas import LeadMatchRequest, LeadMatchResponse

from agents.identifier.clients import EnricherClient, ScorerClient
from agents.identifier.matcher import LeadMatcherAgent

from shared.config import get_settings
from shared.db.duckdb_repository import DuckDBLeadRepository
from shared.db.lead_repository import LeadRepository
from shared.tracing import trace_user_id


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


@route.post("/leads/match", response_model=LeadMatchResponse)
async def match_leads(payload: LeadMatchRequest, _user_id=Depends(current_user), conn=Depends(database)) -> LeadMatchResponse:
    enforce_user_limit(conn, _user_id, "lead_match", maximum=10, window_seconds=3600)
    settings = get_settings()
    try:
        repo = _open_lead_repository(settings.leads_db_path)
    except (duckdb.IOException, FileNotFoundError, OSError) as exc:
        raise HTTPException(
            status_code=503,
            detail="Leads database unavailable",
        ) from exc
    try:
        agent = LeadMatcherAgent(
            repository=repo,
            model=settings.leads_model,
            api_key=settings.openrouter_api_key.get_secret_value(),
            gold_lead_threshold=settings.gold_lead_threshold,
            enricher_timeout=settings.enricher_timeout,
            scorer_client=ScorerClient(scorer_url=settings.scorer_url),
            enricher_client=EnricherClient(enricher_url=settings.enricher_url),
        )
        with trace_user_id(_user_id):
            return await agent.match(
                profile=payload.company_profile,
                total_leads=payload.total_leads,
                use_llm=payload.use_llm,
            )
    finally:
        repo.close()
