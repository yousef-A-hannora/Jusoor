"""python run_local.py : the website, the API, the ticket worker, the scorer, the embedder and the Odoo sender in one process,
for a local try.

Needs Postgres from deploy/docker-compose.yml. Open http://localhost:8000"""

import asyncio
import logging
import os

import uvicorn
from dotenv import load_dotenv

load_dotenv()
os.environ["JUSOOR_AUTO_WORKERS"] = "0"      # ticket-worker & scorer run here already; the API must not start them again
os.environ.setdefault("JUSOOR_AGENT_SPAWNER", "1")  # let the admin dashboard spawn & scale the 24/7 agents locally

from agents.embedder import service as embedder  # noqa: E402
from agents.scorer import service as scorer  # noqa: E402
from integrations.odoo import service as odoo  # noqa: E402
from workflow import ticket_worker  # noqa: E402  (reads the environment)


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    server = uvicorn.Server(uvicorn.Config("api.main:app", host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "8000"))))
    tasks = [asyncio.create_task(ticket_worker.make_service().run()), asyncio.create_task(scorer.main()),
             asyncio.create_task(embedder.main()), asyncio.create_task(odoo.main())]
    await server.serve()
    for task in tasks:
        task.cancel()


if __name__ == "__main__":
    asyncio.run(main())
