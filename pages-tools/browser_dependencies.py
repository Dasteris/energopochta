"""Pandas is installed in the browser only when a route needs it."""
from importlib import import_module


class DeferredPandas:
    def __getattr__(self, name):
        return getattr(import_module('pandas'), name)


pandas = DeferredPandas()
