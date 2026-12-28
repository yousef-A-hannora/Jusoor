"""The web server: the API and the website (folder web/)."""

from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from api.odoo import route as odoo_route
from api.routes import route
from api.tickets import route as tickets_route

app = FastAPI(title="Jusoor")
app.include_router(route)
app.include_router(tickets_route)
app.include_router(odoo_route)
app.mount("/", StaticFiles(directory=Path(__file__).resolve().parents[1] / "web", html=True), name="web")
