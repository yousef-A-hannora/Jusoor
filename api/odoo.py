"""The client's own Odoo: connect it, send leads to it. The API key goes in and never comes out."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from api.tickets import current_user, database
from integrations.odoo import store
from integrations.odoo.client import NeedMore, Odoo, OdooError
from shared.tickets import WORTH_SENDING
from shared.input_guardrails import clean_text

route = APIRouter(prefix="/odoo")
NOT_CONNECTED = HTTPException(status_code=409, detail="Connect your Odoo first")


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    auto_send: bool = False
    min_score: int = Field(default=40, ge=0, le=100)      # today no lead gets more than 70: there are no buying signals yet


class Connection(Settings):
    url: str = Field(min_length=4, max_length=300)
    database: str = Field(default="", max_length=100)        # asked for only when Odoo does not tell
    login: str = Field(default="", max_length=254)           # the same: Odoo 18 and before
    api_key: str = Field(min_length=8, max_length=300, repr=False)

    @field_validator("url", "database", "login", "api_key", mode="before")
    @classmethod
    def clean_connection_text(cls, value, info):
        limits = {"url": 300, "database": 100, "login": 254, "api_key": 300}
        return clean_text(value, max_length=limits[info.field_name]) if value is not None else None


class Leads(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ticket_id: UUID
    lead_ids: list[int] | None = Field(default=None, max_length=1000)


@route.get("")
def connection(user_id=Depends(current_user), conn=Depends(database)):
    return {"connection": store.show(conn, user_id)}


@route.put("")
def connect(given: Connection, user_id=Depends(current_user), conn=Depends(database)):
    """The address and the key are enough for most. `need` names a field to ask the client for. Saved only after Odoo accepted
    the key and showed that this user may read leads."""
    try:
        odoo = Odoo(given.url, given.api_key, given.database, given.login)
        odoo.connect()
        odoo.search_read("crm.lead", [], ["id"], 1)
    except NeedMore as more:
        return {"connection": store.show(conn, user_id), "need": more.field, "message": str(more)}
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
