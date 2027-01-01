"""The quality judge.

    python -m agents.judge                  the service: one sample of each agent a day
    python -m agents.judge report [--days 7]
"""

import argparse
import asyncio
import logging
import os

from agents.judge import judge
from shared import llm
from shared.db.setup import connect

EVERY = 3600.0


async def round_():
    """One look at every agent. A failure of one does not stop the other: it is tried again in an hour."""
    if not llm.available():
        judge.logger.warning("no OPENROUTER_API_KEY: the judge waits")
        return
    for agent in judge.AGENTS:
        try:
            with connect() as conn:
                await judge.run_agent(conn, agent)
        except Exception as error:
            judge.logger.warning("%s: %r, again in an hour", agent.name, error)


async def service():
    judge.check_model()
    judge.logger.info("started, model %s", judge.MODEL)
    while True:
        await round_()
        await asyncio.sleep(EVERY)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m agents.judge")
    parser.add_argument("command", nargs="?", choices=["service", "report"], default="service")
    parser.add_argument("--days", type=int, default=7)
    args = parser.parse_args(argv)
    if args.command == "report":
        with connect() as conn:
            print(judge.report(conn, args.days))
        return
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(name)s %(message)s")
    asyncio.run(service())


if __name__ == "__main__":
    main()
