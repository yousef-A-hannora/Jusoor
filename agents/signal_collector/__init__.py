"""24/7 Buying-Signal Collector (Agent 6): feeds, company sites, pinned SIGNAL_CHECK."""

from agents.signal_collector.http import FetchResult, PoliteFetcher
from agents.signal_collector.matcher import CompanyTarget, EntityMatcher, MatchResult
from agents.signal_collector.verifier import (
    RawCandidate,
    SignalVerifier,
    VerifiedSignal,
    canonicalize_url,
    save_verified_signals,
)

__all__ = [
    "CompanyTarget",
    "EntityMatcher",
    "FetchResult",
    "MatchResult",
    "PoliteFetcher",
    "RawCandidate",
    "SignalVerifier",
    "VerifiedSignal",
    "canonicalize_url",
    "save_verified_signals",
]
