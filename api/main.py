
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request


from api.routes import route

from shared.config import get_settings


logger = logging.getLogger("jusoor.api") 

app = FastAPI()
# app.add_middleware(CorrelationIDMiddleware)
app.include_router(route)

@app.get("/")
async def root():
    return {"message": "Welcome to the main API entrypoint!"}

