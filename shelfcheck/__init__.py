"""Shelfcheck assistant plugin.

The plugin is a local tool path for an assistant.  It reads an SKU table,
screens words with the bundled rule layer, checks listing information with the
bundled listing-compliance layer, scores drafts with its own deterministic
rubric, and exports a timestamped workbook.  It needs no web application,
Qdrant, Docker Compose, Keycloak, BM25, or vector search to run.
"""

from __future__ import annotations

__version__ = "0.1.0"

__all__ = ["__version__"]
