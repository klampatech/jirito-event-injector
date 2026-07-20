#!/usr/bin/env python3
"""jirito-event-injector — re-export shim.

The real plugin code lives in ``plugin.py`` (canonical source of truth).
This ``__init__.py`` re-exports ``register`` so the Hermes plugin loader
can find it when importing the ``jirito-event-injector`` package.
"""

from .plugin import register

__all__ = ["register"]
