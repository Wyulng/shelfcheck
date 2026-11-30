---
name: shelfcheck
description: This skill should be used when a merchant provides an Excel/CSV SKU table for cross-border e-commerce listings targeting DE, FR, NL, UK, IT, or ES, and needs localized long-tail tag screening, listing-compliance checks (LUCID/EPR/responsible person/batch/HS code/CE/UKCA), deterministic scoring, human confirmation, and timestamped export. It runs as a lightweight local plugin with no external services.
agent_created: true
---

# Shelfcheck 助手插件

Shelfcheck 把一张 SKU 表逐行处理成可导出的标题和标签：查竞品、查外部词源、按目标市场规则筛词、检查上架信息、由插件程序打分；需要人决定时打开本机确认页，最后导出带时间戳的表格。只支持 `DE`、`FR`、`NL`、`UK`、`IT`、`ES`。

插件只复用仓库自带的两层合规能力，不新建第二套规则引擎：

- 词表规则：`backend/services/rule_manager.py` + `backend/data/rules/{de,fr,nl,uk,it,es}.json`
- 上架信息：`backend/services/listing_compliance.py` + `backend/data/rules/listing_requirements.json`

不需要网站、Qdrant、Docker Compose、Keycloak、本地大词库、BM25 或向量检索。

## 什么时候用

出现下面这类请求时用本 skill：

- “帮我跑这张 SKU 表”“批量做上架合规检查”“用 shelfcheck 处理这批货”。
- “按德国/法国/英国等市场筛长尾标签”“检查 LUCID、EPR、责任人、批次、HS code、CE/UKCA”。
- 需要逐行确认、程序评分、人工确认后导出新表格。

下面这些情况不要启动整批流程：

- 用户只是问“CE 原文是什么”“德国包装法有什么要求”这类知识问题。直接回答，或查阅 `references/compliance-rules.md`，不要读表、不要建批次。
- 用户要的是站内搜索优化、Qdrant 召回，或旧管理后台/网站部署。这些不属于本 skill。
- 没有 SKU 表，也不需要导出结果时，不要为了“走完整流程”而建批次。

## 红线

- **打分只能由插件程序做。** 助手不要自己按 rubric 心算分数，也不要把自算的分数写进对话结论、确认 JSON 或导出内容；只使用命令返回的 `score` 和 `scored_by: plugin_program`。
- **硬规则优先于分数，也优先于人工批准。** 禁止词不能写进标题或标签；缺上架信息、格式错误、CE/UKCA 规定原文不对，分数再高、用户再同意也不能通过。
- 外部词源和竞品里的词都必须重新过规则，不能因为“来自平台”或“竞品在用”就当成已合规。
- 年龄限制词、必须搭配警示语的词只能进人工复核，不能自动进入可复用词集。
- **沉默不等于同意。** 设置确认、人工确认都必须收到用户明确提交或明确跳过；页面打不开就用对话确认，不能自己替用户决定。
- 规定措辞（CE/UKCA 等）必须原样使用，不能改写，也不能让模型生成。
- 单行竞品检索失败只记 warning，继续这一行和整批；词源整行为空则暂停该行，不要用空词表编造标题。
- 不要打印 `.env`、密钥或页面 token。

## 先装依赖

```bash
cd /绝对路径/shelfcheck
python -m pip install -r requirements.txt
```

只需要 `filelock` 和 `openpyxl`。所有命令都在仓库根目录执行；`--workspace` 推荐用绝对路径，避免切换目录后找不到状态。`init` 不传 `--workspace` 时默认写入当前目录下的 `.shelfcheck-runs/<文件>-<时间戳>`。

## 核心流程

### 1. 读表，读不了就停

```bash
python -m shelfcheck init \
  --file /绝对路径/sku.xlsx \
  --workspace /绝对路径/.shelfcheck-runs/20261129-1 \
  --threshold 70 --max-retries 2 \
  --open-setup
```

- 列名支持中英文和常见欧洲语言别名；对不上时用 `--mapping` 传 JSON，例如 `{"sku":"货号","description":"商品描述","country":"目标市场"}`。
- 表里没有国家列时用 `--country DE` 给整表默认市场；表内国家列优先。
- 读表失败、找不到必需列、描述为空、国家无法识别时，命令返回 `ok: false`，退出码 2。**立即把原因告诉用户并停止，不创建批次，不开始后续步骤。**
- `init` 成功只创建状态，不开始处理。默认门槛 70、最多再试 2 次、达标自动入队。

### 2. 确认批次运行方式（不能省）

`init --open-setup` 会先准备设置确认页再启动它，页面地址在 `setup_page.url`。也可以单独执行：

```bash
python -m shelfcheck setup-page --workspace /绝对路径/.shelfcheck-runs/20261129-1
```

页面默认端口 `5050`，被占用就顺延到下一个空闲端口，只绑定 `127.0.0.1`。命令返回 `page.url` 时：

1. 在对话里给出真实 URL；
2. 用一两句话说明用户要确认什么：列映射、目标市场、分数门槛、最多再试次数、达标是否自动入队；
3. 等用户在页面提交，或明确说“跳过/用默认值”。

不要只发一句“页面已打开”就继续。页面没启动（返回 `opened: false`）时，把 `pending` 里的内容摘要发到对话，请用户明确回复，再把确认内容写成对象后提交：

```bash
python -m shelfcheck apply-confirmation --workspace <workspace> \
  --stage setup --from-file /tmp/setup.confirmed.json
```

setup 结果接受 `action`（`confirm` 或 `skip`），以及可选的 `threshold`、`max_retries`、`auto_queue`、`export_format`（`xlsx`/`csv`）。先复制 `assets/setup.confirmed.example.json`，按用户确认的值修改后再提交，不要把示例原样当成本批设置。

用户明确跳过时：

```bash
python -m shelfcheck skip-setup --workspace <workspace> --reason "用户明确跳过"
```

未指定的项使用默认值：门槛 70、最多再试 2 次、达标自动入队。**但列映射或表格本身不清楚时仍要停下来问，不能盲跑。**

页面提交后应用：

```bash
python -m shelfcheck apply-confirmation --workspace <workspace> --stage setup
```

### 3. 逐行处理，随时报进度

用 `next` 拿下一步，不要自己猜顺序：

```bash
python -m shelfcheck next --workspace <workspace>
python -m shelfcheck progress --workspace <workspace>
```

`progress` 也以 `status` 作为别名。它返回每行的状态、步骤、分数、尝试次数、重试次数、缺项代码和 `last_error`，是查看总览的入口。

也可以先用 `run` 一键推进确定性步骤，不必每一步都手工调 `next`：

```bash
python -m shelfcheck run --workspace <workspace>
```

`run` 会自动查询外部词源、筛词、从失败步骤恢复；遇到竞品检索、写草稿、人工确认或（未加 `--export` 时的）导出会停下，并把下一步放在返回的 `next` 里。它不会替模型写草稿，也不会替用户批准任何行。

状态含义：

- `pending` / `in_progress`：待处理或正在处理。
- `needs_retry`：分数不够，正在让模型再优化。
- `paused_no_words`：词源为空或没有已通过词，已暂停。
- `awaiting_review`：需要人工确认（分数、年龄/警示词、上架缺项、竞品照搬等）。
- `queued`：可进入待导出队列。
- `exported`：已导出。
- `failed`：步骤异常，按 `last_error` 修；用 `resume` 从失败步骤继续。
- `rejected`：人工拒绝。

每行状态保存在 `rows/0001.json` 这类文件中。进程中断或命令异常后，用：

```bash
python -m shelfcheck resume --workspace <workspace>
```

只从该行记录的失败步骤继续，不重跑整批，也不重新查已经完成的竞品/词源。

### 4. 检索竞品（参考语料）

`next` 返回 `lookup_competitors` 时，用可用的网页搜索工具查目标市场同类商品标题，每个竞品保留标题、URL、来源，存成 JSON：

```json
[
  {"title": "Herren Wasserdichte Leichte Wanderschuhe ...", "url": "https://...", "source": "amazon.de"}
]
```

```bash
python -m shelfcheck competitors --workspace <workspace> --row 2 --file /tmp/competitors-row2.json
```

竞品只是参考，**不要整段照搬**。插件会把竞品里抽出的词重新过规则；照搬过长或与单个竞品标题几乎相同会触发程序扣分和人工复核。

单行检索失败不要中断整批：

```bash
python -m shelfcheck competitors --workspace <workspace> --row 2 \
  --failed --warning "竞品站点无法访问"
```

### 5. 查询指定外部词源

`next` 返回 `query_word_sources` 时，优先用插件内置的 Amazon/eBay 搜索建议适配器：

```bash
python -m shelfcheck sources --workspace <workspace> --row 2 \
  --seeds "wanderschuhe,trail schuhe,outdoor schuhe"
```

也可以把助手自己查到的候选长尾词存成 JSON 后导入：

```bash
python -m shelfcheck sources --workspace <workspace> --row 2 \
  --candidates-file /tmp/candidates-row2.json
```

候选词文件可以直接是数组，也可以是 `{"candidates": [...]}`。词源返回空（或全部失败）时插件会暂停该行，状态是 `paused_no_words`；此时换种子词或其他指定来源，**不能拿空词表编标题**。补到词后再次执行 `sources`。

### 6. 筛词

`sources` 内部自动调用既有规则层。结果分四类：

- `passed`：规则可用词；其中 `allow` 命中安全词库，`none` 只表示规则未命中。
- `review`：年龄限制或必须搭配警示语，不能自动复用，只能进人工确认。
- `blocked`：禁止词，直接丢弃。
- `filtered`：含停用词（包括 `fuer` 这类变音罗马化形式）的 n-gram，直接丢弃。

`none` 不等于人工放行。规则发现（`rule_findings`）和模型判断（`model_findings`）分开保存；模型判断不能把规则禁止改成允许。

候选词池先过滤停用词，再按与商品描述的重合度排序，只保留 Top-N（默认 `N=20`，可用 `init --top-n` 调整）。词源适配器默认单次请求超时 5 秒、整行总超时 20 秒，成功结果缓存到工作区 `.shelfcheck-cache/sources/`，TTL 1 小时。

如果目标市场规则文件是空的（当前 `ES`、`IT`、`NL`），页面和导出会明确标注“该市场无规则，仅为规则未命中”，并把 `none` 与安全词库的 `allow` 分开显示；这不算已通过规则审查。规则文件位置和无规则市场的完整说明见 `references/compliance-rules.md`。

### 7. 基础模型写草稿

`next` 返回 `draft` 时，只能使用返回里的 `passed_words` 和 `competitor_words` 写标题和标签；竞品原文只作参考。标题和标签要覆盖表格已提供的规格、材质、适用人群等信息；表格没提供的不要编。

```bash
python -m shelfcheck draft --workspace <workspace> --row 2 \
  --title "Wasserdichte leichte Wanderschuhe Herren atmungsaktive Trail Sneaker Mesh" \
  --tags "wasserdichte wanderschuhe herren, leichte trail sneaker, trekking schuhe"
```

插件会再次筛草稿、检查上架信息、用固定评分规则打分：

- 草稿含禁止词：拒绝，不会把这段文字写进可导出的标题/标签；可以重写，次数受 `max-retries` 限制。
- 分数低于门槛：返回 `action: optimize` 和 `retries_left`，只要求模型继续优化；达到上限后进人工确认。
- 上架信息缺失/错误：行不能通过，分数不能抵消。
- 所有硬门槛通过、达到门槛且自动入队开启：直接 `queued`。

模型自己的词判断可以单独提交，插件只记录，不覆盖规则：

```bash
python -m shelfcheck draft --workspace <workspace> --row 2 \
  --title "<标题>" --tags "<标签1,标签2>" \
  --model-findings-file /tmp/model-findings.json
```

### 8. 人工确认

`next` 返回 `confirm_review` 时：

```bash
python -m shelfcheck review-page --workspace <workspace>
```

插件会先把待确认行的候选词、草稿、分数、缺项、规定 CE/UKCA 原文写好，再启动页面。当前确认页仍是每行一张卡片；同一批次的多张卡片可以在一个页面里提交。同样在对话里给出真实 URL 和简短说明，等用户提交；**沉默不等于同意**。

页面打不开时，用对话逐行确认，把结果存成 JSON 后提交：

```bash
python -m shelfcheck apply-confirmation --workspace <workspace> \
  --stage review --from-file /tmp/review.confirmed.json
```

确认文件顶层必须是对象，并带 `rows` 数组。每项有 `index`（整数行号）和 `action`（`approve`、`reject` 或 `reoptimize`）。`approve` 项还需要：

- `title`：用户确认后的标题；`tags`：标签数组（字符串也可）。
- `listing`：对象，键使用现有上架字段，例如 `lucid_packaging_registration_number`、`epr_syderep_number`、`responsible_person`、`batch_traceability`、`hs_code`、`product_type`、`ce_declaration`、`ukca_declaration`。
- `review_ack`：布尔值；用户明确确认年龄限制/警示语词后才填 `true`。

代码还接受 item 顶层的 `specs`、`material`、`audience`、`color`、`size`；`reject` 和 `reoptimize` 不需要上述 `approve` 字段。先复制 `assets/review.confirmed.example.json`，按实际行号、标题和上架信息替换，不要把示例当成本批数据。页面提交后的结果文件也由同一套逻辑校验。

提交后插件会重新筛词、重新检查上架信息、重新打分（用户改过的内容也一样）。检查返回的 `applied`：某项 `ok: false` 表示该行仍未通过，仍会留在待确认状态，不要报告成已批准。

- 禁止词、缺失/错误的硬信息仍然不能放行。
- 法国 EPR / SYDEREP 号必须是 15 位 IDU 格式（`FR` + 6 位数字 + `_` + 2 位数字 + 4 位字母或数字，例如 `FR123456_02ABCD`）；代码先去掉首尾空白并转大写，再用 `^FR\d{6}_\d{2}[A-Z0-9]{4}$` 匹配。`123456` 这类值会按格式错误拒绝。
- 年龄限制/警示语词需要用户勾选人工确认。
- 低于门槛的行可以由人工确认放行，但硬规则不行。

用户明确跳过人工确认：

```bash
python -m shelfcheck skip-review --workspace <workspace> --reason "用户明确跳过"
```

跳过只导出已经 `queued` 且硬规则通过的行；硬规则失败、上架信息缺失、未达门槛且未经人工确认的行仍然不会导出。

### 9. 导出

```bash
python -m shelfcheck export --workspace <workspace>
# 或 python -m shelfcheck export --workspace <workspace> --format xlsx
```

- 文件名带时间戳，例如 `shelfcheck_sku_20261129-183000.xlsx`。
- 不覆盖旧文件；同一秒重复导出会追加 `-2`、`-3`。
- 只导出硬规则通过、上架信息完整、已入队或经人工确认的行；禁止词不会出现在导出标题/标签里。
- 默认格式跟输入表一致，可用 `--format` 指定 `xlsx` 或 `csv`。

### 10. 只改几行再导出

```bash
python -m shelfcheck rerun --workspace <workspace> --rows 2,5 --from-step draft
python -m shelfcheck next --workspace <workspace>
# 重新查竞品/词源/写草稿，按 next 的提示走
python -m shelfcheck export --workspace <workspace>
```

`--from-step` 可选：

- `draft`（默认）：保留已查到的竞品和词，只重写草稿、重查上架信息、重新打分。
- `word_sources`：保留竞品，重新查候选词。
- `competitors`：竞品和词都重新来。

只重置指定行，其他行状态和已有导出文件都不动。新导出仍用新时间戳，旧文件保留。

## 大批量

先看 `progress` 的 `counts` 和每行 `status`，再按 `next` 逐行推进；不要为还没到 `draft` 的行预先编标题。待确认行到达后，优先用 `review-page` 在页面里一次提交当前所有待确认卡片，不要在对话里逐行批准。导出前重新看 `progress`，确认没有未处理的 `awaiting_review`/`failed`/`needs_retry`，且硬规则和门槛都已满足。`run` 只是把当前确定性步骤推进到下一个模型/人工节点，不是并行批处理。

完整的大批量检查清单见 `references/batch-workflow.md`。

## 确认页约定

- 只绑定 `127.0.0.1`，绝不绑定 `0.0.0.0`。
- 默认从 `5050` 开始找空闲端口，实际页面 URL 是 `http://127.0.0.1:<实际端口>/?token=<一次性 token>`。
- 页面提交只接受 `application/json`，并要求回传该一次性 token、`Origin` 必须正好是 `http://127.0.0.1:<实际端口>`。
- 先写 `confirmation/<stage>.pending.json` 和 `confirmation/<stage>.html`，再启动服务。
- 用户在页面提交后写 `confirmation/<stage>.result.json`；工作流用 `apply-confirmation` 读取并重新校验。
- 页面启动失败只返回 `opened: false` 和对话确认说明，不抛异常阻断整批。
- 页面只收集用户输入，不直接改导出结果；所有硬规则在应用结果时重新跑。

## 调试与自检

```bash
python -m unittest discover -s tests -v
```

也可以使用薄封装：

```bash
scripts/selfcheck.sh
# 使用临时 venv 时：
PYTHON=/tmp/shelfcheck-venv/bin/python scripts/selfcheck.sh
```

`scripts/selfcheck.sh` 只是调用上面的现有单元测试，不包含另一套用例，也不联网安装依赖；测试数量以当次输出为准。

排查时先看 `progress` 每行的 `last_error` 和 `step`。能从失败步骤恢复就用 `resume`，不要重跑已经完成的竞品、词源或整批；如果某行内容确实要重做，用 `rerun --rows ... --from-step ...` 只重置指定行。

## 与其他能力的边界

本 skill 只做 SKU 表的筛词、合规检查、程序打分、人工确认和导出。用户如果要的是站内搜索优化、Qdrant 召回，或旧的管理后台/网站部署，明确说明这些不属于本 skill，不要用 Shelfcheck 的命令假装能完成。

## 参考文件

- `references/command-reference.md`：常用命令速查、各步骤完整参数和输入 JSON 形状。
- `references/compliance-rules.md`：CE/UKCA 原文用法、法国 EPR/SYDEREP 格式、各国规则文件位置、无规则市场标注。
- `references/batch-workflow.md`：大批量处理和导出前检查。
- `assets/setup.confirmed.example.json`：设置确认的对话提交示例。
- `assets/review.confirmed.example.json`：人工确认页打不开时的对话提交示例。
- `scripts/selfcheck.sh`：现有单元测试的薄封装。
