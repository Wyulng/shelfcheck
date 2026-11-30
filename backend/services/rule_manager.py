import hashlib
import json
import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from filelock import FileLock
from pathlib import Path
from time import time
from typing import Dict, List, Tuple

from services.collectors.countries import EU_COUNTRIES

logger = logging.getLogger(__name__)

# 规则文件存放目录（基于项目根目录）
BASE_DIR = Path(__file__).parent.parent
RULES_DIR = BASE_DIR / "data" / "rules"
RULES_DIR.mkdir(parents=True, exist_ok=True)

# 合法的国家代码白名单（防止路径遍历攻击）：派生自 countries.EU_COUNTRIES 唯一权威源
VALID_COUNTRIES = {c.lower() for c in EU_COUNTRIES}
COUNTRY_CODES = tuple(c.upper() for c in EU_COUNTRIES)

# 词表只做三类处理；safe 列表是另一份人工放行记录，不用分类规则覆盖它。
RULE_PROHIBITED = "prohibited"
RULE_AGE_RESTRICTED = "age_restricted"
RULE_WARNING_REQUIRED = "warning_required"
# 语义别名：只读代码可直接表达“不可使用”，值仍归一到这三类。
RULE_CANNOT_USE = RULE_PROHIBITED
RULE_CLASSIFICATIONS = (
    RULE_PROHIBITED,
    RULE_AGE_RESTRICTED,
    RULE_WARNING_REQUIRED,
)
RULE_CLASSIFICATION_LABELS = {
    RULE_PROHIBITED: "不可使用",
    RULE_AGE_RESTRICTED: "年龄限制",
    RULE_WARNING_REQUIRED: "必须搭配规定警示语",
}

SEVERITY_CRITICAL = "critical"
SEVERITY_HIGH = "high"
SEVERITY_MEDIUM = "medium"
SEVERITY_LOW = "low"
SEVERITIES = (SEVERITY_CRITICAL, SEVERITY_HIGH, SEVERITY_MEDIUM, SEVERITY_LOW)
_SEVERITY_RANK = {
    SEVERITY_CRITICAL: 3,
    SEVERITY_HIGH: 2,
    SEVERITY_MEDIUM: 1,
    SEVERITY_LOW: 0,
}
_CLASSIFICATION_RANK = {
    RULE_PROHIBITED: 3,
    RULE_AGE_RESTRICTED: 2,
    RULE_WARNING_REQUIRED: 1,
}
_DEFAULT_SEVERITY = {
    RULE_PROHIBITED: SEVERITY_CRITICAL,
    RULE_AGE_RESTRICTED: SEVERITY_HIGH,
    RULE_WARNING_REQUIRED: SEVERITY_MEDIUM,
}


def _normalize_rule_key(word: str) -> str:
    """生成保守比较键；保留标点、连字符和重音，原文不被改写。"""
    normalized = unicodedata.normalize("NFKC", word)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return normalized.casefold()


def _validate_country(country: str) -> str:
    """校验并规范化国家代码，防止路径遍历"""
    c = country.strip().lower()
    if c not in VALID_COUNTRIES:
        raise ValueError(f"Invalid country code: {country}")
    return c


def _normalize_classification(value: object) -> str:
    """把旧字段/别名归一为三类之一；未知分类按禁止处理（fail closed）。"""
    text = str(value or "").strip().lower()
    aliases = {
        "banned": RULE_PROHIBITED,
        "blocked": RULE_PROHIBITED,
        "prohibited": RULE_PROHIBITED,
        "cannot_use": RULE_PROHIBITED,
        "not_allowed": RULE_PROHIBITED,
        "forbidden": RULE_PROHIBITED,
        "age": RULE_AGE_RESTRICTED,
        "age_limit": RULE_AGE_RESTRICTED,
        "age_limited": RULE_AGE_RESTRICTED,
        "age_restricted": RULE_AGE_RESTRICTED,
        "warning": RULE_WARNING_REQUIRED,
        "warning_text_required": RULE_WARNING_REQUIRED,
        "warning_required": RULE_WARNING_REQUIRED,
    }
    return aliases.get(text, RULE_PROHIBITED)


def _normalize_severity(value: object, classification: str) -> str:
    text = str(value or "").strip().lower()
    if text in SEVERITIES:
        return text
    return _DEFAULT_SEVERITY[classification]


def _slug(value: str) -> str:
    """稳定 id 片段：只用于内部规则 id，不改变规则原文。"""
    ascii_value = (
        unicodedata.normalize("NFKD", value)
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    slug = re.sub(r"[^a-z0-9]+", "_", ascii_value.lower()).strip("_")
    return slug or hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


def _generated_rule_id(country: str, classification: str, word: str) -> str:
    return f"{country.lower()}_{classification}_{_slug(word)}"


def _normalize_countries(value: object, fallback: str) -> List[str]:
    """规则条目适用的国家集合；只接受六国代码，非法值忽略。"""
    raw = value if isinstance(value, (list, tuple, set)) else [value] if value else []
    countries: List[str] = []
    for item in raw:
        code = str(item or "").strip().upper()
        if code in COUNTRY_CODES and code not in countries:
            countries.append(code)
    fallback_code = str(fallback or "").strip().upper()
    if not countries and fallback_code in COUNTRY_CODES:
        countries.append(fallback_code)
    return countries


def _normalize_rule_entry(entry: object, country: str, index: int = 0) -> dict | None:
    """
    把规则文件里的旧/新格式统一成分类规则条目。

    每条规则都带 id、countries、severity、classification；regulatory_text
    仅在有可引用的原文时填写，缺失时保留 None，不用模型补写。
    """
    if isinstance(entry, str):
        source = {"word": entry}
    elif isinstance(entry, dict) and isinstance(entry.get("word"), str):
        source = dict(entry)
    else:
        logger.warning("[rules] 忽略非法规则条目: %r", entry)
        return None

    word = source["word"].strip()
    if not word:
        logger.warning("[rules] 忽略空规则条目: %r", entry)
        return None

    classification = _normalize_classification(
        source.get("classification", source.get("rule_type"))
    )
    entry_id = str(
        source.get("id")
        or source.get("entry_id")
        or source.get("rule_id")
        or _generated_rule_id(country, classification, word)
    )
    # 同一文件内出现重复 id 时追加序号，保证每条规则的 id 唯一且可追溯。
    if not entry_id or entry_id == "None":
        entry_id = _generated_rule_id(country, classification, word)

    normalized = dict(source)
    normalized["id"] = entry_id
    normalized["word"] = word
    normalized["classification"] = classification
    normalized["countries"] = _normalize_countries(
        source.get("countries"), country
    )
    normalized["applicable_countries"] = list(normalized["countries"])
    normalized["severity"] = _normalize_severity(
        source.get("severity"), classification
    )
    normalized["regulatory_text"] = (
        source.get("regulatory_text")
        or source.get("regulatory_excerpt")
        or None
    )
    normalized["regulatory_source"] = (
        source.get("regulatory_source") or source.get("source") or None
    )
    normalized["required_warning"] = (
        source.get("required_warning")
        or source.get("warning_text")
        or None
    )
    # rule_id 是兼容字段：内置 UCPD 规则按 group 聚合，校验/留痕仍使用 group id。
    normalized["rule_id"] = str(source.get("rule_id") or entry_id)
    return normalized


def _normalize_entries(entries: list, country: str = "") -> list[dict]:
    """兼容旧接口：字符串和 v2 条目都归一为规则条目。"""
    normalized = []
    for index, entry in enumerate(entries):
        item = _normalize_rule_entry(entry, country, index)
        if item is not None:
            normalized.append(item)
    return normalized


def _normalize_safe_entry(entry: object, country: str, index: int = 0) -> dict | None:
    """安全词条不是分类规则：只补 id/countries 溯源，不套用禁止分类。"""
    if isinstance(entry, str):
        source = {"word": entry}
    elif isinstance(entry, dict) and isinstance(entry.get("word"), str):
        source = dict(entry)
    else:
        logger.warning("[rules] 忽略非法安全词条目: %r", entry)
        return None
    word = source["word"].strip()
    if not word:
        return None
    source["word"] = word
    source.setdefault("id", f"{country.lower()}_safe_{_slug(word)}")
    source.setdefault("countries", _normalize_countries(None, country))
    return source


def _normalize_safe_entries(entries: list, country: str = "") -> list[dict]:
    normalized = []
    for index, entry in enumerate(entries):
        item = _normalize_safe_entry(entry, country, index)
        if item is not None:
            normalized.append(item)
    return normalized


def _extract_words(entries: list, country: str = "") -> List[str]:
    return [e["word"] for e in _normalize_entries(entries, country)]


def _read_country_file(country: str) -> dict:
    return _read_json(RULES_DIR / f"{country}.json")


def _read_safe_file(country: str) -> dict:
    """旧版安全词文件读取；新规则文件把 safe 放在同一个国家文件里。"""
    return _read_json(RULES_DIR / f"{country}_safe.json")


def get_rule_entries(country: str) -> List[dict]:
    """获取某国家的分类规则条目（不含代码内置的 UCPD 种子）。"""
    country = _validate_country(country)
    data = _read_country_file(country)
    raw: list = []
    if isinstance(data.get("rules"), list):
        raw.extend(data["rules"])
    if isinstance(data.get("banned"), list):
        raw.extend(data["banned"])

    normalized: list[dict] = []
    seen_ids: set[str] = set()
    for index, entry in enumerate(raw):
        item = _normalize_rule_entry(entry, country, index)
        if item is None:
            continue
        if item["id"] in seen_ids:
            item["id"] = f"{item['id']}_{index}"
        item.setdefault("source", "file")
        seen_ids.add(item["id"])
        normalized.append(item)
    return normalized


def get_banned_entries(country: str) -> List[dict]:
    """兼容旧命名：返回该国家的分类规则条目。"""
    return get_rule_entries(country)


def get_banned_words(country: str) -> List[str]:
    """获取某国家的禁用词列表（包含三类受限词，均由规则层处理）"""
    return _extract_words(get_rule_entries(country), country)


def get_safe_entries(country: str) -> List[dict]:
    """获取某国家的人工放行词条目；新文件在 rules/{country}.json 的 safe 下。"""
    country = _validate_country(country)
    data = _read_country_file(country)
    if isinstance(data.get("safe"), list):
        raw = data["safe"]
    else:
        raw = _read_safe_file(country).get("safe", [])
    return _normalize_safe_entries(raw, country)


def get_safe_words(country: str) -> List[str]:
    """获取某国家的安全词列表（人工确认通过）"""
    return [entry["word"] for entry in get_safe_entries(country)]


def get_classification_groups(country: str, *, include_builtin: bool = True) -> dict[str, list[dict]]:
    """按三类返回规则，供审核页/测试直接查看分类边界。"""
    entries = get_all_rule_entries(country) if include_builtin else get_rule_entries(country)
    groups: dict[str, list[dict]] = {classification: [] for classification in RULE_CLASSIFICATIONS}
    for entry in entries:
        groups[entry["classification"]].append(entry)
    return groups


def get_classification_counts(country: str, *, include_builtin: bool = True) -> dict[str, int]:
    groups = get_classification_groups(country, include_builtin=include_builtin)
    return {classification: len(items) for classification, items in groups.items()}


# ---------- UCPD 2024/825 Annex I 内置种子（2026-09-27 起适用） ----------
# 内置在代码中而非规则文件：确保无法被误删；管理端新增的词写规则文件。
# 每个 group 保留稳定 rule_id 与 LLM 审核提示词、拦截留痕保持一致，供溯源举证。
UCPD_ANNEX_I_SOURCE = (
    "Directive (EU) 2024/825 amending Directives 2005/29/EC and 2011/83/EU, "
    "Annex I to Directive 2005/29/EC (new points 4a-4d)"
)
UCPD_ENV_BANNED: Dict[str, List[str]] = {
    "ucpd_env_generic": [
        # EN
        "eco-friendly", "eco friendly", "environmentally friendly", "environment friendly",
        "sustainable", "sustainability", "biodegradable", "100% natural", "all-natural",
        # DE
        "umweltfreundlich", "klimafreundlich", "nachhaltig", "biologisch abbaubar",
        "100% natürlich", "öko-freundlich",
        # FR
        "respectueux de l'environnement", "écologique", "ecologique", "éco-responsable",
        "eco-responsable", "biodégradable", "100% naturel",
        # NL
        "milieuvriendelijk", "biologisch afbreekbaar", "100% natuurlijk", "duurzaam",
        # IT
        "ecologico", "ecologica", "ecosostenibile", "biodegradabile", "100% naturale",
        # ES
        "ecológico", "ecologica", "ecologico", "respetuoso con el medio ambiente",
        "biodegradable", "100% natural",
    ],
    "ucpd_carbon_offset": [
        # EN
        "climate-neutral", "climate neutral", "carbon-neutral", "carbon neutral",
        "net-zero", "net zero", "zero emission", "co2 neutral", "co2-neutral",
        "carbon offset", "carbon-offset", "climateneutral",
        # DE
        "klimaneutral", "co2-neutral", "co2 neutral", "kohlenstoffneutral", "emissionsfrei",
        # FR
        "neutre en carbone", "neutre en climat", "climatiquement neutre", "zéro émission",
        # NL
        "klimaatneutraal", "co2-neutraal",
        # IT
        "a impatto zero", "carbon neutral",
        # ES
        "neutro en carbono", "climáticamente neutro", "carbono neutral",
    ],
    "ucpd_env_unverified_label": [
        # 自造/未认证的环保标签措辞（真实认证标签如 EU Ecolabel 需人工放行）
        "eco label", "eco-label", "green label", "green seal", "eco certified", "eco-certified",
    ],
}

UCPD_RULE_METADATA: Dict[str, dict] = {
    "ucpd_env_generic": {
        "classification": RULE_PROHIBITED,
        "countries": list(COUNTRY_CODES),
        "severity": SEVERITY_CRITICAL,
        "regulatory_text": (
            "Directive (EU) 2024/825, Annex I, new point 4a to Directive 2005/29/EC: "
            "‘Making a generic environmental claim for which the trader is not able "
            "to demonstrate recognised excellent environmental performance relevant "
            "to the claim.’"
        ),
        "regulatory_source": UCPD_ANNEX_I_SOURCE,
        "categories": ["environmental_claim", "greenwashing"],
    },
    "ucpd_carbon_offset": {
        "classification": RULE_PROHIBITED,
        "countries": list(COUNTRY_CODES),
        "severity": SEVERITY_CRITICAL,
        "regulatory_text": (
            "Directive (EU) 2024/825, Annex I, new point 4c to Directive 2005/29/EC: "
            "‘Making a claim, based on the offsetting of greenhouse gas emissions, "
            "that a product has a neutral, reduced or positive impact on the "
            "environment in terms of greenhouse gas emissions.’"
        ),
        "regulatory_source": UCPD_ANNEX_I_SOURCE,
        "categories": ["carbon_offset", "greenwashing"],
    },
    "ucpd_env_unverified_label": {
        "classification": RULE_PROHIBITED,
        "countries": list(COUNTRY_CODES),
        "severity": SEVERITY_CRITICAL,
        "regulatory_text": (
            "Directive (EU) 2024/825, Annex I, new point 4d to Directive 2005/29/EC: "
            "‘Displaying a sustainability label which is not based on a certification "
            "scheme or not established by public authorities.’"
        ),
        "regulatory_source": UCPD_ANNEX_I_SOURCE,
        "categories": ["sustainability_label", "greenwashing"],
    },
}

_BUILTIN_ENTRIES_CACHE: list[dict] | None = None


def get_builtin_rule_entries(country: str | None = None) -> List[dict]:
    """
    返回内置 UCPD 规则条目。

    每个词条都有独立 id，但 rule_id 保持 group id（ucpd_env_generic 等），
    兼容既有审核提示词、拦截留痕和测试。
    """
    global _BUILTIN_ENTRIES_CACHE
    if _BUILTIN_ENTRIES_CACHE is None:
        entries: list[dict] = []
        for group_id, terms in UCPD_ENV_BANNED.items():
            metadata = UCPD_RULE_METADATA[group_id]
            for term in terms:
                entries.append({
                    "id": f"{group_id}:{_slug(term)}",
                    "rule_id": group_id,
                    "word": term,
                    "classification": metadata["classification"],
                    "countries": list(metadata["countries"]),
                    "applicable_countries": list(metadata["countries"]),
                    "severity": metadata["severity"],
                    "regulatory_text": metadata["regulatory_text"],
                    "regulatory_source": metadata["regulatory_source"],
                    "categories": list(metadata.get("categories", [])),
                    "required_warning": None,
                    "source": "builtin",
                })
        _BUILTIN_ENTRIES_CACHE = entries

    if country is None:
        return [dict(entry) for entry in _BUILTIN_ENTRIES_CACHE]
    code = _validate_country(country).upper()
    return [
        dict(entry)
        for entry in _BUILTIN_ENTRIES_CACHE
        if code in entry["countries"]
    ]


def get_all_rule_entries(country: str) -> List[dict]:
    """某国家的完整规则集：文件规则 + 代码内置种子；六国仍分别加载。"""
    code = _validate_country(country).upper()
    file_entries = []
    for entry in get_rule_entries(country):
        item = dict(entry)
        item["source"] = "file"
        file_entries.append(item)
    return file_entries + get_builtin_rule_entries(code)


# 匹配用正则缓存：词边界保护（"öko" 不误伤 "ökologisch"；"green" 不误伤 "greenwich"）
_TERM_PATTERNS: Dict[str, re.Pattern] = {}


def _term_pattern(term: str) -> re.Pattern:
    p = _TERM_PATTERNS.get(term)
    if p is None:
        p = re.compile(rf"\b{re.escape(term)}\b", re.IGNORECASE)
        _TERM_PATTERNS[term] = p
    return p


# 内存缓存（带上限）：{file_path_str: (data, load_time)}
_cache: Dict[str, tuple[dict, float]] = {}
_CACHE_TTL = 60.0  # 缓存有效期（秒）
_CACHE_MAX_SIZE = 128  # 防止无限增长，超出后清除最旧条目


def _evict_if_needed():
    """缓存超出上限时清除最旧的条目。"""
    if len(_cache) >= _CACHE_MAX_SIZE:
        oldest_key = min(_cache, key=lambda k: _cache[k][1])
        _cache.pop(oldest_key, None)


def _read_json(file_path: Path) -> dict:
    """安全读取 JSON 文件，带内存缓存。"""
    key = str(file_path)
    now = time()
    if key in _cache:
        data, load_time = _cache[key]
        if now - load_time < _CACHE_TTL:
            return data
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        data = {}
    _evict_if_needed()
    _cache[key] = (data, now)
    return data


def _invalidate_cache(file_path: Path):
    """写入后清除对应缓存。"""
    _cache.pop(str(file_path), None)


def _write_json(file_path: Path, data: dict):
    """安全写入 JSON 文件（带跨平台文件锁）"""
    lock_path = str(file_path) + ".lock"
    lock = FileLock(lock_path, timeout=10)
    with lock:
        with open(file_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    _invalidate_cache(file_path)


def add_banned_word(
    country: str,
    word: str,
    rule_id: str | None = None,
    categories: List[str] | None = None,
    added_by: str = "",
    *,
    classification: str = RULE_PROHIBITED,
    severity: str | None = None,
    countries: List[str] | None = None,
    regulatory_text: str | None = None,
    regulatory_source: str | None = None,
    required_warning: str | None = None,
) -> dict:
    """
    将词汇加入对应国家的分类规则（默认“不可使用”），返回更新结果摘要。

    旧文件只有 banned 数组时继续写 banned，避免既有管理端数据格式断裂；
    新文件写 rules 数组，每条规则都带 id/countries/severity/regulatory_text。
    """
    country = _validate_country(country)
    classification = _normalize_classification(classification)
    file_path = RULES_DIR / f"{country}.json"
    data = _read_json(file_path)
    use_legacy_banned = "rules" not in data and isinstance(data.get("banned"), list)

    if use_legacy_banned:
        entries = _normalize_entries(data.get("banned", []), country)
    else:
        entries = _normalize_entries(data.get("rules", []), country)

    word_key = _normalize_rule_key(word)
    existing_keys = {
        _normalize_rule_key(e["word"])
        for e in entries
        if isinstance(e.get("word"), str)
    }
    if word_key in existing_keys:
        logger.debug("[rules] 规则词已存在: %s (%s)", word, country)
        return {
            "action": "exists",
            "list": "banned",
            "country": country,
            "word": word,
            "classification": classification,
        }

    entry_id = rule_id or _generated_rule_id(country, classification, word)
    entry_countries = _normalize_countries(countries, country)
    entry = {
        "id": entry_id,
        "rule_id": entry_id,
        "word": word,
        "classification": classification,
        "countries": entry_countries,
        "severity": _normalize_severity(severity, classification),
        "regulatory_text": regulatory_text,
        "regulatory_source": regulatory_source,
        "required_warning": required_warning,
        "categories": categories or [],
        "added_by": added_by,
        "added_at": datetime.now(timezone.utc).isoformat(),
    }
    entries.append(entry)
    if use_legacy_banned:
        data["banned"] = entries
    else:
        data["rules"] = entries
        data.setdefault("schema_version", 3)
        data.setdefault("country", country.upper())
    _write_json(file_path, data)
    logger.info(
        "[rules] 添加规则词: %s (%s, classification=%s, id=%s, by=%s)",
        word,
        country,
        classification,
        entry_id,
        added_by,
    )
    return {
        "action": "added",
        "list": "banned",
        "country": country,
        "word": word,
        "classification": classification,
        "rule_id": entry_id,
    }


def add_safe_word(country: str, word: str, categories: List[str] | None = None,
                  added_by: str = "") -> dict:
    """
    将词汇加入对应国家的安全词库（v2 条目，含溯源信息）。
    """
    country = _validate_country(country)
    file_path = RULES_DIR / f"{country}.json"
    data = _read_json(file_path)
    if "safe" not in data:
        data["safe"] = []
    entries = _normalize_safe_entries(data["safe"], country)
    word_key = _normalize_rule_key(word)
    existing_keys = {
        _normalize_rule_key(e["word"])
        for e in entries
        if isinstance(e.get("word"), str)
    }
    if word_key not in existing_keys:
        entries.append({
            "word": word,
            "categories": categories or [],
            "rule_id": None,
            "added_by": added_by,
            "added_at": datetime.now(timezone.utc).isoformat(),
        })
        data["safe"] = entries
        data.setdefault("schema_version", 3)
        data.setdefault("country", country.upper())
        _write_json(file_path, data)
        logger.info(f"[rules] 添加安全词: {word} ({country}, by={added_by})")
        return {"action": "added", "list": "safe", "country": country, "word": word}
    logger.debug(f"[rules] 安全词已存在: {word} ({country})")
    return {"action": "exists", "list": "safe", "country": country, "word": word}


def remove_banned_word(country: str, word: str) -> dict:
    """从分类规则中删除指定词（同时兼容旧 banned 数组）。"""
    country = _validate_country(country)
    file_path = RULES_DIR / f"{country}.json"
    data = _read_json(file_path)
    word_key = _normalize_rule_key(word)
    removed = False
    for key in ("rules", "banned"):
        if key not in data:
            continue
        entries = _normalize_entries(data.get(key, []), country)
        remaining = [
            e for e in entries
            if _normalize_rule_key(e["word"]) != word_key
        ]
        if len(remaining) != len(entries):
            data[key] = remaining
            removed = True
    if removed:
        _write_json(file_path, data)
        return {"action": "removed", "list": "banned", "country": country, "word": word}
    return {"action": "not_found", "list": "banned", "country": country, "word": word}


def remove_safe_word(country: str, word: str) -> dict:
    """从安全词库删除指定词"""
    country = _validate_country(country)
    file_path = RULES_DIR / f"{country}.json"
    data = _read_json(file_path)
    entries = _normalize_safe_entries(data.get("safe", []), country)
    word_key = _normalize_rule_key(word)
    remaining = [
        e for e in entries
        if _normalize_rule_key(e["word"]) != word_key
    ]
    if len(remaining) != len(entries):
        data["safe"] = remaining
        _write_json(file_path, data)
        return {"action": "removed", "list": "safe", "country": country, "word": word}
    return {"action": "not_found", "list": "safe", "country": country, "word": word}


def _match_ucpd(word: str, country: str | None = None) -> Tuple[str, str] | None:
    """UCPD 内置种子匹配（词边界、忽略大小写）。命中返回 (group rule_id, 命中词)。"""
    normalized_word = _normalize_rule_key(word)
    country_code = country.strip().upper() if isinstance(country, str) and country.strip() else None
    for rule_id, terms in UCPD_ENV_BANNED.items():
        metadata = UCPD_RULE_METADATA[rule_id]
        if country_code and country_code not in metadata["countries"]:
            continue
        for term in terms:
            normalized_term = _normalize_rule_key(term)
            if normalized_term and _term_pattern(normalized_term).search(normalized_word):
                return rule_id, term
    return None


def _entry_countries(entry: dict) -> List[str]:
    return _normalize_countries(entry.get("countries"), "")


def _entry_finding(entry: dict) -> dict:
    """规则命中记录：只记录规则原文和结构化分类，不让模型补写。"""
    return {
        "source": "wordlist",
        "entry_id": entry.get("id"),
        "rule_id": entry.get("rule_id") or entry.get("id"),
        "word": entry.get("word"),
        "matched_term": entry.get("word"),
        "classification": entry.get("classification"),
        "classification_label": RULE_CLASSIFICATION_LABELS.get(
            entry.get("classification", ""), entry.get("classification")
        ),
        "severity": entry.get("severity"),
        "countries": list(entry.get("countries") or []),
        "applicable_countries": list(entry.get("countries") or []),
        "rule_source": entry.get("source") or "file",
        "regulatory_text": entry.get("regulatory_text"),
        "regulatory_source": entry.get("regulatory_source"),
        "required_warning": entry.get("required_warning"),
        "categories": list(entry.get("categories") or []),
    }


@dataclass(frozen=True)
class WordRuleEvaluation:
    """词表检查结果：区分可放行、需人工复核和硬拦截。"""

    decision: str  # allow / review / block / none
    reason: str
    rule_id: str | None
    classification: str | None
    severity: str | None
    matches: tuple[dict, ...] = ()
    findings: tuple[dict, ...] = ()
    safe_match: bool = False

    @property
    def allowed(self) -> bool:
        return self.decision == "allow"

    @property
    def requires_human_review(self) -> bool:
        return self.decision == "review"

    @property
    def blocked(self) -> bool:
        return self.decision == "block"

    def to_dict(self) -> dict:
        return {
            "decision": self.decision,
            "reason": self.reason,
            "rule_id": self.rule_id,
            "classification": self.classification,
            "severity": self.severity,
            "safe_match": self.safe_match,
            "matches": [dict(item) for item in self.matches],
            "rule_findings": [dict(item) for item in self.findings],
        }


def evaluate_word_against_rules(
    word: str,
    country: str,
    category: str | None = None,
    *,
    banned_first: bool = False,
) -> WordRuleEvaluation:
    """
    对词表做分类判定，规则优先于安全词库（安全词不能覆盖硬规则）：

    - prohibited / age_restricted / warning_required 命中 → block 或 review；
    - 命中安全词库且没有规则命中 → allow；
    - 都没有 → none，交由模型判断。

    age_restricted 和 warning_required 不自动进入可复用词库，必须人工复核。
    """
    country_code = _validate_country(country)
    word_key = _normalize_rule_key(word)
    matches: list[dict] = []
    seen_ids: set[str] = set()

    # 保留 _match_ucpd 的旧调用契约（测试和外部补丁会替换它）；命中后补一条结构化记录。
    ucpd_hit = _match_ucpd(word, country_code)
    if ucpd_hit:
        group_id, term = ucpd_hit
        entry = next(
            (
                item for item in get_builtin_rule_entries(country_code)
                if item.get("rule_id") == group_id and item.get("word") == term
            ),
            None,
        )
        if entry is None:
            metadata = UCPD_RULE_METADATA.get(group_id, {})
            entry = {
                "id": f"{group_id}:{_slug(term)}",
                "rule_id": group_id,
                "word": term,
                "classification": metadata.get("classification", RULE_PROHIBITED),
                "countries": list(metadata.get("countries", COUNTRY_CODES)),
                "applicable_countries": list(metadata.get("countries", COUNTRY_CODES)),
                "severity": metadata.get("severity", SEVERITY_CRITICAL),
                "regulatory_text": metadata.get("regulatory_text"),
                "regulatory_source": metadata.get("regulatory_source"),
                "required_warning": None,
                "categories": list(metadata.get("categories", [])),
                "source": "builtin",
            }
        if entry["id"] not in seen_ids:
            seen_ids.add(entry["id"])
            matches.append(entry)

    for index, raw_entry in enumerate(get_banned_entries(country_code)):
        entry = _normalize_rule_entry(raw_entry, country_code, index)
        if entry is None:
            continue
        if country_code.upper() not in _entry_countries(entry):
            continue
        term_key = _normalize_rule_key(entry["word"]) if isinstance(entry.get("word"), str) else ""
        if term_key and term_key in word_key:
            if entry["id"] not in seen_ids:
                seen_ids.add(entry["id"])
                matches.append(entry)

    safe_match = any(
        _normalize_rule_key(safe_word) == word_key
        for safe_word in get_safe_words(country_code)
        if isinstance(safe_word, str)
    )

    if not matches:
        if safe_match:
            return WordRuleEvaluation(
                decision="allow",
                reason="通过安全词库",
                rule_id=None,
                classification=None,
                severity=None,
                safe_match=True,
            )
        return WordRuleEvaluation(
            decision="none",
            reason="",
            rule_id=None,
            classification=None,
            severity=None,
        )

    # 严重度最高且分类最严格的规则做主判定；其余命中全部保留在 findings 中。
    ordered = sorted(
        matches,
        key=lambda item: (
            _CLASSIFICATION_RANK.get(item.get("classification"), 0),
            _SEVERITY_RANK.get(item.get("severity"), 0),
        ),
        reverse=True,
    )
    primary = ordered[0]
    classifications = {item.get("classification") for item in ordered}
    decision = "block" if RULE_PROHIBITED in classifications else "review"
    rule_id = primary.get("rule_id") or primary.get("id")
    classification = primary.get("classification")
    severity = primary.get("severity")

    if classification == RULE_PROHIBITED:
        reason = (
            f"命中{country_code.upper()}禁用词规则({rule_id}, severity={severity})"
        )
    elif classification == RULE_AGE_RESTRICTED:
        reason = (
            f"命中{country_code.upper()}年龄限制词规则({rule_id}, severity={severity})；"
            "不得自动复用，需人工复核适用年龄限制"
        )
    else:
        required_warning = primary.get("required_warning")
        warning_hint = f"；规定警示原文: {required_warning}" if required_warning else ""
        reason = (
            f"命中{country_code.upper()}强制警示语词规则({rule_id}, severity={severity})"
            f"；必须搭配规定警示原文{warning_hint}"
        )

    findings = tuple(_entry_finding(item) for item in ordered)
    return WordRuleEvaluation(
        decision=decision,
        reason=reason,
        rule_id=rule_id,
        classification=classification,
        severity=severity,
        matches=tuple(dict(item) for item in ordered),
        findings=findings,
        safe_match=safe_match,
    )


def check_word_against_rules(
    word: str,
    country: str,
    category: str | None = None,
    *,
    banned_first: bool = False,
    details: dict | None = None,
) -> Tuple[bool | None, str, str | None]:
    """
    综合检查安全词库和分类规则（含 UCPD 内置种子）：
    - 规则优先于安全词库；prohibited / age_restricted / warning_required 都返回 False
      （有条件使用也必须先人工复核，不能自动进入可复用词库）
    - 命中安全词且无规则命中 → (True, "通过安全词库", None)
    - 都没有 → (None, "", None)，需进一步模型判断

    details 传入 dict 时写入完整分类判定（decision/findings 等），供 alignment
    分别记录规则问题和模型判断；不改变原有三元组返回约定。
    banned_first 为旧调用方保留，当前规则始终优先于安全词库。
    """
    evaluation = evaluate_word_against_rules(word, country, category=category)
    if details is not None:
        details.update(evaluation.to_dict())

    if evaluation.decision == "allow":
        return True, evaluation.reason, None
    if evaluation.decision in ("block", "review"):
        return False, evaluation.reason, evaluation.rule_id
    return None, "", None
