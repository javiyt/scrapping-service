"""DDGS search provider — native in-process metasearch backend.

- :class:`DdgsConfig` — validated provider configuration
  (``proxy`` is a secret: excluded from serialization, masked in repr).
- :class:`DdgsProvider` — the :class:`SearchProvider` implementation.
- :mod:`mapping` — the only place where DDGS method/parameter/backend names
  live.

The underlying ``ddgs`` library is an **optional dependency** (the
``search-ddgs`` extra): the provider reports ``available=false`` with a
clear reason when it is not installed, and the service still boots.
"""

from app.search.providers.ddgs.config import DdgsConfig
from app.search.providers.ddgs.provider import DdgsProvider

__all__ = ["DdgsConfig", "DdgsProvider"]
