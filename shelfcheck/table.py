"""Read and write SKU tables (Excel and CSV) for the local plugin.

Reading is strict: an unreadable file, an unmappable column, an unknown market,
or an empty product description stops the workflow before any batch state is
created.  The exporter writes new timestamped files and never overwrites an
existing path.
"""

from __future__ import annotations

import csv
import io
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable

from .compliance import (
    COUNTRY_CODES,
    LISTING_FIELDS,
    normalize_country,
)
from .errors import TableReadError

REQUIRED_FIELDS = ("sku", "description", "country")

CANONICAL_FIELDS = (
    "sku",
    "description",
    "country",
    "title",
    "tags",
    "category",
    "product_type",
    *LISTING_FIELDS[1:],
    "specs",
    "material",
    "audience",
    "color",
    "size",
)

_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "sku": (
        "sku", "skuid", "sku id", "article number", "article no", "article no.",
        "article", "item number", "item no", "item id", "product id", "product code",
        "artikelnummer", "artikel nr", "référence", "reference", "codigo", "codice",
        "货号", "商品编码", "产品编码", "编号", "款号", "sku编码",
    ),
    "description": (
        "description", "product description", "product name", "name", "product",
        "desc", "item name", "title description", "beschreibung", "produktbeschreibung",
        "beschreibung des produkts", "produktname", "description du produit", "nom du produit",
        "beschrijving", "productnaam", "descrizione", "nome prodotto", "descripción",
        "nombre del producto", "商品描述", "产品描述", "描述", "商品名称", "产品名称", "品名",
        "商品说明", "产品说明", "商品简介", "产品简介",
    ),
    "country": (
        "country", "destination country", "target country", "market", "target market",
        "destination market", "marketplace", "site", "country code", "zielmarkt",
        "ziel land", "land", "markt", "pays", "marché", "pays de destination",
        "land van bestemming", "bestemming", "paese", "mercato", "país", "mercado",
        "国家", "目标国家", "目标市场", "站点", "市场", "销售国家", "目的国",
    ),
    "title": (
        "title", "product title", "existing title", "current title", "listing title",
        "titel", "produkttitel", "titre", "titre du produit", "titel product",
        "titolo", "titolo prodotto", "título", "titulo", "标题", "商品标题", "产品标题",
    ),
    "tags": (
        "tags", "tag", "keywords", "keyword", "search terms", "search keywords",
        "existing tags", "current tags", "schlagwörter", "stichwörter", "tags produit",
        "mots clés", "trefwoorden", "zoekwoorden", "parole chiave", "tag", "palabras clave",
        "标签", "关键词", "关键字", "搜索词", "现有标签",
    ),
    "category": (
        "category", "product category", "cat", "kategorie", "produktkategorie",
        "catégorie", "categorie", "categoria", "类目", "品类", "分类", "商品类目",
    ),
    "product_type": (
        "product type", "producttype", "type", "produkttyp", "produktart",
        "type de produit", "productsoort", "tipo di prodotto", "tipo de producto",
        "产品类型", "商品类型", "类型",
    ),
    "lucid_packaging_registration_number": (
        "lucid", "lucid number", "lucid registration", "lucid packaging registration number",
        "lucid registrierungsnummer", "lucid nummer", "lucid numéro", "lucid numero",
        "包装注册号", "lucid注册号", "德国包装注册号",
    ),
    "epr_syderep_number": (
        "epr", "epr number", "syderep", "syderep number", "epr/syderep",
        "epr syderep number", "epr nummer", "numéro epr", "numero epr",
        "epr注册号", "法国包装申报号", "法国epr",
    ),
    "responsible_person": (
        "responsible person", "eu responsible person", "uk responsible person",
        "verantwortliche person", "personne responsable", "verantwoordelijke persoon",
        "persona responsabile", "persona responsable", "责任人", "欧盟责任人", "英国责任人",
    ),
    "batch_traceability": (
        "batch", "batch number", "batch traceability", "lot", "lot number",
        "traceability", "traceability id", "charge", "chargennummer", "lotnummer",
        "lote", "lotto", "批次", "批次号", "追溯信息", "批次追溯",
    ),
    "hs_code": (
        "hs code", "hscode", "hs", "hs number", "customs code", "tariff code",
        "tariff number", "zolltarifnummer", "zolltarif", "code hs", "code sh",
        "tariefcode", "codice doganale", "código aduanero", "海关编码", "hs编码", "税则号",
    ),
    "ce_declaration": (
        "ce declaration", "ce declaration of conformity", "ce doc", "ce conformity",
        "ce-konformitätserklärung", "déclaration ce", "ce verklaring", "dichiarazione ce",
        "declaración ce", "ce声明", "ce符合性声明",
    ),
    "ukca_declaration": (
        "ukca declaration", "ukca declaration of conformity", "ukca doc",
        "ukca conformity", "ukca声明", "ukca符合性声明",
    ),
    "specs": (
        "specs", "specifications", "specification", "technical specs", "details",
        "spezifikationen", "produktspezifikationen", "spécifications", "specificaties",
        "specifiche", "especificaciones", "规格", "参数", "产品规格",
    ),
    "material": (
        "material", "materials", "fabric", "composition", "materialzusammensetzung",
        "matière", "materiaal", "materiale", "materiales", "材质", "面料", "材料",
    ),
    "audience": (
        "audience", "target audience", "intended audience", "user", "users",
        "gender", "zielgruppe", "geschlecht", "public cible", "doelgroep",
        "pubblico", "pubblico target", "público", "público objetivo",
        "适用人群", "目标人群", "适用对象", "适用年龄", "受众", "性别",
    ),
    "color": (
        "color", "colour", "farbe", "couleur", "kleur", "colore", "color", "颜色",
    ),
    "size": (
        "size", "sizes", "größe", "grösse", "taille", "maat", "taglia", "talla",
        "尺寸", "尺码", "大小",
    ),
}


def _normalize_header(value: object) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = text.casefold()
    text = re.sub(r"[^\w\u4e00-\u9fff]+", " ", text, flags=re.UNICODE)
    return " ".join(text.split())


_ALIAS_LOOKUP: dict[str, str] = {}
for _field, _aliases in _FIELD_ALIASES.items():
    for _alias in _aliases:
        _ALIAS_LOOKUP.setdefault(_normalize_header(_alias), _field)


def _cell_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def parse_tags(value: object) -> list[str]:
    """Split a comma/semicolon/pipe separated tag cell, preserving order."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        parts = [str(item) for item in value]
    else:
        parts = re.split(r"[,，;；|\n\r]+", _cell_text(value))
    tags: list[str] = []
    seen: set[str] = set()
    for part in parts:
        tag = " ".join(str(part).split()).strip(" -")
        if not tag:
            continue
        key = tag.casefold()
        if key in seen:
            continue
        seen.add(key)
        tags.append(tag)
    return tags


def _detect_delimiter(sample: str) -> str:
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        return dialect.delimiter
    except csv.Error:
        return ","


def _read_csv_matrix(path: Path) -> list[list[str]]:
    raw = path.read_bytes()
    if b"\x00" in raw[:4096]:
        raise TableReadError(
            "表格文件包含 NUL 字节，无法作为 CSV 读取。请另存为 UTF-8 CSV 或 .xlsx。",
            details={"path": str(path)},
        )
    text: str | None = None
    used_encoding = ""
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            text = raw.decode(encoding)
            used_encoding = encoding
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise TableReadError(
            "CSV 编码无法识别；请另存为 UTF-8 或 GB18030 后重试。",
            details={"path": str(path)},
        )
    if not text.strip():
        raise TableReadError("CSV 文件是空的，没有任何表头或商品行。", details={"path": str(path)})
    delimiter = _detect_delimiter(text[:4096])
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    return [[_cell_text(cell) for cell in row] for row in reader]


def _read_xlsx_matrix(path: Path, sheet: str | None = None) -> tuple[list[list[str]], str]:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:  # pragma: no cover - dependency is declared
        raise TableReadError(
            "读取 Excel 需要 openpyxl。请先按仓库根目录的 requirements.txt 安装依赖后重试。",
            details={"path": str(path)},
        ) from exc
    try:
        workbook = load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 - any parser failure is a hard stop
        raise TableReadError(
            f"Excel 文件无法读取：{exc}。请确认文件未损坏且格式为 .xlsx/.xlsm。",
            details={"path": str(path)},
        ) from exc
    try:
        if sheet:
            if sheet not in workbook.sheetnames:
                raise TableReadError(
                    f"Excel 中找不到工作表 {sheet!r}。",
                    details={"path": str(path), "sheets": list(workbook.sheetnames)},
                )
            worksheet = workbook[sheet]
        else:
            worksheet = workbook.active
        matrix = [
            [_cell_text(value) for value in row]
            for row in worksheet.iter_rows(values_only=True)
        ]
        return matrix, worksheet.title
    finally:
        workbook.close()


def _header_score(row: Iterable[str]) -> int:
    score = 0
    for cell in row:
        if _normalize_header(cell) in _ALIAS_LOOKUP:
            score += 1
    return score


def _find_header_row(matrix: list[list[str]]) -> int:
    best_index = 0
    best_score = -1
    for index, row in enumerate(matrix[:15]):
        if not any(str(cell).strip() for cell in row):
            continue
        score = _header_score(row)
        if score > best_score:
            best_index, best_score = index, score
    return best_index


def _build_mapping(
    headers: list[str],
    explicit: dict[str, str] | None,
    *,
    default_country: str | None,
) -> dict[str, str]:
    present = {header: index for index, header in enumerate(headers) if str(header).strip()}
    mapping: dict[str, str] = {}
    if explicit:
        normalized_headers = {_normalize_header(header): header for header in present}
        for canonical, source in explicit.items():
            if canonical not in CANONICAL_FIELDS:
                raise TableReadError(
                    f"列映射包含未知字段 {canonical!r}。",
                    details={"allowed": list(CANONICAL_FIELDS)},
                )
            source_text = str(source).strip()
            if source_text in present:
                mapping[canonical] = source_text
                continue
            resolved = normalized_headers.get(_normalize_header(source_text))
            if resolved is None:
                raise TableReadError(
                    f"列映射指定的来源列 {source_text!r} 不在表头中。",
                    details={"headers": headers},
                )
            mapping[canonical] = resolved
    else:
        for header in present:
            canonical = _ALIAS_LOOKUP.get(_normalize_header(header))
            if canonical is None:
                continue
            if canonical in mapping:
                raise TableReadError(
                    f"有多列都像 {canonical!r} 字段：{mapping[canonical]!r} 和 {header!r}；"
                    "请用 --mapping 明确指定。",
                    details={"field": canonical, "headers": [mapping[canonical], header]},
                )
            mapping[canonical] = header

    required = list(REQUIRED_FIELDS)
    if default_country:
        required.remove("country")
    missing = [field for field in required if field not in mapping]
    if missing:
        raise TableReadError(
            "无法映射必需列，已停止，未开始后续步骤。缺少："
            + "、".join(missing)
            + "。请检查表头，或用 --mapping 指定列名。",
            details={"missing_fields": missing, "headers": headers},
        )
    return mapping


@dataclass
class ProductRow:
    """One product row with canonical fields and unchanged source cells."""

    index: int
    source_row: int
    sku: str
    description: str
    country: str
    title: str = ""
    tags: list[str] = field(default_factory=list)
    category: str = ""
    product_type: str = ""
    listing: dict[str, Any] = field(default_factory=dict)
    key_info: dict[str, str] = field(default_factory=dict)
    extras: dict[str, str] = field(default_factory=dict)

    def product_dict(self) -> dict[str, Any]:
        payload = {
            "sku": self.sku,
            "description": self.description,
            "country": self.country,
            "title": self.title,
            "tags": list(self.tags),
            "category": self.category,
            "product_type": self.product_type,
            **{field: self.key_info.get(field, "") for field in ("specs", "material", "audience", "color", "size")},
            **{field: self.listing.get(field, "") for field in LISTING_FIELDS},
        }
        payload["extras"] = dict(self.extras)
        payload["source_row"] = self.source_row
        return payload

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "source_row": self.source_row,
            "sku": self.sku,
            "description": self.description,
            "country": self.country,
            "title": self.title,
            "tags": list(self.tags),
            "category": self.category,
            "product_type": self.product_type,
            "listing": dict(self.listing),
            "key_info": dict(self.key_info),
            "extras": dict(self.extras),
        }


@dataclass
class TableData:
    """Parsed SKU table plus the mapping that was actually applied."""

    path: str
    format: str
    sheet: str | None
    headers: list[str]
    mapping: dict[str, str]
    rows: list[ProductRow]
    skipped_rows: list[int] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        countries: dict[str, int] = {}
        for row in self.rows:
            countries[row.country] = countries.get(row.country, 0) + 1
        return {
            "path": self.path,
            "format": self.format,
            "sheet": self.sheet,
            "headers": self.headers,
            "mapping": dict(self.mapping),
            "row_count": len(self.rows),
            "countries": countries,
            "skipped_rows": list(self.skipped_rows),
            "preview": [row.to_dict() for row in self.rows[:5]],
        }


def read_sku_table(
    path: str | Path,
    *,
    mapping: dict[str, str] | None = None,
    default_country: str | None = None,
    sheet: str | None = None,
) -> TableData:
    """Read and validate an SKU table; raise ``TableReadError`` on any problem."""
    file_path = Path(path).expanduser()
    if not file_path.exists():
        raise TableReadError("表格文件不存在。", details={"path": str(file_path)})
    if not file_path.is_file():
        raise TableReadError("表格路径不是文件。", details={"path": str(file_path)})
    suffix = file_path.suffix.lower()
    if suffix == ".csv":
        matrix = _read_csv_matrix(file_path)
        table_format = "csv"
        sheet_name = None
    elif suffix in (".xlsx", ".xlsm"):
        matrix, sheet_name = _read_xlsx_matrix(file_path, sheet)
        table_format = "xlsx"
    elif suffix == ".xls":
        raise TableReadError(
            "旧版 .xls 无法读取；请用 Excel 另存为 .xlsx 或 .csv 后重试。",
            details={"path": str(file_path)},
        )
    else:
        raise TableReadError(
            f"不支持的表格格式 {suffix or '(无扩展名)'}；只支持 .xlsx、.xlsm、.csv。",
            details={"path": str(file_path)},
        )

    if not matrix or not any(any(cell for cell in row) for row in matrix):
        raise TableReadError("表格没有任何内容。", details={"path": str(file_path)})

    header_index = _find_header_row(matrix)
    headers = [str(cell).strip() for cell in matrix[header_index]]
    if not any(headers):
        raise TableReadError("表格找不到表头行。", details={"path": str(file_path)})

    mapping = _build_mapping(headers, mapping, default_country=default_country)
    header_lookup = {header: index for index, header in enumerate(headers) if header}
    repeated = [header for header in header_lookup if headers.count(header) > 1]
    if repeated:
        raise TableReadError(
            "表头有重复列名：" + "、".join(sorted(set(repeated))) + "。请先改成唯一列名。",
            details={"headers": headers},
        )

    normalized_default = normalize_country(default_country) if default_country else None
    if default_country and normalized_default is None:
        raise TableReadError(
            f"默认目标市场 {default_country!r} 不在支持范围内。",
            details={"supported": list(COUNTRY_CODES)},
        )

    rows: list[ProductRow] = []
    skipped: list[int] = []
    for offset, raw_row in enumerate(matrix[header_index + 1:], start=header_index + 2):
        if not any(str(cell).strip() for cell in raw_row):
            continue
        values = {
            canonical: _cell_text(
                raw_row[header_lookup[source]]
                if header_lookup[source] < len(raw_row)
                else ""
            )
            for canonical, source in mapping.items()
        }
        sku = values.get("sku", "")
        description = values.get("description", "")
        country_raw = values.get("country", "")
        if not sku and not description and not country_raw:
            skipped.append(offset)
            continue
        if not sku:
            raise TableReadError(
                f"第 {offset} 行缺少 SKU/货号，已停止，未开始后续步骤。",
                details={"sheet_row": offset},
            )
        if not description:
            raise TableReadError(
                f"第 {offset} 行（SKU {sku}）缺少商品描述，已停止，未开始后续步骤。",
                details={"sheet_row": offset, "sku": sku},
            )
        country = normalize_country(country_raw) or normalized_default
        if country is None:
            raise TableReadError(
                f"第 {offset} 行（SKU {sku}）的目标市场无法识别：{country_raw!r}。"
                f"只支持 {', '.join(COUNTRY_CODES)}，或为整表指定 --country。",
                details={"sheet_row": offset, "sku": sku, "country": country_raw},
            )
        tags = parse_tags(values.get("tags", ""))
        listing = {
            field: values.get(field, "")
            for field in LISTING_FIELDS
            if field in mapping
        }
        key_info = {
            field: values.get(field, "")
            for field in ("specs", "material", "audience", "color", "size")
            if field in mapping
        }
        mapped_sources = set(mapping.values())
        extras = {
            header: _cell_text(raw_row[index]) if index < len(raw_row) else ""
            for index, header in enumerate(headers)
            if header and header not in mapped_sources
        }
        rows.append(ProductRow(
            index=len(rows) + 1,
            source_row=offset,
            sku=sku,
            description=description,
            country=country,
            title=values.get("title", ""),
            tags=tags,
            category=values.get("category", ""),
            product_type=values.get("product_type", ""),
            listing=listing,
            key_info=key_info,
            extras=extras,
        ))

    if not rows:
        raise TableReadError(
            "表格只有表头，没有任何商品行。", details={"path": str(file_path)}
        )
    seen_skus: dict[str, int] = {}
    for row in rows:
        key = row.sku.casefold()
        if key in seen_skus:
            raise TableReadError(
                f"SKU {row.sku!r} 在第 {seen_skus[key]} 行和第 {row.source_row} 行重复；"
                "一行只能对应一个商品，请先去重后重试。",
                details={"sku": row.sku, "rows": [seen_skus[key], row.source_row]},
            )
        seen_skus[key] = row.source_row
    return TableData(
        path=str(file_path),
        format=table_format,
        sheet=sheet_name,
        headers=headers,
        mapping=mapping,
        rows=rows,
        skipped_rows=skipped,
    )


_FORMULA_PREFIXES = ("=", "+", "-", "@")


def neutralize_spreadsheet_value(value: object) -> object:
    """Prefix spreadsheet formula-like strings so Excel/CSV keep them as text.

    Titles, tags, listing fields, and any human-edited value pass through the
    same exporter.  A leading apostrophe is the portable text marker used for
    both CSV and Excel; Excel cells are additionally forced to string type.
    """
    if not isinstance(value, str):
        return value
    text = value
    dangerous = (
        text[:1] in _FORMULA_PREFIXES
        or "\t" in text
        or "\r" in text
        or "\n" in text
    )
    return f"'{text}" if dangerous else text


def _write_xlsx_text_cell(worksheet, row: int, column: int, value: object) -> None:
    """Assign a cell and force strings to ``data_type='s'``.

    ``openpyxl`` auto-detects a leading ``=`` as a formula when assigning a
    value.  The exporter may receive human-edited text, so every string is
    explicitly written as a plain string instead.
    """
    cell = worksheet.cell(row=row, column=column, value=value)
    if isinstance(value, str):
        cell.data_type = "s"


def write_rows(path: str | Path, headers: list[str], rows: Iterable[dict[str, Any]]) -> Path:
    """Write export rows to a new ``.xlsx`` or ``.csv`` file.

    The caller supplies an already-unique, timestamped path.  This function
    still refuses to overwrite an existing file.  Every string is neutralized
    against spreadsheet formula injection before it reaches disk.
    """
    target = Path(path)
    if target.exists():
        raise TableReadError(
            "导出路径已存在，拒绝覆盖旧文件。",
            details={"path": str(target)},
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    suffix = target.suffix.lower()
    materialized = list(rows)
    safe_headers = [str(neutralize_spreadsheet_value(str(header))) for header in headers]
    if suffix == ".csv":
        with target.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(safe_headers)
            for row in materialized:
                writer.writerow([
                    neutralize_spreadsheet_value(row.get(header, ""))
                    for header in headers
                ])
        return target
    if suffix == ".xlsx":
        try:
            from openpyxl import Workbook
        except ImportError as exc:  # pragma: no cover - dependency is declared
            raise TableReadError(
                "写 Excel 需要 openpyxl。请先按仓库根目录的 requirements.txt 安装依赖后重试。",
            ) from exc
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.title = "shelfcheck"
        for column, header in enumerate(headers, start=1):
            _write_xlsx_text_cell(worksheet, 1, column, str(header))
        for row_index, row in enumerate(materialized, start=2):
            for column, header in enumerate(headers, start=1):
                value = row.get(header, "")
                if isinstance(value, (list, tuple)):
                    value = ", ".join(str(item) for item in value)
                # Excel cells are written as strings (``data_type='s'``), so
                # formula-like text stays text and prescribed wording keeps
                # its exact characters.
                _write_xlsx_text_cell(worksheet, row_index, column, value)
        for column in worksheet.columns:
            width = max((len(str(cell.value or "")) for cell in column), default=8)
            worksheet.column_dimensions[column[0].column_letter].width = min(max(width + 2, 10), 60)
        workbook.save(target)
        return target
    raise TableReadError(
        f"不支持的导出格式 {suffix!r}；只支持 .xlsx 和 .csv。",
        details={"path": str(target)},
    )
