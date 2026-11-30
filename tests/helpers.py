"""Shared fixtures for the Shelfcheck plugin tests."""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path
from typing import Any, Iterable

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from shelfcheck import compliance  # noqa: E402
from shelfcheck.state import Workspace  # noqa: E402
from shelfcheck.table import read_sku_table  # noqa: E402
from shelfcheck.workflow import Batch  # noqa: E402

HEADERS = [
    "SKU",
    "Description",
    "Country",
    "Product Type",
    "Responsible Person",
    "Batch Traceability",
    "HS Code",
    "Specs",
    "Material",
    "Audience",
    "LUCID",
    "EPR",
    "CE Declaration",
    "UKCA Declaration",
]

CANDIDATES = [
    "wasserdichte wanderschuhe herren",
    "leichte trail sneaker",
    "atmungsaktive outdoor schuhe",
    "trekking schuhe",
    "wanderhalbschuhe",
    "outdoor schuhe",
    "herren wanderschuhe",
    "trail running schuhe",
]

COMPETITORS = [
    {"title": "Herren Wasserdichte Leichte Wanderschuhe Atmungsaktive Trail Sneaker"},
    {"title": "Waterproof hiking shoes lightweight outdoor trail sneakers for men"},
]

GOOD_TITLE = (
    "Wasserdichte leichte Wanderschuhe Herren atmungsaktive Trail Sneaker "
    "Mesh waterproof lightweight outdoor Trekking"
)
GOOD_TAGS = (
    "wasserdichte wanderschuhe herren, leichte trail sneaker, "
    "atmungsaktive outdoor schuhe, trekking schuhe, wanderhalbschuhe, "
    "mesh, herren"
)


def product_row(
    sku: str = "A1",
    *,
    country: str = "DE",
    description: str = (
        "Waterproof lightweight hiking shoes for men breathable trail sneakers"
    ),
    product_type: str = "other",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return one complete SKU-table row that passes the listing checks."""
    row: dict[str, Any] = {
        "SKU": sku,
        "Description": description,
        "Country": country,
        "Product Type": product_type,
        "Responsible Person": "ACME GmbH, Musterstrasse 1, Berlin",
        "Batch Traceability": f"LOT-{sku}",
        "HS Code": "620342",
        "Specs": "waterproof",
        "Material": "mesh",
        "Audience": "men",
        "LUCID": "DE1234567890123" if country == "DE" else "",
        "EPR": "FR123456_02ABCD" if country == "FR" else "",
        "CE Declaration": "",
        "UKCA Declaration": "",
    }
    if product_type in ("toy", "electronics", "ppe"):
        prescribed = compliance.prescribed_texts(country, product_type)
        ce = next((item for item in prescribed if item["scheme"] == "CE"), None)
        ukca = next((item for item in prescribed if item["scheme"] == "UKCA"), None)
        if ce:
            row["CE Declaration"] = ce["text"]
        if ukca:
            row["UKCA Declaration"] = ukca["text"]
    if extra:
        row.update(extra)
    return row


def write_csv(path: Path, rows: Iterable[dict[str, Any]], headers: list[str] | None = None) -> Path:
    headers = headers or HEADERS
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=headers, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    return path


def make_batch(
    tmp: Path,
    rows: Iterable[dict[str, Any]] | None = None,
    *,
    threshold: int = 70,
    max_retries: int = 2,
    auto_queue: bool = True,
    setup: str = "skip",
    export_format: str = "csv",
) -> Batch:
    """Create a batch from a CSV fixture and optionally confirm/skip setup."""
    source = write_csv(tmp / "sku.csv", list(rows) if rows is not None else [product_row()])
    table = read_sku_table(source)
    batch = Batch.create(
        tmp / "run",
        table,
        threshold=threshold,
        max_retries=max_retries,
        auto_queue=auto_queue,
        export_format=export_format,
    )
    if setup == "skip":
        batch.skip_setup(reason="unit test")
    elif setup == "confirm":
        batch.apply_setup_result({"action": "confirm"})
    return batch


def prepare_candidates(batch: Batch, index: int = 1, candidates: Iterable[str] = CANDIDATES) -> dict[str, Any]:
    batch.record_competitors(index, COMPETITORS)
    return batch.record_word_sources(index, list(candidates))


def process_good(
    batch: Batch,
    index: int = 1,
    *,
    title: str = GOOD_TITLE,
    tags: str = GOOD_TAGS,
    candidates: Iterable[str] = CANDIDATES,
) -> dict[str, Any]:
    prepare_candidates(batch, index, candidates)
    return batch.submit_draft(index, title, tags)


def read_export(path: Path) -> list[dict[str, str]]:
    with path.open("r", encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def row_state(batch: Batch, index: int = 1) -> dict[str, Any]:
    return batch.row(index)
