"""Thin bridge to the bundled backend rule layer.

The plugin deliberately reuses :mod:`services.rule_manager` and
:mod:`services.listing_compliance`.  It does not create a second rule engine and
does not import a web application, Qdrant, or any collector.  Only the
``backend`` directory is placed on ``sys.path``.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any, Iterable

from .errors import ShelfcheckPluginError

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = REPO_ROOT / "backend"

if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

# rule_manager imports filelock at module import time even though this plugin
# only reads rules.  Keep the local tool path importable before the small
# declared dependency is installed; never shadow an installed filelock.
try:  # pragma: no cover - the normal path has the real package
    import filelock as _filelock  # noqa: F401
except ModuleNotFoundError:  # pragma: no cover - fallback host without filelock
    from . import _filelock as _filelock_fallback

    sys.modules.setdefault("filelock", _filelock_fallback)

try:  # pragma: no cover - import failure is reported through the CLI
    from services import listing_compliance as _listing_compliance
    from services import rule_manager as _rule_manager
except Exception as exc:  # noqa: BLE001 - missing local dependency needs a clear report
    raise ShelfcheckPluginError(
        "无法加载 Shelfcheck 规则层。请先在仓库根目录安装 requirements.txt"
        "（filelock 必需），再重试。",
        details={"backend": str(BACKEND_ROOT), "cause": str(exc)},
    ) from exc

RULE_PROHIBITED = _rule_manager.RULE_PROHIBITED
RULE_AGE_RESTRICTED = _rule_manager.RULE_AGE_RESTRICTED
RULE_WARNING_REQUIRED = _rule_manager.RULE_WARNING_REQUIRED

LISTING_APPROVED = _listing_compliance.STATUS_APPROVED
LISTING_HUMAN_REVIEW = _listing_compliance.STATUS_HUMAN_REVIEW_REQUIRED

COUNTRY_CODES = ("DE", "FR", "NL", "UK", "IT", "ES")

_COUNTRY_ALIASES = {
    "de": "DE",
    "deu": "DE",
    "germany": "DE",
    "deutschland": "DE",
    "德国": "DE",
    "fr": "FR",
    "fra": "FR",
    "france": "FR",
    "法国": "FR",
    "nl": "NL",
    "nld": "NL",
    "netherlands": "NL",
    "holland": "NL",
    "niederlande": "NL",
    "荷兰": "NL",
    "uk": "UK",
    "gb": "UK",
    "gbr": "UK",
    "united kingdom": "UK",
    "great britain": "UK",
    "england": "UK",
    "英国": "UK",
    "it": "IT",
    "ita": "IT",
    "italy": "IT",
    "italia": "IT",
    "意大利": "IT",
    "es": "ES",
    "esp": "ES",
    "spain": "ES",
    "españa": "ES",
    "espana": "ES",
    "西班牙": "ES",
}

LISTING_FIELDS = (
    "product_type",
    "lucid_packaging_registration_number",
    "epr_syderep_number",
    "responsible_person",
    "batch_traceability",
    "hs_code",
    "ce_declaration",
    "ukca_declaration",
)


def normalize_country(value: object) -> str | None:
    """Return one of the six supported market codes, or ``None``."""
    if value is None:
        return None
    text = " ".join(str(value).replace("_", " ").split()).strip()
    if not text:
        return None
    # Accept common SKU-table spellings such as "amazon.de", "Amazon DE",
    # and "德国站" without making the market list fuzzy.
    text = re.sub(r"^amazon[\s.\-]*", "", text, flags=re.IGNORECASE)
    text = text.replace("站", "").strip()
    if not text:
        return None
    return _COUNTRY_ALIASES.get(text.casefold())


def require_country(value: object) -> str:
    """Return a validated market code; raise ``ValueError`` for anything else."""
    country = normalize_country(value)
    if country is None:
        raise ValueError(
            f"不支持的目标市场: {value!r}；只支持 {', '.join(COUNTRY_CODES)}"
        )
    return country


def _evaluation_payload(
    word: str,
    country: str,
    *,
    origin: str = "candidate",
    source: str | None = None,
) -> dict[str, Any]:
    evaluation = _rule_manager.evaluate_word_against_rules(word, country)
    payload = evaluation.to_dict()
    decision = payload["decision"]
    return {
        "word": word,
        "origin": origin,
        "source": source,
        "decision": decision,
        "allowed": decision == "allow",
        "requires_human_review": decision == "review",
        "blocked": decision == "block",
        # ``none`` means the built-in rules did not match.  The word is
        # rule-clear, but it is not a manual safe-list approval.  The two
        # states are kept visibly separate.
        "rule_clear": decision == "none",
        "reusable": decision in ("allow", "none"),
        "reason": payload["reason"],
        "rule_id": payload["rule_id"],
        "classification": payload["classification"],
        "severity": payload["severity"],
        "safe_match": payload["safe_match"],
        "rule_findings": payload["rule_findings"],
    }


def screen_word(
    word: str,
    country: str,
    *,
    origin: str = "candidate",
    source: str | None = None,
) -> dict[str, Any]:
    """Screen one candidate word/phrase with the per-country rule layer."""
    return _evaluation_payload(
        str(word), require_country(country), origin=origin, source=source
    )


def screen_words(
    words: Iterable[object],
    country: str,
    *,
    origin: str = "candidate",
    source: str | None = None,
) -> dict[str, Any]:
    """Screen candidate words and split them into reusable/review/blocked.

    Input items may be plain strings or dicts with ``word`` plus optional
    ``origin``/``source`` metadata.  Prohibited entries are dropped from
    ``passed``; age-restricted and warning-required entries are listed under
    ``review`` and are not reusable without a human decision.
    """
    code = require_country(country)
    passed: list[dict[str, Any]] = []
    review: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    seen: set[str] = set()
    findings: list[dict[str, Any]] = []

    for item in words:
        if isinstance(item, dict):
            word = str(item.get("word") or item.get("query") or "").strip()
            item_origin = str(item.get("origin") or origin)
            item_source = item.get("source") or source
        else:
            word = str(item).strip()
            item_origin = origin
            item_source = source
        if not word:
            continue
        key = " ".join(word.casefold().split())
        if key in seen:
            continue
        seen.add(key)
        payload = screen_word(
            word, code, origin=item_origin, source=item_source
        )
        for finding in payload["rule_findings"]:
            enriched = dict(finding)
            enriched["origin"] = item_origin
            enriched["source"] = item_source
            findings.append(enriched)
        if payload["blocked"]:
            blocked.append(payload)
        elif payload["requires_human_review"]:
            review.append(payload)
        else:
            passed.append(payload)

    return {
        "country": code,
        "passed": passed,
        "review": review,
        "blocked": blocked,
        "rule_findings": findings,
        "counts": {
            "passed": len(passed),
            "review": len(review),
            "blocked": len(blocked),
        },
    }


def screen_draft_texts(
    title: str, tags: Iterable[str], country: str
) -> dict[str, Any]:
    """Re-screen a submitted draft's title and each tag.

    The draft is checked again even when every candidate word already passed,
    because the foundation model can combine words into new text.  Any hard
    block rejects the draft; review-only words are reported separately.
    """
    code = require_country(country)
    entries: list[dict[str, Any]] = []
    if str(title or "").strip():
        entries.append(screen_word(str(title), code, origin="draft", source="title"))
    for tag in tags:
        text = str(tag).strip()
        if not text:
            continue
        entries.append(screen_word(text, code, origin="draft", source="tag"))

    blocked = [entry for entry in entries if entry["blocked"]]
    review = [entry for entry in entries if entry["requires_human_review"]]
    findings: list[dict[str, Any]] = []
    for entry in blocked + review:
        for finding in entry["rule_findings"]:
            enriched = dict(finding)
            enriched["draft_field"] = entry["source"]
            enriched["draft_text"] = entry["word"]
            findings.append(enriched)
    return {
        "country": code,
        "entries": entries,
        "blocked": blocked,
        "review": review,
        "rule_findings": findings,
    }


def apply_model_findings(
    screened: dict[str, Any], model_findings: Iterable[object] | None
) -> dict[str, Any]:
    """Record model findings separately without changing rule findings.

    For words the rule layer left as ``none``, a model finding may ask for
    review or block.  It can never turn a rule block or rule review into an
    allow.  The returned list is stored under ``model_findings``; it is never
    merged into ``rule_findings``.
    """
    findings: list[dict[str, Any]] = []
    if not model_findings:
        return {"findings": findings, "rule_findings": screened.get("rule_findings", [])}
    by_word = {
        " ".join(str(entry.get("word", "")).casefold().split()): entry
        for entry in (
            screened.get("passed", [])
            + screened.get("review", [])
            + screened.get("blocked", [])
        )
    }
    for item in model_findings:
        if not isinstance(item, dict):
            continue
        word = str(item.get("word") or "").strip()
        if not word:
            continue
        decision = str(item.get("decision") or "none").strip().lower()
        if decision not in ("allow", "review", "block", "none"):
            decision = "none"
        entry = by_word.get(" ".join(word.casefold().split()))
        prior = entry["decision"] if entry else "none"
        effective = decision
        if prior == "block":
            effective = "block"
        elif prior == "review" and decision == "allow":
            effective = "review"
        findings.append({
            "source": "model",
            "word": word,
            "decision": decision,
            "effective_decision": effective,
            "reason": str(item.get("reason") or ""),
            "rule_decision": prior,
        })
    return {"findings": findings, "rule_findings": screened.get("rule_findings", [])}


def listing_inputs(product: dict[str, Any]) -> dict[str, Any]:
    """Extract only the structured listing fields; titles are never evidence."""
    return {field: product.get(field) for field in LISTING_FIELDS if product.get(field) not in (None, "")}


def check_listing(country: str, product: dict[str, Any]) -> dict[str, Any]:
    """Run the repo's fail-closed listing-information check."""
    code = require_country(country)
    try:
        result = _listing_compliance.evaluate_listing_compliance(
            code, **listing_inputs(product)
        )
        return result.to_dict()
    except Exception as exc:  # noqa: BLE001 - the compliance gate must fail closed
        return {
            "target_country": code,
            "status": LISTING_HUMAN_REVIEW,
            "approved": False,
            "missing": [{
                "id": "listing_compliance_error",
                "field": "listing_compliance",
                "code": "exception",
                "severity": "blocking",
                "reason": f"上架信息检查异常，按人工复核处理: {exc}",
            }],
            "prescribed_text": [],
            "checked_fields": [],
            "version": "unknown",
            "evaluated_at": "",
        }


def prescribed_texts(country: str, product_type: str | None = None) -> list[dict[str, Any]]:
    """Return fixed CE/UKCA wording for the page; never model-written."""
    try:
        return [
            item.to_dict()
            for item in _listing_compliance.get_prescribed_texts(
                require_country(country), product_type
            )
        ]
    except Exception:  # noqa: BLE001 - optional page detail only
        return []


NO_MARKET_RULES_NOTE = "该市场无规则，仅为规则未命中"


def market_rule_coverage(country: str) -> dict[str, Any]:
    """Describe whether the target market has market-specific rules.

    ES/IT/NL currently ship an empty rule file.  Their words therefore fall
    through to ``none``/``rule_clear``; that is not a safety review.  The
    result keeps the generic UCPD seed rules visible separately so callers can
    label the state without pretending the market has local rules.
    """
    code = require_country(country)
    try:
        market_rules = list(_rule_manager.get_rule_entries(code))
        builtin_rules = list(_rule_manager.get_builtin_rule_entries(code))
        safe_words = list(_rule_manager.get_safe_words(code))
    except Exception as exc:  # noqa: BLE001 - coverage is reporting, not a gate
        return {
            "country": code,
            "status": "unknown",
            "has_market_rules": False,
            "market_rules": 0,
            "generic_rules": 0,
            "safe_words": 0,
            "note": f"无法读取市场规则覆盖情况：{exc}",
        }
    has_market_rules = bool(market_rules)
    if has_market_rules:
        note = (
            f"该市场有 {len(market_rules)} 条市场规则、{len(safe_words)} 个安全词；"
            f"另有 {len(builtin_rules)} 条通用 UCPD 规则。"
        )
        status = "has_market_rules"
    else:
        note = (
            f"{NO_MARKET_RULES_NOTE}（市场规则 0 条；"
            f"安全词 {len(safe_words)} 个；仅有 {len(builtin_rules)} 条通用 UCPD 规则）。"
            "“规则未命中”不等于已通过规则审查。"
        )
        status = "no_market_rules"
    return {
        "country": code,
        "status": status,
        "has_market_rules": has_market_rules,
        "market_rules": len(market_rules),
        "generic_rules": len(builtin_rules),
        "safe_words": len(safe_words),
        "note": note,
        "label": NO_MARKET_RULES_NOTE,
    }


def rule_engine_module() -> Any:
    """Expose the reused rule module for callers that need classification groups."""
    return _rule_manager


def listing_module() -> Any:
    """Expose the reused listing module for callers that need raw result objects."""
    return _listing_compliance
