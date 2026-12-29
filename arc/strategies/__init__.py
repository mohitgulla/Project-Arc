"""Strategies as frozen files (E34.6): what is traded, and at which stage.

* :mod:`arc.strategies.files`: one version, ``config/strategies/<id>.v<n>.yaml``, and its hash
* :mod:`arc.strategies.stages`: ``config/strategy_stages.yaml``, the hash and stage the owner
  approved per version. :func:`~arc.strategies.stages.load_registry` refuses a changed file.
* :mod:`arc.strategies.register`: writes the versions to the engine's store
* :mod:`arc.strategies.assumptions`: hashes of the cost and exit files a study ran with
"""
