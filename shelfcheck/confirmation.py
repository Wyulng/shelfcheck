"""Local confirmation page for the Shelfcheck plugin.

The page is served from a standard-library HTTP server bound to ``127.0.0.1``
only.  The default port is 5050; if it is occupied the next free port is used.
Content is rendered and written to disk before the server starts.  The server
only persists the raw submitted result; the workflow validates it afterwards,
so the page cannot bypass hard rules.  Submissions require a one-time token
from the prepared page, an exact loopback ``Origin``, and a JSON content type;
a cross-site simple request cannot write the result file.
"""

from __future__ import annotations

import html
import json
import logging
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from .errors import ConfirmationError
from .state import Workspace, atomic_write_json, read_json, utc_now

logger = logging.getLogger(__name__)

HOST = "127.0.0.1"
DEFAULT_PORT = 5050
PORT_SPAN = 50
MAX_BODY_BYTES = 1_000_000
TOKEN_FIELD = "page_token"
TOKEN_HEADERS = ("X-Shelfcheck-Token", "X-CSRF-Token", "X-Confirmation-Token")
TOKEN_QUERY = "token"


def _new_token() -> str:
    return secrets.token_urlsafe(32)


def _token_matches(candidate: object, expected: str) -> bool:
    if not isinstance(candidate, str) or not expected:
        return False
    return secrets.compare_digest(candidate, expected)


def _is_json_content_type(value: str | None) -> bool:
    """Only accept ``application/json``; simple cross-site form posts use text/plain."""
    if not value:
        return False
    media_type = value.split(";", 1)[0].strip().lower()
    return media_type == "application/json"


LISTING_LABELS = {
    "product_type": "产品类型",
    "lucid_packaging_registration_number": "德国 LUCID 包装注册号",
    "epr_syderep_number": "法国 EPR / SYDEREP 号",
    "responsible_person": "责任人",
    "batch_traceability": "批次 / 追溯信息",
    "hs_code": "海关 HS 编码",
    "ce_declaration": "CE 符合性声明（必须原文）",
    "ukca_declaration": "UKCA 符合性声明（必须原文）",
}


def result_path(workspace: Workspace | str | Path, stage: str) -> Path:
    workspace = workspace if isinstance(workspace, Workspace) else Workspace(workspace)
    return workspace.confirmation_file(stage, "result")


def pending_path(workspace: Workspace | str | Path, stage: str) -> Path:
    workspace = workspace if isinstance(workspace, Workspace) else Workspace(workspace)
    return workspace.confirmation_file(stage, "pending")


def html_path(workspace: Workspace | str | Path, stage: str) -> Path:
    workspace = workspace if isinstance(workspace, Workspace) else Workspace(workspace)
    return workspace.confirmation_file(stage, "html", "html")


def _e(value: object) -> str:
    return html.escape(str(value if value is not None else ""))


def _render_setup(payload: dict[str, Any]) -> str:
    token_json = json.dumps(str(payload.get(TOKEN_FIELD) or ""))
    mapping_rows = "".join(
        f"<tr><td>{_e(canonical)}</td><td>{_e(source)}</td></tr>"
        for canonical, source in (payload.get("mapping") or {}).items()
    )
    preview_rows = "".join(
        f"<tr><td>{_e(row.get('index'))}</td><td>{_e(row.get('sku'))}</td>"
        f"<td>{_e(row.get('country'))}</td><td>{_e(row.get('description'))}</td></tr>"
        for row in (payload.get("rows") or [])[:8]
    )
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Shelfcheck · 确认本批次运行方式</title>
<style>
:root {{ color-scheme: light; }}
* {{ box-sizing: border-box; }}
body {{ margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Noto Sans SC", sans-serif;
       background: #f4f6f8; color: #17212b; }}
main {{ max-width: 980px; margin: 0 auto; padding: 28px 20px 60px; }}
h1 {{ font-size: 24px; margin: 0 0 6px; }}
.sub {{ color: #5a6b7b; margin: 0 0 22px; line-height: 1.6; }}
.card {{ background: #fff; border: 1px solid #dbe2e8; border-radius: 10px; padding: 18px 20px; margin-bottom: 16px; }}
h2 {{ font-size: 17px; margin: 0 0 12px; }}
table {{ border-collapse: collapse; width: 100%; font-size: 13px; }}
th, td {{ border-bottom: 1px solid #edf0f3; text-align: left; padding: 7px 8px; vertical-align: top; }}
th {{ color: #536474; font-weight: 600; }}
.grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 14px; }}
label {{ display: block; font-size: 13px; color: #405264; margin-bottom: 5px; }}
input[type=number] {{ width: 100%; padding: 8px 10px; border: 1px solid #c8d2db; border-radius: 7px; font-size: 14px; }}
.check {{ display: flex; gap: 8px; align-items: flex-start; font-size: 13px; color: #405264; }}
.actions {{ display: flex; flex-wrap: wrap; gap: 10px; margin-top: 20px; }}
button {{ border: 1px solid transparent; border-radius: 8px; padding: 10px 16px; font-size: 14px; cursor: pointer; }}
.primary {{ background: #166534; color: #fff; }}
.secondary {{ background: #fff; border-color: #b9c5d0; color: #25384a; }}
.danger {{ background: #fff; border-color: #d6a2a2; color: #8a2c2c; }}
.note {{ background: #f8fafc; border-left: 3px solid #8aa4b8; padding: 10px 12px; font-size: 13px; color: #405264; line-height: 1.6; }}
.status {{ margin-top: 14px; font-size: 14px; min-height: 20px; }}
.ok {{ color: #166534; }} .err {{ color: #a02121; }}
</style>
</head>
<body>
<main>
<h1>Shelfcheck 批次确认</h1>
<p class="sub">批次 {_e(payload.get('batch_id'))} · 源文件 {_e(payload.get('source_file'))}<br>
先确认这些设置，插件才会开始逐行处理。沉默不等于同意；没有提交结果前不会继续。</p>

<div class="card">
<h2>本批次设置</h2>
<div class="grid">
  <div><label>分数门槛（0–100）</label><input id="threshold" type="number" min="0" max="100" required value="{_e(payload.get('threshold'))}"></div>
  <div><label>最多额外重试次数（0–10）</label><input id="max_retries" type="number" min="0" max="10" required value="{_e(payload.get('max_retries'))}"></div>
  <div><label>达到门槛是否自动进入待导出队列</label>
    <label class="check"><input id="auto_queue" type="checkbox" {'checked' if payload.get('auto_queue') else ''}> 达标自动入队，不逐行点击</label>
  </div>
  <div><label>导出格式</label><input id="export_format" type="text" value="{_e(payload.get('export_format'))}" readonly></div>
</div>
<p class="note">未填写时使用默认值：分数门槛 70、最多再试 2 次、达标自动入队。目标市场与列映射如下；如果要改列映射，请重新运行 init。</p>
</div>

<div class="card">
<h2>列映射</h2>
<table><thead><tr><th>插件字段</th><th>表格列</th></tr></thead><tbody>{mapping_rows}</tbody></table>
</div>

<div class="card">
<h2>目标市场与商品行</h2>
<p class="sub">共 {_e(payload.get('row_count'))} 行；市场：{_e('、'.join(payload.get('countries') or []))}。</p>
<table><thead><tr><th>#</th><th>SKU</th><th>国家</th><th>商品描述（截断）</th></tr></thead><tbody>{preview_rows}</tbody></table>
</div>

<div class="card">
<h2>提交</h2>
<p class="note">{_e(payload.get('instructions'))}</p>
<div class="actions">
  <button class="primary" data-action="confirm">确认设置，开始处理</button>
  <button class="secondary" data-action="skip">明确跳过确认，使用默认值</button>
</div>
<div id="status" class="status"></div>
</div>
</main>
<script>
const TOKEN = {token_json};
const statusEl = document.getElementById('status');
async function submit(action) {{
  const payload = {{
    token: TOKEN,
    action: action,
    threshold: Number(document.getElementById('threshold').value),
    max_retries: Number(document.getElementById('max_retries').value),
    auto_queue: document.getElementById('auto_queue').checked,
    export_format: document.getElementById('export_format').value
  }};
  if (action === 'skip' && !confirm('跳过设置确认会使用默认值，且仅对本次批次生效。确定跳过？')) return;
  statusEl.className = 'status';
  statusEl.textContent = '正在提交…';
  try {{
    const response = await fetch('/api/submit', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json', 'X-Shelfcheck-Token': TOKEN}},
      body: JSON.stringify(payload)
    }});
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || ('HTTP ' + response.status));
    statusEl.className = 'status ok';
    statusEl.textContent = '已保存。可以关闭本页，回到对话继续。';
  }} catch (error) {{
    statusEl.className = 'status err';
    statusEl.textContent = '提交失败：' + error.message;
  }}
}}
document.querySelectorAll('button[data-action]').forEach(button => {{
  button.addEventListener('click', () => submit(button.dataset.action));
}});
</script>
</body>
</html>"""


def _render_review(payload: dict[str, Any]) -> str:
    token_json = json.dumps(str(payload.get(TOKEN_FIELD) or ""))
    cards: list[str] = []
    for row in payload.get("rows") or []:
        index = row.get("index")
        score = row.get("score") or {}
        gaps = "".join(
            f"<li>{_e(gap.get('reason'))}</li>" for gap in row.get("gaps") or []
        ) or "<li>无</li>"
        counts = (row.get("screening") or {}).get("counts") or {}
        decisions = (row.get("screening") or {}).get("decisions") or {}
        passed_entries = (row.get("screening") or {}).get("passed") or []
        allow_count = int(decisions.get("allow", sum(
            1 for item in passed_entries if item.get("decision") == "allow"
        )))
        none_count = int(decisions.get("none", sum(
            1 for item in passed_entries if item.get("decision") != "allow"
        )))
        coverage = row.get("rule_coverage") or {}
        no_market_rules = coverage.get("status") == "no_market_rules"
        if no_market_rules:
            rule_meta = (
                f"规则未命中词 {none_count} · 安全词库命中词 {allow_count} · "
                f"人工复核词 {counts.get('review', 0)} · 拦截词 {counts.get('blocked', 0)}"
            )
            rule_warning = (
                "<p class=\"warn\">该市场无规则，仅为规则未命中；"
                "不要把“规则未命中”当成已经通过规则审查。</p>"
            )
        else:
            rule_meta = (
                f"安全词库通过词 {allow_count} · 规则未命中词 {none_count} · "
                f"人工复核词 {counts.get('review', 0)} · 拦截词 {counts.get('blocked', 0)}"
            )
            rule_warning = ""
        draft_screening = row.get("draft_screening") or {}
        all_blocked = (
            ((row.get("screening") or {}).get("blocked") or [])
            + (draft_screening.get("blocked") or [])
        )
        all_review = (
            ((row.get("screening") or {}).get("review") or [])
            + (draft_screening.get("review") or [])
        )
        blocked_words = "、".join(_e(item.get("word")) for item in all_blocked) or "无"
        review_words = "、".join(_e(item.get("word")) for item in all_review) or "无"
        product = row.get("product") or {}
        listing_fields: list[str] = []
        for field, label in LISTING_LABELS.items():
            if field == "product_type":
                options = "".join(
                    f"<option value='{_e(value)}' {'selected' if str(product.get(field) or '') == value else ''}>{_e(value)}</option>"
                    for value in ("other", "toy", "electronics", "ppe")
                )
                listed = str(product.get(field) or "")
                if listed and listed not in ("other", "toy", "electronics", "ppe"):
                    options += f"<option value='{_e(listed)}' selected>{_e(listed)}</option>"
                listing_fields.append(
                    f"<div class='field'><label>{_e(label)}</label>"
                    f"<select data-field='{_e(field)}'>{options}</select></div>"
                )
                continue
            if field in ("ce_declaration", "ukca_declaration"):
                prescribed = next(
                    (
                        item for item in (row.get("prescribed_text") or [])
                        if item.get("field") == field
                    ),
                    None,
                )
                fixed = (prescribed or {}).get("text", "")
                # 规定原文直接作为输入框默认值，不再要求人工点击填入
                initial = fixed if fixed else str(product.get(field) or "")
                reset = (
                    f"<button type='button' class='fill secondary' data-target='f_{index}_{field}' "
                    f"data-text='{_e(fixed)}'>恢复规定原文</button>"
                    if fixed else ""
                )
                listing_fields.append(
                    f"<div class='field full has-prescribed'><label>{_e(label)}"
                    f"<span class='req-badge'>已自动填入 · 必须原样</span></label>"
                    f"<textarea id='f_{index}_{field}' data-field='{_e(field)}' rows='6'>{_e(initial)}</textarea>"
                    f"{reset}"
                    + (f"<details><summary>规定的固定原文（已自动填入，请勿改写）</summary><pre class='prescribed'>{_e(fixed)}</pre></details>" if fixed else "")
                    + "</div>"
                )
                continue
            listing_fields.append(
                f"<div class='field'><label>{_e(label)}</label>"
                f"<input data-field='{_e(field)}' type='text' value='{_e(product.get(field) or '')}'></div>"
            )
        approve_disabled = "" if row.get("can_approve") else " disabled"
        action_options = [
            "<option value='pending'>请选择处理方式</option>",
            f"<option value='approve'{approve_disabled}>批准并加入待导出</option>",
            "<option value='reoptimize'>退回模型重新优化</option>",
            "<option value='reject'>拒绝该行</option>",
        ]
        cards.append(f"""
<div class="card row-card" data-index="{_e(index)}">
  <div class="row-head">
    <div><strong>#{_e(index)} · {_e(row.get('sku'))} · {_e(row.get('country'))}</strong>
      <span class="badge">{_e(row.get('status'))}</span></div>
    <div class="score">
      <span class="score-label">程序评分</span>
      <strong class="score-value">{_e(score.get('total', '—'))}</strong>
      <span class="score-total">/ 100</span>
      <span class="score-threshold">门槛 {_e(payload.get('threshold'))}</span>
    </div>
  </div>
  <div class="row-meta">{rule_meta}</div>
  {rule_warning}
  <p class="blocked">拦截词：{blocked_words}<br>年龄限制/警示语词：{review_words}</p>
  <details><summary>缺项与分数明细</summary><ul>{gaps}</ul>
    <pre class="json">{_e(json.dumps(score, ensure_ascii=False, indent=2))}</pre></details>
  <div class="field full"><label>标题（可以直接编辑，不需要再让模型改）</label>
    <textarea class="title" rows="3">{_e(row.get('title'))}</textarea></div>
  <div class="field full"><label>标签（逗号分隔）</label>
    <textarea class="tags" rows="2">{_e(', '.join(row.get('tags') or []))}</textarea></div>
  <div class="grid">{''.join(listing_fields)}</div>
  <label class="check big-check {'is-disabled' if not row.get('requires_review_ack') else ''}">
    <input type="checkbox" class="review-ack" {'disabled' if not row.get('requires_review_ack') else ''}>
    <span class="txt">我确认已人工核对本行的年龄限制或警示语要求（勾选后本行才可导出；不会把词加入自动可复用词库）</span>
  </label>
  <div class="field"><label>本行处理方式</label><select class="action">{''.join(action_options)}</select></div>
  <p class="hint">{'该行没有可批准的草稿；请先补词或拒绝。' if not row.get('can_approve') else '批准后仍会由程序重新校验硬规则和上架信息；人工确认不能放行禁止词。'}</p>
</div>""")
    if not cards:
        cards.append("<div class='card'><p>没有需要人工确认的行。</p></div>")
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Shelfcheck · 人工确认</title>
<style>
:root {{ color-scheme: light; }}
* {{ box-sizing: border-box; }}
body {{ margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Noto Sans SC", sans-serif;
       background: #f4f6f8; color: #17212b; }}
main {{ max-width: 1080px; margin: 0 auto; padding: 28px 20px 70px; }}
h1 {{ font-size: 24px; margin: 0 0 6px; }}
.sub {{ color: #5a6b7b; margin: 0 0 20px; line-height: 1.6; }}
.card {{ background: #fff; border: 1px solid #dbe2e8; border-radius: 10px; padding: 18px 20px; margin-bottom: 16px; }}
.row-head {{ display: flex; flex-wrap: wrap; justify-content: space-between; gap: 10px; align-items: baseline; }}
.badge {{ display: inline-block; margin-left: 8px; padding: 2px 8px; border-radius: 999px; background: #eef3f7; color: #40576b; font-size: 12px; font-weight: 500; }}
.score {{ font-size: 14px; color: #405264; }}
.row-meta {{ color: #5a6b7b; font-size: 13px; margin-top: 6px; }}
.blocked {{ color: #7c4a1e; font-size: 13px; line-height: 1.6; }}
.warn {{ color: #8a2c2c; background: #fff4f2; border-left: 3px solid #c05050; padding: 8px 10px; font-size: 13px; line-height: 1.6; }}
.grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 12px; margin-top: 12px; }}
.field {{ margin-top: 10px; }}
.field.full {{ grid-column: 1 / -1; }}
label {{ display: block; font-size: 13px; color: #405264; margin-bottom: 5px; }}
input[type=text], textarea, select {{ width: 100%; padding: 8px 10px; border: 1px solid #c8d2db; border-radius: 7px; font-size: 14px; font-family: inherit; }}
textarea {{ resize: vertical; }}
.check {{ display: flex; gap: 8px; align-items: flex-start; font-size: 13px; color: #405264; margin-top: 14px; line-height: 1.5; }}
details {{ margin-top: 10px; font-size: 13px; }}
pre {{ white-space: pre-wrap; word-break: break-word; background: #f8fafc; border: 1px solid #e3e9ee; padding: 10px; border-radius: 7px; font-size: 12px; max-height: 260px; overflow: auto; }}
.hint {{ font-size: 12px; color: #667788; margin: 8px 0 0; }}
.actions {{ position: sticky; bottom: 0; background: #f4f6f8; padding: 14px 0; display: flex; gap: 10px; flex-wrap: wrap; }}
button {{ border: 1px solid transparent; border-radius: 8px; padding: 10px 16px; font-size: 14px; cursor: pointer; }}
.primary {{ background: #166534; color: #fff; }}
.secondary {{ background: #fff; border-color: #b9c5d0; color: #25384a; padding: 6px 10px; margin-top: 6px; }}
.status {{ margin-top: 12px; font-size: 14px; min-height: 20px; }}
.ok {{ color: #166534; }} .err {{ color: #a02121; }}
.batch-tools {{ display:flex; align-items:center; gap:10px; flex-wrap:wrap; background:var(--card, #fff); border:1px solid #dbe2e8; border-radius:10px; padding:12px 16px; margin-bottom:16px; }}
.batch-tools button {{ font-size:13px; }}
.score {{ font-size:13px; color:#405264; display:flex; align-items:baseline; gap:8px; }}
.score-label {{ color:#5a6b7b; }}
.score-value {{ font-size:46px; line-height:1; font-weight:500; color:#166534; }}
.score-total {{ font-size:14px; color:#8797a5; }}
.score-threshold {{ font-size:12px; color:#536474; background:#eef3f7; padding:2px 8px; border-radius:999px; }}
.big-check {{ display:flex; align-items:flex-start; gap:10px; padding:10px 12px; border:1px solid #c8d2db; border-radius:8px; cursor:pointer; }}
.big-check input {{ width:22px; height:22px; margin:0; accent-color:#166534; flex:none; }}
.big-check .txt {{ font-size:13px; line-height:1.5; }}
.big-check.is-disabled {{ opacity:.5; cursor:not-allowed; }}
.has-prescribed textarea {{ border-color:#8aa4b8; background:#f8fbff; }}
.req-badge {{ display:inline-block; margin-left:8px; font-size:11px; color:#8a5a00; background:#fff4d6; padding:1px 7px; border-radius:999px; }}
.row-card {{ border-left:4px solid #8aa4b8; }}
</style>
</head>
<body>
<main>
<h1>Shelfcheck 人工确认</h1>
<p class="sub">批次 {_e(payload.get('batch_id'))} · 门槛 {_e(payload.get('threshold'))} · 最多再试 {_e(payload.get('max_retries'))} 次。<br>
{_e(payload.get('instructions'))}</p>
<form id="review-form">
<div class="batch-tools">
  <strong>批量操作</strong>
  <button type="button" id="ack-all" class="secondary">勾选全部需确认行</button>
  <button type="button" id="ack-none" class="secondary">取消全部勾选</button>
  <button type="button" id="approve-all" class="secondary">全部设为批准</button>
  <span class="hint">批量操作只改选项，不会替你提交；仍需点击底部“提交确认结果”</span>
</div>
{''.join(cards)}
<div class="actions">
  <button class="primary" type="submit">提交确认结果</button>
  <span id="status" class="status"></span>
</div>
</form>
</main>
<script>
const TOKEN = {token_json};
document.getElementById('ack-all')?.addEventListener('click', () => {{
  document.querySelectorAll('.review-ack:not(:disabled)').forEach(el => {{ el.checked = true; }});
}});
document.getElementById('ack-none')?.addEventListener('click', () => {{
  document.querySelectorAll('.review-ack:not(:disabled)').forEach(el => {{ el.checked = false; }});
}});
document.getElementById('approve-all')?.addEventListener('click', () => {{
  document.querySelectorAll('.row-card .action').forEach(sel => {{
    const ok = Array.from(sel.options).some(o => o.value === 'approve' && !o.disabled);
    if (ok) sel.value = 'approve';
  }});
}});
document.querySelectorAll('.fill').forEach(button => {{
  button.addEventListener('click', () => {{
    const target = document.getElementById(button.dataset.target);
    if (target) target.value = button.dataset.text || '';
  }});
}});
document.getElementById('review-form').addEventListener('submit', async event => {{
  event.preventDefault();
  const rows = [];
  for (const card of document.querySelectorAll('.row-card')) {{
    const action = card.querySelector('.action').value;
    if (action === 'pending') continue;
    const listing = {{}};
    card.querySelectorAll('[data-field]').forEach(input => {{ listing[input.dataset.field] = input.value; }});
    rows.push({{
      index: Number(card.dataset.index),
      action: action,
      title: card.querySelector('.title').value,
      tags: card.querySelector('.tags').value,
      review_ack: card.querySelector('.review-ack').checked,
      listing: listing
    }});
  }}
  if (!rows.length) {{
    alert('还没有选择任何行的处理方式。');
    return;
  }}
  const below = rows.filter(row => row.action === 'approve');
  if (below.length && !confirm('将提交 ' + below.length + ' 行的批准结果。硬规则和上架信息仍会由程序重新校验。继续？')) return;
  const statusEl = document.getElementById('status');
  statusEl.className = 'status';
  statusEl.textContent = '正在提交…';
  try {{
    const response = await fetch('/api/submit', {{
      method: 'POST',
      headers: {{'Content-Type': 'application/json', 'X-Shelfcheck-Token': TOKEN}},
      body: JSON.stringify({{token: TOKEN, rows: rows}})
    }});
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || ('HTTP ' + response.status));
    statusEl.className = 'status ok';
    statusEl.textContent = '已保存。可以关闭本页，回到对话继续导出。';
  }} catch (error) {{
    statusEl.className = 'status err';
    statusEl.textContent = '提交失败：' + error.message;
  }}
}});
</script>
</body>
</html>"""


def render_page(stage: str, payload: dict[str, Any]) -> str:
    """Render a self-contained page; no external assets or network calls."""
    if stage == "setup":
        return _render_setup(payload)
    if stage == "review":
        return _render_review(payload)
    raise ConfirmationError(f"未知确认页阶段: {stage}")


def prepare_page(
    workspace: Workspace | str | Path,
    stage: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Write pending JSON and rendered HTML before any server is started."""
    workspace = workspace if isinstance(workspace, Workspace) else Workspace(workspace)
    workspace.ensure()
    pending = pending_path(workspace, stage)
    page = html_path(workspace, stage)
    token = _new_token()
    secured_payload = dict(payload)
    secured_payload[TOKEN_FIELD] = token
    atomic_write_json(pending, secured_payload)
    page.write_text(render_page(stage, secured_payload), encoding="utf-8")
    return {
        "stage": stage,
        "pending": str(pending),
        "html": str(page),
        "result": str(result_path(workspace, stage)),
        "url_path": f"/?{TOKEN_QUERY}={quote(token)}",
    }


class ConfirmationServer:
    """In-process local HTTP server used by tests and the detached CLI server."""

    def __init__(
        self,
        workspace: Workspace | str | Path,
        stage: str,
        *,
        port: int = DEFAULT_PORT,
        host: str = HOST,
        open_browser: bool = False,
    ) -> None:
        self.workspace = workspace if isinstance(workspace, Workspace) else Workspace(workspace)
        self.stage = stage
        self.host = host
        self.requested_port = int(port)
        self.open_browser = open_browser
        self.httpd: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.actual_port: int | None = None
        self.token: str = ""
        self._result_written = threading.Event()
        self._shutdown_started = False
        self._submit_lock = threading.Lock()
        self._submit_consumed = False

    @property
    def url(self) -> str:
        """Base URL; API clients append endpoint paths to this value."""
        if self.actual_port is None:
            raise ConfirmationError("确认页还没有启动。")
        return f"http://{self.host}:{self.actual_port}/"

    @property
    def page_url(self) -> str:
        """Human-facing URL.  It carries the one-time submission token."""
        if not self.token:
            raise ConfirmationError("确认页还没有一次性 token。")
        return f"{self.url}?{TOKEN_QUERY}={quote(self.token)}"

    @property
    def expected_origin(self) -> str:
        if self.actual_port is None:
            raise ConfirmationError("确认页还没有启动。")
        return f"http://{self.host}:{self.actual_port}"

    def start(self) -> "ConfirmationServer":
        """Bind the first free port and serve in a daemon thread."""
        if self.httpd is not None:
            return self
        html_file = html_path(self.workspace, self.stage)
        if not html_file.is_file():
            raise ConfirmationError(
                "确认页内容还没有准备；必须先 prepare_page，再启动服务。",
                details={"html": str(html_file)},
            )
        pending = read_json(pending_path(self.workspace, self.stage))
        token = pending.get(TOKEN_FIELD) if isinstance(pending, dict) else None
        if not isinstance(token, str) or not token:
            raise ConfirmationError(
                "确认页缺少一次性提交 token；请重新准备确认页。",
                details={"stage": self.stage},
            )
        self.token = token
        last_error: Exception | None = None
        for offset in range(PORT_SPAN):
            port = self.requested_port + offset
            if port > 65535:
                break
            try:
                server = ThreadingHTTPServer(
                    (self.host, port), self._handler_factory()
                )
            except OSError as exc:
                last_error = exc
                continue
            server.daemon_threads = True
            server.allow_reuse_address = False
            self.httpd = server
            self.actual_port = int(server.server_address[1])
            self.thread = threading.Thread(
                target=server.serve_forever, name=f"shelfcheck-confirm-{self.stage}", daemon=True
            )
            self.thread.start()
            if self.open_browser:
                try:
                    webbrowser.open(self.page_url)
                except Exception:  # noqa: BLE001 - the URL is still returned
                    logger.warning("无法自动打开浏览器: %s", self.page_url)
            return self
        raise ConfirmationError(
            f"无法在 {self.host}:{self.requested_port} 起的 {PORT_SPAN} 个端口内启动本地确认页。",
            details={"host": self.host, "last_error": str(last_error)},
        )

    def _handler_factory(self):
        server_self = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "ShelfcheckConfirm/1.0"

            def log_message(self, fmt: str, *args: object) -> None:
                logger.debug("[confirm] " + fmt, *args)

            def _send(self, status: int, body: bytes, content_type: str) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header(
                    "Content-Security-Policy",
                    "default-src 'none'; style-src 'unsafe-inline'; "
                    "script-src 'unsafe-inline'; connect-src 'self'; "
                    "form-action 'self'; frame-ancestors 'none'",
                )
                self.end_headers()
                self.wfile.write(body)

            def _json(self, status: int, payload: dict[str, Any]) -> None:
                self._send(
                    status,
                    json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    "application/json; charset=utf-8",
                )

            def do_GET(self) -> None:  # noqa: N802 - stdlib protocol
                path = urlsplit(self.path).path
                if path in ("/", "/index.html"):
                    try:
                        body = html_path(server_self.workspace, server_self.stage).read_bytes()
                    except OSError:
                        self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "page missing"})
                        return
                    self._send(HTTPStatus.OK, body, "text/html; charset=utf-8")
                    return
                if path == "/api/pending":
                    payload = read_json(pending_path(server_self.workspace, server_self.stage), {})
                    self._json(HTTPStatus.OK, payload if isinstance(payload, dict) else {})
                    return
                if path == "/api/health":
                    self._json(HTTPStatus.OK, {
                        "ok": True,
                        "stage": server_self.stage,
                        "url": server_self.url,
                    })
                    return
                if path == "/api/result":
                    payload = read_json(result_path(server_self.workspace, server_self.stage))
                    if payload is None:
                        self._json(HTTPStatus.NOT_FOUND, {"error": "no result yet"})
                    else:
                        self._json(HTTPStatus.OK, payload)
                    return
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

            def do_POST(self) -> None:  # noqa: N802 - stdlib protocol
                path = urlsplit(self.path).path
                if path != "/api/submit":
                    self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                    return
                # Reject form posts before reading a body.  A cross-site
                # text/plain form is a simple request and is never preflighted.
                if not _is_json_content_type(self.headers.get("Content-Type")):
                    self._json(
                        HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                        {"error": "Content-Type must be application/json"},
                    )
                    return
                origin = (self.headers.get("Origin") or "").strip().rstrip("/")
                if origin != server_self.expected_origin:
                    self._json(
                        HTTPStatus.FORBIDDEN,
                        {"error": "origin is not the local confirmation page"},
                    )
                    return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid content length"})
                    return
                if length <= 0 or length > MAX_BODY_BYTES:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid body size"})
                    return
                try:
                    payload = json.loads(self.rfile.read(length).decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid JSON"})
                    return
                if not isinstance(payload, dict):
                    self._json(HTTPStatus.BAD_REQUEST, {"error": "body must be a JSON object"})
                    return
                token = (
                    next(
                        (self.headers.get(name) for name in TOKEN_HEADERS if self.headers.get(name)),
                        None,
                    )
                    or payload.get(TOKEN_QUERY)
                )
                # Read the pending file on every submission.  Preparing a
                # page again rotates the token, which also invalidates any
                # still-open tab from the previous preparation.
                pending_now = read_json(
                    pending_path(server_self.workspace, server_self.stage)
                )
                expected_token = (
                    pending_now.get(TOKEN_FIELD)
                    if isinstance(pending_now, dict)
                    else server_self.token
                )
                if not _token_matches(token, str(expected_token or "")):
                    self._json(
                        HTTPStatus.FORBIDDEN,
                        {"error": "missing or invalid confirmation token"},
                    )
                    return
                with server_self._submit_lock:
                    if server_self._submit_consumed or result_path(
                        server_self.workspace, server_self.stage
                    ).is_file():
                        self._json(
                            HTTPStatus.CONFLICT,
                            {"error": "confirmation was already submitted"},
                        )
                        return
                    payload = dict(payload)
                    payload.pop(TOKEN_QUERY, None)
                    payload.pop(TOKEN_FIELD, None)
                    payload["submitted_at"] = utc_now()
                    payload["stage"] = server_self.stage
                    try:
                        atomic_write_json(
                            result_path(server_self.workspace, server_self.stage), payload
                        )
                    except OSError as exc:
                        self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                        return
                    server_self._submit_consumed = True
                server_self._result_written.set()
                self._json(HTTPStatus.OK, {
                    "ok": True,
                    "stage": server_self.stage,
                    "result": str(result_path(server_self.workspace, server_self.stage)),
                })
                server_self._schedule_shutdown()

        return Handler

    def _schedule_shutdown(self) -> None:
        if self._shutdown_started:
            return
        self._shutdown_started = True
        timer = threading.Timer(0.35, self.stop)
        timer.daemon = True
        timer.start()

    def wait_for_result(self, timeout: float | None = None) -> bool:
        """Block until a result file is written or the timeout expires."""
        if result_path(self.workspace, self.stage).is_file():
            return True
        return self._result_written.wait(timeout)

    def stop(self) -> None:
        if self.httpd is not None:
            try:
                self.httpd.shutdown()
            except Exception:  # noqa: BLE001 - best-effort teardown
                pass
            try:
                self.httpd.server_close()
            except Exception:  # noqa: BLE001
                pass
            self.httpd = None
        if self.thread is not None:
            self.thread.join(timeout=2)
            self.thread = None


def open_page(
    workspace: Workspace | str | Path,
    stage: str,
    *,
    port: int = DEFAULT_PORT,
    open_browser: bool = True,
) -> dict[str, Any]:
    """Start the local page and return its real URL or a conversation fallback.

    The caller must have prepared the page content first.  Startup failures are
    returned, not raised, so the agent can fall back to confirmation in chat.
    """
    server = ConfirmationServer(
        workspace, stage, port=port, open_browser=open_browser
    )
    try:
        server.start()
    except Exception as exc:  # noqa: BLE001 - fallback is part of the contract
        logger.warning("[shelfcheck-plugin] 确认页启动失败，改用对话确认: %s", exc)
        return {
            "opened": False,
            "fallback": "conversation",
            "stage": stage,
            "reason": str(exc),
            "instruction": (
                "本地确认页启动失败。请在对话中列出待确认内容并请用户明确回复；"
                "沉默不等于同意。确认结果可以用 apply-confirmation --from-file 提交。"
            ),
        }
    return {
        "opened": True,
        "stage": stage,
        "url": server.page_url,
        "base_url": server.url,
        "host": server.host,
        "port": server.httpd.server_address[1] if server.httpd else server.actual_port,
        "result": str(result_path(workspace, stage)),
        "instruction": (
            "已在对话里给出真实 URL 和简短说明，并等待用户提交或明确跳过；"
            "不要把沉默当作同意。页面提交后，工作流会读取结果并重新校验硬规则。"
        ),
    }


def wait_for_server(
    workspace: Workspace | str | Path, stage: str, *, timeout: float = 8.0
) -> dict[str, Any] | None:
    """Wait for a detached server descriptor and verify its health endpoint."""
    workspace = workspace if isinstance(workspace, Workspace) else Workspace(workspace)
    descriptor = workspace.confirmation_file(stage, "server")
    deadline = time.time() + timeout
    while time.time() < deadline:
        payload = read_json(descriptor)
        if isinstance(payload, dict):
            if not payload.get("opened"):
                return payload
            health_url = str(payload.get("health_url") or "")
            if not health_url:
                base = str(payload.get("base_url") or payload.get("url") or "")
                health_url = f"{base}api/health"
            try:
                with urllib.request.urlopen(health_url, timeout=1.5) as response:
                    if response.status == 200:
                        return payload
            except (urllib.error.URLError, OSError):
                pass
        time.sleep(0.15)
    return None


def serve_forever(
    workspace: Workspace | str | Path,
    stage: str,
    *,
    port: int = DEFAULT_PORT,
    open_browser: bool = True,
) -> int:
    """CLI entrypoint for a detached server process.

    Writes ``confirmation/<stage>.server.json`` once bound, then waits for a
    submission.  The result file is the durable handoff read by the workflow.
    """
    workspace = workspace if isinstance(workspace, Workspace) else Workspace(workspace)
    server = ConfirmationServer(
        workspace, stage, port=port, open_browser=open_browser
    )
    try:
        server.start()
    except Exception as exc:  # noqa: BLE001 - descriptor reports the fallback
        atomic_write_json(
            workspace.confirmation_file(stage, "server"),
            {"opened": False, "stage": stage, "error": str(exc)},
        )
        return 1
    atomic_write_json(
        workspace.confirmation_file(stage, "server"),
        {
            "opened": True,
            "stage": stage,
            "url": server.page_url,
            "base_url": server.url,
            "health_url": f"{server.url}api/health",
            "page_token": server.token,
            "host": server.host,
            "port": server.actual_port,
            "pid": os.getpid(),
            "started_at": utc_now(),
            "result": str(result_path(workspace, stage)),
        },
    )
    try:
        if server.thread is not None:
            server.thread.join()
    finally:
        server.stop()
    return 0
