"""Local listing-information completeness checks for approved tag words.

This module is deliberately separate from :mod:`services.rule_manager`: word
classification decides whether a word may be reused at all, while this layer
checks whether the structured listing data needed for the target market is
complete.  Registration numbers, responsible-person details, batch data, and
customs codes never become blocklist entries.

The check is fail-closed.  Missing or malformed data produces
``human_review_required`` and the response lists each gap plus the fixed
prescribed conformity wording from the rules data.  A value found in the
product title or copy is never treated as evidence; only the explicit request
fields are inspected, and this module never writes to a storefront.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).parent.parent
REQUIREMENTS_PATH = BASE_DIR / "data" / "rules" / "listing_requirements.json"

COUNTRY_CODES = ("DE", "FR", "NL", "UK", "IT", "ES")
EU_COUNTRY_CODES = ("DE", "FR", "NL", "IT", "ES")
KNOWN_PRODUCT_TYPES = ("toy", "electronics", "ppe", "other")

STATUS_APPROVED = "approved"
STATUS_HUMAN_REVIEW_REQUIRED = "human_review_required"

_PRODUCT_TYPE_ALIASES = {
    "toy": "toy",
    "toys": "toy",
    "spielzeug": "toy",
    "jouet": "toy",
    "speelgoed": "toy",
    "giocattolo": "toy",
    "juguete": "toy",
    "玩具": "toy",
    "electronics": "electronics",
    "electronic": "electronics",
    "electrical": "electronics",
    "electrical-equipment": "electronics",
    "electronic-equipment": "electronics",
    "elektronik": "electronics",
    "électronique": "electronics",
    "elektronica": "electronics",
    "elettronica": "electronics",
    "electrónica": "electronics",
    "电子": "electronics",
    "电子产品": "electronics",
    "电器": "electronics",
    "ppe": "ppe",
    "personal-protective-equipment": "ppe",
    "personal protective equipment": "ppe",
    "protective-equipment": "ppe",
    "防护用品": "ppe",
    "个人防护用品": "ppe",
    "other": "other",
    "general": "other",
    "apparel": "other",
    "clothing": "other",
    "fashion": "other",
    "textile": "other",
    "home": "other",
    "kitchen": "other",
    "beauty": "other",
    "cosmetics": "other",
    "jewellery": "other",
    "jewelry": "other",
    "accessories": "other",
    "其他": "other",
    "服装": "other",
    "服饰": "other",
    "鞋靴": "other",
    "家居": "other",
    "美妆": "other",
    "配饰": "other",
}

class ListingComplianceConfigurationError(RuntimeError):
    """The fixed requirements data cannot be read or is malformed."""


@dataclass(frozen=True)
class ListingRequirement:
    """One required piece of local listing information."""

    id: str
    field: str
    countries: tuple[str, ...]
    severity: str
    label: str
    reason: str
    validation: str
    regulatory_text: str | None
    regulatory_source: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "field": self.field,
            "countries": list(self.countries),
            "severity": self.severity,
            "label": self.label,
            "reason": self.reason,
            "validation": self.validation,
            "regulatory_text": self.regulatory_text,
            "regulatory_source": self.regulatory_source,
        }


@dataclass(frozen=True)
class PrescribedText:
    """Fixed conformity wording that callers must reproduce exactly."""

    id: str
    scheme: str
    country_group: str
    countries: tuple[str, ...]
    product_types: tuple[str, ...]
    field: str
    label: str
    text: str
    source: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "scheme": self.scheme,
            "country_group": self.country_group,
            "countries": list(self.countries),
            "product_types": list(self.product_types),
            "field": self.field,
            "label": self.label,
            "text": self.text,
            "source": self.source,
        }


@dataclass(frozen=True)
class ListingComplianceResult:
    """Result of the listing-information completeness check."""

    target_country: str
    status: str
    missing: tuple[dict[str, Any], ...]
    prescribed_text: tuple[dict[str, Any], ...]
    checked_fields: tuple[str, ...]
    version: str
    evaluated_at: str

    @property
    def approved(self) -> bool:
        return self.status == STATUS_APPROVED

    @property
    def requires_human_review(self) -> bool:
        return not self.approved

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "target_country": self.target_country,
            "status": self.status,
            "approved": self.approved,
            "missing": [dict(item) for item in self.missing],
            "prescribed_text": [dict(item) for item in self.prescribed_text],
            "checked_fields": list(self.checked_fields),
            "evaluated_at": self.evaluated_at,
        }


def _as_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _load_config() -> dict[str, Any]:
    try:
        raw = json.loads(REQUIREMENTS_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ListingComplianceConfigurationError(
            "listing requirements data file is missing"
        ) from exc
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ListingComplianceConfigurationError(
            "listing requirements data file cannot be read"
        ) from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("requirements"), list):
        raise ListingComplianceConfigurationError(
            "listing requirements data file has no requirements list"
        )
    if not isinstance(raw.get("prescribed_texts"), list):
        raise ListingComplianceConfigurationError(
            "listing requirements data file has no prescribed_texts list"
        )
    return raw


def _requirement_from_dict(item: object) -> ListingRequirement | None:
    if not isinstance(item, dict):
        return None
    try:
        return ListingRequirement(
            id=str(item["id"]),
            field=str(item["field"]),
            countries=tuple(str(code).upper() for code in item["countries"]),
            severity=str(item.get("severity") or "blocking"),
            label=str(item["label"]),
            reason=str(item["reason"]),
            validation=str(item.get("validation") or "non_empty"),
            regulatory_text=item.get("regulatory_text"),
            regulatory_source=item.get("regulatory_source"),
        )
    except (KeyError, TypeError):
        logger.warning("[listing_compliance] 忽略非法要求条目: %r", item)
        return None


def _prescribed_from_dict(item: object) -> PrescribedText | None:
    if not isinstance(item, dict):
        return None
    try:
        return PrescribedText(
            id=str(item["id"]),
            scheme=str(item["scheme"]),
            country_group=str(item["country_group"]),
            countries=tuple(str(code).upper() for code in item["countries"]),
            product_types=tuple(str(kind) for kind in item["product_types"]),
            field=str(item["field"]),
            label=str(item["label"]),
            text=str(item["text"]),
            source=str(item["source"]),
        )
    except (KeyError, TypeError):
        logger.warning("[listing_compliance] 忽略非法固定措辞条目: %r", item)
        return None


def get_listing_requirements(country: str) -> tuple[ListingRequirement, ...]:
    """Return the structured requirements that apply to ``country``."""
    code = country.strip().upper()
    if code not in COUNTRY_CODES:
        raise ValueError(f"Invalid country code: {country}")
    config = _load_config()
    requirements = []
    for item in config["requirements"]:
        requirement = _requirement_from_dict(item)
        if requirement is None:
            continue
        if code in requirement.countries:
            requirements.append(requirement)
    return tuple(requirements)


def get_prescribed_texts(
    country: str,
    product_type: str | None = None,
) -> tuple[PrescribedText, ...]:
    """Return prescribed conformity wording for a country and product type."""
    code = country.strip().upper()
    if code not in COUNTRY_CODES:
        raise ValueError(f"Invalid country code: {country}")
    config = _load_config()
    result = []
    for item in config["prescribed_texts"]:
        prescribed = _prescribed_from_dict(item)
        if prescribed is None:
            continue
        if code not in prescribed.countries:
            continue
        if product_type is not None and product_type not in prescribed.product_types:
            continue
        result.append(prescribed)
    return tuple(result)


def _normalize_product_type(value: object) -> tuple[str | None, bool]:
    text = _as_text(value)
    if text is None:
        return None, False
    key = re.sub(r"\s+", " ", text.casefold()).replace("_", "-")
    normalized = _PRODUCT_TYPE_ALIASES.get(key)
    if normalized is None:
        normalized = _PRODUCT_TYPE_ALIASES.get(key.replace("-", " "))
    if normalized is None:
        return key, False
    return normalized, True


def _validate_lucid(value: object) -> str | None:
    text = _as_text(value)
    if text is None:
        return None
    compact = re.sub(r"\s+", "", text).upper()
    return compact if re.fullmatch(r"DE\d{13}", compact) else None


def _validate_hs_code(value: object) -> str | None:
    text = _as_text(value)
    if text is None:
        return None
    compact = re.sub(r"[\s.\-]", "", text)
    return compact if re.fullmatch(r"\d{6,10}", compact) else None


def _validate_syderep_idu(value: object) -> str | None:
    """Validate the ADEME SYDEREP identifiant unique (IDU) format.

    The 15-character form is ``FR`` + 6 digits + ``_`` + 2-digit filière code
    + 4 letters/digits.  It is the observable form in ADEME's public registered
    producer dataset; ADEME does not publish a character-level regex.
    """
    text = _as_text(value)
    if text is None:
        return None
    compact = text.strip().upper()
    return compact if re.fullmatch(r"FR\d{6}_\d{2}[A-Z0-9]{4}", compact) else None


def _matches_prescribed(value: object, prescribed_text: str) -> bool:
    text = _as_text(value)
    if text is None:
        return False
    normalized_value = text.replace("\r\n", "\n").strip()
    normalized_prescribed = prescribed_text.replace("\r\n", "\n").strip()
    return normalized_value == normalized_prescribed


def _finding(
    *,
    finding_id: str,
    field: str,
    reason: str,
    countries: tuple[str, ...],
    label: str | None = None,
    regulatory_text: str | None = None,
    regulatory_source: str | None = None,
    code: str = "missing",
) -> dict[str, Any]:
    return {
        "id": finding_id,
        "field": field,
        "code": code,
        "severity": "blocking",
        "countries": list(countries),
        "label": label,
        "reason": reason,
        "regulatory_text": regulatory_text,
        "regulatory_source": regulatory_source,
    }


def _configuration_failure(country: str) -> ListingComplianceResult:
    return ListingComplianceResult(
        target_country=country,
        status=STATUS_HUMAN_REVIEW_REQUIRED,
        missing=(
            _finding(
                finding_id="listing_requirements_config",
                field="configuration",
                reason=(
                    "Listing requirements data is unavailable or malformed; "
                    "the listing cannot be approved automatically."
                ),
                countries=(country,),
                label="Listing requirements configuration",
                code="configuration_error",
            ),
        ),
        prescribed_text=(),
        checked_fields=(),
        version="unknown",
        evaluated_at=datetime.now(timezone.utc).isoformat(),
    )


def evaluate_listing_compliance(
    target_country: str,
    *,
    product_type: str | None = None,
    lucid_packaging_registration_number: str | None = None,
    epr_syderep_number: str | None = None,
    responsible_person: str | None = None,
    batch_traceability: str | None = None,
    hs_code: str | None = None,
    ce_declaration: str | None = None,
    ukca_declaration: str | None = None,
) -> ListingComplianceResult:
    """
    Check local listing information for an already-approved word/product copy.

    Only structured arguments count.  The function does not scan titles or
    copy for registration numbers, does not call an LLM to write required
    wording, and does not modify any storefront.  Missing or malformed values
    yield ``human_review_required`` with the applicable fixed wording.
    """
    country = target_country.strip().upper()
    if country not in COUNTRY_CODES:
        raise ValueError(f"Invalid country code: {target_country}")

    try:
        requirements = get_listing_requirements(country)
        config = _load_config()
        version = str(config.get("version") or "unknown")
    except (ListingComplianceConfigurationError, ValueError):
        logger.exception("[listing_compliance] 固定要求数据不可用")
        return _configuration_failure(country)
    except Exception:
        # 合规门禁必须 fail closed：配置或校验异常不能把商品放行。
        logger.exception("[listing_compliance] 上架信息检查异常，按人工复核处理")
        return _configuration_failure(country)

    values: dict[str, object] = {
        "lucid_packaging_registration_number": lucid_packaging_registration_number,
        "epr_syderep_number": epr_syderep_number,
        "responsible_person": responsible_person,
        "batch_traceability": batch_traceability,
        "hs_code": hs_code,
        "ce_declaration": ce_declaration,
        "ukca_declaration": ukca_declaration,
    }
    validators = {
        "lucid_registration": _validate_lucid,
        "hs_code": _validate_hs_code,
        "syderep_idu": _validate_syderep_idu,
        "non_empty": _as_text,
    }

    missing: list[dict[str, Any]] = []
    checked_fields: list[str] = []
    for requirement in requirements:
        checked_fields.append(requirement.field)
        raw_value = values.get(requirement.field)
        validator = validators.get(requirement.validation, _as_text)
        validated = validator(raw_value)
        if validated is None:
            reason = requirement.reason
            if _as_text(raw_value) is not None:
                reason = (
                    f"{requirement.reason} The supplied value is not in the "
                    "required format."
                )
            missing.append(_finding(
                finding_id=requirement.id,
                field=requirement.field,
                reason=reason,
                countries=requirement.countries,
                label=requirement.label,
                regulatory_text=requirement.regulatory_text,
                regulatory_source=requirement.regulatory_source,
                code="invalid" if _as_text(raw_value) is not None else "missing",
            ))

    checked_fields.append("product_type")
    normalized_product_type, product_type_known = _normalize_product_type(product_type)
    if not product_type_known:
        missing.append(_finding(
            finding_id="product_type",
            field="product_type",
            reason=(
                "Product type is required to determine whether CE or UKCA "
                "prescribed wording applies."
            ),
            countries=(country,),
            label="Product type",
        ))
    else:
        prescribed_texts = get_prescribed_texts(country, normalized_product_type)
        for prescribed in prescribed_texts:
            checked_fields.append(prescribed.field)
            if not _matches_prescribed(values.get(prescribed.field), prescribed.text):
                missing.append(_finding(
                    finding_id=prescribed.id,
                    field=prescribed.field,
                    reason=(
                        f"{prescribed.label} is required for this product type. "
                        "Use the prescribed original wording exactly; do not "
                        "paraphrase or generate it."
                    ),
                    countries=prescribed.countries,
                    label=prescribed.label,
                    regulatory_text=prescribed.text,
                    regulatory_source=prescribed.source,
                    code=(
                        "invalid" if _as_text(values.get(prescribed.field)) is not None
                        else "missing"
                    ),
                ))

    # Only return the fixed wording that is actually required for a gap; never
    # ask a model to produce or rewrite it.
    prescribed_payload = []
    if missing:
        for prescribed in get_prescribed_texts(country, normalized_product_type):
            if any(item["id"] == prescribed.id for item in missing):
                prescribed_payload.append(prescribed.to_dict())

    return ListingComplianceResult(
        target_country=country,
        status=STATUS_APPROVED if not missing else STATUS_HUMAN_REVIEW_REQUIRED,
        missing=tuple(missing),
        prescribed_text=tuple(prescribed_payload),
        checked_fields=tuple(checked_fields),
        version=version,
        evaluated_at=datetime.now(timezone.utc).isoformat(),
    )


def check_listing_compliance(target_country: str, **kwargs: Any) -> ListingComplianceResult:
    """Alias for callers that use a ``check_*`` naming convention."""
    return evaluate_listing_compliance(target_country, **kwargs)
