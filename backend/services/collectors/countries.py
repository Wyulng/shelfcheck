"""Shelfcheck 支持的目标市场（唯一权威源）。

与 Amazon 欧洲站点对齐的六国：DE/FR/NL/UK/IT/ES。
``services.rule_manager`` 从这里派生 ``VALID_COUNTRIES``，不要另处硬编码。
"""

EU_COUNTRIES = ["DE", "FR", "NL", "UK", "IT", "ES"]

# 本地化语言名
LANGUAGE_NAMES = {
    "DE": "德语",
    "FR": "法语",
    "NL": "荷兰语",
    "UK": "英语",
    "IT": "意大利语",
    "ES": "西班牙语",
}
