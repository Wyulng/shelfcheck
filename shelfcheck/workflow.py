"""Per-row workflow engine for the local Shelfcheck assistant plugin.

The foundation model is responsible for competitor lookup, word-source
queries, and writing a draft.  This module owns the deterministic parts:
screening through the bundled rule layer, listing checks, scoring, retry
limits, persistence, confirmation state, and export eligibility.
"""

from __future__ import annotations

import functools
import json
from pathlib import Path
from typing import Any, Callable, Iterable

from . import compliance, rubric, screening
from .errors import ExportError, WorkflowError
from .state import (
    Workspace,
    new_batch_id,
    timestamp_slug,
    utc_now,
)
from .table import ProductRow, TableData, parse_tags, write_rows

TERMINAL_STATUSES = {"queued", "exported", "rejected"}
REVIEW_STATUSES = {"awaiting_review", "failed", "paused_no_words"}
EXPORT_STATUSES = {"queued", "exported"}

EXPORT_COLUMNS = [
    "sku",
    "description",
    "country",
    "title",
    "tags",
    "category",
    "product_type",
    "lucid_packaging_registration_number",
    "epr_syderep_number",
    "responsible_person",
    "batch_traceability",
    "hs_code",
    "ce_declaration",
    "ukca_declaration",
    "specs",
    "material",
    "audience",
    "color",
    "size",
    "score",
    "score_threshold",
    "status",
    "hard_compliance",
    "rule_findings",
    "gaps",
    "rule_coverage",
    "screened_words",
    "human_edited_fields",
]


def _normalize_competitors(items: Iterable[object]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for item in items or []:
        if isinstance(item, dict):
            title = str(item.get("title") or item.get("text") or "").strip()
            payload = {
                "title": title,
                "url": str(item.get("url") or "").strip() or None,
                "source": str(item.get("source") or "agent_search").strip(),
            }
        else:
            payload = {"title": str(item).strip(), "url": None, "source": "agent_search"}
        if payload["title"]:
            normalized.append(payload)
    return normalized


def _normalize_word_candidates(items: Iterable[object]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items or []:
        if isinstance(item, dict):
            word = str(item.get("word") or item.get("query") or "").strip()
            payload = dict(item)
            payload["word"] = word
        else:
            word = str(item).strip()
            payload = {"word": word, "origin": "word_source"}
        if not word:
            continue
        key = " ".join(word.casefold().split())
        if key in seen:
            continue
        seen.add(key)
        payload.setdefault("origin", "word_source")
        normalized.append(payload)
    return normalized


def _gap(code: str, reason: str, *, field: str | None = None, severity: str = "blocking") -> dict[str, Any]:
    return {
        "code": code,
        "field": field,
        "severity": severity,
        "reason": reason,
    }


def _serialized(*, refresh: bool = True) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Run one workflow operation under the workspace state lock.

    Refreshing the batch state after acquiring the lock prevents two commands
    that loaded the same workspace from overwriting each other's exports or
    setup/review flags.  The lock is re-entrant, so helpers may save rows while
    the operation still holds it.
    """
    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(func)
        def wrapper(self, *args, **kwargs):
            with self.workspace.lock():
                if refresh:
                    self.state = self.workspace.load_batch()
                return func(self, *args, **kwargs)
        return wrapper
    return decorator


class Batch:
    """One persisted plugin batch."""

    def __init__(self, workspace: Workspace, state: dict[str, Any]) -> None:
        self.workspace = workspace
        self.state = state

    # ------------------------------------------------------------------
    # Creation and loading
    # ------------------------------------------------------------------
    @classmethod
    def create(
        cls,
        workspace_path: str | Path,
        table: TableData,
        *,
        threshold: int = rubric.DEFAULT_THRESHOLD,
        max_retries: int = 2,
        auto_queue: bool = True,
        export_format: str | None = None,
        candidate_top_n: int = screening.DEFAULT_TOP_N,
    ) -> "Batch":
        """Create a persisted batch from an already-validated table."""
        if not 0 <= int(threshold) <= 100:
            raise WorkflowError("score threshold 必须在 0 到 100 之间。")
        if not 0 <= int(max_retries) <= 10:
            raise WorkflowError("max retries 必须在 0 到 10 之间。")
        if not 1 <= int(candidate_top_n) <= 200:
            raise WorkflowError("candidate top-N 必须在 1 到 200 之间。")
        workspace = Workspace(workspace_path)
        if workspace.batch_file.exists():
            raise WorkflowError(
                "目标 workspace 已有批次状态；请换一个目录，避免覆盖旧批次。",
                details={"workspace": str(workspace.root)},
            )
        workspace.ensure()
        batch_id = new_batch_id()
        now = utc_now()
        output_format = export_format or ("xlsx" if table.format == "xlsx" else "csv")
        if output_format not in ("xlsx", "csv"):
            raise WorkflowError("导出格式只支持 xlsx 或 csv。")
        state = {
            "schema_version": 1,
            "batch_id": batch_id,
            "created_at": now,
            "updated_at": now,
            "source_file": table.path,
            "source_format": table.format,
            "source_sheet": table.sheet,
            "headers": table.headers,
            "mapping": table.mapping,
            "row_count": len(table.rows),
            "threshold": int(threshold),
            "max_retries": int(max_retries),
            "auto_queue": bool(auto_queue),
            "candidate_top_n": int(candidate_top_n),
            "export_format": output_format,
            "setup_status": "pending",
            "setup_confirmed_at": None,
            "setup_skipped_at": None,
            "review_status": "not_ready",
            "review_confirmed_at": None,
            "review_skipped_at": None,
            "exports": [],
        }
        batch = cls(workspace, state)
        for product_row in table.rows:
            row = batch._new_row(product_row)
            workspace.save_row(row)
        workspace.save_batch(state)
        return batch

    @classmethod
    def load(cls, workspace_path: str | Path) -> "Batch":
        """Load a batch and verify that its row files still exist."""
        workspace = Workspace(workspace_path)
        with workspace.lock():
            state = workspace.load_batch()
            batch = cls(workspace, state)
            for index in range(1, int(state.get("row_count", 0)) + 1):
                workspace.load_row(index)
        return batch

    def _new_row(self, product_row: ProductRow) -> dict[str, Any]:
        return {
            "index": product_row.index,
            "source_row": product_row.source_row,
            "sku": product_row.sku,
            "country": product_row.country,
            "product": product_row.product_dict(),
            "status": "pending",
            "step": "competitors",
            "attempts": 0,
            "retries_used": 0,
            "run_generation": 1,
            "competitors": {"status": "pending", "items": [], "warning": None},
            "word_sources": {"status": "pending", "candidates": [], "sources": []},
            "screening": {
                "passed": [],
                "review": [],
                "blocked": [],
                "rule_findings": [],
                "model_findings": [],
                "counts": {"passed": 0, "review": 0, "blocked": 0},
            },
            "draft": {"title": "", "tags": [], "model_findings": []},
            "draft_screen": {"blocked": [], "review": [], "rule_findings": []},
            "rule_coverage": None,
            "human_edits": {},
            "listing": None,
            "score": None,
            "gaps": [],
            "flags": {"hard_ok": False, "review_words": False},
            "human_approved": False,
            "review_ack": False,
            "last_error": None,
            "confirmation_error": None,
            "history": [],
            "created_at": utc_now(),
            "updated_at": utc_now(),
        }

    # ------------------------------------------------------------------
    # Persistence helpers
    # ------------------------------------------------------------------
    def _save(self) -> None:
        self.workspace.save_batch(self.state)

    def _save_row(self, row: dict[str, Any]) -> None:
        self.workspace.save_row(row)

    def row(self, index: int) -> dict[str, Any]:
        row = self.workspace.load_row(int(index))
        return row

    def _update_row(self, index: int, mutate) -> dict[str, Any]:
        return self.workspace.update_row(index, mutate)

    def _log(self, row: dict[str, Any], step: str, status: str, message: str = "") -> None:
        row.setdefault("history", []).append({
            "at": utc_now(),
            "step": step,
            "status": status,
            "message": message,
        })

    def _require_setup(self) -> None:
        if self.state.get("setup_status") not in ("confirmed", "skipped"):
            raise WorkflowError(
                "批次运行方式还没有确认（列映射、目标市场、分数门槛、重试次数、是否自动入队）。"
                "请先打开 setup 确认页，或按用户明确指示跳过；沉默不等于同意。",
                details={
                    "workspace": str(self.workspace.root),
                    "command": f"python -m shelfcheck setup-page --workspace {self.workspace.root}",
                },
            )

    # ------------------------------------------------------------------
    # Setup page
    # ------------------------------------------------------------------
    def setup_payload(self) -> dict[str, Any]:
        """Prepare the batch-config confirmation content before any page starts."""
        rows = [self.row(index) for index in range(1, int(self.state["row_count"]) + 1)]
        countries = sorted({row["country"] for row in rows})
        return {
            "stage": "setup",
            "batch_id": self.state["batch_id"],
            "source_file": self.state["source_file"],
            "source_format": self.state["source_format"],
            "source_sheet": self.state.get("source_sheet"),
            "headers": self.state.get("headers", []),
            "mapping": self.state.get("mapping", {}),
            "row_count": self.state["row_count"],
            "countries": countries,
            "market_rule_coverage": [
                compliance.market_rule_coverage(country) for country in countries
            ],
            "threshold": self.state["threshold"],
            "max_retries": self.state["max_retries"],
            "auto_queue": self.state["auto_queue"],
            "export_format": self.state["export_format"],
            "defaults": {
                "threshold": rubric.DEFAULT_THRESHOLD,
                "max_retries": 2,
                "auto_queue": True,
            },
            "rows": [
                {
                    "index": row["index"],
                    "sku": row["sku"],
                    "country": row["country"],
                    "description": row["product"].get("description", "")[:160],
                }
                for row in rows
            ],
            "instructions": (
                "确认本批次的列映射、目标市场、分数门槛、最多重试次数，以及达到门槛的行是否自动进入待导出队列。"
                "未填写时使用默认值：门槛 70、最多再试 2 次、达标自动入队。"
                "页面提交后才会开始逐行处理；沉默不等于同意。"
            ),
        }

    @_serialized()
    def prepare_setup(self) -> dict[str, Any]:
        """Write setup content to disk; the server starts only after this returns."""
        payload = self.setup_payload()
        from .state import atomic_write_json

        self.workspace.confirmation_file("setup", "result").unlink(missing_ok=True)
        atomic_write_json(
            self.workspace.confirmation_file("setup", "pending"), payload
        )
        self.state["setup_status"] = "pending"
        self._save()
        return payload

    @_serialized()
    def apply_setup_result(self, result: dict[str, Any]) -> dict[str, Any]:
        """Apply an explicit setup-page or conversation confirmation."""
        if not isinstance(result, dict):
            raise WorkflowError("setup 确认结果不是 JSON 对象。")
        action = str(result.get("action") or "confirm").strip().lower()
        if action not in ("confirm", "skip"):
            raise WorkflowError("setup 确认结果 action 只能是 confirm 或 skip。")
        if action == "skip":
            self.state["setup_status"] = "skipped"
            self.state["setup_skipped_at"] = utc_now()
        else:
            if result.get("threshold") is not None:
                threshold = int(result["threshold"])
                if not 0 <= threshold <= 100:
                    raise WorkflowError("score threshold 必须在 0 到 100 之间。")
                self.state["threshold"] = threshold
            if result.get("max_retries") is not None:
                retries = int(result["max_retries"])
                if not 0 <= retries <= 10:
                    raise WorkflowError("max retries 必须在 0 到 10 之间。")
                self.state["max_retries"] = retries
            if result.get("auto_queue") is not None:
                self.state["auto_queue"] = bool(result["auto_queue"])
            if result.get("export_format") in ("xlsx", "csv"):
                self.state["export_format"] = result["export_format"]
            self.state["setup_status"] = "confirmed"
            self.state["setup_confirmed_at"] = utc_now()
        from .state import atomic_write_json

        atomic_write_json(
            self.workspace.confirmation_file("setup", "result"),
            {"action": action, "applied_at": utc_now(), "config": self.config_summary()},
        )
        self._save()
        return {
            "action": action,
            "setup_status": self.state["setup_status"],
            "config": self.config_summary(),
            "next": self.next_action(),
        }

    @_serialized()
    def skip_setup(self, reason: str | None = None) -> dict[str, Any]:
        """Honor an explicit user instruction to skip batch-run confirmation.

        Anything not stated keeps the documented defaults.  Column mapping and
        table readability were already checked before the batch was created.
        """
        self.state["setup_status"] = "skipped"
        self.state["setup_skipped_at"] = utc_now()
        self.state["setup_skip_reason"] = reason or "user explicitly skipped"
        from .state import atomic_write_json

        atomic_write_json(
            self.workspace.confirmation_file("setup", "result"),
            {
                "action": "skip",
                "applied_at": utc_now(),
                "reason": self.state["setup_skip_reason"],
                "config": self.config_summary(),
            },
        )
        self._save()
        return {"setup_status": "skipped", "config": self.config_summary()}

    def config_summary(self) -> dict[str, Any]:
        return {
            "threshold": self.state["threshold"],
            "max_retries": self.state["max_retries"],
            "auto_queue": self.state["auto_queue"],
            "candidate_top_n": self.state.get("candidate_top_n", screening.DEFAULT_TOP_N),
            "export_format": self.state["export_format"],
            "mapping": self.state.get("mapping", {}),
            "countries": sorted({
                self.row(index)["country"]
                for index in range(1, int(self.state["row_count"]) + 1)
            }),
        }

    # ------------------------------------------------------------------
    # Processing: competitors
    # ------------------------------------------------------------------
    @_serialized()
    def record_competitors(
        self,
        index: int,
        competitors: Iterable[object],
        *,
        status: str = "ok",
        warning: str | None = None,
    ) -> dict[str, Any]:
        """Record competitor reference rows and screen every extracted phrase.

        A failed lookup for one row is recorded as a warning and does not abort
        the batch.
        """
        self._require_setup()
        index = int(index)
        row = self.row(index)
        if row["step"] not in ("competitors", "competitor_screening"):
            if row.get("competitors", {}).get("status") in ("ok", "failed"):
                return {"row": index, "status": row["status"], "step": row["step"], "note": "competitors already recorded"}
            raise WorkflowError(
                f"第 {index} 行当前步骤是 {row['step']}，不能重新记录竞品。",
                details={"row": index, "step": row["step"]},
            )
        status = "failed" if str(status).lower() == "failed" else "ok"
        normalized = _normalize_competitors(competitors)
        if not normalized and row["step"] == "competitor_screening":
            normalized = list((row.get("competitors") or {}).get("items") or [])
            status = (row.get("competitors") or {}).get("status", "ok")
        row["competitors"] = {
            "status": status,
            "items": normalized,
            "warning": warning or (None if status == "ok" else "竞品检索失败，本行继续处理，但竞品参考为空。"),
            "recorded_at": utc_now(),
        }
        row["step"] = "competitor_screening"
        row["status"] = "in_progress"
        self._log(row, "competitors", "ok" if status == "ok" else "warning", warning or "")
        self._save_row(row)
        try:
            country = row["country"]
            competitor_screen = screening.screen_competitor_texts(
                country,
                [item["title"] for item in normalized],
                product=row.get("product"),
                limit=int(self.state.get("candidate_top_n", screening.DEFAULT_TOP_N)),
            )
            row["competitor_screening"] = competitor_screen
            row["step"] = "word_sources"
            row["status"] = "pending"
            self._log(row, "competitors", "screened", f"竞品词通过 {competitor_screen['counts']['passed']} 个")
            self._save_row(row)
        except Exception as exc:  # noqa: BLE001 - persist the exact failure step
            row["status"] = "failed"
            row["last_error"] = f"竞品词筛选失败: {exc}"
            row["gaps"] = [_gap("competitor_screen_error", row["last_error"])]
            self._log(row, "competitors", "failed", row["last_error"])
            self._save_row(row)
            raise
        return {
            "row": index,
            "status": row["status"],
            "step": row["step"],
            "competitors": row["competitors"],
            "competitor_screening": {
                "counts": row["competitor_screening"]["counts"],
                "warning": row["competitors"].get("warning"),
            },
            "next": self.next_action(),
        }

    # ------------------------------------------------------------------
    # Processing: external word sources
    # ------------------------------------------------------------------
    @_serialized()
    def query_word_sources(
        self,
        index: int,
        *,
        seeds: Iterable[str] | None = None,
        source_names: Iterable[str] | None = None,
        timeout: float = 5.0,
        total_timeout: float = 20.0,
    ) -> dict[str, Any]:
        """Query the designated external sources, then record their candidates.

        Network work happens here, outside the persisted screening step.  An
        empty or failed source result pauses the row; it never invents words.
        """
        from . import sources as source_module

        self._require_setup()
        index = int(index)
        row = self.row(index)
        if row["step"] not in ("word_sources", "screening"):
            raise WorkflowError(
                f"第 {index} 行当前步骤是 {row['step']}，不能查询词源。",
                details={"row": index, "step": row["step"]},
            )
        seed_list = source_module.resolve_seeds(row["product"], seeds)
        if not seed_list:
            return self.record_word_sources(
                index,
                [],
                source_report={"status": "empty", "reason": "没有可用的种子词", "sources": []},
            )
        report = source_module.fetch_word_sources(
            row["country"],
            seed_list,
            source_names=source_names or source_module.SOURCE_NAMES,
            timeout=timeout,
            total_timeout=total_timeout,
            cache_dir=self.workspace.cache_dir / "sources",
            cache_ttl=source_module.DEFAULT_CACHE_TTL,
        )
        return self.record_word_sources(
            index,
            report["candidates"],
            source_report=report,
        )

    @_serialized()
    def record_word_sources(
        self,
        index: int,
        candidates: Iterable[object],
        *,
        source_report: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Persist external candidates, then screen them through the rule layer."""
        self._require_setup()
        index = int(index)
        row = self.row(index)
        if row["step"] not in ("word_sources", "screening"):
            raise WorkflowError(
                f"第 {index} 行当前步骤是 {row['step']}，不能记录候选词。",
                details={"row": index, "step": row["step"]},
            )
        normalized = _normalize_word_candidates(candidates)
        previous = row.get("word_sources") or {}
        merged = _normalize_word_candidates(
            list(previous.get("candidates") or []) + normalized
        )
        row["word_sources"] = {
            "status": "ok" if merged else "empty",
            "candidates": merged,
            "sources": (source_report or {}).get("sources", []),
            "report": source_report or {},
            "recorded_at": utc_now(),
        }
        row["step"] = "screening"
        row["status"] = "in_progress"
        row["last_error"] = None
        self._save_row(row)
        if not merged:
            row["status"] = "paused_no_words"
            row["step"] = "word_sources"
            row["gaps"] = [_gap(
                "no_word_source_candidates",
                "该行词源没有返回任何候选词；已暂停，不用空词表编造标题。",
            )]
            self._log(row, "word_sources", "paused", "词源为空")
            self._save_row(row)
            return {
                "row": index,
                "status": row["status"],
                "step": row["step"],
                "gaps": row["gaps"],
                "instruction": "请换种子词或改用其他指定词源；仍然为空时保持暂停，不要编造标题和标签。",
                "next": self.next_action(),
            }
        return self._run_screening(index)

    def _run_screening(self, index: int) -> dict[str, Any]:
        """Deterministic screening step; safe to resume after an interruption."""
        index = int(index)
        row = self.row(index)
        row["status"] = "in_progress"
        row["step"] = "screening"
        row["last_error"] = None
        self._save_row(row)
        try:
            country = row["country"]
            limit = int(self.state.get("candidate_top_n", screening.DEFAULT_TOP_N))
            source_screen = screening.screen_candidate_pool(
                country,
                row["word_sources"].get("candidates", []),
                default_origin="word_source",
                product=row.get("product"),
                limit=limit,
            )
            competitor_screen = row.get("competitor_screening") or screening.screen_competitor_texts(
                country,
                [item.get("title", "") for item in row.get("competitors", {}).get("items", [])],
                product=row.get("product"),
                limit=limit,
            )
            merged = screening.merge_candidate_screenings(
                source_screen, competitor_screen, country=country
            )
            before_limit = len(merged["passed"])
            merged["passed"] = screening.rank_candidates(
                merged["passed"], row.get("product"), limit=limit
            )
            merged["decisions"] = {
                "allow": sum(1 for entry in merged["passed"] if entry.get("decision") == "allow"),
                "none": sum(1 for entry in merged["passed"] if entry.get("decision") != "allow"),
            }
            merged["counts"] = {
                **merged.get("counts", {}),
                "passed": len(merged["passed"]),
                **merged["decisions"],
            }
            merged["pool"] = {
                "limit": limit,
                "before_limit": before_limit,
                "after_limit": len(merged["passed"]),
            }
            coverage = merged.get("rule_coverage") or compliance.market_rule_coverage(country)
            merged["rule_coverage"] = coverage
            row["rule_coverage"] = coverage
            row["screening"] = {
                **merged,
                "word_source": source_screen,
                "competitor": competitor_screen,
                "model_findings": [],
                "screened_at": utc_now(),
            }
            if not merged["passed"]:
                row["status"] = "paused_no_words"
                row["step"] = "word_sources"
                row["gaps"] = [_gap(
                    "no_passed_words",
                    "所有候选词都被规则拦截或需要人工复核，没有可写标题的已通过词。",
                )]
                self._log(row, "screening", "paused", "没有已通过词")
                self._save_row(row)
                return {
                    "row": index,
                    "status": row["status"],
                    "step": row["step"],
                    "screening": self._screening_summary(row),
                    "gaps": row["gaps"],
                    "next": self.next_action(),
                }
            row["step"] = "draft"
            row["status"] = "pending"
            row["gaps"] = []
            self._log(
                row, "screening", "ok",
                f"规则可用 {merged['counts']['passed']}（安全词 {merged['decisions']['allow']} / 未命中 {merged['decisions']['none']}），人工复核 {merged['counts']['review']}，拦截 {merged['counts']['blocked']}",
            )
            self._save_row(row)
            return {
                "row": index,
                "status": row["status"],
                "step": row["step"],
                "screening": self._screening_summary(row),
                "next": self.next_action(),
            }
        except Exception as exc:  # noqa: BLE001 - persist the exact failed step
            row["status"] = "failed"
            row["step"] = "screening"
            row["last_error"] = f"词表筛选失败: {exc}"
            row["gaps"] = [_gap("screening_error", row["last_error"])]
            self._log(row, "screening", "failed", row["last_error"])
            self._save_row(row)
            raise

    # ------------------------------------------------------------------
    # Processing: draft, listing, score
    # ------------------------------------------------------------------
    @_serialized()
    def submit_draft(
        self,
        index: int,
        title: str,
        tags: Iterable[str] | str,
        *,
        model_findings: Iterable[object] | None = None,
    ) -> dict[str, Any]:
        """Screen, check, and score a foundation-model draft.

        The plugin is the only component that assigns a score.  A below-
        threshold draft is sent back for optimization at most the agreed
        number of extra tries; a prohibited word rejects the draft outright.
        """
        self._require_setup()
        index = int(index)
        row = self.row(index)
        if row["step"] not in ("draft", "scoring"):
            raise WorkflowError(
                f"第 {index} 行当前步骤是 {row['step']}，现在不能提交草稿。",
                details={"row": index, "step": row["step"]},
            )
        title_text = " ".join(str(title or "").split()).strip()
        if not title_text:
            raise WorkflowError("草稿标题不能为空。", details={"row": index})
        tags_list = parse_tags(tags)
        if not tags_list:
            raise WorkflowError("草稿至少需要 1 个标签。", details={"row": index})
        draft_screen = screening.screen_draft(row["country"], title_text, tags_list)
        findings = screening.attach_model_findings(draft_screen, model_findings)
        row["draft_screen"] = {
            "blocked": draft_screen["blocked"],
            "review": draft_screen["review"],
            "rule_findings": findings["rule_findings"],
            "model_findings": findings["model_findings"],
            "screened_at": utc_now(),
        }
        row["screening"]["model_findings"] = findings["model_findings"]
        row["draft"]["model_findings"] = findings["model_findings"]
        row["attempts"] = int(row.get("attempts", 0)) + 1

        attempt = {
            "attempt": row["attempts"],
            "at": utc_now(),
            "title": title_text,
            "tags": list(tags_list),
            "blocked": [
                {"word": entry["word"], "rule_id": entry["rule_id"], "reason": entry["reason"]}
                for entry in draft_screen["blocked"]
            ],
            "review": [
                {"word": entry["word"], "rule_id": entry["rule_id"], "reason": entry["reason"]}
                for entry in draft_screen["review"]
            ],
        }
        attempts_log = row.setdefault("draft_attempts", [])
        attempts_log.append(attempt)
        row["last_error"] = None

        # Hard block: never store a prohibited draft as an accepted title/tag.
        if draft_screen["blocked"]:
            row["draft"] = {"title": "", "tags": [], "model_findings": findings["model_findings"]}
            row["score"] = None
            row["listing"] = None
            row["flags"] = {"hard_ok": False, "review_words": False}
            row["gaps"] = [_gap(
                "prohibited_words",
                "草稿包含禁止使用的词，已拒绝；禁止词不会写入导出标题或标签。",
            )]
            self._log(row, "draft", "blocked", row["gaps"][0]["reason"])
            remaining = 1 + int(self.state["max_retries"]) - int(row["attempts"])
            if remaining > 0:
                row["status"] = "needs_retry"
                row["step"] = "draft"
                row["retries_used"] = max(0, int(row["attempts"]) - 1)
                self._save_row(row)
                return {
                    "row": index,
                    "status": row["status"],
                    "score": None,
                    "action": "optimize",
                    "reason": "prohibited_words",
                    "retries_left": remaining,
                    "blocked": row["gaps"],
                    "instruction": "草稿含禁止词，必须重写；只能使用已通过筛选的词。",
                    "next": self.next_action(),
                }
            row["status"] = "awaiting_review"
            row["step"] = "review"
            self._save_row(row)
            return {
                "row": index,
                "status": row["status"],
                "score": None,
                "action": "review_required",
                "gaps": row["gaps"],
                "next": self.next_action(),
            }

        # The rule layer cleared the draft; now check listing information and
        # score.  Listing gaps are never offset by a high score.
        row["draft"] = {
            "title": title_text,
            "tags": list(tags_list),
            "model_findings": findings["model_findings"],
            "submitted_at": utc_now(),
        }
        row["step"] = "listing"
        row["status"] = "in_progress"
        self._save_row(row)
        listing = compliance.check_listing(row["country"], row["product"])
        row["listing"] = listing
        attempt["listing_status"] = listing["status"]

        row["step"] = "scoring"
        score = self._score(row)
        attempt["score"] = score["total"]
        attempt["score_passed"] = score["passed"]
        row["score"] = score
        row["gaps"] = self._evaluate_gates(row, listing, score)
        row["flags"] = {
            "hard_ok": not row["draft_screen"]["blocked"] and listing["approved"],
            "review_words": bool(row["screening"].get("review") or row["draft_screen"].get("review")),
        }

        self._save_row(row)
        if row["status"] == "needs_retry":
            remaining = int(self.state["max_retries"]) - int(row["retries_used"])
            return {
                "row": index,
                "status": row["status"],
                "score": score,
                "action": "optimize",
                "reason": "below_threshold",
                "retries_left": max(0, remaining),
                "gaps": row["gaps"],
                "instruction": "分数低于门槛，请只用已通过筛选的词继续优化，然后重新提交。",
                "next": self.next_action(),
            }
        return {
            "row": index,
            "status": row["status"],
            "score": score,
            "listing": {
                "status": listing["status"],
                "missing": listing["missing"],
            },
            "action": "next" if row["status"] == "queued" else "review_required",
            "gaps": row["gaps"],
            "next": self.next_action(),
        }

    def _score(self, row: dict[str, Any]) -> dict[str, Any]:
        # Long-tail/tightness coverage is measured against the qualified word
        # pool from word sources.  Competitor phrases are reference material
        # and are scored in their own component.
        passed = (
            (row["screening"].get("word_source") or {}).get("passed")
            or row["screening"].get("passed", [])
        )
        competitor_words = (row.get("competitor_screening") or {}).get("passed", [])
        competitor_titles = [
            item.get("title", "")
            for item in (row.get("competitors") or {}).get("items", [])
        ]
        return rubric.score_draft(
            row["product"],
            row["draft"],
            passed,
            competitor_words,
            competitor_titles,
            threshold=int(self.state["threshold"]),
            competitor_status=(row.get("competitors") or {}).get("status"),
        )

    def _evaluate_gates(
        self,
        row: dict[str, Any],
        listing: dict[str, Any],
        score: dict[str, Any],
    ) -> list[dict[str, Any]]:
        gaps: list[dict[str, Any]] = []
        if row["draft_screen"].get("blocked"):
            gaps.append(_gap("prohibited_words", "草稿包含禁止使用的词，不能通过。"))
        if row["draft_screen"].get("review"):
            gaps.append(_gap(
                "review_words",
                "草稿包含年龄限制或必须搭配警示语的词，需人工复核，不能自动入队。",
            ))
        if (row["screening"].get("review")):
            gaps.append(_gap(
                "review_words_pool",
                "候选词池里有年龄限制或警示语词，不能自动进入可复用词集。",
                severity="review",
            ))
        if not listing.get("approved"):
            for missing in listing.get("missing", []):
                gaps.append(_gap(
                    "listing_compliance",
                    missing.get("reason", "必需的上架信息缺失或格式错误。"),
                    field=missing.get("field"),
                ))
        if not score.get("passed"):
            gaps.append(_gap(
                "low_score",
                f"程序评分 {score.get('total')} 低于门槛 {score.get('threshold')}。",
            ))
        competitor_copy = False
        if score.get("findings"):
            for finding in score["findings"]:
                if finding.get("code") == "competitor_copy":
                    competitor_copy = True
                    gaps.append(_gap(
                        "competitor_copy",
                        "标题与单个竞品标题几乎相同或整段照搬；必须重写。",
                        severity="review",
                    ))

        hard_ok = not row["draft_screen"].get("blocked") and listing.get("approved")
        review_words = bool(row["draft_screen"].get("review") or row["screening"].get("review"))
        if not hard_ok:
            row["status"] = "awaiting_review"
            row["step"] = "review"
        elif competitor_copy:
            row["status"] = "awaiting_review"
            row["step"] = "review"
        elif review_words:
            row["status"] = "awaiting_review"
            row["step"] = "review"
        elif not score.get("passed"):
            if int(row["attempts"]) < 1 + int(self.state["max_retries"]):
                row["status"] = "needs_retry"
                row["step"] = "draft"
                row["retries_used"] = max(0, int(row["attempts"]) - 1)
            else:
                row["status"] = "awaiting_review"
                row["step"] = "review"
        elif not self.state.get("auto_queue", True):
            row["status"] = "awaiting_review"
            row["step"] = "review"
            gaps.append(_gap(
                "manual_queue",
                "该行已达到门槛，但本批次关闭了自动入队，需要人工确认后导出。",
                severity="review",
            ))
        else:
            row["status"] = "queued"
            row["step"] = "done"
        return gaps

    # ------------------------------------------------------------------
    # Progress / next action
    # ------------------------------------------------------------------
    @_serialized()
    def progress(self) -> dict[str, Any]:
        rows = [self.row(index) for index in range(1, int(self.state["row_count"]) + 1)]
        counts: dict[str, int] = {}
        for row in rows:
            counts[row["status"]] = counts.get(row["status"], 0) + 1
        return {
            "batch_id": self.state["batch_id"],
            "workspace": str(self.workspace.root),
            "source_file": self.state["source_file"],
            "row_count": self.state["row_count"],
            "setup_status": self.state.get("setup_status"),
            "review_status": self.state.get("review_status"),
            "threshold": self.state["threshold"],
            "max_retries": self.state["max_retries"],
            "auto_queue": self.state["auto_queue"],
            "counts": counts,
            "export_files": [item.get("path") for item in self.state.get("exports", [])],
            "rows": [
                {
                    "index": row["index"],
                    "sku": row["sku"],
                    "country": row["country"],
                    "status": row["status"],
                    "phase": (
                        "reoptimizing" if row["status"] == "needs_retry"
                        else "blocked" if row["status"] in ("awaiting_review", "failed")
                        else row["status"]
                    ),
                    "step": row["step"],
                    "score": (row.get("score") or {}).get("total"),
                    "score_threshold": self.state["threshold"],
                    "attempts": row.get("attempts", 0),
                    "retries_used": row.get("retries_used", 0),
                    "gaps": [gap["code"] for gap in row.get("gaps", [])],
                    "rule_coverage": row.get("rule_coverage") or compliance.market_rule_coverage(row["country"]),
                    "last_error": row.get("last_error"),
                }
                for row in rows
            ],
        }

    @_serialized()
    def next_action(self) -> dict[str, Any]:
        """Return the next action the agent should take, in workflow order."""
        if self.state.get("setup_status") not in ("confirmed", "skipped"):
            return {
                "action": "confirm_setup",
                "workspace": str(self.workspace.root),
                "instruction": (
                    "先确认本批次的列映射、目标市场、分数门槛、最大重试次数和自动入队策略。"
                    "打开本地确认页，并在对话里给出真实 URL 和简短说明；沉默不等于同意。"
                ),
                "command": f"python -m shelfcheck setup-page --workspace {self.workspace.root}",
            }
        rows = [self.row(index) for index in range(1, int(self.state["row_count"]) + 1)]
        for row in rows:
            if row["status"] in ("queued", "exported", "rejected"):
                continue
            if row["status"] == "needs_retry" or row["step"] == "draft":
                return self._draft_action(row)
            if row["status"] == "paused_no_words" or row["step"] == "word_sources":
                return {
                    "action": "query_word_sources",
                    "row": row["index"],
                    "sku": row["sku"],
                    "country": row["country"],
                    "instruction": (
                        "为该行查询指定外部词源（平台搜索建议等），拿到候选长尾词后交给插件；"
                        "如果所有来源都为空，暂停该行，不要用空词表编造标题。"
                    ),
                    "command": (
                        f"python -m shelfcheck sources --workspace {self.workspace.root} "
                        f"--row {row['index']} --seeds \"<目标市场种子词>\""
                    ),
                    "alternative_command": (
                        f"python -m shelfcheck sources --workspace {self.workspace.root} "
                        f"--row {row['index']} --candidates-file <候选词.json>"
                    ),
                }
            if row["step"] in ("competitors", "competitor_screening"):
                return {
                    "action": "lookup_competitors",
                    "row": row["index"],
                    "sku": row["sku"],
                    "country": row["country"],
                    "instruction": (
                        "检索目标市场同类竞品的标题作为参考语料。只作参考，不整段照抄；"
                        "竞品词仍要经过规则筛选。单行检索失败就记录 warning 后继续，不要中断整批。"
                    ),
                    "command": (
                        f"python -m shelfcheck competitors --workspace {self.workspace.root} "
                        f"--row {row['index']} --file <竞品.json>"
                    ),
                    "failure_command": (
                        f"python -m shelfcheck competitors --workspace {self.workspace.root} "
                        f"--row {row['index']} --failed --warning \"检索失败原因\""
                    ),
                }
            if row["step"] in ("screening", "listing", "scoring"):
                return {
                    "action": "resume",
                    "row": row["index"],
                    "instruction": "该行在确定性步骤中断，可从失败步骤恢复，不要重跑整批。",
                    "command": f"python -m shelfcheck resume --workspace {self.workspace.root}",
                }
            if row["step"] == "review" or row["status"] == "awaiting_review":
                continue
        review_rows = [
            row for row in rows
            if row["status"] in REVIEW_STATUSES or row["step"] == "review"
        ]
        if review_rows and self.state.get("review_status") not in ("submitted", "skipped"):
            return {
                "action": "confirm_review",
                "rows": [row["index"] for row in review_rows],
                "instruction": (
                    "准备待确认行的候选词、草稿、分数和缺项，再打开本地确认页；"
                    "同时在对话里给出真实 URL 和简短说明。沉默不等于同意。"
                    "如果页面打不开，改用对话确认。"
                ),
                "command": f"python -m shelfcheck review-page --workspace {self.workspace.root}",
            }
        return {
            "action": "export",
            "instruction": (
                "确认已完成（或用户明确跳过）。只导出硬规则通过、上架信息完整、"
                "达到门槛或经人工确认的行；文件名必须带时间戳，旧文件保留。"
            ),
            "command": f"python -m shelfcheck export --workspace {self.workspace.root}",
        }

    def _draft_action(self, row: dict[str, Any]) -> dict[str, Any]:
        passed = row["screening"].get("passed", [])
        competitors = (row.get("competitor_screening") or {}).get("passed", [])
        product = row["product"]
        return {
            "action": "draft",
            "row": row["index"],
            "sku": row["sku"],
            "country": row["country"],
            "product": {
                "description": product.get("description"),
                "category": product.get("category"),
                "specs": product.get("specs"),
                "material": product.get("material"),
                "audience": product.get("audience"),
                "existing_title": product.get("title"),
                "existing_tags": product.get("tags"),
            },
            "passed_words": [
                {"word": entry["word"], "origin": entry.get("origin"), "long_tail": entry.get("long_tail")}
                for entry in passed
            ],
            "competitor_reference": [
                item.get("title") for item in (row.get("competitors") or {}).get("items", [])
            ],
            "competitor_words": [
                {"word": entry["word"], "origin": "competitor"}
                for entry in competitors
            ],
            "retries_used": row.get("retries_used", 0),
            "retries_left": max(0, int(self.state["max_retries"]) - int(row.get("retries_used", 0))),
            "instruction": (
                "基础模型只用 passed_words / competitor_words 里已通过筛选的词写标题和标签，"
                "可参考竞品语料但不得整段照抄，不得写入禁止词或未通过词。"
                "规格、材质、适用人群等表格已提供的信息要写进标题或标签，表格没提供的不补写。"
            ),
            "command": (
                f"python -m shelfcheck draft --workspace {self.workspace.root} --row {row['index']} "
                "--title \"<标题>\" --tags \"<标签1,标签2>\""
            ),
        }

    # ------------------------------------------------------------------
    # One-command orchestration
    # ------------------------------------------------------------------
    @_serialized()
    def run(
        self,
        *,
        max_steps: int = 20,
        auto_sources: bool = True,
        export: bool = False,
        seeds: Iterable[str] | None = None,
        timeout: float = 5.0,
        total_timeout: float = 20.0,
    ) -> dict[str, Any]:
        """Advance deterministic steps until a model/user decision is needed.

        ``run`` never writes a draft for the model and never approves a review
        row.  It can query word sources, run screening/resume, and optionally
        export once all gates are already satisfied.  Competitor lookup, draft
        writing, and human confirmation stop the loop and return ``next``.
        """
        steps: list[dict[str, Any]] = []
        limit = max(1, int(max_steps))
        for _ in range(limit):
            action = self.next_action()
            name = action.get("action")
            step = {
                "action": name,
                "row": action.get("row"),
                "rows": action.get("rows"),
            }
            steps.append(step)
            if name == "query_word_sources" and auto_sources:
                try:
                    result = self.query_word_sources(
                        int(action["row"]),
                        seeds=seeds,
                        timeout=timeout,
                        total_timeout=total_timeout,
                    )
                except Exception as exc:  # noqa: BLE001 - return a recoverable failure
                    step["error"] = str(exc)
                    break
                step["result_status"] = result.get("status")
                if result.get("status") == "paused_no_words":
                    break
                continue
            if name == "resume":
                result = self.resume()
                step["resumed"] = result.get("resumed", [])
                step["needs_agent"] = result.get("needs_agent", [])
                if not result.get("resumed"):
                    break
                continue
            if name == "export" and export:
                try:
                    step["export"] = self.export()
                except (ExportError, WorkflowError) as exc:
                    step["error"] = str(exc)
                break
            break
        return {
            "steps": steps,
            "stopped_at": steps[-1]["action"] if steps else None,
            "next": self.next_action(),
            "progress": self.progress(),
        }

    # ------------------------------------------------------------------
    # Resume
    # ------------------------------------------------------------------
    @_serialized()
    def resume(self) -> dict[str, Any]:
        """Resume unfinished rows from their persisted step, not from row one."""
        self._require_setup()
        resumed: list[dict[str, Any]] = []
        needs_agent: list[dict[str, Any]] = []
        for index in range(1, int(self.state["row_count"]) + 1):
            row = self.row(index)
            if row["status"] in ("queued", "exported", "rejected"):
                continue
            step = row["step"]
            if step == "screening" and row.get("word_sources", {}).get("candidates"):
                try:
                    result = self._run_screening(index)
                    resumed.append({"row": index, "from_step": "screening", "result": result})
                except Exception as exc:  # noqa: BLE001 - report the same failed step
                    resumed.append({"row": index, "from_step": "screening", "error": str(exc)})
                continue
            if step == "scoring" and row.get("draft", {}).get("title"):
                try:
                    row = self.row(index)
                    row["status"] = "in_progress"
                    row["step"] = "scoring"
                    self._save_row(row)
                    listing = row.get("listing") or compliance.check_listing(row["country"], row["product"])
                    row["listing"] = listing
                    score = self._score(row)
                    row["score"] = score
                    row["gaps"] = self._evaluate_gates(row, listing, score)
                    row["flags"] = {
                        "hard_ok": not row["draft_screen"].get("blocked") and listing.get("approved"),
                        "review_words": bool(row["screening"].get("review") or row["draft_screen"].get("review")),
                    }
                    self._log(row, "scoring", "resumed", "从评分步骤恢复")
                    self._save_row(row)
                    resumed.append({"row": index, "from_step": "scoring", "result": {"status": row["status"], "score": score}})
                except Exception as exc:  # noqa: BLE001
                    resumed.append({"row": index, "from_step": "scoring", "error": str(exc)})
                continue
            if step == "listing" and row.get("draft", {}).get("title"):
                try:
                    row = self.row(index)
                    listing = compliance.check_listing(row["country"], row["product"])
                    row["listing"] = listing
                    row["step"] = "scoring"
                    row["status"] = "in_progress"
                    self._save_row(row)
                    score = self._score(row)
                    row["score"] = score
                    row["gaps"] = self._evaluate_gates(row, listing, score)
                    row["flags"] = {
                        "hard_ok": not row["draft_screen"].get("blocked") and listing.get("approved"),
                        "review_words": bool(row["screening"].get("review") or row["draft_screen"].get("review")),
                    }
                    self._log(row, "listing", "resumed", "从上架检查步骤恢复并完成评分")
                    self._save_row(row)
                    resumed.append({"row": index, "from_step": "listing", "result": {"status": row["status"], "score": score}})
                except Exception as exc:  # noqa: BLE001
                    resumed.append({"row": index, "from_step": "listing", "error": str(exc)})
                continue
            needs_agent.append({
                "row": index,
                "step": step,
                "status": row["status"],
                "next": self.next_action(),
            })
        self._save()
        return {
            "resumed": resumed,
            "needs_agent": needs_agent,
            "progress": self.progress(),
        }

    # ------------------------------------------------------------------
    # Confirmation
    # ------------------------------------------------------------------
    def review_payload(self) -> dict[str, Any]:
        """Prepare all review-row content before a page is started."""
        rows = []
        for index in range(1, int(self.state["row_count"]) + 1):
            row = self.row(index)
            if row["status"] not in REVIEW_STATUSES and row["step"] != "review":
                continue
            listing = row.get("listing") or {}
            prescribed = compliance.prescribed_texts(
                row["country"], row["product"].get("product_type")
            )
            required_ids = {
                item.get("id") for item in listing.get("missing", [])
                if item.get("field") in ("ce_declaration", "ukca_declaration")
            }
            rows.append({
                "index": row["index"],
                "sku": row["sku"],
                "country": row["country"],
                "status": row["status"],
                "title": row.get("draft", {}).get("title", ""),
                "tags": row.get("draft", {}).get("tags", []),
                "score": row.get("score"),
                "gaps": row.get("gaps", []),
                "rule_coverage": row.get("rule_coverage") or compliance.market_rule_coverage(row["country"]),
                "screening": self._screening_summary(row),
                "draft_screening": {
                    "blocked": [
                        {"word": entry["word"], "reason": entry.get("reason")}
                        for entry in row.get("draft_screen", {}).get("blocked", [])
                    ],
                    "review": [
                        {"word": entry["word"], "reason": entry.get("reason")}
                        for entry in row.get("draft_screen", {}).get("review", [])
                    ],
                    "rule_findings": row.get("draft_screen", {}).get("rule_findings", []),
                },
                "listing": {
                    "status": listing.get("status", "not_checked"),
                    "missing": listing.get("missing", []),
                    "prescribed_text": [
                        item for item in listing.get("prescribed_text", [])
                        if not required_ids or item.get("id") in required_ids
                    ],
                },
                "prescribed_text": [
                    item for item in prescribed
                    if not required_ids or item.get("id") in required_ids
                ],
                "product": {
                    field: row["product"].get(field, "")
                    for field in (
                        "product_type", "lucid_packaging_registration_number",
                        "epr_syderep_number", "responsible_person", "batch_traceability",
                        "hs_code", "ce_declaration", "ukca_declaration",
                        "specs", "material", "audience", "color", "size",
                    )
                },
                "requires_review_ack": bool(
                    row.get("draft_screen", {}).get("review")
                ),
                "can_approve": bool(row.get("draft", {}).get("title"))
                and not row.get("draft_screen", {}).get("blocked"),
                "attempts": row.get("attempts", 0),
                "retries_used": row.get("retries_used", 0),
            })
        return {
            "stage": "review",
            "batch_id": self.state["batch_id"],
            "threshold": self.state["threshold"],
            "max_retries": self.state["max_retries"],
            "auto_queue": self.state["auto_queue"],
            "rows": rows,
            "instructions": (
                "以下行需要人工确认：分数未达门槛、含年龄限制/警示语词、上架信息缺失，"
                "或达到门槛但本批关闭了自动入队。可以直接编辑标题、标签和缺失信息，"
                "不需要再让模型改；也可以退回让模型重新优化。"
                "禁止词和缺失的硬性信息在提交后仍会被程序重新校验，人工确认也不能放行硬规则拦截。"
            ),
        }

    @_serialized()
    def prepare_review(self) -> dict[str, Any]:
        payload = self.review_payload()
        from .state import atomic_write_json

        self.workspace.confirmation_file("review", "result").unlink(missing_ok=True)
        atomic_write_json(
            self.workspace.confirmation_file("review", "pending"), payload
        )
        if payload["rows"]:
            self.state["review_status"] = "pending"
            self._save()
        return payload

    @_serialized()
    def apply_review_result(self, result: dict[str, Any]) -> dict[str, Any]:
        """Apply an explicit confirmation-page or conversation result."""
        if not isinstance(result, dict):
            raise WorkflowError("确认结果不是 JSON 对象。")
        items = result.get("rows")
        if not isinstance(items, list):
            raise WorkflowError("确认结果缺少 rows 列表。")
        applied: list[dict[str, Any]] = []
        reoptimized = False
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                index = int(item.get("index"))
            except (TypeError, ValueError):
                continue
            row = self.row(index)
            action = str(item.get("action") or "approve").strip().lower()
            if action not in ("approve", "reject", "reoptimize"):
                applied.append({"index": index, "ok": False, "error": f"未知 action: {action}"})
                continue
            if action == "reject":
                row["status"] = "rejected"
                row["step"] = "done"
                row["gaps"] = [_gap("human_rejected", "人工在确认页拒绝该行。", severity="review")]
                row["human_approved"] = False
                self._log(row, "review", "rejected", "人工拒绝")
                self._save_row(row)
                applied.append({"index": index, "ok": True, "action": "reject", "status": row["status"]})
                continue
            if action == "reoptimize":
                row["status"] = "pending"
                row["step"] = "draft"
                row["gaps"] = []
                row["score"] = None
                row["confirmation_error"] = None
                row["human_approved"] = False
                row["review_ack"] = False
                reoptimized = True
                self._log(row, "review", "reoptimize", "人工退回给模型重新优化")
                self._save_row(row)
                applied.append({"index": index, "ok": True, "action": "reoptimize", "status": row["status"]})
                continue
            outcome = self._apply_human_approval(row, item)
            applied.append(outcome)
        if applied:
            self.state["review_confirmed_at"] = utc_now()
            remaining = any(
                self.row(index)["status"] in REVIEW_STATUSES
                for index in range(1, int(self.state["row_count"]) + 1)
            )
            if reoptimized:
                self.state["review_status"] = "not_ready"
            elif remaining:
                self.state["review_status"] = "pending"
            else:
                self.state["review_status"] = "submitted"
        self._save()
        return {
            "applied": applied,
            "review_status": self.state.get("review_status"),
            "progress": self.progress(),
            "next": self.next_action(),
        }

    def _record_human_edit(
        self,
        row: dict[str, Any],
        field: str,
        previous: object,
        value: object,
    ) -> None:
        """Mark a field the human changed so the export can be audited."""
        before = previous if isinstance(previous, (list, dict)) else str(previous or "")
        after = value if isinstance(value, (list, dict)) else str(value or "")
        if before == after:
            return
        row.setdefault("human_edits", {})[field] = {
            "source": "human",
            "edited_at": utc_now(),
            "previous": previous,
            "value": value,
        }

    def _apply_human_approval(self, row: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
        index = row["index"]
        edited_title = item.get("title")
        edited_tags = item.get("tags")
        if edited_title is not None:
            new_title = " ".join(str(edited_title).split())
            self._record_human_edit(row, "title", row["draft"].get("title", ""), new_title)
            row["draft"]["title"] = new_title
        if edited_tags is not None:
            new_tags = parse_tags(edited_tags)
            self._record_human_edit(row, "tags", row["draft"].get("tags", []), new_tags)
            row["draft"]["tags"] = new_tags
        listing_updates = item.get("listing") or {}
        if isinstance(listing_updates, dict):
            for field in compliance.LISTING_FIELDS:
                if field in listing_updates:
                    self._record_human_edit(
                        row, field, row["product"].get(field, ""), listing_updates[field]
                    )
                    row["product"][field] = listing_updates[field]
        for field in ("specs", "material", "audience", "color", "size"):
            if field in item and item[field] is not None:
                new_value = str(item[field])
                self._record_human_edit(
                    row, field, row["product"].get(field, ""), new_value
                )
                row["product"][field] = new_value
        review_ack = bool(item.get("review_ack"))
        row["review_ack"] = review_ack

        title = row["draft"].get("title", "")
        tags = row["draft"].get("tags", [])
        if not title or not tags:
            row["status"] = "awaiting_review"
            row["step"] = "review"
            row["confirmation_error"] = "标题和标签不能为空。"
            self._save_row(row)
            return {"index": index, "ok": False, "error": row["confirmation_error"]}

        draft_screen = screening.screen_draft(row["country"], title, tags)
        row["draft_screen"] = {
            "blocked": draft_screen["blocked"],
            "review": draft_screen["review"],
            "rule_findings": draft_screen["rule_findings"],
            "model_findings": row.get("draft_screen", {}).get("model_findings", []),
            "screened_at": utc_now(),
        }
        if draft_screen["blocked"]:
            row.setdefault("rejected_confirmation_attempts", []).append({
                "at": utc_now(),
                "title": title,
                "tags": list(tags),
                "blocked": [
                    {"word": entry["word"], "rule_id": entry["rule_id"]}
                    for entry in draft_screen["blocked"]
                ],
            })
            row["draft"] = {
                "title": "",
                "tags": [],
                "model_findings": row.get("draft", {}).get("model_findings", []),
            }
            row["status"] = "awaiting_review"
            row["step"] = "review"
            row["human_approved"] = False
            row["gaps"] = [_gap(
                "prohibited_words",
                "人工编辑后的标题或标签仍含禁止词，不能放行。",
            )]
            row["confirmation_error"] = "人工编辑仍含禁止词，未通过。"
            self._log(row, "review", "blocked", row["confirmation_error"])
            self._save_row(row)
            return {
                "index": index,
                "ok": False,
                "error": row["confirmation_error"],
                "gaps": row["gaps"],
            }

        listing = compliance.check_listing(row["country"], row["product"])
        row["listing"] = listing
        score = self._score(row)
        row["score"] = score
        review_words = bool(draft_screen["review"])
        if review_words and not review_ack:
            row["status"] = "awaiting_review"
            row["step"] = "review"
            row["human_approved"] = False
            row["gaps"] = [_gap(
                "review_words",
                "该行含年龄限制或警示语词，需要人工勾选确认后才能导出。",
            )]
            row["confirmation_error"] = "含年龄限制/警示语词，尚未人工确认。"
            self._log(row, "review", "needs_ack", row["confirmation_error"])
            self._save_row(row)
            return {"index": index, "ok": False, "error": row["confirmation_error"]}

        if not listing.get("approved"):
            row["status"] = "awaiting_review"
            row["step"] = "review"
            row["human_approved"] = False
            row["gaps"] = [
                _gap(
                    "listing_compliance",
                    missing.get("reason", "必需的上架信息缺失或格式错误。"),
                    field=missing.get("field"),
                )
                for missing in listing.get("missing", [])
            ]
            row["confirmation_error"] = "上架信息仍不完整，未通过。"
            self._log(row, "review", "listing_gap", row["confirmation_error"])
            self._save_row(row)
            return {
                "index": index,
                "ok": False,
                "error": row["confirmation_error"],
                "listing": listing.get("missing", []),
            }

        row["status"] = "queued"
        row["step"] = "done"
        row["human_approved"] = True
        row["confirmation_error"] = None
        row["gaps"] = []
        row["flags"] = {"hard_ok": True, "review_words": review_words}
        self._log(
            row, "review", "approved",
            "人工确认通过" + ("（分数低于门槛）" if not score.get("passed") else ""),
        )
        self._save_row(row)
        return {
            "index": index,
            "ok": True,
            "action": "approve",
            "status": row["status"],
            "score": score.get("total"),
            "score_below_threshold": not score.get("passed"),
            "review_ack": review_ack,
        }

    @_serialized()
    def skip_review_confirmation(self, reason: str | None = None) -> dict[str, Any]:
        """Record an explicit skip; queued rows export, hard-fail rows stay out."""
        self.state["review_status"] = "skipped"
        self.state["review_skipped_at"] = utc_now()
        self.state["review_skip_reason"] = reason or "user explicitly skipped"
        self._save()
        return {
            "review_status": "skipped",
            "exportable_rows": [row["index"] for row in self._exportable_rows()],
            "note": "跳过确认只影响仍需人工确认的行；硬规则拦截的行仍然不会导出。",
        }

    def _screening_summary(self, row: dict[str, Any]) -> dict[str, Any]:
        screening_state = row.get("screening", {})
        return {
            "passed": [
                {
                    "word": entry["word"],
                    "origin": entry.get("origin"),
                    "long_tail": entry.get("long_tail"),
                    "decision": entry.get("decision"),
                    "rule_clear": entry.get("rule_clear"),
                }
                for entry in screening_state.get("passed", [])
            ],
            "review": [
                {"word": entry["word"], "origin": entry.get("origin"), "reason": entry.get("reason")}
                for entry in screening_state.get("review", [])
            ],
            "blocked": [
                {"word": entry["word"], "origin": entry.get("origin"), "reason": entry.get("reason")}
                for entry in screening_state.get("blocked", [])
            ],
            "filtered": [
                {"word": entry.get("word"), "reason": entry.get("filtered_reason")}
                for entry in screening_state.get("filtered", [])
            ],
            "counts": screening_state.get("counts", {}),
            "decisions": screening_state.get("decisions", {}),
            "pool": screening_state.get("pool", {}),
            "rule_coverage": row.get("rule_coverage") or screening_state.get("rule_coverage"),
            "rule_findings": screening_state.get("rule_findings", []),
            "model_findings": screening_state.get("model_findings", []),
        }

    # ------------------------------------------------------------------
    # Rerun and export
    # ------------------------------------------------------------------
    @_serialized()
    def rerun(self, indexes: Iterable[int], *, from_step: str = "draft") -> dict[str, Any]:
        """Reset only the requested rows; other rows keep their state."""
        if from_step not in ("competitors", "word_sources", "draft"):
            raise WorkflowError("from_step 只能是 competitors、word_sources 或 draft。")
        selected = [int(index) for index in indexes]
        if not selected:
            raise WorkflowError("请至少指定一行重跑。")
        if any(index < 1 or index > int(self.state["row_count"]) for index in selected):
            raise WorkflowError("重跑行号超出批次范围。")
        reset: list[int] = []
        for index in selected:
            row = self.row(index)
            row["status"] = "pending"
            row["step"] = from_step
            row["last_error"] = None
            row["confirmation_error"] = None
            row["human_approved"] = False
            row["review_ack"] = False
            row["retries_used"] = 0
            row["attempts"] = 0
            row["score"] = None
            row["listing"] = None
            row["draft"] = {"title": "", "tags": [], "model_findings": []}
            row["draft_screen"] = {"blocked": [], "review": [], "rule_findings": []}
            row["gaps"] = []
            row["flags"] = {"hard_ok": False, "review_words": False}
            row["run_generation"] = int(row.get("run_generation", 1)) + 1
            if from_step == "competitors":
                row["competitors"] = {"status": "pending", "items": [], "warning": None}
                row.pop("competitor_screening", None)
            if from_step in ("competitors", "word_sources"):
                row["word_sources"] = {"status": "pending", "candidates": [], "sources": []}
                row["screening"] = {
                    "passed": [], "review": [], "blocked": [],
                    "rule_findings": [], "model_findings": [],
                    "counts": {"passed": 0, "review": 0, "blocked": 0},
                }
            self._log(row, "rerun", "reset", f"从 {from_step} 重跑")
            self._save_row(row)
            reset.append(index)
        if selected:
            self.state["review_status"] = "not_ready"
        self._save()
        return {
            "rerun": reset,
            "from_step": from_step,
            "progress": self.progress(),
            "next": self.next_action(),
        }

    def _exportable_rows(self) -> list[dict[str, Any]]:
        rows = []
        for index in range(1, int(self.state["row_count"]) + 1):
            row = self.row(index)
            if row["status"] not in EXPORT_STATUSES:
                continue
            if row.get("draft_screen", {}).get("blocked"):
                continue
            listing = row.get("listing") or {}
            if not listing.get("approved"):
                continue
            if not row.get("draft", {}).get("title"):
                continue
            review_words = bool(row.get("draft_screen", {}).get("review"))
            if review_words and not row.get("review_ack") and not row.get("human_approved"):
                continue
            rows.append(row)
        return rows

    @_serialized()
    def export(self, *, export_format: str | None = None) -> dict[str, Any]:
        """Write a new timestamped export; old exports are never overwritten."""
        review_status = self.state.get("review_status")
        outstanding = [
            self.row(index) for index in range(1, int(self.state["row_count"]) + 1)
            if self.row(index)["status"] in REVIEW_STATUSES
        ]
        if outstanding and review_status != "skipped":
            raise WorkflowError(
                "还有需要人工确认的行，不能先导出。请先提交确认页结果，或按用户明确指示跳过确认；"
                "跳过确认也不会放行硬规则失败的行。",
                details={
                    "rows": [row["index"] for row in outstanding],
                    "command": f"python -m shelfcheck review-page --workspace {self.workspace.root}",
                },
            )
        rows = self._exportable_rows()
        if not rows:
            raise ExportError(
                "没有可导出的行。硬规则失败、上架信息缺失或未确认的行不会进入导出文件。",
                details={
                    "statuses": {
                        row["index"]: row["status"]
                        for row in (self.row(index) for index in range(1, int(self.state["row_count"]) + 1))
                    }
                },
            )
        chosen_format = (export_format or self.state.get("export_format") or "xlsx").lower()
        if chosen_format not in ("xlsx", "csv"):
            raise ExportError("导出格式只支持 xlsx 或 csv。")
        source_stem = Path(self.state["source_file"]).stem
        timestamp = timestamp_slug()
        filename = f"shelfcheck_{source_stem}_{timestamp}.{chosen_format}"
        target = self.workspace.exports_dir / filename
        counter = 2
        while target.exists():
            target = self.workspace.exports_dir / (
                f"shelfcheck_{source_stem}_{timestamp}-{counter}.{chosen_format}"
            )
            counter += 1
        payload_rows = [self._export_row(row) for row in rows]
        headers = list(EXPORT_COLUMNS)
        for row in rows:
            for header in (row["product"].get("extras") or {}):
                if header and header not in headers:
                    headers.append(header)
        write_rows(target, headers, payload_rows)
        exported_at = utc_now()
        for row in rows:
            row["status"] = "exported"
            row["exported_at"] = exported_at
            row["export_file"] = str(target)
            row.setdefault("export_history", []).append(str(target))
            self._save_row(row)
        self.state.setdefault("exports", []).append({
            "path": str(target),
            "format": chosen_format,
            "rows": [row["index"] for row in rows],
            "exported_at": exported_at,
        })
        self._save()
        return {
            "path": str(target),
            "format": chosen_format,
            "row_count": len(rows),
            "rows": [row["index"] for row in rows],
            "old_exports_kept": [
                item["path"] for item in self.state.get("exports", [])[:-1]
            ],
            "note": "文件名包含时间戳，旧导出文件保留，未覆盖。",
        }

    def _export_row(self, row: dict[str, Any]) -> dict[str, Any]:
        product = row["product"]
        payload = {
            "sku": row["sku"],
            "description": product.get("description", ""),
            "country": row["country"],
            "title": row.get("draft", {}).get("title", ""),
            "tags": ", ".join(row.get("draft", {}).get("tags", [])),
            "category": product.get("category", ""),
            "product_type": product.get("product_type", ""),
            "lucid_packaging_registration_number": product.get("lucid_packaging_registration_number", ""),
            "epr_syderep_number": product.get("epr_syderep_number", ""),
            "responsible_person": product.get("responsible_person", ""),
            "batch_traceability": product.get("batch_traceability", ""),
            "hs_code": product.get("hs_code", ""),
            "ce_declaration": product.get("ce_declaration", ""),
            "ukca_declaration": product.get("ukca_declaration", ""),
            "specs": product.get("specs", ""),
            "material": product.get("material", ""),
            "audience": product.get("audience", ""),
            "color": product.get("color", ""),
            "size": product.get("size", ""),
            "score": (row.get("score") or {}).get("total"),
            "score_threshold": self.state["threshold"],
            "status": "human_approved" if row.get("human_approved") else "auto_queued",
            "hard_compliance": "passed",
            "rule_findings": json.dumps({
                "candidate": row.get("screening", {}).get("rule_findings", []),
                "draft": row.get("draft_screen", {}).get("rule_findings", []),
            }, ensure_ascii=False),
            "gaps": json.dumps(row.get("gaps", []), ensure_ascii=False),
            "rule_coverage": json.dumps(
                row.get("rule_coverage") or compliance.market_rule_coverage(row["country"]),
                ensure_ascii=False,
            ),
            "screened_words": json.dumps({
                "counts": row.get("screening", {}).get("counts", {}),
                "decisions": row.get("screening", {}).get("decisions", {}),
                "rule_clear_only": bool(
                    (row.get("rule_coverage") or {}).get("status") == "no_market_rules"
                ),
            }, ensure_ascii=False),
            "human_edited_fields": json.dumps(
                row.get("human_edits", {}), ensure_ascii=False
            ),
        }
        for header, value in (row["product"].get("extras") or {}).items():
            payload.setdefault(header, value)
        return payload
