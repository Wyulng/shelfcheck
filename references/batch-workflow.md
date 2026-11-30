# 大批量处理

Shelfcheck 当前按行串行推进，没有并行批处理参数；确认页仍是每行一张卡片。这里的“大批量”指一张表里有很多行，不是另一个 CLI 模式。

## 先看总览

`init` 和设置确认完成后，用 `progress` 看总览：

```bash
python -m shelfcheck progress --workspace <workspace>
```

重点看：

- `counts`：各状态的行数，例如 `awaiting_review`、`needs_retry`、`paused_no_words`、`failed`、`queued`。
- `rows[].status` / `rows[].step`：每行现在卡在哪一步。
- `rows[].last_error`：失败原因。
- `rows[].gaps`：硬规则缺项代码。
- `export_files`：已生成的导出文件。

`status` 是 `progress` 的别名。`progress` 只接受 `--workspace`；没有额外的摘要参数。

## 按 next 推进，不要预写

每次用 `next` 拿当前真正要做的动作：

```bash
python -m shelfcheck next --workspace <workspace>
```

`next` 一次只返回一个动作和对应的行号。不要为还没到 `draft` 步骤的行预先编标题，也不要在竞品或词源为空时先写草稿。这样可以避免把未筛过的词带进结果。

较大批次通常这样循环：

1. 处理 `lookup_competitors` / `query_word_sources`；
2. 等 `next` 给出 `draft` 时只写当前行的标题和标签；
3. 用 `progress` 看是否出现 `needs_retry`、`paused_no_words` 或 `failed`；
4. 对 `needs_retry` 按返回的 `retries_left` 继续优化；对 `paused_no_words` 换种子词或候选来源；对 `failed` 用 `resume`；
5. 当 `next` 返回 `confirm_review` 时处理所有待确认行。

`run` 可以把当前确定性步骤推进到下一个模型/人工节点：

```bash
python -m shelfcheck run --workspace <workspace>
```

它不是并行批处理器。遇到竞品检索、写草稿、人工确认或未要求导出时仍会停下。

## 优先处理待确认行

`awaiting_review` 的行会阻塞正常导出。不要把它们留到最后才处理，也不要在对话里逐行让用户批准。

当 `next` 返回 `confirm_review` 时，打开一次本机确认页：

```bash
python -m shelfcheck review-page --workspace <workspace>
```

当前页面仍是每行一张卡片；同一批次的多张待确认卡片可以在一个表单里提交。把真实 URL 和简短说明发给用户，等用户明确提交。页面打不开时，按 `SKILL.md` 的对话确认路径写 JSON，再执行：

```bash
python -m shelfcheck apply-confirmation --workspace <workspace> \
  --stage review --from-file <确认 JSON>
```

能由本机确认页完成的修改（标题、标签、缺失上架字段）不要改成对话里逐行批准。用户没有明确同意时不要填 `review_ack: true`。

## 其他状态的批量处理

- `paused_no_words`：换 `--seeds` 或 `--candidates-file` 重新 `sources`；没有词就保持暂停，不要编造标题。
- `needs_retry`：只对 `next` 给出的当前行重写；重试次数受 `--max-retries` 限制。
- `failed`：先看 `last_error`，修数据/输入后用 `resume` 从失败步骤继续，不要整批重跑。
- 只有某几行要重做时，用 `rerun --rows ... --from-step ...` 重置指定行；不要 rerun 全表。
- `rejected` 是用户拒绝的行，不应为了凑导出数量绕过。

## 导出前检查

先再看一次 `progress`，然后确认：

1. 没有遗漏的 `awaiting_review`；如果用户明确跳过人工确认，要记录 `skip-review` 的明确理由。
2. 没有未处理的 `failed`、`needs_retry` 或 `paused_no_words`。
3. `queued` 行的上架信息完整，CE/UKCA 原文没有改写，禁止词没有进入标题/标签。
4. 分数由插件程序返回，`scored_by` 是 `plugin_program`；不要在对话里自算分数。
5. 导出格式与用户要求一致；默认跟随输入表。

再导出：

```bash
python -m shelfcheck export --workspace <workspace>
```

导出只包含硬规则通过、上架信息完整、`queued` 或 `exported` 的行。文件名带时间戳，旧文件保留；需要新结果时重新导出，不要覆盖旧文件。
