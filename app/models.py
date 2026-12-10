"""Pydantic models for Epic promotions and per-game claim results."""

from enum import Enum

from pydantic import BaseModel


class PromotionGame(BaseModel):
    title: str
    url: str
    id: str = ""
    namespace: str = ""
    description: str = ""
    offerType: str = ""


class ClaimStatus(str, Enum):
    CLAIMED = "claimed"
    OWNED = "owned"
    FAILED = "failed"
    SKIPPED = "skipped"


class ClaimResult(BaseModel):
    title: str
    url: str
    status: ClaimStatus
    detail: str = ""


class NotLoggedInError(Exception):
    """The browser context has no valid Epic session."""
