"""The client's own Odoo: connect it, send leads to it. The API key goes in and never comes out."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from api.tickets import current_user, database
from integrations.odoo import store
from integrations.odoo.client import Odoo, OdooError

route = APIRouter(prefix="/odoo")
WORTH_SENDING = 30         # below it, in the live runs of 2026-12-28: competitors and companies of another kind
NOT_CONNECTED = HTTPException(status_code=409, detail="Connect your Odoo first")


class Settings(BaseModel):
    auto_send: bool = False
    min_score: int = Field(default=40, ge=0, le=100)      # today no lead gets more than 70: there are no buying signals yet


class Connection(Settings):
    url: str = Field(min_length=4, max_length=300)
    database: str = Field(min_length=1, max_length=100)
    login: str = Field(min_length=1, max_length=254)
    api_key: str = Field(min_length=8, max_length=300, repr=False)


class Leads(BaseModel):
    ticket_id: UUID
    lead_ids: list[int] | None = Field(default=None, max_length=1000)


@route.get("")
def connection(user_id=Depends(current_user), conn=Depends(database)):
    return {"connection": store.show(conn, user_id)}


@route.put("")
def connect(given: Connection, user_id=Depends(current_user), conn=Depends(database)):
    """Saved only after Odoo accepted the key and showed that this user may make leads."""
    try:
        odoo = Odoo(given.url, given.database, given.login, given.api_key)
        odoo.connect()
        odoo.search_read("crm.lead", [], ["id"], 1)
    except OdooError as error:
        raise HTTPException(status_code=422, detail=str(error)) from None
    try:
        store.save(conn, user_id, odoo, given.auto_send, given.min_score)
    except RuntimeError:
        raise HTTPException(status_code=503, detail="The server is not ready to keep API keys yet") from None
    return {"connection": store.show(conn, user_id)}


@route.patch("")
def change(given: Settings, user_id=Depends(current_user), conn=Depends(database)):
    if not store.settings(conn, user_id, given.auto_send, given.min_score):
        raise NOT_CONNECTED
    return {"connection": store.show(conn, user_id)}


@route.delete("")
def disconnect(user_id=Depends(current_user), conn=Depends(database)):
    return {"disconnected": store.forget(conn, user_id)}


@route.post("/leads", status_code=202)
def send(given: Leads, user_id=Depends(current_user), conn=Depends(database)):
    """All the leads of a ticket that are worth sending, or exactly the chosen ones. Another user's ticket or lead adds nothing. A lead that is already there is not sent again."""
    if store.show(conn, user_id) is None:
        raise NOT_CONNECTED
    return {"queued": store.queue(conn, user_id, given.ticket_id, given.lead_ids,
                                  0 if given.lead_ids else WORTH_SENDING)}
