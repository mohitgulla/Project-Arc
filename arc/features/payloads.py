"""Context payload of the regime features (D16). Kinds: :mod:`arc.context.kinds`."""

from __future__ import annotations

from pydantic import ConfigDict

from arc.features.snapshot import FeatureSnapshot

__all__ = [
    "RegimePayload",
]

_FORBID = ConfigDict(extra="forbid")


class RegimePayload(FeatureSnapshot):
    """Regime + vol features for one underlying (E4.3).

    v4 (E16.2, D76): ``technicals`` (defaulted ``None``), so v3 rows still validate.
    v5 (E23.0, D98): ``technicals`` gains the volume-profile / OI-wall fields (all
    defaulted ``None``), so v4 rows still validate.
    v6 (E23.1, D98): ``technicals.range_pos_20d`` (defaulted ``None``), so v5 rows
    still validate.
    v7 (E28.2, D131): ``technicals.sma100`` (defaulted ``None``), so v6 rows still
    validate (the short_premium_regime gate's SPY SMA100 input).
    """

    model_config = _FORBID
