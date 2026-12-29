"""Account, quote, pricing and open-book reads, shared by every order path (E34.2, D200).

* :mod:`arc.book.account`: the gate's account snapshot, live caps, day-trade count.
* :mod:`arc.book.quotes`: leg quotes and the check a close must pass.
* :mod:`arc.book.pricing`: a structure re-priced from a fresh chain, and its limit price.
* :mod:`arc.book.open_book`: open positions, their max loss and Greeks.
* :mod:`arc.book.gate_inputs`: the gate's market snapshot, earnings, trend, correlations.
* :mod:`arc.book.exit_ev`: the managed-exit numbers behind the Net EV floor.
* :mod:`arc.book.order_budget`: today's order budget and the settings it implies.
* :mod:`arc.book.run`: what a job step records when it reads the account.

Everything here is plain code over market data, the audit store and the broker account.
Nothing submits an order. Import the module you need; this package loads none of them.
"""
