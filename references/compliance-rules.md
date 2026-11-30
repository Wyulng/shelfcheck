# Shelfcheck 合规规则与格式

Shelfcheck 只读取仓库自带的规则，不联网查询监管数据库，也不让模型生成规定原文。规则文件是唯一事实来源：

| 规则 | 文件 | 调用入口 |
| --- | --- | --- |
| 词表规则 | `backend/data/rules/{de,fr,nl,uk,it,es}.json` | `backend/services/rule_manager.py` |
| 上架信息要求与 CE/UKCA 原文 | `backend/data/rules/listing_requirements.json` | `backend/services/listing_compliance.py` |
| 通用 UCPD 种子规则 | `backend/services/rule_manager.py` 中的内置条目 | `backend/services/rule_manager.py` |

插件只通过 `shelfcheck/compliance.py` 调用这两层规则，不新建第二套规则引擎。需要改规则时应改上述规则源；本 skill 文档不复制一份可执行规则。

## 上架字段与各国硬要求

每个商品都会检查 `product_type`。当前上架要求如下：

| 市场 | 市场专属字段 | 通用字段 |
| --- | --- | --- |
| `DE` | `lucid_packaging_registration_number` | `responsible_person`、`batch_traceability`、`hs_code`、`product_type` |
| `FR` | `epr_syderep_number` | 同上 |
| `NL` | 无市场专属字段 | 同上 |
| `UK` | 无市场专属字段 | 同上 |
| `IT` | 无市场专属字段 | 同上 |
| `ES` | 无市场专属字段 | 同上 |

玩具、电器和防护用品还会按市场追加 CE 或 UKCA 声明原文检查：

- 欧盟市场（`DE`、`FR`、`NL`、`IT`、`ES`）和 `UK` 分别对应 `ce_declaration` / `ukca_declaration`。
- 只有 `product_type` 归一化为 `toy`、`electronics` 或 `ppe` 时才要求；`other` 及其他已知类型不要求该声明。
- `product_type` 本身是必需字段。代码接受常见别名（例如 `toys`、`Spielzeug`、`玩具`、`electronics`、`电器`、`ppe`、`防护用品`）；无法识别时会产生 `product_type` 缺项。

### 格式校验

| 字段 | 代码行为 |
| --- | --- |
| `lucid_packaging_registration_number` | 去掉所有空白并转大写后，必须匹配 `^DE\d{13}$`，即 `DE` + 13 位数字。 |
| `epr_syderep_number` | 去掉首尾空白并转大写后，必须匹配 `^FR\d{6}_\d{2}[A-Z0-9]{4}$`。详见下一节。 |
| `hs_code` | 去掉空白、点号和连字符后，必须是 6–10 位数字。 |
| `responsible_person` | 去空白后不能为空。 |
| `batch_traceability` | 去空白后不能为空。 |
| `ce_declaration` / `ukca_declaration` | 必须与规定的完整原文相等；只忽略首尾空白和 CRLF 换行差异。 |

标题或描述里出现注册号、批次号或 CE 声明文字都不能替代结构化字段；代码只检查请求中的字段，不扫描标题当证据。

## 法国 EPR / SYDEREP：15 位 IDU

法国 EPR 的 `epr_syderep_number` 使用 ADEME SYDEREP 的唯一标识（IDU）格式。插件要求的可观察格式是 15 个字符：

```text
FR + 6 位数字 + _ + 2 位数字 + 4 位字母或数字
```

与 `backend/services/listing_compliance.py` 的 `_validate_syderep_idu` 完全一致的处理顺序是：

1. `text.strip()`：去掉首尾空白；
2. `.upper()`：转成大写；
3. `re.fullmatch(r"FR\d{6}_\d{2}[A-Z0-9]{4}", compact)`。

等价的正则写法是 `^FR\d{6}_\d{2}[A-Z0-9]{4}$`。注意：

- 只会去掉首尾空白，**字符串内部空格不会被删除**。`FR 123456_02ABCD` 会失败。
- 小写会先转成大写，所以 ` fr123456_02abcd ` 可以通过。
- 下划线是格式的一部分，计入 15 个字符；`FR123456-02ABCD` 会失败。
- `123456`、`FR123456`、`FR123456_02ABC`、`FR123456_02ABCDE` 都会按格式错误拒绝。
- 插件只校验格式，不验证该 IDU 是否真实注册、是否属于当前商品类目；不会有联网的 ADEME 查询。

有效示例：`FR123456_02ABCD`。

## CE / UKCA 规定原文怎么用

规定原文存放在 `backend/data/rules/listing_requirements.json` 的 `prescribed_texts` 中，每条包含 `id`、`scheme`、`countries`、`product_types`、`field`、`label`、`text` 和 `source`。

使用规则：

1. 确认商品的目标市场和 `product_type`。
2. 从对应的 `text` 取完整原文，原样放进 `ce_declaration` 或 `ukca_declaration`。
3. 不要改写、翻译、截断、补句，也不要让基础模型“生成一份符合性声明”。代码比较的是固定原文。
4. 如果字段缺失或原文不完全一致，上架检查会失败；`review-page` 的 `prescribed_text` 会给出当前缺项对应的原文，`apply-confirmation` 应用后仍会重新校验。
5. `source` 是该规定文本的来源链接，不是让模型自行扩写法律的提示。

当前固定原文的来源：

- CE：`https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:32008D0768`
- UKCA：`https://www.gov.uk/guidance/ukca-marking-conformity-assessment-and-declaration-of-conformity`

代码只在“需要该声明却缺失/不匹配”时返回 `prescribed_text`，不会把原文当成模型可自由编辑的建议。

## 各市场词表规则与“无规则市场”

词表规则文件位于：

```text
backend/data/rules/de.json
backend/data/rules/fr.json
backend/data/rules/nl.json
backend/data/rules/uk.json
backend/data/rules/it.json
backend/data/rules/es.json
```

规则文件里的 `rules` 是该市场的分类规则，`safe` 是安全词。除此之外，`rule_manager.py` 还提供内置 UCPD 通用规则；它们和市场规则分开统计。

当前 `ES`、`IT`、`NL` 没有市场规则：

- `NL` 目前有安全词，但没有市场规则，仍按“无市场规则”标注。
- `ES`、`IT` 的规则文件为空。
- 通用 UCPD 规则仍可能命中，不能把“没有市场规则”误说成“完全没有规则”。

当某市场的 `get_rule_entries(country)` 为空时，`shelfcheck.compliance.market_rule_coverage()` 返回：

```json
{
  "status": "no_market_rules",
  "has_market_rules": false,
  "label": "该市场无规则，仅为规则未命中"
}
```

页面和导出会带上该 `rule_coverage`。此时词的 `decision: none` 只表示规则未命中，不是人工放行，也不是“已通过规则审查”；`allow` 才表示命中安全词库。导出中的 `screened_words.rule_clear_only` 也会标出这种情况。

不要把 `none` 改写成 `allow`，不要给无规则市场补造规则，也不要用模型判断替代规则结论。词表规则结果显示在 `rule_findings`，模型自己的补充判断单独存在 `model_findings`，后者不能把 `block` 改成 `allow`。
