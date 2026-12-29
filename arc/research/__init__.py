"""Offline index research: fixed-width SPY/QQQ/IWM spread studies on real quotes (E33.1).

- :mod:`~arc.research.closes`    stored daily closes of the ETFs and the Cboe indices
- :mod:`~arc.research.quotes`    closing quotes to mid, spread, implied vol and delta
- :mod:`~arc.research.legs`      spread kinds, one priced leg, intrinsic value, max loss
- :mod:`~arc.research.data`      read-only study inputs, locks on 2010-2019 and 2024+
- :mod:`~arc.research.trials`    trial log: counts every version, registers every study
- :mod:`~arc.research.simulate`  the study spec and the weekly simulation
- :mod:`~arc.research.entry`     entry rules, decided by the live evaluator
- :mod:`~arc.research.report`    intervals, pass rule, report
- :mod:`~arc.research.account`   one $5,000 account next to the same money in SPY
- :mod:`~arc.research.two_way`   counts and detail of the both-directions study (E30.9)
- :mod:`~arc.research.cli`       ``python -m arc.research.cli``, also ``arc research``

An import-linter contract keeps this package off the old backtester, ML, experiments,
personas, the pipeline, the stock universe, Slack, the broker and execution.
"""
