"""Candidate screening helpers.

Every external-source word and every competitor word passes through
:mod:`shelfcheck.compliance` before it can become reusable.  The rule findings are
stored separately from any model findings.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Iterable

from .compliance import apply_model_findings, market_rule_coverage, screen_draft_texts, screen_words

DEFAULT_TOP_N = 20
_UMLAUT_ROMANIZATION = str.maketrans({
    "ä": "ae",
    "ö": "oe",
    "ü": "ue",
    "ß": "ss",
    "Ä": "ae",
    "Ö": "oe",
    "Ü": "ue",
})

_STOPWORDS = {
    # English
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in", "is",
    "it", "of", "on", "or", "the", "to", "with", "women", "men", "kids", "new",
    # German
    "der", "die", "das", "den", "dem", "des", "ein", "eine", "einer", "und",
    "oder", "für", "über", "mit", "von", "zu", "im", "in", "am", "auf", "aus",
    "bei", "beim", "zum", "zur", "durch", "gegen", "ohne", "um", "als", "auch",
    "nicht", "sich", "ist", "sind", "wird", "werden",
    # French
    "le", "la", "les", "un", "une", "des", "du", "de", "et", "ou", "pour",
    "avec", "sur", "dans", "par", "au", "aux", "en",
    # Dutch
    "de", "het", "een", "en", "of", "voor", "met", "van", "op", "in", "bij",
    # Italian
    "il", "lo", "la", "i", "gli", "le", "un", "una", "e", "o", "per", "con",
    "su", "di", "da", "in",
    # Spanish
    "el", "la", "los", "las", "un", "una", "unos", "unas", "y", "o", "para",
    "con", "sobre", "de", "del", "en",
}

# German umlauts often appear romanized in marketplace search suggestions.
# Derive the variants from the curated list instead of hand-adding each one.
_STOPWORDS |= {
    token.translate(_UMLAUT_ROMANIZATION)
    for token in list(_STOPWORDS)
    if token.translate(_UMLAUT_ROMANIZATION) != token
}

_TOKEN_RE = re.compile(r"[^\W_]+(?:['’\-][^\W_]+)*", re.UNICODE)


def normalize_text(text: object) -> str:
    """NFKC + whitespace normalization; case is preserved for display."""
    return " ".join(unicodedata.normalize("NFKC", str(text or "")).split())


def tokenize(text: object) -> list[str]:
    """Return lowercase word tokens; CJK runs become character bigrams."""
    normalized = normalize_text(text).casefold()
    tokens: list[str] = []
    for match in _TOKEN_RE.finditer(normalized):
        token = match.group(0)
        if not token:
            continue
        if any("\u4e00" <= char <= "\u9fff" for char in token):
            chars = [char for char in token if "\u4e00" <= char <= "\u9fff"]
            if len(chars) == 1:
                tokens.append(chars[0])
            else:
                tokens.extend("".join(chars[i:i + 2]) for i in range(len(chars) - 1))
        else:
            tokens.append(token)
    return tokens


def content_tokens(text: object) -> list[str]:
    """Tokenize and drop common function words used across the six markets."""
    return [token for token in tokenize(text) if token not in _STOPWORDS and len(token) > 1]


def is_stopword(token: object) -> bool:
    """Return whether a token is a known function word or a romanized variant."""
    return str(token or "").casefold() in _STOPWORDS


def has_stopword(word: object) -> bool:
    """Return whether any token in a phrase is a function word."""
    return any(token in _STOPWORDS for token in tokenize(word))


def is_long_tail(word: str) -> bool:
    """A long tail has at least two meaningful words and no function word.

    A single long compound is deliberately not a long tail: marketplace
    suggestions such as ``wanderhalbschuhe`` are head terms, not long-tail
    coverage.
    """
    if has_stopword(word):
        return False
    return len({token for token in content_tokens(word) if len(token) > 1}) >= 2


def extract_phrase_candidates(texts: Iterable[str], *, max_phrases: int = 120) -> list[str]:
    """Extract unigrams and short n-grams that contain no stopword.

    Windows are taken over the original token order; a stopword inside a
    two- or three-token window invalidates that whole window.  This prevents
    phrases like ``fuer Trekking`` from being stitched together by dropping
    the function word and joining the remaining tokens.
    """
    phrases: list[str] = []
    seen: set[str] = set()

    def add(candidate: str) -> None:
        text = normalize_text(candidate)
        if not text or has_stopword(text):
            return
        key = text.casefold()
        if key in seen:
            return
        if len(content_tokens(text)) == 0:
            return
        if len(phrases) >= max_phrases:
            return
        seen.add(key)
        phrases.append(text)

    for text in texts:
        normalized = normalize_text(text)
        if not normalized:
            continue
        tokens = _TOKEN_RE.findall(normalized)
        for token in tokens:
            if token.casefold() not in _STOPWORDS:
                add(token)
        for size in (2, 3):
            for start in range(0, max(0, len(tokens) - size + 1)):
                window = tokens[start:start + size]
                if any(token.casefold() in _STOPWORDS for token in window):
                    continue
                add(" ".join(window))
    return phrases


def _product_anchor_tokens(product: dict[str, Any] | None) -> set[str]:
    if not product:
        return set()
    text = " ".join(
        str(product.get(field) or "")
        for field in (
            "description", "category", "specs", "material", "audience",
            "color", "size", "title",
        )
    )
    return {token for token in content_tokens(text) if len(token) > 1}


def _relevance_key(word: str, product_tokens: set[str]) -> tuple[int, float, int]:
    tokens = [token for token in content_tokens(word) if len(token) > 1]
    if not tokens or not product_tokens:
        return (0, 0.0, len(tokens))
    matched = sum(1 for token in tokens if token in product_tokens)
    return (matched, matched / len(tokens), len(tokens))


def rank_candidates(
    entries: Iterable[dict[str, Any]],
    product: dict[str, Any] | None,
    *,
    limit: int = DEFAULT_TOP_N,
) -> list[dict[str, Any]]:
    """Order candidates by overlap with the product text and keep Top-N."""
    materialized = list(entries)
    product_tokens = _product_anchor_tokens(product)
    if not product_tokens:
        return materialized[:limit] if limit is not None else materialized
    indexed = list(enumerate(materialized))
    indexed.sort(
        key=lambda item: (
            _relevance_key(str(item[1].get("word", "")), product_tokens),
            -item[0],
        ),
        reverse=True,
    )
    ranked = [entry for _, entry in indexed]
    return ranked[:limit] if limit is not None else ranked


def screen_candidate_pool(
    country: str,
    candidates: Iterable[object],
    *,
    default_origin: str = "word_source",
    product: dict[str, Any] | None = None,
    limit: int | None = DEFAULT_TOP_N,
) -> dict:
    """Screen a mixed candidate pool, filter stopword phrases, and keep Top-N.

    ``limit`` applies to the reusable ``passed`` pool only.  Review and blocked
    entries remain visible so a hard rule is never hidden by ranking.
    """
    if limit is not None and int(limit) < 1:
        raise ValueError("candidate top-N must be at least 1")
    normalized_candidates = []
    filtered: list[dict[str, Any]] = []
    for item in candidates:
        if isinstance(item, dict):
            payload = dict(item)
        else:
            payload = {"word": str(item), "origin": default_origin}
        payload.setdefault("origin", default_origin)
        word = normalize_text(payload.get("word", ""))
        if has_stopword(word):
            payload["word"] = word
            payload["filtered_reason"] = "stopword"
            payload["long_tail"] = False
            filtered.append(payload)
            continue
        payload["word"] = word
        payload["long_tail"] = is_long_tail(word)
        normalized_candidates.append(payload)
    result = screen_words(normalized_candidates, country)
    annotations = {
        " ".join(str(item.get("word", "")).casefold().split()): item
        for item in normalized_candidates
    }
    for bucket in ("passed", "review", "blocked"):
        for entry in result[bucket]:
            extra = annotations.get(" ".join(entry["word"].casefold().split()), {})
            entry["long_tail"] = bool(extra.get("long_tail"))
            entry["rank_score"] = extra.get("rank_score")
            entry["origin"] = entry.get("origin") or extra.get("origin")
    before_limit = len(result["passed"])
    result["passed"] = rank_candidates(result["passed"], product, limit=limit) if limit is not None else result["passed"]
    result["filtered"] = filtered
    result["counts"] = {
        "passed": len(result["passed"]),
        "review": len(result["review"]),
        "blocked": len(result["blocked"]),
        "filtered": len(filtered),
        "allow": sum(1 for entry in result["passed"] if entry.get("decision") == "allow"),
        "none": sum(1 for entry in result["passed"] if entry.get("decision") != "allow"),
    }
    result["pool"] = {
        "limit": limit,
        "before_limit": before_limit,
        "after_limit": len(result["passed"]),
        "filtered_stopwords": len(filtered),
    }
    result["rule_coverage"] = market_rule_coverage(country)
    return result


def _dedupe_entries(entries: Iterable[dict]) -> list[dict]:
    seen: set[str] = set()
    result: list[dict] = []
    for entry in entries:
        key = " ".join(str(entry.get("word", "")).casefold().split())
        if not key or key in seen:
            continue
        seen.add(key)
        result.append(entry)
    return result


def screen_competitor_texts(
    country: str,
    competitors: Iterable[object],
    *,
    product: dict[str, Any] | None = None,
    limit: int = DEFAULT_TOP_N,
) -> dict:
    """Screen both full competitor titles and phrases extracted from them.

    The full-title pass guarantees that a prohibited or warning word late in a
    long title is still seen even when the phrase cap is reached.  Passing
    titles are not added to the reusable pool; only the reference phrases are.
    """
    titles: list[str] = []
    for item in competitors:
        if isinstance(item, dict):
            title = item.get("title") or item.get("text") or ""
        else:
            title = str(item)
        text = normalize_text(title)
        if text:
            titles.append(text)
    phrases = extract_phrase_candidates(titles)
    result = screen_candidate_pool(
        country, phrases, default_origin="competitor", product=product, limit=limit
    )
    title_screen = screen_words(
        titles, country, origin="competitor", source="competitor_title"
    )
    result["blocked"] = _dedupe_entries(title_screen["blocked"] + result["blocked"])
    result["review"] = _dedupe_entries(title_screen["review"] + result["review"])
    result["rule_findings"] = title_screen["rule_findings"] + result["rule_findings"]
    result["counts"] = {
        "passed": len(result["passed"]),
        "review": len(result["review"]),
        "blocked": len(result["blocked"]),
        "filtered": len(result.get("filtered", [])),
        "allow": sum(1 for entry in result["passed"] if entry.get("decision") == "allow"),
        "none": sum(1 for entry in result["passed"] if entry.get("decision") != "allow"),
    }
    result["competitor_titles"] = titles
    return result


def merge_candidate_screenings(*screenings: dict, country: str) -> dict:
    """Merge independent screenings, de-duplicating by word.

    A blocked/review verdict wins over a passed verdict for the same word, so a
    word cannot become reusable by appearing in a second source.
    """
    merged: dict[str, dict] = {}
    order: list[str] = []
    rule_findings: list[dict] = []
    filtered: list[dict] = []
    coverage: dict[str, Any] | None = None
    for screening in screenings:
        if not screening:
            continue
        if coverage is None and isinstance(screening.get("rule_coverage"), dict):
            coverage = dict(screening["rule_coverage"])
        for finding in screening.get("rule_findings", []):
            rule_findings.append(dict(finding))
        for entry in screening.get("filtered", []):
            filtered.append(dict(entry))
        for bucket_rank, bucket in ((2, "blocked"), (1, "review"), (0, "passed")):
            for entry in screening.get(bucket, []):
                key = " ".join(str(entry.get("word", "")).casefold().split())
                if not key:
                    continue
                current = merged.get(key)
                if current is None:
                    merged[key] = dict(entry)
                    order.append(key)
                else:
                    current_rank = (
                        2 if current.get("blocked")
                        else 1 if current.get("requires_human_review")
                        else 0
                    )
                    if bucket_rank > current_rank:
                        merged[key] = dict(entry)
                    else:
                        for origin in str(entry.get("origin") or "").split(","):
                            if origin and origin not in str(current.get("origin") or ""):
                                current["origin"] = (
                                    f"{current.get('origin')},{origin}"
                                    if current.get("origin") else origin
                                )
    passed = [merged[key] for key in order if not merged[key].get("blocked") and not merged[key].get("requires_human_review")]
    review = [merged[key] for key in order if merged[key].get("requires_human_review")]
    blocked = [merged[key] for key in order if merged[key].get("blocked")]
    decisions = {
        "allow": sum(1 for entry in passed if entry.get("decision") == "allow"),
        "none": sum(1 for entry in passed if entry.get("decision") != "allow"),
    }
    return {
        "country": country,
        "passed": passed,
        "review": review,
        "blocked": blocked,
        "filtered": _dedupe_entries(filtered),
        "rule_findings": rule_findings,
        "rule_coverage": coverage,
        "counts": {
            "passed": len(passed),
            "review": len(review),
            "blocked": len(blocked),
            "filtered": len(_dedupe_entries(filtered)),
            **decisions,
        },
        "decisions": decisions,
    }


def screen_draft(country: str, title: str, tags: Iterable[str]) -> dict:
    """Re-screen the draft text with the target market's built-in rules."""
    return screen_draft_texts(title, tags, country)


def attach_model_findings(screening: dict, model_findings: Iterable[object] | None) -> dict:
    """Store model findings separately; never alter rule findings in place."""
    result = apply_model_findings(screening, model_findings)
    return {
        "model_findings": result["findings"],
        "rule_findings": result["rule_findings"],
    }
