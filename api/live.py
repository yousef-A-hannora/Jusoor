"""WebSocket /tickets/{id}/live: a client's page gets every lead at the moment it is scored.

The services say NOTIFY (shared/tickets.py notify) in the transaction that saves a lead. One thread of this process listens and
hands it to the open pages of that ticket; each page then gets the lead itself, read as its owner. The first message of
the page is its token: an address with a token in it would end in logs.

    page:   {"token": "..."}
    server: {"type": "ticket", "ticket": {...}}   at the start and when the search moves on
            {"type": "lead", "lead": {...}}       one scored lead
            {"type": "sync"}                      something may have been missed: read the leads again
            {"type": "ping"}
Closed with 4401 (log in again), 4404 (not your ticket) or 4429 (too many open pages)."""

import asyncio
import json
import logging
import threading
from contextlib import suppress
from uuid import UUID

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from fastapi.encoders import jsonable_encoder

from api import auth
from shared import tickets
from shared.db.setup import connect

logger = logging.getLogger("jusoor.live")
route = APIRouter()
PING = 25.0             # seconds; the login is checked again with every one
PAGES = 5               # open at the same time for one client
SYNC = {"lead": None, "sync": True}


class Hub:
    def __init__(self):
        self.pages, self.lock, self.thread = {}, threading.Lock(), None      # ticket -> {(loop, queue)}

    def join(self, ticket_id):
        page = (asyncio.get_running_loop(), asyncio.Queue())
        ready = threading.Event()
        with self.lock:
            self.pages.setdefault(str(ticket_id), set()).add(page)
            if self.thread is None or not self.thread.is_alive():
                self.listening = ready
                self.thread = threading.Thread(target=self._listen, daemon=True, name="live-leads")
                self.thread.start()
            ready = self.listening
        return page, ready

    def leave(self, ticket_id, page):
        with self.lock:
            open_pages = self.pages.get(str(ticket_id), set())
            open_pages.discard(page)
            if not open_pages:
                self.pages.pop(str(ticket_id), None)

    def _send(self, pages, event):
        for loop, queue in pages:
            with suppress(RuntimeError):             # its loop is closed
                loop.call_soon_threadsafe(queue.put_nowait, event)

    def _listen(self):
        """Until no page is open. After a lost connection every page reads its leads again."""
        lost, wait = False, threading.Event()
        while True:
            try:
                with connect() as conn:
                    conn.execute("LISTEN " + tickets.CHANNEL)
                    self.listening.set()
                    if lost:
                        with self.lock:
                            everyone = [p for pages in self.pages.values() for p in pages]
                        self._send(everyone, SYNC)
                    lost = False
                    while True:
                        for note in conn.notifies(timeout=5, stop_after=1):
                            event = json.loads(note.payload)
                            with self.lock:
                                pages = list(self.pages.get(event["ticket"], ()))
                            self._send(pages, event)
                        with self.lock:
                            if not self.pages:
                                self.thread = None
                                return
            except Exception as error:
                lost = True
                logger.warning("live leads: %r, again in 2 seconds", error)
                wait.wait(2)


hub = Hub()
open_pages = {}


def _as_owner(token, read):
    """read(conn, user_id) for the user of this token; None when the login has ended."""
    with connect() as conn:
        user_id = auth.user_of(conn, token)
        return None if user_id is None else (user_id, read(conn, user_id))


@route.websocket("/tickets/{ticket_id}/live")
async def live(socket: WebSocket, ticket_id: UUID):
    await socket.accept()
    page = user_id = gone = None
    try:
        try:
            first = json.loads(await asyncio.wait_for(socket.receive_text(), 10))
            token = first["token"]
            owner = await asyncio.to_thread(_as_owner, token, lambda conn, user: tickets.get(conn, ticket_id, user))
        except (asyncio.TimeoutError, ValueError, KeyError, TypeError, AttributeError):
            owner = None
        if owner is None:
            return await socket.close(4401)
        if owner[1] is None:
            return await socket.close(4404)
        if open_pages.get(owner[0], 0) >= PAGES:
            return await socket.close(4429)
        user_id = owner[0]
        open_pages[user_id] = open_pages.get(user_id, 0) + 1
        page, ready = hub.join(ticket_id)
        await asyncio.to_thread(ready.wait, 10)      # from here nothing is missed; what came before, the page reads itself
        gone = asyncio.create_task(socket.receive())
        event = {"lead": None}
        while True:
            if event is None:
                sign = await asyncio.to_thread(_as_owner, token, lambda conn, user: True)
                if sign is None:
                    return await socket.close(4401)
                await socket.send_json({"type": "ping"})
            elif event.get("sync"):
                await socket.send_json({"type": "sync"})
            elif event["lead"]:
                lead_id = event["lead"]
                _, found = await asyncio.to_thread(_as_owner, token, lambda conn, user: tickets.leads(
                    conn, ticket_id, user, lead_id=lead_id)) or (None, [])
                for lead in found:
                    await socket.send_json({"type": "lead", "lead": jsonable_encoder(lead)})
            else:
                _, ticket = await asyncio.to_thread(_as_owner, token, lambda conn, user: tickets.get(conn, ticket_id, user)) or (None, None)
                if ticket:
                    await socket.send_json({"type": "ticket", "ticket": jsonable_encoder(ticket)})
            waiting = asyncio.create_task(page[1].get())
            done, _ = await asyncio.wait({waiting, gone}, timeout=PING, return_when=asyncio.FIRST_COMPLETED)
            if gone in done:
                waiting.cancel()
                if gone.result()["type"] == "websocket.disconnect":
                    return
                return await socket.close(1008)      # the page has nothing else to say
            elif waiting in done:
                event = waiting.result()
            else:
                waiting.cancel()
                event = None
    except (WebSocketDisconnect, RuntimeError):      # the page was closed while we wrote to it
        pass
    finally:
        if gone is not None:
            gone.cancel()
        if page is not None:
            hub.leave(ticket_id, page)
        if user_id is not None:
            open_pages[user_id] -= 1
            if not open_pages[user_id]:
                del open_pages[user_id]
