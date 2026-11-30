# Shelfcheck 命令参考

所有命令都在仓库根目录执行，并输出一个 JSON 对象。成功时顶层 `ok` 为 `true`；失败时看 `ok`、`code`、`error`、`details`。读表错误退出码为 2，其他工作流/插件错误为 3，未捕获的内部错误为 1。不要打印 `.env`、密钥或页面 token。

工作区（workspace）保存 `batch.json`、逐行状态、确认页文件、缓存和导出。推荐传绝对路径；`init` 不传 `--workspace` 时，默认目录是当前目录下的 `.shelfcheck-runs/<文件名主干>-<YYYYMMDD-HHMMSS>`，文件名中的空格等字符会被替换为 `-`。

## init

```bash
python -m shelfcheck init \
  --file /绝对路径/sku.xlsx \
  --workspace /绝对路径/.shelfcheck-runs/20261129-1 \
  --threshold 70 --max-retries 2 --top-n 20
```

可用参数如下：

| 参数 | 必填 | 说明 |
| --- | --- | --- |
| `--file` | 是 | `.xlsx`、`.xlsm` 或 `.csv` SKU 表。 |
| `--workspace` | 否 | 批次状态目录；默认 `.shelfcheck-runs/<文件>-<时间戳>`。已有批次或非空目录会被拒绝。 |
| `--mapping` | 否 | 列映射 JSON，可传 JSON 字符串、`@文件` 或文件路径。 |
| `--country` | 否 | 整表默认市场；表内国家列优先。只接受支持的六个市场或其常见别名。 |
| `--sheet` | 否 | Excel 工作表名。 |
| `--threshold` | 否 | 分数门槛，0–100，默认 70。 |
| `--max-retries` | 否 | 最多额外重试次数，0–10，默认 2。 |
| `--top-n` | 否 | 候选词池保留数量，1–200，默认 20。 |
| `--auto-queue` / `--no-auto-queue` | 否 | 达标是否自动入队，默认开启。 |
| `--format` | 否 | 导出格式 `xlsx` 或 `csv`；默认跟随输入表。 |
| `--open-setup` | 否 | 创建后立刻准备并打开设置确认页。与 `--skip-setup` 互斥。 |
| `--skip-setup` | 否 | 用户已明确跳过设置确认，采用默认值。不要用它代替确认。 |
| `--port` | 否 | 设置确认页起始端口，默认 5050。 |
| `--no-browser` | 否 | 不自动打开浏览器，但仍返回页面 URL。 |

示例：

```bash
python -m shelfcheck init --file /绝对路径/sku.xlsx \
  --workspace /绝对路径/.shelfcheck-runs/20261129-1 \
  --threshold 70 --max-retries 2 --open-setup

python -m shelfcheck init --file /绝对路径/sku.csv \
  --workspace /绝对路径/.shelfcheck-runs/20261129-2 \
  --mapping '{"sku":"货号","description":"商品描述","country":"目标市场"}' \
  --country DE --top-n 30 --no-auto-queue
```

`--mapping` 可用的键与表头字段：`sku`、`description`、`country`、`title`、`tags`、`category`、`product_type`、`lucid_packaging_registration_number`、`epr_syderep_number`、`responsible_person`、`batch_traceability`、`hs_code`、`ce_declaration`、`ukca_declaration`、`specs`、`material`、`audience`、`color`、`size`。必需列是 `sku`、`description`、`country`，但 `country` 可以由 `--country` 提供默认值。

## setup-page

```bash
python -m shelfcheck setup-page --workspace <workspace> [--port 5050] [--no-browser]
```

准备设置确认页并启动本机服务。返回的 `page.url` 是真实地址；`page.opened: false` 时按 `page.pending` 做对话确认。页面只绑定 `127.0.0.1`。

## review-page

```bash
python -m shelfcheck review-page --workspace <workspace> [--port 5050] [--no-browser]
```

准备所有待确认行并启动本机确认页。当前页面是每行一张卡片；没有待确认行时返回 `opened: false`、`reason: no_review_rows`，不需要打开页面。

## apply-confirmation

```bash
python -m shelfcheck apply-confirmation --workspace <workspace> \
  --stage setup|review [--from-file <确认 JSON>]
```

| 参数 | 说明 |
| --- | --- |
| `--stage` | `setup` 或 `review`，默认 `review`。 |
| `--from-file` | 对话确认结果；省略时读取页面提交的 `confirmation/<stage>.result.json`。值可以是路径、`@路径`、`-`（stdin）或内联 JSON。 |

页面提交结果和对话结果最终都走同一套 `apply_setup_result` / `apply_review_result` 校验。

### setup 结果结构

```json
{
  "action": "confirm",
  "threshold": 70,
  "max_retries": 2,
  "auto_queue": true,
  "export_format": "xlsx"
}
```

- `action`：`confirm` 或 `skip`。缺省按 `confirm` 处理。
- `threshold`：0–100，可选。
- `max_retries`：0–10，可选。
- `auto_queue`：布尔，可选。
- `export_format`：`xlsx` 或 `csv`，可选。

示例文件：`assets/setup.confirmed.example.json`。`action: skip` 只记录跳过并使用当前配置，不会应用其他字段。

### review 结果结构

顶层必须是对象，并带 `rows` 数组：

```json
{
  "rows": [
    {
      "index": 1,
      "action": "approve",
      "title": "<确认后的标题>",
      "tags": ["<标签1>", "<标签2>"],
      "listing": {
        "product_type": "other",
        "lucid_packaging_registration_number": "DE1234567890123",
        "responsible_person": "ACME GmbH, Musterstrasse 1, Berlin",
        "batch_traceability": "LOT-A1",
        "hs_code": "620342"
      },
      "review_ack": true
    }
  ]
}
```

| 字段 | 说明 |
| --- | --- |
| `index` | 整数行号，必须能在当前批次中找到。 |
| `action` | `approve`、`reject`、`reoptimize`；缺省按 `approve` 处理。 |
| `title` | `approve` 时的确认标题；不能为空。 |
| `tags` | `approve` 时的标签数组，也接受逗号分隔字符串；不能为空。 |
| `listing` | `approve` 时的上架字段对象，键使用 `LISTING_FIELDS` 中的字段；缺少的硬字段仍会失败。 |
| `review_ack` | 布尔；页面提示 `requires_review_ack` 时，用户明确确认年龄/警示语后才为 `true`。 |
| `specs`、`material`、`audience`、`color`、`size` | 可选，item 顶层的字符串字段；会覆盖对应商品字段并记入人工修改记录。 |

- `reject`：该行标记为 `rejected`，不导出。
- `reoptimize`：该行退回 `draft`，清空分数和缺项，等待模型重写。
- `approve`：重新筛标题/标签、检查上架信息、重新程序评分；低于门槛可人工放行，硬规则失败仍不能放行。
- 返回的 `applied` 逐项给出结果；某项 `ok: false` 时该行仍在待确认状态，按错误补齐后重新提交。
- 从文件提交不需要页面 token；不要把页面 token 写进对话 JSON。
- 示例文件：`assets/review.confirmed.example.json`。示例中的行号、标题和上架字段需要按当前批次替换。

完整上架字段列表：`product_type`、`lucid_packaging_registration_number`、`epr_syderep_number`、`responsible_person`、`batch_traceability`、`hs_code`、`ce_declaration`、`ukca_declaration`。字段校验细节见 `compliance-rules.md`。

## skip-setup / skip-review

```bash
python -m shelfcheck skip-setup --workspace <workspace> [--reason "用户明确跳过"]
python -m shelfcheck skip-review --workspace <workspace> [--reason "用户明确跳过"]
```

只有用户明确表示跳过时才能调用。`skip-review` 不会让硬规则失败、上架信息缺失或未达门槛且未人工确认的行变得可导出。

## next / progress / status / resume

```bash
python -m shelfcheck next --workspace <workspace>
python -m shelfcheck progress --workspace <workspace>
python -m shelfcheck status --workspace <workspace>
python -m shelfcheck resume --workspace <workspace>
```

- `next`：按工作流顺序返回下一步动作及 `progress` 总览。
- `progress`：返回 `counts`、`export_files` 和每行 `status`、`step`、`score`、`attempts`、`retries_used`、`gaps`、`last_error`。`status` 是同一命令的别名。
- `resume`：只从中断行记录的失败步骤继续，不重跑整批，也不重新查已完成的竞品/词源。

`progress` 只接受 `--workspace`，没有额外的摘要参数；总览直接读返回的 `counts` 和 `rows`。

## competitors

```bash
python -m shelfcheck competitors --workspace <workspace> --row 2 \
  --file /tmp/competitors-row2.json

python -m shelfcheck competitors --workspace <workspace> --row 2 \
  --failed --warning "竞品站点无法访问"
```

| 参数 | 说明 |
| --- | --- |
| `--row` | 行号。 |
| `--file` | 竞品 JSON；可以是数组，或带 `competitors` / `items` / `rows` 数组的对象。`-` 表示从 stdin 读取。 |
| `--failed` | 记录本行检索失败；不会中断整批。 |
| `--warning` | 失败或人工说明。 |

竞品数组示例：

```json
[
  {"title": "Herren Wasserdichte Leichte Wanderschuhe ...", "url": "https://...", "source": "amazon.de"}
]
```

只有 `title` 必需；`url` 和 `source` 可选。插件会重新筛竞品词，不会直接复用竞品原文。

## sources

```bash
python -m shelfcheck sources --workspace <workspace> --row 2 \
  --seeds "wanderschuhe,trail schuhe,outdoor schuhe"

python -m shelfcheck sources --workspace <workspace> --row 2 \
  --candidates-file /tmp/candidates-row2.json
```

| 参数 | 说明 |
| --- | --- |
| `--row` | 行号。 |
| `--seeds` | 逗号分隔的种子词；省略时由商品描述解析。 |
| `--candidates-file` | 助手整理好的候选词 JSON；提供后不再发网络请求。 |
| `--source` | 内置来源，可选 `amazon_suggest` 或 `ebay_suggest`；可重复。 |
| `--timeout` | 单次来源请求超时秒数，默认 5。 |
| `--total-timeout` | 整行词源查询总超时秒数，默认 20。 |

候选词 JSON 可以是数组，或带 `candidates` / `words` / `rows` 数组的对象；每项是字符串，或带 `word`（也接受 `query`）的对象。词源全部为空时行会变成 `paused_no_words`，不要用空词表写标题。

## run

```bash
python -m shelfcheck run --workspace <workspace> [--seeds "词1,词2"] \
  [--max-steps 20] [--no-auto-sources] [--export] \
  [--timeout 5] [--total-timeout 20]
```

推进确定性的步骤，遇到竞品检索、写草稿、人工确认或未要求导出时会停下。`--max-steps` 限制循环次数，默认 20；`--no-auto-sources` 不自动查词源；`--export` 只在所有门槛已满足时尝试导出。`run` 不会写草稿或替用户批准。

## draft

```bash
python -m shelfcheck draft --workspace <workspace> --row 2 \
  --title "<标题>" --tags "<标签1,标签2>" \
  [--model-findings-file /tmp/model-findings.json]
```

| 参数 | 说明 |
| --- | --- |
| `--row` | 行号。 |
| `--title` | 标题，不能为空。 |
| `--tags` | 逗号分隔标签。 |
| `--model-findings-file` | 模型词判断 JSON；只记录，不覆盖规则。 |

模型判断文件可以是数组，或带 `findings` / `model_findings` 数组的对象；每项可含 `word`、`decision`（`allow`/`review`/`block`/`none`）、`reason`。规则禁止或要求复核的结论不会被模型判断放宽。

## export

```bash
python -m shelfcheck export --workspace <workspace> [--format xlsx|csv]
```

只导出硬规则通过、上架信息完整、状态为 `queued` 或 `exported` 的行。还有 `awaiting_review`、`failed` 或 `paused_no_words` 行且未跳过人工确认时，导出会被拒绝。文件名带时间戳；旧文件保留。导出目录是 `<workspace>/exports/`。

## rerun

```bash
python -m shelfcheck rerun --workspace <workspace> --rows 2,5 --from-step draft
```

| 参数 | 说明 |
| --- | --- |
| `--rows` | 必填，逗号分隔行号，例如 `2,5`。 |
| `--from-step` | `draft`（默认）、`word_sources` 或 `competitors`。 |

只重置指定行并与已有导出并存；其他行状态不动。`draft` 保留已查竞品和词；`word_sources` 保留竞品并重查候选词；`competitors` 竞品和词都重来。
