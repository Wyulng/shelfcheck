"""Deterministic draft scoring for the Shelfcheck plugin.

Scores are always computed by this module, never by the foundation model.  The
fixed rubric is:

* tightness to the product: 30%
* useful long-tail coverage: 25%
* comparison with similar competitors: 20%
* readability: 15%
* key-information completeness: 10%

Readability uses mechanical signals only (length, repetition, duplicate tags,
and stuffing).  Key-information deductions apply only to fields the table
actually provided.  Hard compliance is checked outside this module and can
never be replaced by a score.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from difflib import SequenceMatcher
from typing import Any, Iterable

from .screening import content_tokens, is_long_tail, normalize_text, tokenize

RUBRIC_VERSION = "shelfcheck-plugin-rubric-2"
DEFAULT_THRESHOLD = 70
WEIGHTS = {
    "tightness": 0.30,
    "long_tail": 0.25,
    "competitors": 0.20,
    "readability": 0.15,
    "key_info": 0.10,
}
KEY_INFO_FIELDS = ("specs", "material", "audience", "color", "size")
COMPETITOR_COPY_PENALTY = 25
_KEY_INFO_SYNONYMS = {
    "men": ("men", "man", "male", "herren", "homme", "hommes", "heren", "uomo", "hombres", "männer", "manner"),
    "women": ("women", "woman", "female", "damen", "femme", "femmes", "dames", "donna", "mujeres", "frauen"),
    "kids": ("kids", "kid", "children", "child", "kinder", "enfant", "enfants", "kinderen", "bambini", "niños", "ninos"),
    "unisex": ("unisex",),
    "waterproof": ("waterproof", "wasserdicht", "wasserdichte", "imperméable", "impermeable", "waterdicht", "impermeabile", "impermeable"),
    "lightweight": ("lightweight", "leicht", "leichte", "léger", "leger", "lichtgewicht", "leggero", "ligero"),
    "cotton": ("cotton", "baumwolle", "coton", "katoen", "cotone", "algodón", "algodon"),
    "leather": ("leather", "leder", "cuir", "leer", "pelle", "cuero"),
    "wood": ("wood", "wooden", "holz", "bois", "hout", "legno", "madera"),
    "plastic": ("plastic", "kunststoff", "plastique", "plastica", "plástico", "plastico"),
}


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _phrase_present(phrase: str, title: str, tags: Iterable[str]) -> bool:
    phrase_text = normalize_text(phrase).casefold()
    if not phrase_text:
        return False
    combined = " ".join(
        [normalize_text(title), *[normalize_text(tag) for tag in tags]]
    ).casefold()
    if phrase_text in combined:
        return True
    phrase_tokens = tokenize(phrase_text)
    if not phrase_tokens:
        return False
    combined_tokens = tokenize(combined)
    width = len(phrase_tokens)
    if width == 1:
        return phrase_tokens[0] in combined_tokens
    return any(
        combined_tokens[index:index + width] == phrase_tokens
        for index in range(max(0, len(combined_tokens) - width + 1))
    )


def _unique_words(entries: Iterable[object]) -> list[dict[str, Any]]:
    unique: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for item in entries:
        if isinstance(item, dict):
            word = normalize_text(item.get("word") or item.get("query") or "")
            payload = dict(item)
        else:
            word = normalize_text(item)
            payload = {"word": word}
        if not word:
            continue
        if "long_tail" not in payload:
            payload["long_tail"] = is_long_tail(word)
        key = word.casefold()
        if key not in unique:
            unique[key] = payload
            order.append(key)
        elif not unique[key].get("long_tail") and payload.get("long_tail"):
            unique[key]["long_tail"] = True
    return [unique[key] for key in order]


def _coverage(entries: list[dict[str, Any]], title: str, tags: list[str]) -> tuple[int, int]:
    if not entries:
        return 0, 0
    used = sum(
        1 for entry in entries
        if _phrase_present(str(entry.get("word", "")), title, tags)
    )
    return used, len(entries)


def _matched_entries(
    entries: list[dict[str, Any]], title: str, tags: list[str]
) -> list[str]:
    return [
        normalize_text(entry.get("word", ""))
        for entry in entries
        if _phrase_present(str(entry.get("word", "")), title, tags)
    ]


def pool_hash(entries: Iterable[object]) -> str:
    """Stable SHA-256 of the qualified candidate pool used for scoring.

    The rubric version includes this value, so a score can be traced back to
    the exact word pool it was computed against.
    """
    keys: set[str] = set()
    for item in entries:
        if isinstance(item, dict):
            word = normalize_text(item.get("word") or item.get("query") or "")
            long_tail = "1" if item.get("long_tail") else "0"
        else:
            word = normalize_text(item)
            long_tail = "0"
        if word:
            keys.add(f"{word.casefold()}|{long_tail}")
    material = "\n".join(sorted(keys)).encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def _anchor_tokens(product: dict[str, Any]) -> list[str]:
    """Latin-script product anchors; CJK-only descriptions cannot be matched mechanically."""
    text = " ".join(str(product.get(field) or "") for field in (
        "description", "category", "specs", "material", "audience", "color", "size"
    ))
    seen: set[str] = set()
    anchors: list[str] = []
    for token in content_tokens(text):
        if not re.search(r"[a-z0-9]", token, re.IGNORECASE):
            continue
        if token in seen:
            continue
        seen.add(token)
        anchors.append(token)
    return anchors


def _tightness(
    product: dict[str, Any],
    title: str,
    tags: list[str],
    passed: list[dict[str, Any]],
) -> tuple[float, dict[str, Any]]:
    used, total = _coverage(passed, title, tags)
    matched = _matched_entries(passed, title, tags)
    passed_ratio = used / total if total else 0.0
    anchors = _anchor_tokens(product)
    if anchors:
        anchor_set = set(anchors)
        draft_tokens = set(tokenize(title) + [token for tag in tags for token in tokenize(tag)])
        matched_count = len(anchor_set & draft_tokens)
        anchor_ratio = min(1.0, matched_count / min(len(anchors), 20))
        ratio = 0.65 * passed_ratio + 0.35 * anchor_ratio
        mode = "passed_words+description"
    else:
        anchor_ratio = None
        ratio = passed_ratio
        mode = "passed_words"
    return _clamp(ratio), {
        "mode": mode,
        "passed_used": used,
        "passed_total": total,
        "passed_ratio": round(passed_ratio, 4),
        "matched_passed_words": matched,
        "description_anchor_ratio": None if anchor_ratio is None else round(anchor_ratio, 4),
    }


def _stuffing_stats(title: str, tags: list[str]) -> dict[str, Any]:
    """Mechanical stuffing measures, scoped per field.

    Repeating a word between a title and a tag is normal coverage, not
    stuffing.  Repetition is therefore measured inside the title and inside
    each individual tag; duplicate tags are counted separately.
    """
    title_tokens = tokenize(title)
    title_counts = Counter(title_tokens)
    title_unique = len(title_counts)
    title_repeated_ratio = (
        0.0 if not title_tokens else 1.0 - (title_unique / len(title_tokens))
    )
    title_max_frequency = max(title_counts.values(), default=0)

    tag_max_frequency = 0
    tag_repeated_ratio = 0.0
    for tag in tags:
        tokens = tokenize(tag)
        counts = Counter(tokens)
        tag_max_frequency = max(tag_max_frequency, max(counts.values(), default=0))
        if tokens:
            tag_repeated_ratio = max(
                tag_repeated_ratio, 1.0 - (len(counts) / len(tokens))
            )

    all_tokens = title_tokens + [token for tag in tags for token in tokenize(tag)]
    duplicate_tags = len(tags) - len({normalize_text(tag).casefold() for tag in tags})
    hard = (
        title_max_frequency >= 4
        or title_repeated_ratio > 0.45
        or tag_max_frequency >= 4
        or tag_repeated_ratio > 0.60
        or len(tags) > 25
        or duplicate_tags >= 2
    )
    mild = (
        title_max_frequency == 3
        or title_repeated_ratio > 0.30
        or tag_max_frequency == 3
        or tag_repeated_ratio > 0.40
        or len(tags) > 18
        or duplicate_tags == 1
    )
    return {
        "token_count": len(all_tokens),
        "unique_token_count": len(set(all_tokens)),
        "repeated_ratio": round(title_repeated_ratio, 4),
        "max_frequency": title_max_frequency,
        "tag_repeated_ratio": round(tag_repeated_ratio, 4),
        "tag_max_frequency": tag_max_frequency,
        "tag_count": len(tags),
        "duplicate_tags": duplicate_tags,
        "hard_stuffing": hard,
        "mild_stuffing": mild and not hard,
    }


def _long_tail(
    title: str,
    tags: list[str],
    passed: list[dict[str, Any]],
    stats: dict[str, Any],
) -> tuple[float, dict[str, Any]]:
    """Score long-tail coverage as hits / all eligible long tails.

    The old target was capped at six, so a large pool that used only a few
    words still received full marks.  The coverage ratio keeps the same 25%
    weight but makes the pool size matter.
    """
    long_tail_entries = [entry for entry in passed if entry.get("long_tail")]
    used, total = _coverage(long_tail_entries, title, tags)
    matched = _matched_entries(long_tail_entries, title, tags)
    if total == 0:
        base = 0.0
    else:
        base = used / total
    if stats["hard_stuffing"]:
        factor = 0.45
    elif stats["mild_stuffing"]:
        factor = 0.75
    else:
        factor = 1.0
    return _clamp(base * factor), {
        "used_long_tail": used,
        "available_long_tail": total,
        "coverage_ratio": round(base, 4),
        "matched_long_tail_words": matched,
        "stuffing_factor": factor,
        "note": (
            "按命中的合格长尾数 / 词池中合格长尾总数计算；不再按固定小目标封顶。"
            if total else "词池中没有合格长尾词，本项为 0。"
        ),
    }


def _near_identical(draft_title: str, competitor_titles: Iterable[str]) -> dict[str, Any] | None:
    draft_text = normalize_text(draft_title).casefold()
    draft_tokens = tokenize(draft_text)
    if len(draft_tokens) < 3:
        return None
    for competitor in competitor_titles:
        competitor_text = normalize_text(competitor).casefold()
        if not competitor_text:
            continue
        competitor_tokens = tokenize(competitor_text)
        if len(competitor_tokens) < 3:
            continue
        if draft_text == competitor_text:
            return {"reason": "exact_title", "competitor_title": competitor}
        draft_set, competitor_set = set(draft_tokens), set(competitor_tokens)
        union = draft_set | competitor_set
        jaccard = len(draft_set & competitor_set) / len(union) if union else 0.0
        sequence_ratio = SequenceMatcher(None, draft_text, competitor_text).ratio()
        if jaccard >= 0.85 or sequence_ratio >= 0.92:
            return {
                "reason": "near_identical_title",
                "competitor_title": competitor,
                "jaccard": round(jaccard, 4),
                "sequence_ratio": round(sequence_ratio, 4),
            }
        # A long shared passage is a copy even when the overall titles differ.
        matcher = SequenceMatcher(None, draft_tokens, competitor_tokens)
        longest = max((block.size for block in matcher.get_matching_blocks()), default=0)
        if longest >= 8 or (longest >= 5 and longest / max(1, len(draft_tokens)) >= 0.5):
            return {
                "reason": "copied_passage",
                "competitor_title": competitor,
                "longest_shared_tokens": longest,
            }
    return None


def _competitors(
    draft_title: str,
    tags: list[str],
    competitor_words: list[dict[str, Any]],
    competitor_titles: list[str],
    competitor_status: str | None,
) -> tuple[float, dict[str, Any], list[dict[str, Any]], int]:
    used, total = _coverage(competitor_words, draft_title, tags)
    matched = _matched_entries(competitor_words, draft_title, tags)
    copy = _near_identical(draft_title, competitor_titles)
    if total == 0:
        ratio = 0.6
        note = "没有可用的已通过竞品词；本项按中性分处理，不据此扣分。"
    else:
        ratio = min(1.0, used / min(total, 8))
        note = ""
    if copy:
        ratio = 0.0
    findings: list[dict[str, Any]] = []
    penalty = 0
    if copy:
        findings.append({
            "code": "competitor_copy",
            "severity": "high",
            "message": "标题与单个竞品标题几乎相同或整段照搬，按固定规则重扣。",
            **copy,
        })
        penalty = COMPETITOR_COPY_PENALTY
    return _clamp(ratio), {
        "used_competitor_words": used,
        "available_competitor_words": total,
        "matched_competitor_words": matched,
        "competitor_lookup_status": competitor_status or "unknown",
        "near_identical": bool(copy),
        "note": note,
    }, findings, penalty


def _readability(
    title: str, tags: list[str], stats: dict[str, Any]
) -> tuple[float, dict[str, Any]]:
    score = 1.0
    title_text = normalize_text(title)
    title_length = len(title_text)
    title_tokens = tokenize(title_text)
    notes: list[str] = []

    if title_length < 15:
        score -= 0.35
        notes.append("标题过短")
    elif title_length < 30:
        score -= 0.2
        notes.append("标题偏短")
    elif title_length > 220:
        score -= 0.35
        notes.append("标题过长")
    elif title_length > 180:
        score -= 0.15
        notes.append("标题偏长")

    if len(tags) == 0:
        score -= 0.3
        notes.append("没有标签")
    elif len(tags) < 3:
        score -= 0.15
        notes.append("标签过少")
    elif len(tags) > 30:
        score -= 0.4
        notes.append("标签过多")
    elif len(tags) > 20:
        score -= 0.2
        notes.append("标签偏多")

    long_tags = [tag for tag in tags if len(normalize_text(tag)) > 80]
    if long_tags:
        score -= min(0.2, 0.05 * len(long_tags))
        notes.append("单个标签过长")
    tiny_tags = [tag for tag in tags if 0 < len(normalize_text(tag)) < 2]
    if tiny_tags:
        score -= min(0.1, 0.02 * len(tiny_tags))
        notes.append("存在过短标签")

    if stats["max_frequency"] >= 5:
        score -= 0.3
        notes.append("同一个词重复过多")
    elif stats["max_frequency"] == 4:
        score -= 0.2
        notes.append("同一个词重复较多")
    elif stats["max_frequency"] == 3:
        score -= 0.1
        notes.append("同一个词出现三次")

    if stats["repeated_ratio"] > 0.45:
        score -= 0.25
        notes.append("整体重复率过高")
    elif stats["repeated_ratio"] > 0.30:
        score -= 0.12
        notes.append("整体重复率偏高")

    if stats["duplicate_tags"]:
        score -= min(0.3, 0.1 * stats["duplicate_tags"])
        notes.append("标签重复")

    if title_tokens and len(set(title_tokens)) / len(title_tokens) < 0.45:
        score -= 0.1
        notes.append("标题用词重复")

    return _clamp(score), {
        "title_length": title_length,
        "title_token_count": len(title_tokens),
        "tag_count": len(tags),
        "notes": notes,
    }


def _provided_key_info(product: dict[str, Any]) -> dict[str, str]:
    return {
        field: normalize_text(product.get(field))
        for field in KEY_INFO_FIELDS
        if normalize_text(product.get(field))
    }


def _synonyms(value: str) -> list[str]:
    """Small synonym table for key-information values across the six markets."""
    key = normalize_text(value).casefold()
    if key in _KEY_INFO_SYNONYMS:
        return list(_KEY_INFO_SYNONYMS[key])
    return [key]


def _token_variant_present(value: str, title: str, tags: list[str]) -> bool:
    """Match inflected forms such as ``wasserdicht`` / ``wasserdichte``."""
    draft_tokens = set(
        tokenize(title) + [token for tag in tags for token in tokenize(tag)]
    )
    for value_token in content_tokens(value):
        if len(value_token) < 5:
            continue
        for draft_token in draft_tokens:
            if len(draft_token) >= 5 and (
                draft_token.startswith(value_token)
                or value_token.startswith(draft_token)
            ):
                return True
    return False


def _key_info(
    product: dict[str, Any], title: str, tags: list[str]
) -> tuple[float, dict[str, Any]]:
    provided = _provided_key_info(product)
    if not provided:
        return 1.0, {
            "provided_fields": [],
            "present_fields": [],
            "unverifiable_fields": [],
            "note": "表格没有提供规格/材质/适用人群等字段，不扣分也不补写。",
        }
    present: list[str] = []
    unverifiable: list[str] = []
    for field, value in provided.items():
        if not re.search(r"[A-Za-z0-9]", value):
            unverifiable.append(field)
            continue
        numbers = re.findall(r"\d+(?:[.,]\d+)?", value)
        if numbers and not all(number in normalize_text(title) + " " + " ".join(tags) for number in numbers):
            continue
        if any(_phrase_present(synonym, title, tags) for synonym in _synonyms(value)):
            present.append(field)
            continue
        if _token_variant_present(value, title, tags):
            present.append(field)
            continue
        value_tokens = [token for token in content_tokens(value) if len(token) > 1]
        if value_tokens:
            draft_tokens = set(
                content_tokens(title) + [token for tag in tags for token in content_tokens(tag)]
            )
            matched = sum(1 for token in value_tokens if token in draft_tokens)
            if matched / len(value_tokens) >= 0.75:
                present.append(field)
    denominator = len(provided) - len(unverifiable)
    ratio = 1.0 if denominator == 0 else len(present) / denominator
    return _clamp(ratio), {
        "provided_fields": sorted(provided),
        "present_fields": sorted(present),
        "missing_fields": sorted(set(provided) - set(present) - set(unverifiable)),
        "unverifiable_fields": sorted(unverifiable),
        "note": (
            "仅检查表格提供的字段；非拉丁文本无法机械核对，按不可核对处理。"
            if unverifiable else "仅检查表格提供的字段。"
        ),
    }


def score_draft(
    product: dict[str, Any],
    draft: dict[str, Any],
    passed_words: Iterable[object],
    competitor_words: Iterable[object] = (),
    competitor_titles: Iterable[object] = (),
    *,
    threshold: int = DEFAULT_THRESHOLD,
    competitor_status: str | None = None,
) -> dict[str, Any]:
    """Score a draft with the fixed rubric and return component details.

    ``passed_words`` must only contain entries cleared by the rule layer.  This
    function does not screen words and does not call an LLM.
    """
    title = normalize_text(draft.get("title"))
    tags = [
        normalize_text(tag) for tag in draft.get("tags", [])
        if normalize_text(tag)
    ]
    passed = _unique_words(passed_words)
    fingerprint = pool_hash(passed)
    version = f"{RUBRIC_VERSION}+pool.{fingerprint[:12]}"
    competitors = _unique_words(competitor_words)
    competitor_title_texts = [
        normalize_text(item.get("title") if isinstance(item, dict) else item)
        for item in competitor_titles
    ]
    competitor_title_texts = [item for item in competitor_title_texts if item]
    stats = _stuffing_stats(title, tags)

    tightness, tightness_detail = _tightness(product, title, tags, passed)
    long_tail, long_tail_detail = _long_tail(title, tags, passed, stats)
    competitor_ratio, competitor_detail, competitor_findings, copy_penalty = _competitors(
        title, tags, competitors, competitor_title_texts, competitor_status
    )
    readability, readability_detail = _readability(title, tags, stats)
    key_info, key_info_detail = _key_info(product, title, tags)

    ratios = {
        "tightness": tightness,
        "long_tail": long_tail,
        "competitors": competitor_ratio,
        "readability": readability,
        "key_info": key_info,
    }
    components = {
        name: {
            "weight": WEIGHTS[name],
            "ratio": round(ratios[name], 4),
            "points": round(WEIGHTS[name] * ratios[name] * 100, 2),
        }
        for name in WEIGHTS
    }
    raw_total = sum(WEIGHTS[name] * ratios[name] for name in WEIGHTS) * 100
    total = max(0.0, raw_total - copy_penalty)
    total_int = int(round(total))
    findings: list[dict[str, Any]] = list(competitor_findings)
    if stats["hard_stuffing"]:
        findings.append({
            "code": "keyword_stuffing",
            "severity": "medium",
            "message": "标题或标签存在机械堆词，已按固定规则扣分。",
            "stats": {
                "max_frequency": stats["max_frequency"],
                "repeated_ratio": stats["repeated_ratio"],
                "tag_count": stats["tag_count"],
            },
        })
    if key_info_detail.get("missing_fields"):
        findings.append({
            "code": "key_info_missing",
            "severity": "medium",
            "message": "表格提供的规格/材质/适用人群等信息没有出现在标题或标签中。",
            "fields": key_info_detail["missing_fields"],
        })

    matched_words = {
        "passed": tightness_detail.get("matched_passed_words", []),
        "long_tail": long_tail_detail.get("matched_long_tail_words", []),
        "competitor": competitor_detail.get("matched_competitor_words", []),
    }
    return {
        "rubric_version": version,
        "rubric_policy": RUBRIC_VERSION,
        "pool_hash": fingerprint,
        "threshold": int(threshold),
        "total": total_int,
        "raw_total": round(raw_total, 2),
        "passed": total_int >= int(threshold),
        "components": components,
        "matched_words": matched_words,
        "details": {
            "tightness": tightness_detail,
            "long_tail": long_tail_detail,
            "competitors": competitor_detail,
            "readability": readability_detail,
            "key_info": key_info_detail,
            "stuffing": stats,
            "pool": {
                "hash": fingerprint,
                "version": version,
                "size": len(passed),
                "long_tail_total": long_tail_detail.get("available_long_tail", 0),
            },
        },
        "penalties": (
            [{"code": "competitor_copy", "points": -copy_penalty}] if copy_penalty else []
        ),
        "findings": findings,
        "scored_by": "plugin_program",
    }
