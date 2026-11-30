# Shelfcheck

**Local-first SKU compliance pre-check for cross-border e-commerce — Excel/CSV in, audited export out.**

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue?logo=python)](https://www.python.org/)
[![Dependencies](https://img.shields.io/badge/dependencies-filelock%20%7C%20openpyxl-lightgrey)]()
[![License](https://img.shields.io/badge/license-see%20LICENSE-green)](LICENSE)

Shelfcheck is a local-only CLI skill that screens marketplace SKU spreadsheets for banned terms, validates listing compliance fields, applies a fixed scoring rubric, and exports an audited file after human confirmation. It is built for **DE / FR / UK** marketplace pre-checks and runs entirely on your machine — no cloud service, no vector database, no persistent server.

> [!IMPORTANT]
> Shelfcheck performs **pre-checks**, not certification. Hard-rule failures cannot be waived by score, human approval, or skip. See [Rules & Safety](#rules--safety).

**Contents:** [Quick Start](#quick-start) · [Workflow](#workflow) · [Commands](#commands) · [Rules & Safety](#rules--safety) · [Testing](#testing) · [Project Structure](#project-structure)

## Quick Start

**Requirements:** Python 3.10+, `filelock`, `openpyxl`. Nothing else.

```bash
git clone https://github.com/Wyulng/shelfcheck.git
cd shelfcheck
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
python -m pip install -r requirements.txt
```

**Minimal run** — initialize a batch, confirm setup, and let `run` advance deterministic steps until a model or human decision is required:

```bash
python -m shelfcheck init \
  --file /absolute/path/to/sku.xlsx \
  --workspace /absolute/path/to/.shelfcheck-runs/batch-1 \
  --threshold 70 --max-retries 2 \
  --open-setup

# After submitting the local setup confirmation page:
python -m shelfcheck apply-confirmation --workspace /absolute/path/to/.shelfcheck-runs/batch-1 --stage setup

python -m shelfcheck run --workspace /absolute/path/to/.shelfcheck-runs/batch-1
```

`run` stops and returns a `next` action when competitor lookup, draft generation, human review, or export is needed. It never writes titles on your behalf or approves rows automatically.

If column headers don't match the expected names, add a manual mapping:

```bash
python -m shelfcheck init \
  --file /absolute/path/to/sku.xlsx \
  --workspace /absolute/path/to/.shelfcheck-runs/batch-1 \
  --mapping '{"sku":"货号","description":"商品描述","country":"目标市场"}'
```

## Workflow

Shelfcheck processes rows through seven stages. Every stage emits a JSON object with `ok`, `code`, and `next` fields.

| Stage | What happens | Hard boundary |
|---|---|---|
| **1. Read** | Parses Excel/CSV, detects common CN/EN column names, supports manual mapping | Fails with exit code `2`; no half-created batch |
| **2. Screen terms** | Queries external word sources, filters banned terms, flags age-restricted and warning-required terms for DE/FR/UK | ES/IT/NL are explicitly marked **“no rule file — rule miss, not clearance”** |
| **3. Check listing fields** | Validates DE LUCID, FR EPR/SYDEREP, responsible-person info, batch traceability, customs code, CE/UKCA phrasing | Missing or incorrect fields cannot be offset by score |
| **4. Draft & score** | Applies a fixed rubric to title and tags; **the model does not assign scores** | Banned terms or hard-rule failures block the row |
| **5. Human review** | Local page on `127.0.0.1` collects per-row confirmation and edits | Re-screens, re-checks, and re-scores after any manual edit |
| **6. Confirm setup** | Collects batch settings before processing starts | Silence is not consent — processing does not begin until confirmed or explicitly skipped |
| **7. Export** | Writes a timestamped file; old exports are never overwritten | Only hard-rule-passed, complete, confirmed rows are exported |

Recovery is supported mid-batch:

```bash
python -m shelfcheck resume --workspace <WS>
python -m shelfcheck rerun  --workspace <WS> --rows 2,5 --from-step draft
```

`resume` continues from the recorded failed step. `rerun` resets only the specified rows. Valid `--from-step` values: `draft` (default), `word_sources`, `competitors`.

## Commands

Every command outputs a single JSON object. On failure, inspect `ok`, `code`, `error`, and `details`. **Never print `.env`, secrets, or page tokens into conversations or logs.**

<details>
<summary><strong>Full command reference</strong> (click to expand)</summary>

| Command | Purpose |
|---|---|
| `init` | Read spreadsheet, validate schema, create batch state |
| `setup-page` | Prepare and open the local setup confirmation page |
| `apply-confirmation` | Apply setup or review results submitted via page or conversation |
| `skip-setup` / `skip-review` | Record an explicit user skip |
| `next` | Return the next action to execute |
| `progress` / `status` | Inspect per-row state, score, retries, and missing items |
| `run` | Advance all deterministic steps; stop at model or human decisions |
| `competitors` | Record competitor reference JSON for a row; failures can be warnings |
| `sources` | Query external word sources or import candidate seeds |
| `draft` | Submit title/tags; re-screen, re-check, re-score |
| `review-page` | Prepare and open the per-row human review page |
| `export` | Write a timestamped export file |
| `rerun` | Reset and re-run specified rows only |
| `resume` | Continue from the recorded failed step |

</details>

## Rules & Safety

Shelfcheck is designed around one principle: **hard rules are not negotiable.**

- **Rule locations.** Term rules live in `backend/services/rule_manager.py`; listing-field rules live in `backend/services/listing_compliance.py`. The skill reads these rules and does not maintain a second rule set.
- **Market coverage is honest.** `ES`, `IT`, and `NL` have no term-rule files. Results are explicitly labeled **“this market has no rule file — rule miss only”**; a rule miss is never reported as “passed rule review.”
- **Human edits do not bypass checks.** After manual changes, the row is re-screened, re-checked, and re-scored. Hard-rule failures cannot be overridden by human approval or skip.
- **Local-only by default.** Pages, state, and caches are written only to the local workspace. State files use `filelock` to prevent concurrent corruption.
- **Confirmation page accepts only local JSON POSTs** with a one-time token and an exact `Origin` match (`http://127.0.0.1:<port>`). Cross-site simple requests are rejected.
- **Export neutralizes formula injection** — text starting with `=`, `+`, `-`, or `@` is written as plain text.
- **Banned terms cannot enter any export path**, regardless of score, retry, skip, or manual approval.

## Testing

```bash
python -m unittest discover -s tests -v
```

Tests use only the standard library. Coverage includes confirmation-page token/Origin validation, export formula protection, FR EPR/SYDEREP format checks, word-pool Top-N and cleanup, score calibration, no-rule market labeling, state file locking, `rank_score`, word-source caching and timeout, and `run` orchestration.

## Project Structure

```
shelfcheck/
├── README.md
├── LICENSE
├── requirements.txt
├── SKILL.md                         # Skill specification
├── agent.md                         # Model-facing instructions
├── CLAUDE.md                        # Identical to agent.md
├── references/
│   ├── command-reference.md         # Full command and parameter reference
│   ├── compliance-rules.md          # Rules, EPR formats, market coverage
│   └── batch-workflow.md            # Guidance for large batches
├── scripts/
│   └── selfcheck.sh                 # Thin wrapper around existing unit tests
├── assets/                          # Example confirmation JSON files
├── backend/
│   ├── services/
│   │   ├── rule_manager.py          # Term-rule layer
│   │   └── listing_compliance.py    # Listing-field rule layer
│   ├── collectors/countries.py      # Market constants
│   └── data/rules/                  # Rule JSON files
├── shelfcheck/                      # Skill package
└── tests/                           # Plugin tests
```

---

# Shelfcheck

**本地优先的跨境电商 SKU 合规预处理工具 — 输入 Excel/CSV，输出经审计的导出文件。**

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue?logo=python)](https://www.python.org/)
[![Dependencies](https://img.shields.io/badge/dependencies-filelock%20%7C%20openpyxl-lightgrey)]()
[![License](https://img.shields.io/badge/license-see%20LICENSE-green)](LICENSE)

Shelfcheck 是一个仅在本地运行的命令行 Skill，用于对电商 SKU 表格做禁词筛查、上架信息合规校验、固定 rubric 打分，并在人工确认后导出带审计信息的文件。它面向 **DE / FR / UK** 市场的合规预处理，完全在你自己的机器上运行——不依赖云服务、向量数据库或常驻服务。

> [!IMPORTANT]
> Shelfcheck 做的是**预处理检查**，不是合规认证。硬规则的失败不能被分数、人工批准或跳过所覆盖。详见 [规则与安全](#规则与安全)。

**目录：** [快速开始](#快速开始) · [工作流](#工作流) · [命令](#命令) · [规则与安全](#规则与安全) · [测试](#测试) · [项目结构](#项目结构)

## 快速开始

**环境要求：** Python 3.10+、`filelock`、`openpyxl`，仅此而已。

```bash
git clone https://github.com/Wyulng/shelfcheck.git
cd shelfcheck
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
python -m pip install -r requirements.txt
```

**最小运行** — 初始化批次、确认设置，然后让 `run` 推进确定性步骤，直到需要模型或人工决策时停下：

```bash
python -m shelfcheck init \
  --file /absolute/path/to/sku.xlsx \
  --workspace /absolute/path/to/.shelfcheck-runs/batch-1 \
  --threshold 70 --max-retries 2 \
  --open-setup

# 提交本地设置确认页后：
python -m shelfcheck apply-confirmation --workspace /absolute/path/to/.shelfcheck-runs/batch-1 --stage setup

python -m shelfcheck run --workspace /absolute/path/to/.shelfcheck-runs/batch-1
```

当需要竞品参考、草稿生成、人工确认或导出时，`run` 会停止并返回一个 `next` 动作。它不会替你写标题，也不会自动批准任何行。

若表格列名与预期不符，可手动映射：

```bash
python -m shelfcheck init \
  --file /absolute/path/to/sku.xlsx \
  --workspace /absolute/path/to/.shelfcheck-runs/batch-1 \
  --mapping '{"sku":"货号","description":"商品描述","country":"目标市场"}'
```

## 工作流

Shelfcheck 按七个阶段逐行处理，每个阶段都输出包含 `ok`、`code`、`next` 字段的 JSON 对象。

| 阶段 | 做什么 | 硬边界 |
|---|---|---|
| **1. 读取** | 解析 Excel/CSV，识别常见中英文列名，支持手动映射 | 失败即退出码 `2`，不留下半成品批次 |
| **2. 词表筛查** | 查询外部词源，过滤禁词，标记 DE/FR/UK 的年龄限制词与需警示语搭配词 | ES/IT/NL 明确标注为 **“该市场无规则文件——仅为规则未命中”** |
| **3. 上架字段检查** | 校验德国 LUCID、法国 EPR/SYDEREP、责任人信息、批次追溯、海关编码、CE/UKCA 表述 | 缺失或错误的字段不能用分数抵消 |
| **4. 草稿与打分** | 用固定 rubric 对标题和标签打分；**模型不参与给分** | 禁词或硬规则失败会阻断该行 |
| **5. 人工确认** | 绑定 `127.0.0.1` 的本地页面逐行收集确认与修改 | 任何人工修改后都会重新筛词、重新检查、重新打分 |
| **6. 确认设置** | 处理开始前收集批次设置 | 沉默不等于同意——未确认或未明确跳过前不开始处理 |
| **7. 导出** | 写出带时间戳的文件，旧文件不覆盖 | 仅导出硬规则通过、信息完整、已确认的行 |

支持批次中途恢复：

```bash
python -m shelfcheck resume --workspace <WS>
python -m shelfcheck rerun  --workspace <WS> --rows 2,5 --from-step draft
```

`resume` 从记录的失败步骤继续；`rerun` 只重置指定行。`--from-step` 可选值：`draft`（默认）、`word_sources`、`competitors`。

## 命令

所有命令都输出单个 JSON 对象。失败时请检查 `ok`、`code`、`error` 和 `details`。**切勿把 `.env`、密钥或页面 token 打印到对话或日志中。**

<details>
<summary><strong>完整命令参考</strong>（点击展开）</summary>

| 命令 | 用途 |
|---|---|
| `init` | 读取表格、校验表结构、创建批次状态 |
| `setup-page` | 准备并打开本地设置确认页 |
| `apply-confirmation` | 应用通过页面或对话提交的设置或审阅结果 |
| `skip-setup` / `skip-review` | 记录用户显式跳过 |
| `next` | 返回下一个应执行的动作 |
| `progress` / `status` | 查看逐行状态、分数、重试次数与缺失项 |
| `run` | 推进所有确定性步骤，在模型或人工决策处停止 |
| `competitors` | 记录某行的竞品参考 JSON；失败可降级为警告 |
| `sources` | 查询外部词源或导入候选种子词 |
| `draft` | 提交标题/标签，并重新筛词、检查、打分 |
| `review-page` | 准备并打开逐行人工确认页 |
| `export` | 写出带时间戳的导出文件 |
| `rerun` | 仅重置并重跑指定行 |
| `resume` | 从记录的失败步骤继续 |

</details>

## 规则与安全

Shelfcheck 的设计围绕一个原则：**硬规则不可协商。**

- **规则位置。** 词表规则位于 `backend/services/rule_manager.py`；上架字段规则位于 `backend/services/listing_compliance.py`。Skill 读取这些规则，不维护第二套规则。
- **市场覆盖是诚实的。** `ES`、`IT`、`NL` 没有词表规则文件。结果会明确标注为 **“该市场无规则文件——仅为规则未命中”**；规则未命中永远不会被报告为“已通过规则审查”。
- **人工修改不绕过检查。** 手动修改后，该行会重新筛词、重新检查、重新打分。硬规则失败不能被人工批准或跳过覆盖。
- **默认仅本地。** 页面、状态和缓存只写入本地工作区。状态文件使用 `filelock` 防止并发损坏。
- **确认页仅接受本地 JSON POST**，要求一次性 token 且 `Origin` 精确匹配（`http://127.0.0.1:<port>`）。跨站简单请求会被拒绝。
- **导出中和公式注入**——以 `=`、`+`、`-`、`@` 开头的文本按纯文本写入。
- **禁词无法进入任何导出路径**，无论分数、重试、跳过还是人工批准。

## 测试

```bash
python -m unittest discover -s tests -v
```

测试仅使用标准库，覆盖确认页 token/Origin 校验、导出公式防护、法国 EPR/SYDEREP 格式检查、词池 Top-N 与清理、分数校准、无规则市场标注、状态文件加锁、`rank_score`、词源缓存与超时，以及 `run` 编排。

## 项目结构

```
shelfcheck/
├── README.md
├── LICENSE
├── requirements.txt
├── SKILL.md                         # Skill 规范
├── agent.md                         # 面向模型的说明
├── CLAUDE.md                        # 与 agent.md 相同
├── references/
│   ├── command-reference.md         # 完整命令与参数参考
│   ├── compliance-rules.md          # 规则、EPR 格式、市场覆盖
│   └── batch-workflow.md            # 大批量处理指引
├── scripts/
│   └── selfcheck.sh                 # 对现有单元测试的薄封装
├── assets/                          # 示例确认 JSON 文件
├── backend/
│   ├── services/
│   │   ├── rule_manager.py          # 词表规则层
│   │   └── listing_compliance.py    # 上架字段规则层
│   ├── collectors/countries.py      # 市场常量
│   └── data/rules/                  # 规则 JSON 文件
├── shelfcheck/                      # Skill 包
└── tests/                           # 插件测试
```
