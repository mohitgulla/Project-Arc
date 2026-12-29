"""What the Broker reports: its ladder plan and its daily reconcile journal.

Plain pydantic data for the order and reconcile cards; no client, no network.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

__all__ = [
    "AnomalyReport",
    "BrokerPlan",
    "ImprovementStep",
    "LessonLearned",
    "ReconcileOutput",
]

# ---------------------------------------------------------------------------
# Broker — order plan for approved proposals (D56: was the Investor; deterministic)
# ---------------------------------------------------------------------------


class ImprovementStep(BaseModel):
    """A price improvement step in the execution plan."""

    step_number: int = Field(..., ge=1)
    price: float = Field(..., description="Limit price for this step")
    wait_seconds: int = Field(..., ge=0, description="Seconds to wait before moving to next step")


class BrokerPlan(BaseModel):
    """The Broker's ladder for a single approved proposal (rendered on the order card)."""

    ticker: str
    structure_type: str
    order_type: str = Field(..., description="limit | market (always limit for Phase 1)")
    initial_limit_price: float = Field(..., description="Initial limit at mid-price")
    improvement_steps: list[ImprovementStep] = Field(
        ..., description="Bounded price improvement steps"
    )
    timeout_seconds: int = Field(..., ge=0, description="Total timeout before cancel")
    contracts: int = Field(..., ge=1)
    notes: str = Field(..., description="Execution notes and rationale")


# ---------------------------------------------------------------------------
# Broker reconcile — daily journal, anomalies, lessons (D56: was the Auditor)
# ---------------------------------------------------------------------------


class AnomalyReport(BaseModel):
    """A single anomaly detected during reconciliation."""

    category: str = Field(
        ...,
        description="fill_discrepancy | position_mismatch | pnl_deviation | missing_event | other",
    )
    severity: str = Field(..., description="info | warning | critical")
    description: str
    affected_orders: list[str] = Field(default_factory=list, description="Order IDs affected")


class LessonLearned(BaseModel):
    """A lesson extracted from recent trading activity."""

    topic: str
    observation: str
    recommendation: str


class ReconcileOutput(BaseModel):
    """Broker reconcile output: daily journal with anomalies and lessons (``journal`` kind)."""

    journal_date: str = Field(..., description="ISO-8601 date")
    daily_pnl: float = Field(..., description="Net daily P&L")
    open_positions: int = Field(..., ge=0)
    closed_today: int = Field(..., ge=0)
    fills_reviewed: int = Field(..., ge=0)
    anomalies: list[AnomalyReport] = Field(default_factory=list)
    lessons: list[LessonLearned] = Field(default_factory=list)
    journal_narrative: str = Field(..., description="Full daily journal narrative")
    reconciliation_status: str = Field(..., description="clean | discrepancies_found | pending")
