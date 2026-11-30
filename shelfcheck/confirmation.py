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
import re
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


def _json_for_script(value: object) -> str:
    """Serialize data for an inline ``application/json`` block.

    Escaping ``<``/``>`` prevents a spreadsheet value from closing the script
    element; the parsed value is unchanged, so prescribed wording stays exact.
    """
    text = json.dumps(value, ensure_ascii=False)
    return (
        text.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


_REVIEW_TEMPLATE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Shelfcheck · 人工确认</title>
<style>
:root {
  color-scheme: light;
  --bg: #f4f6f8; --panel: #fff; --line: #dbe2e8; --ink: #17212b;
  --muted: #5a6b7b; --green: #166534; --green-soft: #e8f5ec;
  --red: #a02121; --red-soft: #fdecec; --amber: #8a5a00;
  --amber-soft: #fff4d6; --blue: #1f5f8b; --blue-soft: #eaf3fa;
}
* { box-sizing: border-box; }
[hidden] { display: none !important; }
html, body { height: 100%; }
body {
  margin: 0; background: var(--bg); color: var(--ink); font-size: 14px;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Noto Sans SC", sans-serif;
  overflow-x: hidden;
}
body.drawer-open { overflow: hidden; }
button, input, select, textarea { font: inherit; }
button {
  border: 1px solid #b9c5d0; background: #fff; color: #25384a;
  border-radius: 7px; padding: 6px 10px; font-size: 12px; cursor: pointer;
}
button:hover:not(:disabled) { border-color: #7f95a8; background: #f8fbfd; }
button:disabled { opacity: .45; cursor: not-allowed; }
button.primary { background: var(--green); border-color: var(--green); color: #fff; }
button.primary:hover:not(:disabled) { background: #14542b; }
button.danger { color: var(--red); border-color: #d6a2a2; }
button.ghost { border-color: transparent; background: transparent; }
main { max-width: 1440px; margin: 0 auto; padding: 16px 20px 0; }
.page-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 18px; }
h1 { font-size: 22px; margin: 0 0 4px; }
.sub { margin: 0; color: var(--muted); font-size: 13px; line-height: 1.5; }
.instructions { max-width: 660px; margin: 0; color: var(--muted); font-size: 12px; line-height: 1.6; }
.metrics { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; margin: 14px 0 10px; }
.metric {
  text-align: left; background: var(--panel); border: 1px solid var(--line);
  border-left: 4px solid #8aa4b8; border-radius: 10px; padding: 9px 14px;
}
.metric:hover:not(:disabled) { background: #f9fcfd; }
.metric[data-status-filter="queueable"] { border-left-color: var(--green); }
.metric[data-status-filter="review"] { border-left-color: #b7791f; }
.metric[data-status-filter="blocked"] { border-left-color: var(--red); }
.metric.active { box-shadow: 0 0 0 2px #25384a inset; }
.metric-label { color: var(--muted); font-size: 12px; }
.metric strong { display: block; font-size: 26px; line-height: 1.1; margin: 2px 0; }
.metric-note { color: #8797a5; font-size: 11px; }
.filters {
  display: flex; flex-wrap: wrap; gap: 8px; align-items: center;
  background: var(--panel); border: 1px solid var(--line); border-radius: 10px;
  padding: 9px 12px; margin-bottom: 10px;
}
.filters input[type="search"] {
  flex: 1 1 220px; min-width: 180px; padding: 6px 9px;
  border: 1px solid #c8d2db; border-radius: 7px;
}
.filters select {
  padding: 6px 8px; border: 1px solid #c8d2db; border-radius: 7px;
  background: #fff; min-width: 112px;
}
.filter-count { margin-left: auto; color: var(--muted); font-size: 12px; white-space: nowrap; }
.batch-bar {
  background: var(--panel); border: 1px solid var(--line); border-radius: 10px;
  padding: 9px 12px; margin-bottom: 10px;
}
.batch-top { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
.batch-actions { display: flex; gap: 6px; flex-wrap: wrap; }
.batch-note { color: var(--muted); font-size: 12px; }
.batch-feedback { margin: 6px 0 0; color: var(--muted); font-size: 12px; line-height: 1.5; min-height: 16px; }
.batch-feedback.err { color: var(--red); }
.batch-feedback.ok { color: var(--green); }
.hint { margin: 4px 0 0; color: #667788; font-size: 11px; line-height: 1.5; }
.table-card { background: var(--panel); border: 1px solid var(--line); border-radius: 10px; overflow: hidden; }
.table-wrap { max-height: max(240px, calc(100vh - 460px)); min-height: 240px; overflow: auto; }
table { width: 100%; min-width: 980px; border-collapse: separate; border-spacing: 0; }
thead th {
  position: sticky; top: 0; z-index: 2; background: #eef3f7; color: #40576b;
  font-size: 12px; text-align: left; padding: 8px; border-bottom: 1px solid var(--line);
  white-space: nowrap;
}
tbody td { padding: 6px 8px; border-bottom: 1px solid #edf0f3; vertical-align: middle; font-size: 13px; }
tbody tr:hover { background: #f8fbfd; }
tbody tr.row-selected { background: #f1f8f3; }
.col-check { width: 34px; }
.col-sku { width: 120px; }
.col-title { max-width: 340px; }
.col-market { width: 64px; }
.col-score { width: 70px; }
.col-risk { width: 250px; }
.col-action { width: 116px; }
.col-details { width: 72px; }
.row-sku { font-weight: 700; }
.row-title { display: block; max-width: 330px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.score-value { font-size: 17px; font-weight: 700; }
.score-value.good { color: var(--green); }
.score-value.bad { color: var(--red); }
.details-btn { white-space: nowrap; }
.badge { display: inline-block; padding: 1px 7px; border-radius: 999px; font-size: 11px; margin: 1px 3px 1px 0; white-space: nowrap; }
.badge.danger { background: var(--red-soft); color: var(--red); }
.badge.warn { background: var(--amber-soft); color: var(--amber); }
.badge.info { background: var(--blue-soft); color: var(--blue); }
.badge.more { background: #eef3f7; color: #536474; }
td select {
  width: 100%; padding: 4px 5px; border: 1px solid #c8d2db; border-radius: 6px;
  background: #fff;
}
.empty { text-align: center; color: var(--muted); padding: 42px 12px; }
.pager {
  display: flex; justify-content: space-between; align-items: center; gap: 10px;
  padding: 7px 12px; border-top: 1px solid var(--line); font-size: 12px; color: var(--muted);
}
.page-numbers { display: flex; gap: 4px; flex-wrap: wrap; }
.page-numbers button { padding: 3px 8px; }
.page-numbers button.active { background: #25384a; border-color: #25384a; color: #fff; }
.submit-bar {
  position: sticky; bottom: 0; z-index: 6; margin-top: 10px;
  background: rgba(244, 246, 248, .96); border-top: 1px solid var(--line);
  padding: 9px 12px; display: flex; justify-content: space-between; gap: 12px;
  align-items: center; backdrop-filter: blur(5px);
}
.summary-counts { font-size: 13px; margin: 0; }
.submit-actions { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.status { font-size: 12px; color: var(--muted); min-height: 16px; }
.status.ok { color: var(--green); }
.status.err { color: var(--red); }
.scrim { position: fixed; inset: 0; background: rgba(23, 33, 43, .28); z-index: 20; }
.drawer {
  position: fixed; top: 0; right: 0; z-index: 30; width: 430px; max-width: 100vw;
  height: 100vh; background: #fff; border-left: 1px solid var(--line);
  transform: translateX(102%); transition: transform .2s ease;
  display: flex; flex-direction: column; box-shadow: -8px 0 30px rgba(23, 33, 43, .12);
}
.drawer.open { transform: translateX(0); }
.drawer-head {
  display: flex; justify-content: space-between; align-items: flex-start; gap: 10px;
  padding: 14px 18px; border-bottom: 1px solid var(--line);
}
.drawer-head h2 { font-size: 16px; margin: 0 0 3px; }
.drawer-body { flex: 1; overflow: auto; padding: 12px 18px 18px; }
.drawer-field { margin-bottom: 10px; }
.drawer-field label, .drawer-label { display: block; color: var(--muted); font-size: 12px; margin-bottom: 4px; }
.drawer-field input, .drawer-field textarea, .drawer-field select {
  width: 100%; padding: 7px 8px; border: 1px solid #c8d2db; border-radius: 6px;
  background: #fff;
}
.drawer-field textarea { resize: vertical; }
.drawer-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px 10px; }
.drawer-grid .wide { grid-column: 1 / -1; }
.drawer-section { margin: 14px 0 8px; border-top: 1px solid #edf0f3; padding-top: 12px; }
.drawer-section h3 { font-size: 13px; margin: 0 0 8px; }
.req-badge {
  display: inline-block; margin-left: 6px; font-size: 10px; color: var(--amber);
  background: var(--amber-soft); padding: 1px 6px; border-radius: 999px;
}
.prescribed-pre {
  white-space: pre-wrap; word-break: break-word; max-height: 120px; overflow: auto;
  background: #f8fafc; border: 1px solid #e3e9ee; padding: 7px; border-radius: 6px;
  font-size: 11px; margin: 4px 0 6px;
}
.ack-check {
  display: flex; gap: 8px; align-items: flex-start; border: 1px solid #c8d2db;
  border-radius: 8px; padding: 8px 10px; font-size: 12px; line-height: 1.5;
}
.ack-check input { width: 22px; height: 22px; margin: 0; accent-color: var(--green); flex: none; }
.ack-check.disabled { opacity: .5; }
.drawer-hint { margin: 8px 0 0; font-size: 11px; line-height: 1.5; color: var(--muted); }
.drawer-hint.err { color: var(--red); }
.drawer-foot { padding: 10px 18px; border-top: 1px solid var(--line); display: flex; gap: 8px; flex-wrap: wrap; }
.score-json {
  white-space: pre-wrap; word-break: break-word; max-height: 220px; overflow: auto;
  background: #f8fafc; border: 1px solid #e3e9ee; padding: 7px; border-radius: 6px;
  font-size: 11px;
}
.gap-list { margin: 5px 0 8px; padding-left: 18px; font-size: 12px; line-height: 1.5; color: var(--muted); }
.modal {
  position: fixed; inset: 0; z-index: 40; display: flex; align-items: center;
  justify-content: center; padding: 20px; background: rgba(23, 33, 43, .38);
}
.modal-card {
  background: #fff; width: min(580px, 100%); max-height: 82vh; overflow: auto;
  border-radius: 12px; padding: 18px 20px; box-shadow: 0 16px 44px rgba(23, 33, 43, .22);
}
.modal-card h2 { font-size: 17px; margin: 0 0 8px; }
.modal-card p { font-size: 12px; line-height: 1.6; color: var(--muted); margin: 6px 0; }
.hard-list { margin: 8px 0; padding-left: 18px; color: var(--red); font-size: 12px; line-height: 1.6; }
.modal-actions { display: flex; gap: 8px; flex-wrap: wrap; justify-content: flex-end; margin-top: 14px; }
@media (max-width: 820px) {
  main { padding: 12px 10px 0; }
  .page-head { display: block; }
  .instructions { margin-top: 8px; }
  .metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .submit-bar { align-items: flex-start; flex-direction: column; }
  .table-wrap { max-height: max(220px, calc(100vh - 600px)); }
}
</style>
</head>
<body>
<main>
<header class="page-head">
  <div>
    <h1>Shelfcheck 人工确认</h1>
    <p class="sub">批次 __BATCH_ID__ · 门槛 __THRESHOLD__ · 最多再试 __MAX_RETRIES__ 次</p>
  </div>
  <p class="instructions">__INSTRUCTIONS__</p>
</header>

<section class="metrics" aria-label="批次概览">
  <button type="button" class="metric" data-status-filter="all">
    <span class="metric-label">总行数</span><strong id="metric-total">0</strong>
    <span class="metric-note">本次待确认</span>
  </button>
  <button type="button" class="metric" data-status-filter="queueable">
    <span class="metric-label">可入队</span><strong id="metric-queueable">0</strong>
    <span class="metric-note">补全后可批准</span>
  </button>
  <button type="button" class="metric" data-status-filter="review">
    <span class="metric-label">需人工确认</span><strong id="metric-review">0</strong>
    <span class="metric-note">年龄 / 警示语</span>
  </button>
  <button type="button" class="metric" data-status-filter="blocked">
    <span class="metric-label">硬规则拦截</span><strong id="metric-blocked">0</strong>
    <span class="metric-note">不能直接批准</span>
  </button>
</section>

<section class="filters" aria-label="筛选">
  <input id="search" type="search" placeholder="搜索 SKU / 标题" autocomplete="off">
  <select id="status-filter" aria-label="状态">
    <option value="all">全部状态</option>
    <option value="queueable">可入队</option>
    <option value="review">需人工确认</option>
    <option value="blocked">已拦截</option>
  </select>
  <select id="risk-filter" aria-label="风险">
    <option value="all">全部风险</option>
    <option value="listing">上架缺项</option>
    <option value="age">年龄限制</option>
    <option value="blocked_words">禁用词</option>
    <option value="low_score">低分</option>
    <option value="competitor">竞品照搬</option>
    <option value="no_rules">无市场规则</option>
  </select>
  <select id="market-filter" aria-label="市场">
    <option value="all">全部市场</option>
    <option value="DE">DE</option>
    <option value="FR">FR</option>
    <option value="NL">NL</option>
    <option value="UK">UK</option>
    <option value="IT">IT</option>
    <option value="ES">ES</option>
  </select>
  <button type="button" id="reset-filters" class="ghost">重置</button>
  <button type="button" id="select-filtered">全选筛选结果</button>
  <span id="filter-count" class="filter-count">0 / 0 行</span>
</section>

<section class="batch-bar" aria-label="批量操作">
  <div class="batch-top">
    <div><strong>已选 <span id="selected-count">0</span> 行</strong>
      <span class="batch-note">选择只是意图，不会提交</span></div>
    <div class="batch-actions">
      <button type="button" id="batch-approve">批量批准</button>
      <button type="button" id="batch-reoptimize">批量退回重写</button>
      <button type="button" id="batch-reject" class="danger">批量拒绝</button>
      <button type="button" id="batch-fill">填入规定原文</button>
      <button type="button" id="batch-ack">勾选年龄确认</button>
      <button type="button" id="batch-clear" class="ghost">清除选择</button>
    </div>
  </div>
  <p id="batch-feedback" class="batch-feedback" role="status"></p>
  <p class="hint">批量批准会跳过硬规则失败行并说明原因。即使仍按批准提交，服务端也会重新筛词、重查上架信息和重新打分，人工批准不能放行硬规则。</p>
</section>

<section class="table-card" aria-label="待确认行">
  <div class="table-wrap">
    <table>
      <thead>
        <tr>
          <th class="col-check"><input type="checkbox" id="page-checkbox" aria-label="选择当前页"></th>
          <th class="col-sku">SKU</th>
          <th class="col-title">缩略标题</th>
          <th class="col-market">市场</th>
          <th class="col-score">分数</th>
          <th class="col-risk">风险标签</th>
          <th class="col-action">处理方式</th>
          <th class="col-details">详情</th>
        </tr>
      </thead>
      <tbody id="review-body"></tbody>
    </table>
  </div>
  <div class="pager">
    <span id="page-label">第 1 / 1 页</span>
    <div id="page-numbers" class="page-numbers"></div>
    <span>
      <button type="button" id="page-prev">上一页</button>
      <button type="button" id="page-next">下一页</button>
    </span>
  </div>
</section>

<section class="submit-bar" aria-label="提交">
  <div>
    <p class="summary-counts">提交将生效：批准 <strong id="count-approve">0</strong> · 退回 <strong id="count-reoptimize">0</strong> · 拒绝 <strong id="count-reject">0</strong></p>
    <p class="hint">未点击提交不会写入 review.result.json；只关抽屉或直接关页面都不会产生结果文件。</p>
  </div>
  <div class="submit-actions">
    <span id="status" class="status" role="status"></span>
    <button type="button" id="submit" class="primary">提交确认结果</button>
  </div>
</section>
</main>

<div id="scrim" class="scrim" hidden></div>

<aside id="drawer" class="drawer" aria-hidden="true" aria-label="行详情">
  <header class="drawer-head">
    <div>
      <h2 id="drawer-heading">行详情</h2>
      <p id="drawer-sub" class="sub"></p>
    </div>
    <button type="button" id="drawer-close" class="ghost" aria-label="关闭详情">关闭</button>
  </header>
  <div class="drawer-body">
    <div class="drawer-field">
      <label for="drawer-title">标题（可以直接编辑）</label>
      <textarea id="drawer-title" rows="3"></textarea>
    </div>
    <div class="drawer-field">
      <label for="drawer-tags">标签（逗号分隔）</label>
      <textarea id="drawer-tags" rows="2"></textarea>
    </div>

    <div class="drawer-section">
      <h3>上架字段</h3>
      <div class="drawer-grid">
        <div class="drawer-field"><label for="drawer-listing-responsible_person">责任人</label>
          <input id="drawer-listing-responsible_person" data-listing-field="responsible_person" type="text"></div>
        <div class="drawer-field"><label for="drawer-listing-batch_traceability">批次 / 追溯信息</label>
          <input id="drawer-listing-batch_traceability" data-listing-field="batch_traceability" type="text"></div>
        <div class="drawer-field"><label for="drawer-listing-hs_code">海关 HS 编码</label>
          <input id="drawer-listing-hs_code" data-listing-field="hs_code" type="text"></div>
        <div class="drawer-field"><label for="drawer-listing-product_type">产品类型</label>
          <select id="drawer-listing-product_type" data-listing-field="product_type">
            <option value="other">other</option>
            <option value="toy">toy</option>
            <option value="electronics">electronics</option>
            <option value="ppe">ppe</option>
          </select></div>
        <div class="drawer-field"><label for="drawer-listing-lucid_packaging_registration_number">德国 LUCID 包装注册号</label>
          <input id="drawer-listing-lucid_packaging_registration_number" data-listing-field="lucid_packaging_registration_number" type="text"></div>
        <div class="drawer-field"><label for="drawer-listing-epr_syderep_number">法国 EPR / SYDEREP 号</label>
          <input id="drawer-listing-epr_syderep_number" data-listing-field="epr_syderep_number" type="text"></div>
      </div>
    </div>

    <div class="drawer-section">
      <h3>CE / UKCA <span class="req-badge">规定的固定原文</span></h3>
      <div class="drawer-field">
        <label for="drawer-listing-ce_declaration">CE 符合性声明（必须原样）</label>
        <textarea id="drawer-listing-ce_declaration" data-listing-field="ce_declaration" rows="5"></textarea>
        <button type="button" class="ghost" data-restore-field="ce_declaration">恢复原文</button>
        <div class="drawer-label">规定的固定原文（只读）</div>
        <pre id="drawer-prescribed-ce_declaration" class="prescribed-pre"></pre>
      </div>
      <div class="drawer-field">
        <label for="drawer-listing-ukca_declaration">UKCA 符合性声明（必须原样）</label>
        <textarea id="drawer-listing-ukca_declaration" data-listing-field="ukca_declaration" rows="5"></textarea>
        <button type="button" class="ghost" data-restore-field="ukca_declaration">恢复原文</button>
        <div class="drawer-label">规定的固定原文（只读）</div>
        <pre id="drawer-prescribed-ukca_declaration" class="prescribed-pre"></pre>
      </div>
    </div>

    <div class="drawer-section">
      <label class="ack-check" id="drawer-ack-wrap">
        <input type="checkbox" id="drawer-ack">
        <span>我确认已人工核对本行的年龄限制或警示语要求（勾选后本行才可导出；不会把词加入自动可复用词库）</span>
      </label>
    </div>

    <div class="drawer-section">
      <h3>规则审查</h3>
      <p id="drawer-rule-meta" class="drawer-hint"></p>
      <p id="drawer-rule-words" class="drawer-hint"></p>
      <p id="drawer-rule-warning" class="drawer-hint err" hidden></p>
    </div>

    <div class="drawer-section">
      <h3>缺项与分数明细</h3>
      <ul id="drawer-gaps" class="gap-list"></ul>
      <details>
        <summary>程序评分 JSON</summary>
        <pre id="drawer-score" class="score-json"></pre>
      </details>
    </div>
    <p id="drawer-hint" class="drawer-hint"></p>
  </div>
  <footer class="drawer-foot">
    <button type="button" id="drawer-approve" class="primary">保存并批准</button>
    <button type="button" id="drawer-reoptimize">退回重写</button>
  </footer>
</aside>

<div id="hard-modal" class="modal" hidden>
  <div class="modal-card" role="dialog" aria-modal="true" aria-labelledby="hard-title">
    <h2 id="hard-title">有硬规则失败行仍被标为批准</h2>
    <p>下面这些行即使标成批准，服务端仍会重新筛词、重查上架信息并重新打分；硬规则失败不会被人工批准放行。请选择如何处理，页面不会替你做决定。</p>
    <ul id="hard-list" class="hard-list"></ul>
    <p>如果仍按批准提交，这些行会被服务端拒绝，不会进入导出。</p>
    <div class="modal-actions">
      <button type="button" id="hard-cancel">返回检查</button>
      <button type="button" id="hard-change" class="primary">改为退回重写</button>
      <button type="button" id="hard-keep" class="danger">仍按批准提交</button>
    </div>
  </div>
</div>

<script type="application/json" id="review-data">__ROWS_JSON__</script>
<script id="review-core">
(function (global) {
  'use strict';

  var PAGE_SIZE = 50;
  var LISTING_FIELDS = [
    'product_type', 'lucid_packaging_registration_number', 'epr_syderep_number',
    'responsible_person', 'batch_traceability', 'hs_code',
    'ce_declaration', 'ukca_declaration'
  ];
  var LISTING_LABELS = {
    product_type: '产品类型',
    lucid_packaging_registration_number: '德国 LUCID 包装注册号',
    epr_syderep_number: '法国 EPR / SYDEREP 号',
    responsible_person: '责任人',
    batch_traceability: '批次 / 追溯信息',
    hs_code: '海关 HS 编码',
    ce_declaration: 'CE 符合性声明',
    ukca_declaration: 'UKCA 符合性声明'
  };

  function asText(value) {
    return value === null || value === undefined ? '' : String(value);
  }

  function parseTags(value) {
    if (Array.isArray(value)) {
      return value.map(function (item) { return asText(item).trim(); }).filter(Boolean);
    }
    return asText(value).split(/[,，]/).map(function (item) {
      return item.trim();
    }).filter(Boolean);
  }

  function normalizeRow(raw) {
    var product = raw.product || {};
    var prescribed = Array.isArray(raw.prescribed_text) ? raw.prescribed_text : [];
    var prescribedByField = {};
    prescribed.forEach(function (item) {
      if (item && item.field && item.text !== undefined && item.text !== null) {
        prescribedByField[item.field] = asText(item.text);
      }
    });
    var listingValues = {};
    var originalListing = {};
    LISTING_FIELDS.forEach(function (field) {
      originalListing[field] = asText(product[field]);
      listingValues[field] = prescribedByField[field] !== undefined
        ? prescribedByField[field]
        : asText(product[field]);
    });
    return {
      index: Number(raw.index),
      sku: asText(raw.sku),
      country: asText(raw.country),
      status: asText(raw.status),
      title: asText(raw.title),
      tags: parseTags(raw.tags),
      score: raw.score && typeof raw.score === 'object' ? raw.score : {},
      gaps: Array.isArray(raw.gaps) ? raw.gaps : [],
      rule_coverage: raw.rule_coverage || {},
      screening: raw.screening || {},
      draft_screening: raw.draft_screening || {},
      listing: {
        status: asText((raw.listing || {}).status),
        missing: Array.isArray((raw.listing || {}).missing) ? raw.listing.missing : []
      },
      prescribed_text: prescribed,
      prescribed_by_field: prescribedByField,
      original_listing: originalListing,
      listingValues: listingValues,
      product: product,
      requires_review_ack: Boolean(raw.requires_review_ack),
      can_approve: Boolean(raw.can_approve),
      attempts: Number(raw.attempts || 0),
      retries_used: Number(raw.retries_used || 0),
      action: 'pending',
      review_ack: false,
      selected: false
    };
  }

  function createState(rawRows) {
    return {
      rows: (rawRows || []).map(normalizeRow),
      page: 1,
      filters: { search: '', status: 'all', risk: 'all', market: 'all' }
    };
  }

  function getRow(state, index) {
    var wanted = Number(index);
    for (var i = 0; i < state.rows.length; i += 1) {
      if (state.rows[i].index === wanted) return state.rows[i];
    }
    return null;
  }

  function gapCodes(row) {
    var codes = {};
    (row.gaps || []).forEach(function (gap) {
      if (gap && gap.code) codes[String(gap.code)] = true;
    });
    return codes;
  }

  function unresolvedMissing(row) {
    return (row.listing.missing || []).filter(function (item) {
      var field = item && item.field;
      if (!field || LISTING_FIELDS.indexOf(field) === -1) return true;
      var current = asText(row.listingValues[field]).trim();
      if (!current) return true;
      // An unchanged non-empty value was already rejected by the server
      // (usually a format error); only a human edit may be rechecked.
      return current === asText(row.original_listing[field]).trim();
    });
  }

  function riskBadges(row) {
    var badges = [];
    var codes = gapCodes(row);
    var draft = row.draft_screening || {};
    var draftBlocked = Array.isArray(draft.blocked) ? draft.blocked : [];
    var draftReview = Array.isArray(draft.review) ? draft.review : [];
    if (unresolvedMissing(row).length) {
      badges.push({ key: 'listing', label: '上架缺项', kind: 'danger' });
    }
    if (row.requires_review_ack || draftReview.length || codes.review_words || codes.review_words_pool) {
      badges.push({ key: 'age', label: '年龄限制', kind: 'warn' });
    }
    if (codes.prohibited_words || draftBlocked.length) {
      badges.push({ key: 'blocked_words', label: '禁用词', kind: 'danger' });
    }
    if (row.score && row.score.passed === false) {
      badges.push({ key: 'low_score', label: '低分', kind: 'warn' });
    }
    var competitor = Boolean(codes.competitor_copy);
    if (!competitor && row.score && Array.isArray(row.score.findings)) {
      competitor = row.score.findings.some(function (finding) {
        return finding && finding.code === 'competitor_copy';
      });
    }
    if (competitor) {
      badges.push({ key: 'competitor', label: '竞品照搬', kind: 'warn' });
    }
    if ((row.rule_coverage || {}).status === 'no_market_rules') {
      badges.push({ key: 'no_rules', label: '无市场规则', kind: 'info' });
    }
    return badges;
  }

  function prescribedReason(row) {
    var reasons = [];
    Object.keys(row.prescribed_by_field || {}).forEach(function (field) {
      if (LISTING_FIELDS.indexOf(field) === -1) return;
      var fixed = asText(row.prescribed_by_field[field]);
      var current = asText(row.listingValues[field]);
      var normalize = function (value) {
        return value.replace(/\r\n/g, '\n').trim();
      };
      if (normalize(current) !== normalize(fixed)) {
        reasons.push((LISTING_LABELS[field] || field) + ' 必须原样使用规定原文（可点“恢复原文”）');
      }
    });
    return reasons.length ? '规定原文被改写：' + reasons.join('；') : '';
  }

  function hardIssue(row) {
    if (!row.can_approve) {
      return '没有可批准的草稿（草稿缺失或含禁止词）';
    }
    var missing = unresolvedMissing(row);
    if (missing.length) {
      var reasons = missing.map(function (item) {
        return (item && item.reason) || LISTING_LABELS[item && item.field] || '上架硬性信息缺失';
      });
      return '上架硬性信息未通过：' + reasons.join('；');
    }
    return prescribedReason(row);
  }

  function statusCategory(row) {
    if (hardIssue(row)) return 'blocked';
    if (row.requires_review_ack && !row.review_ack) return 'review';
    return 'queueable';
  }

  function statusCounts(state) {
    var counts = { total: state.rows.length, queueable: 0, review: 0, blocked: 0 };
    state.rows.forEach(function (row) {
      var category = statusCategory(row);
      counts[category] += 1;
    });
    return counts;
  }

  function filterRows(state) {
    var search = asText(state.filters.search).trim().toLowerCase();
    var status = state.filters.status;
    var risk = state.filters.risk;
    var market = state.filters.market;
    return state.rows.filter(function (row) {
      if (search && row.sku.toLowerCase().indexOf(search) === -1
          && row.title.toLowerCase().indexOf(search) === -1) return false;
      if (status !== 'all' && statusCategory(row) !== status) return false;
      if (risk !== 'all' && !riskBadges(row).some(function (badge) {
        return badge.key === risk;
      })) return false;
      if (market !== 'all' && row.country !== market) return false;
      return true;
    });
  }

  function pageCount(state) {
    return Math.max(1, Math.ceil(filterRows(state).length / PAGE_SIZE));
  }

  function clampPage(state) {
    var pages = pageCount(state);
    if (state.page < 1) state.page = 1;
    if (state.page > pages) state.page = pages;
    return state.page;
  }

  function rowsForPage(state) {
    var rows = filterRows(state);
    var page = clampPage(state);
    var start = (page - 1) * PAGE_SIZE;
    return rows.slice(start, start + PAGE_SIZE);
  }

  function selectedRows(state) {
    return state.rows.filter(function (row) { return row.selected; });
  }

  function setSelected(state, index, value) {
    var row = getRow(state, index);
    if (!row) return false;
    row.selected = Boolean(value);
    return true;
  }

  function selectAllFiltered(state) {
    var rows = filterRows(state);
    rows.forEach(function (row) { row.selected = true; });
    return rows.length;
  }

  function setPageSelection(state, value) {
    var rows = rowsForPage(state);
    rows.forEach(function (row) { row.selected = Boolean(value); });
    return rows.length;
  }

  function clearSelection(state) {
    var count = selectedRows(state).length;
    state.rows.forEach(function (row) { row.selected = false; });
    return count;
  }

  function setFilter(state, key, value) {
    if (!(key in state.filters)) return false;
    state.filters[key] = asText(value);
    state.page = 1;
    return true;
  }

  function setPage(state, page) {
    state.page = Math.max(1, Number(page) || 1);
    return state.page;
  }

  function setAction(state, index, action) {
    var row = getRow(state, index);
    if (!row) return false;
    if (['pending', 'approve', 'reoptimize', 'reject'].indexOf(action) === -1) return false;
    row.action = action;
    return true;
  }

  function updateRow(state, index, patch) {
    var row = getRow(state, index);
    if (!row || !patch) return false;
    if (patch.title !== undefined) row.title = asText(patch.title);
    if (patch.tags !== undefined) row.tags = parseTags(patch.tags);
    if (patch.review_ack !== undefined) row.review_ack = Boolean(patch.review_ack);
    if (patch.listing && typeof patch.listing === 'object') {
      LISTING_FIELDS.forEach(function (field) {
        if (patch.listing[field] !== undefined) {
          row.listingValues[field] = asText(patch.listing[field]);
        }
      });
    }
    if (patch.action !== undefined) row.action = patch.action;
    return true;
  }

  function batchApprove(state) {
    var approved = [];
    var skipped = [];
    selectedRows(state).forEach(function (row) {
      var hard = hardIssue(row);
      if (hard) {
        skipped.push({ index: row.index, sku: row.sku, kind: 'hard', reason: hard });
        return;
      }
      if (row.requires_review_ack && !row.review_ack) {
        skipped.push({
          index: row.index, sku: row.sku, kind: 'ack',
          reason: '含年龄限制/警示语，需先勾选年龄确认'
        });
        return;
      }
      row.action = 'approve';
      approved.push(row.index);
    });
    return { approved: approved, skipped: skipped };
  }

  function batchReoptimize(state) {
    var rows = selectedRows(state);
    rows.forEach(function (row) { row.action = 'reoptimize'; });
    return { changed: rows.map(function (row) { return row.index; }) };
  }

  function batchReject(state) {
    var rows = selectedRows(state);
    rows.forEach(function (row) { row.action = 'reject'; });
    return { changed: rows.map(function (row) { return row.index; }) };
  }

  function batchFillPrescribed(state) {
    var filled = [];
    var skipped = [];
    selectedRows(state).forEach(function (row) {
      var count = 0;
      (row.prescribed_text || []).forEach(function (item) {
        if (!item || LISTING_FIELDS.indexOf(item.field) === -1) return;
        if (item.text === undefined || item.text === null) return;
        row.listingValues[item.field] = asText(item.text);
        count += 1;
      });
      if (count) filled.push({ index: row.index, fields: count });
      else skipped.push(row.index);
    });
    return { filled: filled, skipped: skipped };
  }

  function batchAck(state) {
    var acked = [];
    var skipped = [];
    selectedRows(state).forEach(function (row) {
      if (!row.requires_review_ack) {
        skipped.push(row.index);
        return;
      }
      row.review_ack = true;
      acked.push(row.index);
    });
    return { acked: acked, skipped: skipped };
  }

  function collectSubmission(state) {
    var counts = { approve: 0, reoptimize: 0, reject: 0 };
    var rows = [];
    var hardApprovals = [];
    state.rows.forEach(function (row) {
      if (row.action === 'pending') return;
      counts[row.action] = (counts[row.action] || 0) + 1;
      var listing = {};
      LISTING_FIELDS.forEach(function (field) {
        listing[field] = asText(row.listingValues[field]);
      });
      rows.push({
        index: row.index,
        action: row.action,
        title: asText(row.title),
        tags: row.tags.join(', '),
        review_ack: Boolean(row.review_ack),
        listing: listing
      });
      if (row.action === 'approve') {
        var reason = hardIssue(row);
        if (reason) {
          hardApprovals.push({ index: row.index, sku: row.sku, reason: reason });
        }
      }
    });
    return { rows: rows, counts: counts, hardApprovals: hardApprovals };
  }

  function snapshot(state) {
    var submission = collectSubmission(state);
    var actions = {};
    state.rows.forEach(function (row) {
      if (row.action !== 'pending') actions[row.index] = row.action;
    });
    return {
      selected: selectedRows(state).map(function (row) { return row.index; }),
      actions: actions,
      filtered: filterRows(state).map(function (row) { return row.index; }),
      pageRows: rowsForPage(state).map(function (row) { return row.index; }),
      page: state.page,
      pageCount: pageCount(state),
      statusCounts: statusCounts(state),
      counts: submission.counts,
      hardApprovals: submission.hardApprovals,
      submission: submission.rows,
      titles: state.rows.reduce(function (acc, row) { acc[row.index] = row.title; return acc; }, {}),
      listings: state.rows.reduce(function (acc, row) {
        acc[row.index] = Object.assign({}, row.listingValues);
        return acc;
      }, {}),
      ack: state.rows.reduce(function (acc, row) {
        if (row.review_ack) acc[row.index] = true;
        return acc;
      }, {})
    };
  }

  global.ReviewCore = {
    PAGE_SIZE: PAGE_SIZE,
    LISTING_FIELDS: LISTING_FIELDS,
    LISTING_LABELS: LISTING_LABELS,
    createState: createState,
    getRow: getRow,
    riskBadges: riskBadges,
    hardIssue: hardIssue,
    statusCategory: statusCategory,
    statusCounts: statusCounts,
    filterRows: filterRows,
    pageCount: pageCount,
    rowsForPage: rowsForPage,
    selectedRows: selectedRows,
    setSelected: setSelected,
    selectAllFiltered: selectAllFiltered,
    setPageSelection: setPageSelection,
    clearSelection: clearSelection,
    setFilter: setFilter,
    setPage: setPage,
    setAction: setAction,
    updateRow: updateRow,
    batchApprove: batchApprove,
    batchReoptimize: batchReoptimize,
    batchReject: batchReject,
    batchFillPrescribed: batchFillPrescribed,
    batchAck: batchAck,
    collectSubmission: collectSubmission,
    snapshot: snapshot
  };
})(typeof globalThis !== 'undefined' ? globalThis : this);
</script>
<script>
(function () {
  'use strict';
  var core = window.ReviewCore;
  var TOKEN = __TOKEN_JSON__;
  var rawRows = JSON.parse(document.getElementById('review-data').textContent);
  var state = core.createState(rawRows);
  var editingIndex = null;
  var pendingHardSubmission = null;

  var els = {
    search: document.getElementById('search'),
    statusFilter: document.getElementById('status-filter'),
    riskFilter: document.getElementById('risk-filter'),
    marketFilter: document.getElementById('market-filter'),
    resetFilters: document.getElementById('reset-filters'),
    selectFiltered: document.getElementById('select-filtered'),
    filterCount: document.getElementById('filter-count'),
    selectedCount: document.getElementById('selected-count'),
    batchFeedback: document.getElementById('batch-feedback'),
    body: document.getElementById('review-body'),
    pageCheckbox: document.getElementById('page-checkbox'),
    pageLabel: document.getElementById('page-label'),
    pageNumbers: document.getElementById('page-numbers'),
    pagePrev: document.getElementById('page-prev'),
    pageNext: document.getElementById('page-next'),
    countApprove: document.getElementById('count-approve'),
    countReoptimize: document.getElementById('count-reoptimize'),
    countReject: document.getElementById('count-reject'),
    status: document.getElementById('status'),
    submit: document.getElementById('submit'),
    scrim: document.getElementById('scrim'),
    drawer: document.getElementById('drawer'),
    drawerHeading: document.getElementById('drawer-heading'),
    drawerSub: document.getElementById('drawer-sub'),
    drawerTitle: document.getElementById('drawer-title'),
    drawerTags: document.getElementById('drawer-tags'),
    drawerAck: document.getElementById('drawer-ack'),
    drawerAckWrap: document.getElementById('drawer-ack-wrap'),
    drawerGaps: document.getElementById('drawer-gaps'),
    drawerScore: document.getElementById('drawer-score'),
    drawerHint: document.getElementById('drawer-hint'),
    drawerApprove: document.getElementById('drawer-approve'),
    drawerReoptimize: document.getElementById('drawer-reoptimize'),
    drawerClose: document.getElementById('drawer-close'),
    hardModal: document.getElementById('hard-modal'),
    hardList: document.getElementById('hard-list'),
    hardChange: document.getElementById('hard-change'),
    hardKeep: document.getElementById('hard-keep'),
    hardCancel: document.getElementById('hard-cancel')
  };

  function esc(value) {
    return String(value === null || value === undefined ? '' : value).replace(/[&<>"']/g, function (ch) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch];
    });
  }

  function setBatchMessage(text, kind) {
    els.batchFeedback.textContent = text;
    els.batchFeedback.className = 'batch-feedback' + (kind ? ' ' + kind : '');
  }

  function setStatus(text, kind) {
    els.status.textContent = text;
    els.status.className = 'status' + (kind ? ' ' + kind : '');
  }

  function metrics() {
    var counts = core.statusCounts(state);
    document.getElementById('metric-total').textContent = counts.total;
    document.getElementById('metric-queueable').textContent = counts.queueable;
    document.getElementById('metric-review').textContent = counts.review;
    document.getElementById('metric-blocked').textContent = counts.blocked;
    document.querySelectorAll('.metric').forEach(function (button) {
      button.classList.toggle('active', button.dataset.statusFilter === state.filters.status);
    });
  }

  function actionOptions(row) {
    var hard = core.hardIssue(row);
    var ackMissing = row.requires_review_ack && !row.review_ack;
    return [
      ['pending', '待选择'],
      ['approve', '批准'],
      ['reoptimize', '退回'],
      ['reject', '拒绝']
    ].map(function (item) {
      var disabled = item[0] === 'approve' && (hard || ackMissing) ? ' disabled' : '';
      var selected = row.action === item[0] ? ' selected' : '';
      return '<option value="' + item[0] + '"' + disabled + selected + '>' + item[1] + '</option>';
    }).join('');
  }

  function rowHtml(row) {
    var badges = core.riskBadges(row);
    var shown = badges.slice(0, 3).map(function (badge) {
      return '<span class="badge ' + badge.kind + '">' + esc(badge.label) + '</span>';
    });
    if (badges.length > 3) {
      var extra = badges.slice(3).map(function (badge) { return badge.label; }).join('、');
      shown.push('<span class="badge more" title="' + esc(extra) + '">+' + (badges.length - 3) + '</span>');
    }
    var score = row.score && row.score.total !== undefined && row.score.total !== null
      ? row.score.total : '—';
    var scoreClass = row.score && row.score.passed ? 'good' : (row.score ? 'bad' : '');
    return '<tr class="' + (row.selected ? 'row-selected' : '') + '" data-index="' + row.index + '">'
      + '<td><input type="checkbox" class="row-select" ' + (row.selected ? 'checked ' : '')
      + 'aria-label="选择第 ' + row.index + ' 行"></td>'
      + '<td><span class="row-sku">' + esc(row.sku) + '</span></td>'
      + '<td><span class="row-title" title="' + esc(row.title) + '">' + esc(row.title) + '</span></td>'
      + '<td>' + esc(row.country) + '</td>'
      + '<td><span class="score-value ' + scoreClass + '">' + esc(score) + '</span></td>'
      + '<td>' + (shown.join('') || '<span class="batch-note">无</span>') + '</td>'
      + '<td><select class="row-action" aria-label="第 ' + row.index + ' 行处理方式"'
      + (core.hardIssue(row) ? ' title="硬规则失败，不能直接批准"'
          : (row.requires_review_ack && !row.review_ack ? ' title="需先勾选年龄确认"' : ''))
      + '>' + actionOptions(row) + '</select></td>'
      + '<td><button type="button" class="details-btn" data-index="' + row.index + '">详情</button></td>'
      + '</tr>';
  }

  function renderTable() {
    var rows = core.rowsForPage(state);
    if (!rows.length) {
      els.body.innerHTML = '<tr><td colspan="8" class="empty">没有符合筛选条件的行。</td></tr>';
    } else {
      els.body.innerHTML = rows.map(rowHtml).join('');
    }
    var selectedOnPage = rows.filter(function (row) { return row.selected; }).length;
    els.pageCheckbox.disabled = !rows.length;
    els.pageCheckbox.checked = rows.length > 0 && selectedOnPage === rows.length;
    els.pageCheckbox.indeterminate = selectedOnPage > 0 && selectedOnPage < rows.length;
  }

  function renderPager() {
    var pages = core.pageCount(state);
    var filtered = core.filterRows(state);
    els.pageLabel.textContent = '第 ' + state.page + ' / ' + pages + ' 页 · 共 ' + filtered.length + ' 行';
    els.pagePrev.disabled = state.page <= 1;
    els.pageNext.disabled = state.page >= pages;
    var start = Math.max(1, state.page - 2);
    var end = Math.min(pages, start + 4);
    start = Math.max(1, end - 4);
    var buttons = [];
    for (var page = start; page <= end; page += 1) {
      buttons.push('<button type="button" data-page="' + page + '"'
        + (page === state.page ? ' class="active"' : '') + '>' + page + '</button>');
    }
    els.pageNumbers.innerHTML = buttons.join('');
  }

  function renderSummary() {
    var submission = core.collectSubmission(state);
    els.countApprove.textContent = submission.counts.approve || 0;
    els.countReoptimize.textContent = submission.counts.reoptimize || 0;
    els.countReject.textContent = submission.counts.reject || 0;
    els.selectedCount.textContent = core.selectedRows(state).length;
    els.selectFiltered.textContent = '全选筛选结果（' + core.filterRows(state).length + ' 行）';
    els.filterCount.textContent = core.filterRows(state).length + ' / ' + state.rows.length + ' 行';
  }

  function renderAll() {
    metrics();
    renderTable();
    renderPager();
    renderSummary();
  }

  function resetFilters() {
    state.filters = { search: '', status: 'all', risk: 'all', market: 'all' };
    state.page = 1;
    els.search.value = '';
    els.statusFilter.value = 'all';
    els.riskFilter.value = 'all';
    els.marketFilter.value = 'all';
    renderAll();
  }

  function openDrawer(index) {
    var row = core.getRow(state, index);
    if (!row) return;
    editingIndex = row.index;
    els.drawerHeading.textContent = '#' + row.index + ' · ' + row.sku + ' · ' + row.country;
    els.drawerSub.textContent = '状态 ' + row.status + ' · 分数 ' + (
      row.score && row.score.total !== undefined ? row.score.total : '—'
    );
    els.drawerTitle.value = row.title;
    els.drawerTags.value = row.tags.join(', ');
    document.querySelectorAll('[data-listing-field]').forEach(function (input) {
      input.value = row.listingValues[input.dataset.listingField] || '';
    });
    var productSelect = document.getElementById('drawer-listing-product_type');
    var productValue = row.listingValues.product_type || '';
    var hasProductOption = Array.prototype.some.call(productSelect.options, function (option) {
      return option.value === productValue;
    });
    if (productValue && !hasProductOption) {
      var customOption = document.createElement('option');
      customOption.value = productValue;
      customOption.textContent = productValue;
      productSelect.appendChild(customOption);
    }
    productSelect.value = productValue;
    els.drawerAck.checked = Boolean(row.review_ack);
    els.drawerAck.disabled = !row.requires_review_ack;
    els.drawerAckWrap.classList.toggle('disabled', !row.requires_review_ack);
    els.drawerGaps.innerHTML = (row.gaps || []).length
      ? row.gaps.map(function (gap) { return '<li>' + esc(gap.reason || gap.code) + '</li>'; }).join('')
      : '<li>无</li>';
    els.drawerScore.textContent = JSON.stringify(row.score || {}, null, 2);
    var screening = row.screening || {};
    var screeningCounts = screening.counts || {};
    var screeningDecisions = screening.decisions || {};
    var passedEntries = Array.isArray(screening.passed) ? screening.passed : [];
    var allowCount = screeningDecisions.allow !== undefined
      ? Number(screeningDecisions.allow)
      : passedEntries.filter(function (item) { return item && item.decision === 'allow'; }).length;
    var noneCount = screeningDecisions.none !== undefined
      ? Number(screeningDecisions.none)
      : passedEntries.filter(function (item) { return item && item.decision !== 'allow'; }).length;
    var blockedWords = ((screening.blocked || []).concat((row.draft_screening || {}).blocked || []))
      .map(function (item) { return item && item.word; }).filter(Boolean);
    var reviewWords = ((screening.review || []).concat((row.draft_screening || {}).review || []))
      .map(function (item) { return item && item.word; }).filter(Boolean);
    var noMarketRules = (row.rule_coverage || {}).status === 'no_market_rules';
    var ruleMeta = '规则未命中词 ' + noneCount
      + ' · 人工复核词 ' + (screeningCounts.review || 0)
      + ' · 拦截词 ' + (screeningCounts.blocked || 0);
    ruleMeta = noMarketRules
      ? ruleMeta + ' · 安全词库命中词 ' + allowCount
      : '安全词库通过词 ' + allowCount + ' · ' + ruleMeta;
    var ruleMetaEl = document.getElementById('drawer-rule-meta');
    var ruleWarningEl = document.getElementById('drawer-rule-warning');
    ruleMetaEl.textContent = ruleMeta;
    document.getElementById('drawer-rule-words').textContent =
      '拦截词：' + (blockedWords.join('、') || '无')
      + '；年龄限制/警示语词：' + (reviewWords.join('、') || '无');
    ruleWarningEl.hidden = !noMarketRules;
    ruleWarningEl.textContent = noMarketRules
      ? '该市场无规则，仅为规则未命中；不要把“规则未命中”当成已经通过规则审查。'
      : '';
    ['ce_declaration', 'ukca_declaration'].forEach(function (field) {
      var text = row.prescribed_by_field[field];
      var pre = document.getElementById('drawer-prescribed-' + field);
      var button = document.querySelector('[data-restore-field="' + field + '"]');
      pre.textContent = text === undefined ? '（本行没有规定原文）' : text;
      button.disabled = text === undefined;
    });
    els.drawerHint.className = 'drawer-hint';
    els.scrim.hidden = false;
    els.drawer.classList.add('open');
    els.drawer.setAttribute('aria-hidden', 'false');
    document.body.classList.add('drawer-open');
    updateDrawerGuard();
    els.drawerTitle.focus();
  }

  function closeDrawer() {
    editingIndex = null;
    els.drawer.classList.remove('open');
    els.drawer.setAttribute('aria-hidden', 'true');
    els.scrim.hidden = true;
    document.body.classList.remove('drawer-open');
  }

  function drawerPatch() {
    var listing = {};
    document.querySelectorAll('[data-listing-field]').forEach(function (input) {
      listing[input.dataset.listingField] = input.value;
    });
    return {
      title: els.drawerTitle.value,
      tags: els.drawerTags.value,
      review_ack: els.drawerAck.checked,
      listing: listing
    };
  }

  function mergedRow(row, patch) {
    var copy = Object.assign({}, row);
    copy.listingValues = Object.assign({}, row.listingValues, patch.listing);
    return copy;
  }

  function updateDrawerGuard() {
    if (editingIndex === null) return;
    var row = core.getRow(state, editingIndex);
    var patch = drawerPatch();
    var hard = core.hardIssue(mergedRow(row, patch));
    var ackMissing = row.requires_review_ack && !patch.review_ack;
    els.drawerApprove.disabled = Boolean(hard) || ackMissing;
    if (hard) {
      els.drawerHint.textContent = hard + '。硬规则不能由页面批准放行。';
      els.drawerHint.className = 'drawer-hint err';
    } else if (ackMissing) {
      els.drawerHint.textContent = '该行含年龄限制/警示语，必须显式勾选确认后才能批准。';
      els.drawerHint.className = 'drawer-hint err';
    } else {
      els.drawerHint.textContent = '保存只改本地状态，不写结果文件、不提交；仍需点击底部“提交确认结果”。';
      els.drawerHint.className = 'drawer-hint';
    }
  }

  function saveDrawer(action) {
    if (editingIndex === null) return;
    var row = core.getRow(state, editingIndex);
    var patch = drawerPatch();
    if (action === 'approve') {
      var hard = core.hardIssue(mergedRow(row, patch));
      if (hard) {
        els.drawerHint.textContent = hard + '。硬规则不能由页面批准放行。';
        els.drawerHint.className = 'drawer-hint err';
        return;
      }
      if (row.requires_review_ack && !patch.review_ack) {
        els.drawerHint.textContent = '该行含年龄限制/警示语，必须显式勾选确认后才能批准。';
        els.drawerHint.className = 'drawer-hint err';
        return;
      }
    }
    core.updateRow(state, row.index, Object.assign({}, patch, { action: action }));
    closeDrawer();
    renderAll();
    setBatchMessage(
      action === 'approve'
        ? '第 ' + row.index + ' 行已保存并设为批准（本地状态，尚未提交）。'
        : '第 ' + row.index + ' 行已保存并设为退回重写（本地状态，尚未提交）。',
      'ok'
    );
  }

  els.search.addEventListener('input', function (event) {
    state.filters.search = event.target.value;
    state.page = 1;
    renderAll();
  });
  els.statusFilter.addEventListener('change', function (event) {
    state.filters.status = event.target.value;
    state.page = 1;
    renderAll();
  });
  els.riskFilter.addEventListener('change', function (event) {
    state.filters.risk = event.target.value;
    state.page = 1;
    renderAll();
  });
  els.marketFilter.addEventListener('change', function (event) {
    state.filters.market = event.target.value;
    state.page = 1;
    renderAll();
  });
  els.resetFilters.addEventListener('click', resetFilters);
  document.querySelectorAll('.metric').forEach(function (button) {
    button.addEventListener('click', function () {
      state.filters.status = button.dataset.statusFilter;
      state.page = 1;
      els.statusFilter.value = state.filters.status;
      renderAll();
    });
  });
  els.selectFiltered.addEventListener('click', function () {
    var count = core.selectAllFiltered(state);
    renderAll();
    setBatchMessage('已选中当前筛选结果的全部 ' + count + ' 行（含其他页）；切换筛选不会丢失已选。', 'ok');
  });
  document.getElementById('batch-clear').addEventListener('click', function () {
    var count = core.clearSelection(state);
    renderAll();
    setBatchMessage('已清除全部 ' + count + ' 行的选择。', '');
  });
  document.getElementById('batch-approve').addEventListener('click', function () {
    if (!core.selectedRows(state).length) {
      setBatchMessage('还没有选中任何行。', 'err');
      return;
    }
    var result = core.batchApprove(state);
    var parts = ['已将 ' + result.approved.length + ' 行设为批准。'];
    if (result.skipped.length) {
      var hard = result.skipped.filter(function (item) { return item.kind === 'hard'; });
      var ack = result.skipped.filter(function (item) { return item.kind === 'ack'; });
      parts.push('跳过 ' + result.skipped.length + ' 行');
      if (hard.length) parts.push('其中 ' + hard.length + ' 行硬规则失败');
      if (ack.length) parts.push('其中 ' + ack.length + ' 行需先勾选年龄确认');
      parts.push('原因：' + result.skipped.slice(0, 8).map(function (item) {
        return '#' + item.index + ' ' + item.reason;
      }).join('；'));
      if (result.skipped.length > 8) parts.push('等 ' + result.skipped.length + ' 行');
      parts.push('这些行不会因为点批准而绕过服务端硬规则。');
    }
    renderAll();
    setBatchMessage(parts.join(' '), result.skipped.length ? 'err' : 'ok');
  });
  document.getElementById('batch-reoptimize').addEventListener('click', function () {
    if (!core.selectedRows(state).length) {
      setBatchMessage('还没有选中任何行。', 'err');
      return;
    }
    var result = core.batchReoptimize(state);
    renderAll();
    setBatchMessage('已将 ' + result.changed.length + ' 行设为退回重写（本地状态）。', 'ok');
  });
  document.getElementById('batch-reject').addEventListener('click', function () {
    if (!core.selectedRows(state).length) {
      setBatchMessage('还没有选中任何行。', 'err');
      return;
    }
    var count = core.selectedRows(state).length;
    if (!window.confirm('确定把选中的 ' + count + ' 行设为拒绝？这只改本地状态，提交后才会写入结果。')) return;
    var result = core.batchReject(state);
    renderAll();
    setBatchMessage('已将 ' + result.changed.length + ' 行设为拒绝（本地状态）。', 'ok');
  });
  document.getElementById('batch-fill').addEventListener('click', function () {
    if (!core.selectedRows(state).length) {
      setBatchMessage('还没有选中任何行。', 'err');
      return;
    }
    var result = core.batchFillPrescribed(state);
    var fields = result.filled.reduce(function (total, item) { return total + item.fields; }, 0);
    var message = '已为 ' + result.filled.length + ' 行填入 ' + fields + ' 处规定原文（原样写入，不改判定）。';
    if (result.skipped.length) message += ' ' + result.skipped.length + ' 行没有规定原文，已跳过。';
    renderAll();
    setBatchMessage(message, result.filled.length ? 'ok' : 'err');
  });
  document.getElementById('batch-ack').addEventListener('click', function () {
    if (!core.selectedRows(state).length) {
      setBatchMessage('还没有选中任何行。', 'err');
      return;
    }
    var result = core.batchAck(state);
    var message = '已勾选 ' + result.acked.length + ' 行的年龄确认。';
    if (result.skipped.length) message += ' ' + result.skipped.length + ' 行不需要年龄确认，已跳过。';
    message += ' 仍需点击底部提交。';
    renderAll();
    setBatchMessage(message, result.acked.length ? 'ok' : 'err');
  });

  els.pageCheckbox.addEventListener('change', function () {
    core.setPageSelection(state, els.pageCheckbox.checked);
    renderAll();
  });
  els.body.addEventListener('change', function (event) {
    var target = event.target;
    var tr = target.closest('tr[data-index]');
    if (!tr) return;
    var index = Number(tr.dataset.index);
    if (target.classList.contains('row-select')) {
      core.setSelected(state, index, target.checked);
      renderAll();
    } else if (target.classList.contains('row-action')) {
      core.setAction(state, index, target.value);
      renderSummary();
      metrics();
    }
  });
  els.body.addEventListener('click', function (event) {
    var button = event.target.closest('.details-btn');
    if (button) openDrawer(Number(button.dataset.index));
  });
  els.pagePrev.addEventListener('click', function () {
    if (state.page > 1) {
      state.page -= 1;
      renderTable();
      renderPager();
    }
  });
  els.pageNext.addEventListener('click', function () {
    if (state.page < core.pageCount(state)) {
      state.page += 1;
      renderTable();
      renderPager();
    }
  });
  els.pageNumbers.addEventListener('click', function (event) {
    var button = event.target.closest('button[data-page]');
    if (!button) return;
    state.page = Number(button.dataset.page);
    renderTable();
    renderPager();
  });

  document.querySelectorAll('[data-restore-field]').forEach(function (button) {
    button.addEventListener('click', function () {
      if (editingIndex === null) return;
      var row = core.getRow(state, editingIndex);
      var field = button.dataset.restoreField;
      var text = row.prescribed_by_field[field];
      if (text === undefined) return;
      var input = document.querySelector('[data-listing-field="' + field + '"]');
      input.value = text;
      updateDrawerGuard();
    });
  });
  document.querySelectorAll('[data-listing-field]').forEach(function (input) {
    input.addEventListener('input', updateDrawerGuard);
    input.addEventListener('change', updateDrawerGuard);
  });
  els.drawerAck.addEventListener('change', updateDrawerGuard);
  els.drawerTitle.addEventListener('input', updateDrawerGuard);
  els.drawerTags.addEventListener('input', updateDrawerGuard);
  els.drawerClose.addEventListener('click', closeDrawer);
  els.scrim.addEventListener('click', closeDrawer);
  els.drawerApprove.addEventListener('click', function () { saveDrawer('approve'); });
  els.drawerReoptimize.addEventListener('click', function () { saveDrawer('reoptimize'); });
  document.addEventListener('keydown', function (event) {
    if (event.key === 'Escape') {
      if (!els.hardModal.hidden) {
        els.hardModal.hidden = true;
        pendingHardSubmission = null;
      } else if (els.drawer.classList.contains('open')) {
        closeDrawer();
      }
    }
  });

  function showHardModal(submission) {
    pendingHardSubmission = submission;
    els.hardList.innerHTML = submission.hardApprovals.map(function (item) {
      return '<li>#' + item.index + ' · ' + esc(item.sku) + '：' + esc(item.reason) + '</li>';
    }).join('');
    els.hardModal.hidden = false;
  }

  function hideHardModal() {
    els.hardModal.hidden = true;
    pendingHardSubmission = null;
  }

  function postSubmission(submission) {
    setStatus('正在提交…', '');
    els.submit.disabled = true;
    fetch('/api/submit', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Shelfcheck-Token': TOKEN },
      body: JSON.stringify({ token: TOKEN, rows: submission.rows })
    }).then(function (response) {
      return response.json().catch(function () { return {}; }).then(function (data) {
        if (!response.ok) throw new Error(data.error || ('HTTP ' + response.status));
        return data;
      });
    }).then(function () {
      setStatus('已保存。可以关闭本页，回到对话继续。', 'ok');
      setBatchMessage('结果已提交，共写入 ' + submission.rows.length + ' 行。', 'ok');
    }).catch(function (error) {
      els.submit.disabled = false;
      setStatus('提交失败：' + error.message, 'err');
    });
  }

  els.submit.addEventListener('click', function () {
    var submission = core.collectSubmission(state);
    if (!submission.rows.length) {
      setStatus('还没有选择任何行的处理方式。', 'err');
      return;
    }
    if (submission.hardApprovals.length) {
      showHardModal(submission);
      return;
    }
    var message = '将提交 ' + submission.rows.length + ' 行：批准 '
      + submission.counts.approve + ' · 退回 ' + submission.counts.reoptimize
      + ' · 拒绝 ' + submission.counts.reject + '。硬规则和上架信息仍会由程序重新校验。继续？';
    if (!window.confirm(message)) return;
    postSubmission(submission);
  });

  els.hardChange.addEventListener('click', function () {
    if (!pendingHardSubmission) return;
    var indexes = pendingHardSubmission.hardApprovals.map(function (item) { return item.index; });
    indexes.forEach(function (index) { core.setAction(state, index, 'reoptimize'); });
    hideHardModal();
    renderAll();
    setBatchMessage('已将 ' + indexes.length + ' 行硬规则失败行改为退回重写，请确认后再次提交。', 'ok');
  });
  els.hardKeep.addEventListener('click', function () {
    if (!pendingHardSubmission) return;
    var submission = pendingHardSubmission;
    hideHardModal();
    postSubmission(submission);
  });
  els.hardCancel.addEventListener('click', hideHardModal);

  renderAll();
  setBatchMessage('批量操作只改本地选择和处理方式；未点击底部提交不会写入结果文件。', '');
})();
</script>
</body>
</html>"""


_REVIEW_PLACEHOLDER_RE = re.compile(
    r"__(TOKEN_JSON|ROWS_JSON|BATCH_ID|THRESHOLD|MAX_RETRIES|INSTRUCTIONS)__"
)


def _render_review(payload: dict[str, Any]) -> str:
    values = {
        "TOKEN_JSON": json.dumps(str(payload.get(TOKEN_FIELD) or "")),
        "ROWS_JSON": _json_for_script(payload.get("rows") or []),
        "BATCH_ID": _e(payload.get("batch_id")),
        "THRESHOLD": _e(payload.get("threshold")),
        "MAX_RETRIES": _e(payload.get("max_retries")),
        "INSTRUCTIONS": _e(payload.get("instructions")),
    }
    # Substitute once so a title containing a placeholder-like string cannot
    # be rewritten by a later replacement inside the injected JSON block.
    return _REVIEW_PLACEHOLDER_RE.sub(
        lambda match: values[match.group(1)], _REVIEW_TEMPLATE
    )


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
