"""The client's endpoints. A request only reads or writes a few rows; the services do the work."""

import hmac
import os
from typing import Literal
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from api import auth
from integrations.csv_file import leads_csv
from shared import plans, rate_limit, tickets
from shared.db.setup import connect
from shared.schemas.input_schemas import CompanyInput

route = APIRouter()
bearer = HTTPBearer()
NOT_FOUND = HTTPException(status_code=404, detail="Not found")

AUTH_TRIES, AUTH_SECONDS = 30, 900           # logins and new accounts from one address
WRONG_PASSWORDS = 10                         # for one account in the same time, from any address


def too_many(seconds):
    return HTTPException(status_code=429, detail="Too many authentication attempts. Try again later.", headers={"Retry-After": str(seconds)})


def _check_auth_rate_limit(conn, request: Request) -> None:
    seconds = rate_limit.take(conn, "auth:" + (request.client.host if request.client else "unknown"), AUTH_TRIES, AUTH_SECONDS)
    if seconds:
        raise too_many(seconds)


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


def compliance_caller(x_compliance_key: str | None = Header(default=None)):
    """It hides a company from every client, so only the holder of COMPLIANCE_API_KEY may do it, never a client's login."""
    configured = os.environ.get("COMPLIANCE_API_KEY")
    if not configured:
        raise HTTPException(status_code=403, detail="Not available: COMPLIANCE_API_KEY is not set")
    if not x_compliance_key or not hmac.compare_digest(x_compliance_key.encode(), configured.encode()):
        raise HTTPException(status_code=401, detail="Invalid compliance key")
    return "compliance_key"


class Account(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=254)
    password: str = Field(min_length=8, max_length=200)
    name: str | None = Field(default=None, max_length=200)


class NewTicket(BaseModel):
    company: CompanyInput
    target_leads: int = Field(default=tickets.TARGET_LEADS, ge=1, le=1000)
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


@route.post("/auth/register", status_code=201)
def register(account: Account, request: Request, conn=Depends(database)):
    _check_auth_rate_limit(conn, request)
    user_id = auth.register(conn, account.email, account.password, account.name)
    if user_id is None:
        raise HTTPException(status_code=409, detail="This email already has an account")
    return {"user_id": user_id}


@route.post("/auth/login")
def login(account: Account, request: Request, conn=Depends(database)):
    _check_auth_rate_limit(conn, request)
    key = "password:" + auth.digest(account.email.strip().lower())
    seconds = rate_limit.wait(conn, key, WRONG_PASSWORDS, AUTH_SECONDS)
    if seconds:
        raise too_many(seconds)
    token = auth.login(conn, account.email, account.password)
    if token is None:
        rate_limit.hit(conn, key)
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


@route.get("/tickets/{ticket_id}/leads.csv")
def download_leads(ticket_id: UUID, user_id=Depends(current_user), conn=Depends(database)):
    """For the import of Odoo or any other CRM: the leads worth calling, best first."""
    if tickets.get(conn, ticket_id, user_id) is None:
        raise NOT_FOUND
    found = [x for x in tickets.leads(conn, ticket_id, user_id, limit=1000) if x["need_score"] >= tickets.WORTH_SENDING]
    return Response(leads_csv(found), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="jusoor-leads.csv"'})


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
