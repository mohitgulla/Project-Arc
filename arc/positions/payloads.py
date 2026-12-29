"""Context payloads the position manager writes (D16). Kinds: :mod:`arc.context.kinds`."""

from __future__ import annotations

from pydantic import ConfigDict

from arc.positions.evaluate import PositionReview
from arc.positions.exit_case import ExitCase
from arc.positions.portfolio import PortfolioContext

__all__ = [
    "ExitCasePayload",
    "PortfolioContextPayload",
    "PositionReviewPayload",
]

_FORBID = ConfigDict(extra="forbid")


class PositionReviewPayload(PositionReview):
    """E6.4 deterministic review of one open position (subject = open structure id)."""

    model_config = _FORBID


class PortfolioContextPayload(PortfolioContext):
    """E5.9 (D33): Research's deterministic view of the open book (subject ``session``).

    v2 (E13.17, additive): each position may carry ``facts`` (exit path only).
    v3 (E3.5, D57): ``aggregates.delta`` is net dollar delta vs the dollar cap (None when
    a spot is unknown); ``aggregates.delta_shares`` keeps the share-equivalent net.
    v4 (E3.6, D62, additive): ``aggregates.beta_delta`` (beta-weighted $Δ vs its cap),
    ``aggregates.betas`` (β used per underlying) and the ``beta_delta_near_cap`` flag.
    v5 (E3.8, D116, additive): both delta rows count debit verticals / long options at
    sign(Δ) × max loss (the gate's unit); ``net_raw`` keeps the plain Σ Δ × spot.
    v6 (E29.5c, D142, additive): ``account.prev_close_source`` may be ``venue_sod``
    (Robinhood's start-of-day reading).
    """

    model_config = _FORBID


class ExitCasePayload(ExitCase):
    """One exit case Quant judged (E13.17, D56); kind ``exit_case``, subject = structure id."""

    model_config = _FORBID
