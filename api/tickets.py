"""The client's endpoints. A request only reads or writes a few rows; the services do the work."""

import hmac
import os
import threading
import time
from collections import deque
from typing import Literal
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from api import auth
from integrations import odoo as odoo_integration
from shared import plans, tickets
from shared.db.setup import connect
from shared.schemas.input_schemas import CompanyInput

route = APIRouter()
bearer = HTTPBearer()
optional_bearer = HTTPBearer(auto_error=False)
NOT_FOUND = HTTPException(status_code=404, detail="Not found")

_AUTH_RATE_LIMIT = 30
_AUTH_WINDOW_SECONDS = 900
_auth_hits: dict[str, deque[float]] = {}
_auth_hits_lock = threading.Lock()


def _check_auth_rate_limit(request: Request) -> None:
    ip = request.client.host if request.client else "unknown"
    now = time.monotonic()
    with _auth_hits_lock:
        if len(_auth_hits) > 1000:
            stale = [k for k, q in _auth_hits.items() if not q or now - q[-1] >= _AUTH_WINDOW_SECONDS]
            for k in stale:
                _auth_hits.pop(k, None)
        bucket = _auth_hits.setdefault(ip, deque())
        while bucket and now - bucket[0] >= _AUTH_WINDOW_SECONDS:
            bucket.popleft()
        if len(bucket) >= _AUTH_RATE_LIMIT:
            retry_after = max(1, int(_AUTH_WINDOW_SECONDS - (now - bucket[0])))
            raise HTTPException(
                status_code=429,
                detail="Too many authentication attempts. Try again later.",
                headers={"Retry-After": str(retry_after)},
            )
        bucket.append(now)


def _reset_auth_rate_limits() -> None:
    with _auth_hits_lock:
        _auth_hits.clear()


def database():
    try:
        conn = connect()
    except (psycopg.OperationalError, RuntimeError) as exc:      # never show the DSN: it holds the password
        raise HTTPException(status_code=503, detail="Database unavailable") from exc
    try:
        yield conn
    finally:
        conn.close()


def current_user(credentials: HTTPAuthorizationCredentials = Depends(bearer), conn=Depends(database)):
    user_id = auth.user_of(conn, credentials.credentials)
    if user_id is None:
        raise HTTPException(status_code=401, detail="Log in again")
    return user_id


def compliance_caller(
    x_compliance_key: str | None = Header(default=None),
    credentials: HTTPAuthorizationCredentials | None = Depends(optional_bearer),
    conn=Depends(database),
):
    """Require X-Compliance-Key when COMPLIANCE_API_KEY is configured, else a valid bearer token."""
    configured = os.environ.get("COMPLIANCE_API_KEY")
    if configured:
        if not x_compliance_key or not hmac.compare_digest(x_compliance_key, configured):
            raise HTTPException(status_code=401, detail="Invalid compliance key")
        return "compliance_key"
    if credentials is None:
        raise HTTPException(status_code=401, detail="Log in again")
    user_id = auth.user_of(conn, credentials.credentials)
    if user_id is None:
        raise HTTPException(status_code=401, detail="Log in again")
    return user_id


class Account(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=254)
    password: str = Field(min_length=8, max_length=200)
    name: str | None = Field(default=None, max_length=200)


class NewTicket(BaseModel):
    company: CompanyInput
    target_leads: int = Field(default=1000, ge=1, le=1000)
    countries: list[str] | None = None


class Feedback(BaseModel):
    outcome: Literal[
        "contacted", "replied", "meeting", "quote", "deal", "not_interested",
        "bounced", "wrong_number", "closed_company",
    ]
    note: str | None = Field(default=None, max_length=1000)


class OptOutRequest(BaseModel):
    domain: str = Field(min_length=3, max_length=255)
    reason: str | None = Field(default=None, max_length=500)
    requested_by: str | None = Field(default=None, max_length=200)


class OdooConfigRequest(BaseModel):
    odoo_url: str = Field(min_length=8, max_length=500)
    odoo_db: str = Field(min_length=1, max_length=200)
    username: str = Field(min_length=1, max_length=200)
    api_key: str = Field(default="", max_length=500)
    default_stage_id: int | None = None
    auto_push: bool = False
    webhook_secret: str | None = Field(default=None, max_length=200)


class OdooPushRequest(BaseModel):
    lead_ids: list[int] | None = Field(default=None, max_length=200)


@route.post("/auth/register", status_code=201)
def register(account: Account, request: Request, conn=Depends(database)):
    _check_auth_rate_limit(request)
    user_id = auth.register(conn, account.email, account.password, account.name)
    if user_id is None:
        raise HTTPException(status_code=409, detail="This email already has an account")
    return {"user_id": user_id}


@route.post("/auth/login")
def login(account: Account, request: Request, conn=Depends(database)):
    _check_auth_rate_limit(request)
    token = auth.login(conn, account.email, account.password)
    if token is None:
        raise HTTPException(status_code=401, detail="Wrong email or password")
    return {"access_token": token, "token_type": "bearer"}


@route.post("/tickets", status_code=202)
def open_ticket(new: NewTicket, user_id=Depends(current_user), conn=Depends(database)):
    try:
        with conn.transaction():
            plans.check_quota_and_countries(conn, user_id, countries=new.countries)
            ticket_id = tickets.create(conn, user_id, new.company, new.target_leads)
    except plans.QuotaExceededError as exc:
        raise HTTPException(status_code=402, detail=str(exc)) from exc
    except plans.CountryNotAllowedError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"ticket_id": ticket_id, "status": "queued"}


@route.get("/account/plan")
def account_plan(user_id=Depends(current_user), conn=Depends(database)):
    return plans.get_plan_status(conn, user_id)


@route.get("/tickets/latest")
def latest_ticket(user_id=Depends(current_user), conn=Depends(database)):
    return {"ticket": tickets.latest(conn, user_id)}


@route.get("/tickets/{ticket_id}")
def show_ticket(ticket_id: UUID, user_id=Depends(current_user), conn=Depends(database)):
    ticket = tickets.get(conn, ticket_id, user_id)
    if ticket is None:
        raise NOT_FOUND
    return ticket


@route.post("/tickets/{ticket_id}/answers", status_code=202)
def answer_questions(ticket_id: UUID, answers: dict[str, str], user_id=Depends(current_user), conn=Depends(database)):
    if len(answers) > 20 or any(len(k) > 100 or len(v) > 2000 for k, v in answers.items()):
        raise HTTPException(status_code=422, detail="Answers exceed allowed limits")
    try:
        found = tickets.answer(conn, ticket_id, user_id, answers)
    except tickets.TicketError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not found:
        raise NOT_FOUND
    return {"ticket_id": ticket_id, "status": "queued"}


@route.get("/tickets/{ticket_id}/leads")
def show_leads(ticket_id: UUID, only_new: bool = False, limit: int = Query(default=100, ge=1, le=1000),
               offset: int = Query(default=0, ge=0), user_id=Depends(current_user), conn=Depends(database)):
    return {"leads": tickets.leads(conn, ticket_id, user_id, only_new, limit, offset)}


@route.get("/tickets/{ticket_id}/matches")
def show_matches(ticket_id: UUID, limit: int = Query(default=50, ge=1, le=200), offset: int = Query(default=0, ge=0),
                 user_id=Depends(current_user), conn=Depends(database)):
    return {"summary": tickets.match_summary(conn, ticket_id, user_id),
            "matches": tickets.matches(conn, ticket_id, user_id, limit, offset)}


@route.post("/tickets/{ticket_id}/cancel")
def cancel_ticket(ticket_id: UUID, user_id=Depends(current_user), conn=Depends(database)):
    if not tickets.cancel(conn, ticket_id, user_id):
        raise NOT_FOUND
    return {"ticket_id": ticket_id, "status": "cancelled"}


@route.post("/leads/{lead_id}/feedback", status_code=201)
def give_feedback(lead_id: int, given: Feedback, user_id=Depends(current_user), conn=Depends(database)):
    if not tickets.feedback(conn, lead_id, user_id, given.outcome, given.note):
        raise NOT_FOUND
    return {"lead_id": lead_id, "outcome": given.outcome}


@route.post("/compliance/opt-out", status_code=202)
def compliance_opt_out(req: OptOutRequest, _caller=Depends(compliance_caller), conn=Depends(database)):
    normalized = tickets.normalize_opt_out_domain(req.domain)
    if not normalized:
        raise HTTPException(status_code=422, detail="Invalid domain")
    try:
        tickets.opt_out_company(conn, normalized, reason=req.reason, requested_by=req.requested_by)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"status": "recorded"}


@route.post("/integrations/odoo")
def save_odoo_config(cfg: OdooConfigRequest, user_id=Depends(current_user), conn=Depends(database)):
    try:
        saved = odoo_integration.save_connection(
            conn,
            user_id,
            odoo_url=cfg.odoo_url,
            odoo_db=cfg.odoo_db,
            username=cfg.username,
            api_key=cfg.api_key,
            default_stage_id=cfg.default_stage_id,
            auto_push=cfg.auto_push,
            webhook_secret=cfg.webhook_secret,
        )
    except odoo_integration.OdooError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return saved


@route.get("/integrations/odoo")
def get_odoo_config(user_id=Depends(current_user), conn=Depends(database)):
    webhook_path = f"/integrations/odoo/webhook/{user_id}"
    cfg = odoo_integration.get_connection(conn, user_id, include_secrets=False)
    if cfg is None:
        return {"configured": False, "webhook_path": webhook_path}
    return {"configured": True, "webhook_path": webhook_path, **cfg}


@route.post("/integrations/odoo/test")
def test_odoo_config(user_id=Depends(current_user), conn=Depends(database)):
    try:
        return odoo_integration.test_connection(conn, user_id)
    except odoo_integration.OdooError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@route.delete("/integrations/odoo")
def delete_odoo_config(user_id=Depends(current_user), conn=Depends(database)):
    deleted = odoo_integration.delete_connection(conn, user_id)
    return {"deleted": deleted}


@route.post("/tickets/{ticket_id}/push-odoo")
def push_ticket_to_odoo(
    ticket_id: UUID,
    body: OdooPushRequest | None = None,
    user_id=Depends(current_user),
    conn=Depends(database),
):
    if tickets.get(conn, ticket_id, user_id) is None:
        raise NOT_FOUND
    try:
        return odoo_integration.push_ticket_leads(
            conn,
            user_id,
            ticket_id,
            lead_ids=body.lead_ids if body else None,
        )
    except odoo_integration.OdooError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@route.post("/integrations/odoo/sync")
def sync_odoo(user_id=Depends(current_user), conn=Depends(database)):
    try:
        return odoo_integration.sync_odoo_outcomes(conn, user_id)
    except odoo_integration.OdooError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@route.post("/integrations/odoo/webhook/{user_id}")
async def odoo_webhook(
    user_id: UUID,
    request: Request,
    x_odoo_signature: str | None = Header(default=None),
    conn=Depends(database),
):
    raw_body = await request.body()
    if len(raw_body) > 65536:
        raise HTTPException(status_code=413, detail="Payload too large")
    try:
        return odoo_integration.handle_odoo_webhook(conn, user_id, raw_body, x_odoo_signature)
    except PermissionError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
