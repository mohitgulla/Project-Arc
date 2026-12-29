"""The engine's database (E34.5, D201): 15 tables, one file for paper and one for live.

* ``schema/``: the tables, their checks and the append-only triggers.
* :mod:`arc.engine_store.models`: one pydantic model per table.
* :mod:`arc.engine_store.repos`: small repositories; a trade's kind is always named.
* :mod:`arc.engine_store.files`: ``arc engine init``, and the only way to open a file.

The audit store in :mod:`arc.store` stays as a read-only record. Import the module you need.
"""
