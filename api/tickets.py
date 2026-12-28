"""The client's endpoints. A request only reads or writes a few rows; the services do the work."""

from typing import Literal
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from api import auth
from integrations.csv_file import leads_csv
from shared import tickets
from shared.db.setup import connect
from shared.schemas.input_schemas import CompanyInput

route = APIRouter()
bearer = HTTPBearer()
NOT_FOUND = HTTPException(status_code=404, detail="Not found")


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


class Account(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=254)
    password: str = Field(min_length=8, max_length=200)
    name: str | None = Field(default=None, max_length=200)


class NewTicket(BaseModel):
    company: CompanyInput
    target_leads: int = Field(default=tickets.TARGET_LEADS, ge=1, le=1000)


class Feedback(BaseModel):
    outcome: Literal["contacted", "replied", "meeting", "quote", "deal", "not_interested"]
    note: str | None = Field(default=None, max_length=1000)


@route.post("/auth/register", status_code=201)
def register(account: Account, conn=Depends(database)):
    user_id = auth.register(conn, account.email, account.password, account.name)
    if user_id is None:
        raise HTTPException(status_code=409, detail="This email already has an account")
    return {"user_id": user_id}


@route.post("/auth/login")
def login(account: Account, conn=Depends(database)):
    token = auth.login(conn, account.email, account.password)
    if token is None:
        raise HTTPException(status_code=401, detail="Wrong email or password")
    return {"access_token": token, "token_type": "bearer"}


@route.post("/tickets", status_code=202)
def open_ticket(new: NewTicket, user_id=Depends(current_user), conn=Depends(database)):
    return {"ticket_id": tickets.create(conn, user_id, new.company, new.target_leads), "status": "queued"}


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
