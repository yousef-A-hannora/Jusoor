
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request


from src.api.routes import route

from src.core.config import get_settings


logger = logging.getLogger("jusoor.api") 

app = FastAPI()
# app.add_middleware(CorrelationIDMiddleware)
app.include_router(route)

@app.get("/")
async def root():
    return {"message": "Welcome to the main API entrypoint!"}

