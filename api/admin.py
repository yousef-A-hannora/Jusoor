"""Admin authentication and 24/7 agent control dashboard endpoints."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field

from api import auth
from api.tickets import AUTH_SECONDS, WRONG_PASSWORDS, _check_auth_rate_limit, bearer, database, too_many
from shared import admin, agent_manager, agent_report, rate_limit, settings

route = APIRouter(prefix="/admin", tags=["admin"])


class AdminLoginRequest(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=254)
    password: str = Field(min_length=8, max_length=200)


class AgentControlUpdate(BaseModel):
    enabled: bool | None = None
    mode: Literal["database_enrichment", "country_enrichment", "category_enrichment"] | None = None
    target_country: Literal["EG", "SA", "AE", "KW"] | None = None
    target_category: str | None = Field(default=None, max_length=80)
    instances: dict[str, int | Literal["auto"]] | None = None


class SettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    free_leads: int | None = None
    lead_batch: int | None = None


class AgentToggleRequest(BaseModel):
    enabled: bool


def current_admin(
    credentials: HTTPAuthorizationCredentials = Depends(bearer),
    conn=Depends(database),
):
    admin.ensure_admin_schema(conn)
    user_id = auth.user_of(conn, credentials.credentials)
    if user_id is None:
        raise HTTPException(status_code=401, detail="Log in again")
    if not admin.is_admin_user(conn, user_id):
        raise HTTPException(status_code=403, detail="Admin access required")
    return user_id


@route.post("/login")
def admin_login(payload: AdminLoginRequest, request: Request, conn=Depends(database)):
    admin.ensure_admin_schema(conn)
    _check_auth_rate_limit(conn, request)
    email = payload.email.strip().lower()
    key = "admin_password:" + auth.digest(email)
    seconds = rate_limit.wait(conn, key, WRONG_PASSWORDS, AUTH_SECONDS)
    if seconds:
        raise too_many(seconds)

    user = conn.execute(
        "SELECT user_id, email, name, is_admin FROM app.users WHERE email = %s",
        (email,),
    ).fetchone()
    token = auth.login(conn, email, payload.password)
    if token is None:
        rate_limit.hit(conn, key)
        raise HTTPException(status_code=401, detail="Wrong email or password")
    if not user or not user.get("is_admin"):
        # Revoke non-admin token issued during check so client login cannot enter admin panel
        conn.execute("DELETE FROM app.sessions WHERE token_hash = %s", (auth.digest(token),))
        raise HTTPException(status_code=403, detail="Admin access required")
    return {
        "access_token": token,
        "token_type": "bearer",
        "email": user["email"],
        "name": user.get("name") or "Jusoor Admin",
    }


@route.get("/me")
def admin_me(user_id=Depends(current_admin), conn=Depends(database)):
    row = conn.execute(
        "SELECT user_id, email, name, is_admin FROM app.users WHERE user_id = %s",
        (user_id,),
    ).fetchone()
    return {
        "user_id": str(row["user_id"]),
        "email": row["email"],
        "name": row.get("name") or "Jusoor Admin",
        "is_admin": bool(row["is_admin"]),
    }


@route.get("/dashboard")
def get_admin_dashboard(_user_id=Depends(current_admin), conn=Depends(database)):
    return admin.dashboard_snapshot(conn, managed_status=agent_manager.manager.status())


@route.get("/agents/report")
def get_agents_report(_user_id=Depends(current_admin), conn=Depends(database)):
    return agent_report.report(conn)


@route.get("/settings")
def get_settings(_user_id=Depends(current_admin), conn=Depends(database)):
    return settings.all_of(conn)


@route.put("/settings")
def put_settings(payload: SettingsUpdate, user_id=Depends(current_admin), conn=Depends(database)):
    """Counts at once: for every client on the free plan, and from the next batch of leads on."""
    values = payload.model_dump(exclude_none=True)
    try:
        if not values:
            raise ValueError("nothing to change")
        return settings.save(conn, values, user_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@route.put("/agents/control")
async def put_agent_control(
    payload: AgentControlUpdate,
    user_id=Depends(current_admin),
    conn=Depends(database),
):
    try:
        admin.update_agent_control(
            conn,
            enabled=payload.enabled,
            mode=payload.mode,
            target_country=payload.target_country,
            target_category=payload.target_category,
            instances=payload.instances,
            updated_by=user_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    managed = await agent_manager.manager.reconcile()
    return admin.dashboard_snapshot(conn, managed_status=managed)


@route.post("/agents/toggle")
async def toggle_agents(
    payload: AgentToggleRequest,
    user_id=Depends(current_admin),
    conn=Depends(database),
):
    admin.update_agent_control(conn, enabled=payload.enabled, updated_by=user_id)
    managed = await agent_manager.manager.reconcile()
    return admin.dashboard_snapshot(conn, managed_status=managed)
