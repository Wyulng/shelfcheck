"""Light adapters for designated external word sources.

Adapted from ``backend/services/collectors/amazon_suggest.py`` and
``ebay_suggest.py``.  Those modules import ``collector_state`` (and therefore
the database layer), so this file keeps only the endpoint mappings, HTTP
request, and response parsing.  Nothing here imports Qdrant, BM25, the web
application, or the collector database.
The plugin queries the sources for one row at a time and returns candidate
phrases.  Candidates are not trusted: the workflow screens every phrase with
the per-country rule layer before drafting.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Iterable

from .screening import tokenize
from .state import atomic_write_json, read_json

logger = logging.getLogger(__name__)

SOURCE_NAMES = ("amazon_suggest", "ebay_suggest")
DEFAULT_TIMEOUT = 5.0
DEFAULT_TOTAL_TIMEOUT = 20.0
DEFAULT_CACHE_TTL = 3600.0

# Public site IDs only.  These are the same market mappings used by the repo's
# existing collectors; no service credentials are involved.
AMAZON_SITES = {
    "DE": {"domain": "de", "mid": "A1PA6795UKMFR9"},
    "UK": {"domain": "co.uk", "mid": "A1F83G8C2ARO7P"},
    "FR": {"domain": "fr", "mid": "A13V1IB3VIYZZH"},
    "IT": {"domain": "it", "mid": "APJ6JRA9NG5V4"},
    "ES": {"domain": "es", "mid": "A1RKKUPIHCS9HS"},
    "NL": {"domain": "nl", "mid": "A1805IZSGTT6HS"},
}
EBAY_SITES = {"UK": 3, "DE": 77, "FR": 71, "IT": 101, "ES": 186, "NL": 146}

_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"


class SourceFetchError(RuntimeError):
    """One suggest endpoint did not return a usable response."""


def _cache_key(country: str, source: str, seed: str) -> str:
    material = f"{country.upper()}|{source}|{seed.casefold()}".encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def _read_cached_suggestions(
    cache_dir: str | Path | None,
    country: str,
    source: str,
    seed: str,
    *,
    ttl: float,
    clock: Callable[[], float],
) -> list[str] | None:
    if cache_dir is None or ttl <= 0:
        return None
    path = Path(cache_dir) / f"{_cache_key(country, source, seed)}.json"
    payload = read_json(path)
    if not isinstance(payload, dict):
        return None
    try:
        age = clock() - float(payload.get("fetched_at"))
    except (TypeError, ValueError):
        return None
    if age < 0 or age > ttl:
        return None
    suggestions = payload.get("suggestions")
    if not isinstance(suggestions, list):
        return None
    return [str(item) for item in suggestions]


def _write_cached_suggestions(
    cache_dir: str | Path | None,
    country: str,
    source: str,
    seed: str,
    suggestions: list[str],
    *,
    clock: Callable[[], float],
) -> None:
    if cache_dir is None:
        return
    path = Path(cache_dir) / f"{_cache_key(country, source, seed)}.json"
    try:
        atomic_write_json(path, {
            "fetched_at": clock(),
            "country": country.upper(),
            "source": source,
            "seed": seed,
            "suggestions": list(suggestions),
        })
    except OSError:  # pragma: no cover - cache is an optimization only
        logger.warning("[shelfcheck-plugin] 无法写入词源缓存: %s", path)


def _get_json(url: str, params: dict[str, Any], timeout: float) -> Any:
    query = urllib.parse.urlencode(params)
    request = urllib.request.Request(
        f"{url}?{query}",
        headers={
            "User-Agent": _USER_AGENT,
            "Accept": "application/json",
            "Referer": "https://www.amazon.com/" if "amazon" in url else "https://www.ebay.com/",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if getattr(response, "status", 200) != 200:
                raise SourceFetchError(f"HTTP {response.status}")
            charset = response.headers.get_content_charset() or "utf-8"
            return json.loads(response.read().decode(charset, errors="replace"))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError,
            json.JSONDecodeError) as exc:
        raise SourceFetchError(str(exc)) from exc


def _clean_suggestion(value: object, seed: str) -> str | None:
    text = " ".join(str(value or "").split()).strip()
    if not text or text.casefold() == seed.casefold():
        return None
    if text.isdigit() or len(text) < 2:
        return None
    return text


def fetch_amazon_suggestions(
    country: str, seed: str, *, timeout: float = DEFAULT_TIMEOUT
) -> list[str]:
    """Fetch Amazon completion suggestions for one seed, no caching layer."""
    site = AMAZON_SITES.get(country)
    if not site:
        raise SourceFetchError(f"Amazon suggest has no site for {country}")
    data = _get_json(
        f"https://completion.amazon.{site['domain']}/api/2017/suggestions",
        {
            "limit": 11,
            "prefix": seed,
            "alias": "aps",
            "site-variant": "desktop",
            "mid": site["mid"],
        },
        timeout,
    )
    if not isinstance(data, dict) or not isinstance(data.get("suggestions"), list):
        raise SourceFetchError("Amazon suggest response has no suggestions list")
    results = []
    for item in data["suggestions"]:
        value = item.get("value") if isinstance(item, dict) else None
        cleaned = _clean_suggestion(value, seed)
        if cleaned:
            results.append(cleaned)
    return results


def fetch_ebay_suggestions(
    country: str, seed: str, *, timeout: float = DEFAULT_TIMEOUT
) -> list[str]:
    """Fetch eBay autosug suggestions for one seed, no caching layer."""
    site_id = EBAY_SITES.get(country)
    if site_id is None:
        raise SourceFetchError(f"eBay suggest has no site for {country}")
    data = _get_json(
        "https://autosug.ebay.com/autosug",
        {"kwd": seed, "sId": site_id, "fmt": "osr"},
        timeout,
    )
    if not isinstance(data, list) or len(data) < 2 or not isinstance(data[1], list):
        raise SourceFetchError("eBay suggest response has no suggestion list")
    results = []
    for item in data[1]:
        if not isinstance(item, str):
            continue
        cleaned = _clean_suggestion(item, seed)
        if cleaned:
            results.append(cleaned)
    return results


_FETCHERS = {
    "amazon_suggest": fetch_amazon_suggestions,
    "ebay_suggest": fetch_ebay_suggestions,
}


def resolve_seeds(product: dict[str, Any], seeds: Iterable[str] | None = None) -> list[str]:
    """Pick a small seed set for the word sources.

    Callers (the agent) should normally pass market-language seeds.  When they
    do not, the plugin falls back to the existing title, tags, category, and
    Latin description tokens.  An empty result is meaningful: the row has no
    seed and must not be drafted from invented words.
    """
    if isinstance(seeds, str):
        seeds = [part.strip() for part in seeds.split(",") if part.strip()]
    candidates: list[str] = []
    if seeds:
        candidates.extend(str(seed) for seed in seeds)
    else:
        for field in ("title", "category"):
            value = str(product.get(field) or "").strip()
            if value:
                candidates.append(value)
        candidates.extend(str(tag) for tag in product.get("tags") or [])
        description = str(product.get("description") or "")
        latin_tokens = [
            token for token in tokenize(description)
            if re.search(r"[a-zA-Z]", token) and len(token) > 2
        ]
        candidates.extend(latin_tokens[:6])
    result: list[str] = []
    seen: set[str] = set()
    for seed in candidates:
        text = " ".join(str(seed).split()).strip()
        key = text.casefold()
        if not text or key in seen:
            continue
        seen.add(key)
        result.append(text)
        if len(result) >= 8:
            break
    return result


def fetch_word_sources(
    country: str,
    seeds: Iterable[str],
    *,
    source_names: Iterable[str] = SOURCE_NAMES,
    timeout: float = DEFAULT_TIMEOUT,
    total_timeout: float = DEFAULT_TOTAL_TIMEOUT,
    cache_dir: str | Path | None = None,
    cache_ttl: float = DEFAULT_CACHE_TTL,
    clock: Callable[[], float] | None = None,
    monotonic: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Query designated sources with a per-request and an overall timeout.

    Successful suggestions are cached under ``cache_dir`` for ``cache_ttl``
    seconds.  A slow row stops at ``total_timeout`` instead of waiting for
    every seed/source pair; collected candidates remain usable and the row can
    be retried later through the normal ``sources``/``resume`` path.
    """
    if isinstance(seeds, str):
        seeds = [part.strip() for part in seeds.split(",") if part.strip()]
    if isinstance(source_names, str):
        source_names = [source_names]
    source_list = list(source_names)
    seed_list = [seed for seed in seeds if str(seed).strip()]
    clock = clock or time.time
    monotonic = monotonic or time.monotonic
    started = monotonic()
    deadline = started + max(0.0, float(total_timeout))

    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    reports: list[dict[str, Any]] = []
    timed_out = False

    for source_index, source_name in enumerate(source_list):
        if timed_out:
            break
        fetcher = _FETCHERS.get(source_name)
        if fetcher is None:
            reports.append({"source": source_name, "status": "unsupported", "count": 0})
            continue
        source_count = 0
        cached_count = 0
        errors: list[str] = []
        for seed in seed_list:
            if monotonic() >= deadline:
                timed_out = True
                errors.append("total timeout exceeded")
                break
            cached = _read_cached_suggestions(
                cache_dir, country, source_name, seed, ttl=cache_ttl, clock=clock
            )
            if cached is not None:
                suggestions = cached
                cached_count += 1
            else:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    timed_out = True
                    errors.append("total timeout exceeded")
                    break
                request_timeout = max(0.05, min(float(timeout), remaining))
                try:
                    suggestions = fetcher(country, seed, timeout=request_timeout)
                except (SourceFetchError, TimeoutError, OSError) as exc:
                    errors.append(f"{seed}: {exc}")
                    logger.warning("[shelfcheck-plugin] %s 源查询失败: %s", source_name, exc)
                    continue
                _write_cached_suggestions(
                    cache_dir, country, source_name, seed, list(suggestions), clock=clock
                )
            for rank, word in enumerate(suggestions):
                key = word.casefold()
                if key in seen:
                    continue
                seen.add(key)
                candidates.append({
                    "word": word,
                    "origin": "word_source",
                    "source": source_name,
                    "seed": seed,
                    "rank": rank,
                    "rank_score": round(max(0.1, 1.0 - rank / 15.0), 4),
                })
                source_count += 1
        if timed_out:
            status = "timeout"
        else:
            status = "ok" if source_count else ("failed" if errors else "empty")
        reports.append({
            "source": source_name,
            "status": status,
            "count": source_count,
            "cached": cached_count,
            "errors": errors[:5],
        })
        if timed_out:
            for skipped in source_list[source_index + 1:]:
                reports.append({
                    "source": skipped,
                    "status": "timeout",
                    "count": 0,
                    "cached": 0,
                    "errors": ["total timeout exceeded"],
                })

    return {
        "country": country,
        "seeds": seed_list,
        "status": "ok" if candidates else "empty",
        "candidates": candidates,
        "sources": reports,
        "timed_out": timed_out,
        "elapsed_seconds": round(monotonic() - started, 3),
        "timeout_seconds": float(total_timeout),
    }
