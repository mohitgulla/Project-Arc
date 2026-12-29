"""Entry/exit rules: criteria in ``config/rules.yaml``, one evaluator (E31.1, D146).

:mod:`~arc.rules.inputs` computes the named inputs, :mod:`~arc.rules.models` validates the
YAML, :mod:`~arc.rules.evaluate` decides; :mod:`~arc.rules.backtest` and
:mod:`~arc.rules.adapters` hold the backtest and live callers. Nothing here opens or closes
a position.
"""
