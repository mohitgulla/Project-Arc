"""Trigger watcher: evaluates entry/exit rules as market data arrives (E31.2, D146).

Log only. It writes ``rule_events``, heartbeats and ops alerts; it never proposes or orders.
"""
