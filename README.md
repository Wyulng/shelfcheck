# Shelfcheck

## 版本更新

### 2026-11-30

**助手说明文件**（[#1](https://github.com/Wyulng/shelfcheck/pull/1)）

新增了 `agent.md` 和内容完全相同的 `CLAUDE.md`，方便不同助手都能读到插件用法。README 的目录结构里已列出这两个文件，插件本身的行为没有改。

Shelfcheck 是一个面向跨境电商的 SKU 合规优化助手插件。商家给一张 SKU 表，插件逐行筛词、检查上架信息、用固定规则打分，需要人决定时打开本机确认页，最后导出带时间戳的表格。

它只做轻量插件该做的事：不依赖网站、Qdrant、Docker Compose、Keycloak、BM25 或向量检索，也不需要启动任何常驻服务。词表规则和上架信息规则随仓库一起提供，安装两个 Python 依赖即可运行。

## 能做什么

- 读取 Excel/CSV SKU 表，识别常见中英文列名；识别不了时可用列映射 JSON 指定。
- 为目标市场 `DE`、`FR`、`NL`、`UK`、`IT`、`ES` 筛词：禁止词直接丢弃，年龄限制词和必须搭配警示语的词只能进人工复核。
- 检查上架所需信息：德国 LUCID 包装注册号、法国 EPR/SYDEREP 号、责任人、批次追溯、海关编码，以及玩具/电器/防护用品必须原样使用的 CE 或 UKCA 表述。
- 用插件自己的固定 rubric 给标题和标签打分，分数永远由程序计算，不让模型给分。
- 在本机 `127.0.0.1` 打开确认页，收集批次设置和逐行人工确认；页面打不开时可以用对话确认。
- 导出带时间戳的 Excel/CSV；旧文件不覆盖，禁止词不会进入导出内容。

硬规则不能被分数、跳过确认或人工批准覆盖。人工修改标题、标签或上架信息后，插件会重新筛词、重新检查上架信息、重新打分。

## 环境要求

- Python 3.10 或更高版本。
- 只依赖 `filelock` 和 `openpyxl`。

```bash
git clone https://github.com/Wyulng/shelfcheck.git
cd shelfcheck
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

Windows 激活虚拟环境用 `.venv\Scripts\activate`。后面的命令都在仓库根目录执行；`--workspace` 建议使用绝对路径。

## 快速开始

### 1. 读表并创建批次

```bash
python -m shelfcheck init \
  --file /绝对路径/sku.xlsx \
  --workspace /绝对路径/.shelfcheck-runs/20261130-1 \
  --threshold 70 --max-retries 2 \
  --open-setup
```

`init` 只读取并校验表格、创建批次状态，不会自动开始写标题。读表失败时命令返回 `ok: false`，退出码为 2，不会留下半成品批次。

常用参数：

- `--mapping '{"sku":"货号","description":"商品描述","country":"目标市场"}'`：表头对不上时手动映射。
- `--country DE`：整表默认市场；表内的国家列优先。
- `--top-n 20`：候选词按与商品描述的重合度排序后保留的数量，默认 20。
- `--format xlsx|csv`：导出格式，默认跟随输入表。

### 2. 确认批次设置

`--open-setup` 会准备并打开本机确认页。也可以稍后单独执行：

```bash
python -m shelfcheck setup-page --workspace /绝对路径/.shelfcheck-runs/20261130-1
```

确认页只绑定 `127.0.0.1`，默认从 `5050` 开始找空闲端口。命令会在 `page.url` 返回真实地址。确认页收集列映射、目标市场、分数门槛、最多重试次数和是否自动入队；用户提交后执行：

```bash
python -m shelfcheck apply-confirmation --workspace <workspace> --stage setup
```

用户明确表示跳过时：

```bash
python -m shelfcheck skip-setup --workspace <workspace> --reason "用户明确跳过"
```

沉默不等于同意。设置没有确认或明确跳过之前，插件不会开始处理行。

### 3. 推进逐行流程

```bash
python -m shelfcheck next --workspace <workspace>
python -m shelfcheck progress --workspace <workspace>
```

也可以先用 `run` 一键推进所有确定性步骤：

```bash
python -m shelfcheck run --workspace <workspace>
```

`run` 会自动查询外部词源、筛词、从失败步骤恢复，但会在这些地方停下并把下一步放进返回的 `next`：

- 需要检索竞品时；
- 需要基础模型写草稿时；
- 需要人工确认时；
- 所有门槛都满足但没加 `--export` 时（导出这一步也会停）。

它不会替模型写标题，也不会替用户批准任何一行。加 `--export` 只会在所有门槛已经满足时自动导出，不会绕过任何硬规则。

### 4. 竞品与词源

`next` 返回 `lookup_competitors` 时，用可用的搜索工具查目标市场同类商品标题，把结果存成 JSON：

```json
[
  {"title": "Herren Wasserdichte Leichte Wanderschuhe ...", "url": "https://...", "source": "amazon.de"}
]
```

```bash
python -m shelfcheck competitors --workspace <workspace> --row 2 --file /tmp/competitors-row2.json
```

单行检索失败只记 warning，不中断整批：

```bash
python -m shelfcheck competitors --workspace <workspace> --row 2 \
  --failed --warning "竞品站点无法访问"
```

`next` 返回 `query_word_sources` 时，可以查内置的 Amazon/eBay 搜索建议，也可以导入助手自己查到的候选词：

```bash
python -m shelfcheck sources --workspace <workspace> --row 2 \
  --seeds "wanderschuhe,trail schuhe,outdoor schuhe"

python -m shelfcheck sources --workspace <workspace> --row 2 \
  --candidates-file /tmp/candidates-row2.json
```

词源全部为空时该行会暂停为 `paused_no_words`，不能用空词表编标题。补到词后重新执行 `sources` 或 `resume`。

### 5. 写草稿并打分

`next` 返回 `draft` 时，只使用它给出的 `passed_words` 和 `competitor_words` 写标题和标签；表格没提供的规格、材质、人群不要编。

```bash
python -m shelfcheck draft --workspace <workspace> --row 2 \
  --title "Wasserdichte leichte Wanderschuhe Herren atmungsaktive Trail Sneaker Mesh" \
  --tags "wasserdichte wanderschuhe herren, leichte trail sneaker, trekking schuhe"
```

提交后插件会重新筛草稿、检查上架信息并用固定 rubric 打分。禁止词、缺失或错误的上架信息、不正确的 CE/UKCA 原文不会被分数抵消；分数不够可以按返回的 `retries_left` 继续优化，或用 `rerun` 重跑指定行。

### 6. 人工确认

`next` 返回 `confirm_review` 时：

```bash
python -m shelfcheck review-page --workspace <workspace>
```

页面会列出候选词、草稿、分数、缺项和规定原文。用户可以直接改标题、标签和上架信息，也可以退回重写。提交后执行：

```bash
python -m shelfcheck apply-confirmation --workspace <workspace> --stage review
```

页面打不开时，用对话收集同样的内容，存成 JSON 后加 `--from-file /tmp/review.confirmed.json` 提交。用户明确跳过人工确认时用 `skip-review`；跳过只影响已经满足硬规则的行。

### 7. 导出

```bash
python -m shelfcheck export --workspace <workspace>
# 或指定格式
python -m shelfcheck export --workspace <workspace> --format xlsx
```

导出文件例如 `shelfcheck_sku_20261130-183000.xlsx`。只导出硬规则通过、上架信息完整、已入队或经人工确认的行。同一秒重复导出会追加 `-2`、`-3`，旧文件保留。

### 中断后恢复与局部重跑

```bash
python -m shelfcheck resume --workspace <workspace>
python -m shelfcheck rerun --workspace <workspace> --rows 2,5 --from-step draft
```

`resume` 只从各行记录的失败步骤继续，不重跑整批。`rerun` 只重置指定行；`--from-step` 可选 `draft`（默认）、`word_sources`、`competitors`。重跑后按 `next` 的提示继续，导出仍会生成新时间戳文件。

## 常用命令

| 命令 | 作用 |
| --- | --- |
| `init` | 读取并校验 SKU 表，创建批次 |
| `setup-page` | 准备并打开批次设置确认页 |
| `apply-confirmation` | 应用确认页或对话提交的结果 |
| `skip-setup` / `skip-review` | 用户明确跳过设置或人工确认 |
| `next` | 返回下一步应执行的动作 |
| `progress` / `status` | 查看每行状态、分数、重试和缺项 |
| `run` | 一键推进确定性步骤，遇到模型或人工决策时停下 |
| `competitors` | 记录某行的竞品参考，失败可记 warning |
| `sources` | 查询外部词源或导入候选词 |
| `draft` | 提交标题和标签，重新筛词、检查、打分 |
| `review-page` | 准备并打开逐行人工确认页 |
| `export` | 导出带时间戳的表格 |
| `rerun` | 只重跑指定行 |
| `resume` | 从失败步骤恢复 |

每个命令输出一个 JSON 对象。失败时看 `ok`、`code`、`error`、`details`，不要把 `.env`、密钥或页面 token 打印到对话或日志里。

## 规则与安全

- 词表规则固定在 `backend/services/rule_manager.py`，上架信息规则在 `backend/services/listing_compliance.py`；插件只读这些规则，不另建一套。
- 当前 `ES`、`IT`、`NL` 没有词表规则文件。插件会把结果明确标为“该市场无规则，仅为规则未命中”，不会把“规则未命中”说成“已通过规则审查”。
- 确认页提交只接受 `application/json`，要求一次性 token，且 `Origin` 必须正好是当前 `http://127.0.0.1:<端口>`；跨站简单请求会被拒绝。
- 导出会中和公式注入（以 `= + - @` 开头的文本按纯文本写入）。
- 人为修改后仍会重新筛词、重新检查上架信息、重新打分；硬规则失败的行不会被人工批准或跳过热覆盖。
- 页面、状态和缓存都只写在本机工作区。状态文件使用 `filelock` 加锁，避免并发命令互相覆盖。

## 测试

```bash
python -m unittest discover -s tests -v
```

测试只使用标准库 `unittest`，覆盖确认页 token/Origin 校验、导出公式防护、法国 EPR/SYDEREP 格式、词池 Top-N 与清理、分数校准、无规则市场标注、状态文件锁、`rank_score`、词源缓存与超时、`run` 编排等行为。

## 目录结构

```text
README.md
LICENSE
.gitignore
requirements.txt
SKILL.md                      助手使用说明
agent.md                      助手说明（供模型读取）
CLAUDE.md                     与 agent.md 完全相同
references/
  command-reference.md        命令与参数速查
  compliance-rules.md         合规规则、EPR 格式与市场覆盖
  batch-workflow.md           大批量处理指引
scripts/
  selfcheck.sh                现有单元测试的薄封装
assets/
  setup.confirmed.example.json
  review.confirmed.example.json
backend/
  services/
    rule_manager.py           词表规则
    listing_compliance.py     上架信息规则
    collectors/countries.py   市场常量
  data/rules/                 规则 JSON
shelfcheck/                   插件包
tests/                        插件测试
```

## 来源与许可

Shelfcheck 的轻量插件与规则层代码源自 [Joytag](https://github.com/Wyulng/joytag) 的 MIT 许可代码，产品名、命令、请求头、缓存目录和用户可见文案已改为 Shelfcheck。LICENSE 沿用 MIT 文本，版权年份为 2026，权利人为 Shelfcheck contributors。
