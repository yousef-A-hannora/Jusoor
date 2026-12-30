import asyncio
import inspect
import json
import logging
import os
from collections.abc import Callable
from typing import Any
from urllib import request as urllib_request

from shared.schemas.lead_schemas import (
    EnricherCompletion,
    LeadRecord,
    MatchedLead,
    TicketStatus,
)
from shared.schemas.output_schemas import CompanyProfile

logger = logging.getLogger("jusoor.leads.clients")


def _post_json(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib_request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib_request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw.strip() else {}


class ScorerClient:
    """Dispatches ticketed lead batches (`pending` or `final`) to the Scorer agent."""

    def __init__(
        self,
        scorer_url: str | None = None,
        callback: Callable[[str, TicketStatus, CompanyProfile, list[MatchedLead]], Any] | None = None,
        timeout: float = 30.0,
    ):
        self.scorer_url = scorer_url if scorer_url is not None else os.getenv("SCORER_URL", "")
        self.callback = callback
        self.timeout = timeout

    async def send(
        self,
        ticket_id: str,
        ticket_status: TicketStatus,
        profile: CompanyProfile,
        leads: list[MatchedLead],
    ) -> None:
        if self.callback is not None:
            result = self.callback(ticket_id, ticket_status, profile, leads)
            if inspect.isawaitable(result):
                await result
            return

        if self.scorer_url.strip():
            payload = {
                "ticket_id": ticket_id,
                "ticket_status": ticket_status,
                "company_name": profile.company_name,
                "company_profile": profile.model_dump(mode="json"),
                "leads": [lead.model_dump(mode="json") for lead in leads],
            }
            await asyncio.to_thread(_post_json, self.scorer_url.strip(), payload, self.timeout)
            return

        logger.info(
            "Scorer dispatch [ticket=%s status=%s leads=%d] (no SCORER_URL/callback configured).",
            ticket_id,
            ticket_status,
            len(leads),
        )


class EnricherClient:
    """Sends Silver leads to the Enricher and waits for its completion signal within ENRICHER_TIMEOUT."""

    def __init__(
        self,
        enricher_url: str | None = None,
        callback: Callable[[str, CompanyProfile, list[LeadRecord]], Any] | None = None,
    ):
        self.enricher_url = enricher_url if enricher_url is not None else os.getenv("ENRICHER_URL", "")
        self.callback = callback

    async def enrich_and_wait(
        self,
        ticket_id: str,
        profile: CompanyProfile,
        silver_leads: list[LeadRecord],
        timeout: float,
    ) -> EnricherCompletion:
        if not silver_leads:
            return EnricherCompletion(ticket_id=ticket_id, promoted_ids=[], failed_ids=[], timed_out=False)

        async def _invoke() -> EnricherCompletion:
            if self.callback is not None:
                raw = self.callback(ticket_id, profile, silver_leads)
                if inspect.isawaitable(raw):
                    raw = await raw
                if isinstance(raw, EnricherCompletion):
                    return raw
                if isinstance(raw, dict):
                    return EnricherCompletion(
                        ticket_id=str(raw.get("ticket_id", ticket_id)),
                        promoted_ids=[str(x) for x in raw.get("promoted_ids", [])],
                        failed_ids=[str(x) for x in raw.get("failed_ids", [])],
                        timed_out=bool(raw.get("timed_out", False)),
                    )
                if isinstance(raw, list):
                    return EnricherCompletion(
                        ticket_id=ticket_id,
                        promoted_ids=[str(x) for x in raw],
                    )
                return EnricherCompletion(ticket_id=ticket_id)

            if self.enricher_url.strip():
                payload = {
                    "ticket_id": ticket_id,
                    "company_name": profile.company_name,
                    "leads": [lead.model_dump(mode="json") for lead in silver_leads],
                }
                data = await asyncio.to_thread(
                    _post_json, self.enricher_url.strip(), payload, timeout
                )
                return EnricherCompletion(
                    ticket_id=str(data.get("ticket_id", ticket_id)),
                    promoted_ids=[str(x) for x in data.get("promoted_ids", [])],
                    failed_ids=[str(x) for x in data.get("failed_ids", [])],
                    timed_out=bool(data.get("timed_out", False)),
                )

            logger.warning(
                "Enricher requested for ticket=%s (%d silver leads), but no ENRICHER_URL/callback configured.",
                ticket_id,
                len(silver_leads),
            )
            return EnricherCompletion(
                ticket_id=ticket_id,
                promoted_ids=[],
                failed_ids=[lead.id for lead in silver_leads],
                timed_out=False,
            )

        try:
            return await asyncio.wait_for(_invoke(), timeout=timeout)
        except TimeoutError:
            logger.warning(
                "Enricher timed out after %.1fs for ticket=%s (%d silver leads).",
                timeout,
                ticket_id,
                len(silver_leads),
            )
            return EnricherCompletion(
                ticket_id=ticket_id,
                promoted_ids=[],
                failed_ids=[lead.id for lead in silver_leads],
                timed_out=True,
            )
        except Exception as exc:
            logger.warning(
                "Enricher failed for ticket=%s (%d silver leads): %s",
                ticket_id,
                len(silver_leads),
                exc,
            )
            return EnricherCompletion(
                ticket_id=ticket_id,
                promoted_ids=[],
                failed_ids=[lead.id for lead in silver_leads],
                timed_out=False,
            )
