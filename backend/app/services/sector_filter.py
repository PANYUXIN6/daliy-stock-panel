"""概念与板块噪音过滤的单一权威定义。

集中维护三类业务共用但匹配策略不同的非产业噪音清单：
1. 晚报精确分类排除（`EVENING_EXCLUSION_LABELS` + `classify_evening_exclusion`）：
   按 `review_attribute` / `region` / `trading_channel` / `index_constituent` / `style`
   精确全等匹配，返回 `(category, reason)`，与晚报 `RULE_VERSION` 契约对齐。
2. 连板/个股题材归因净化（`ATTRIBUTION_EXTRA_NOISE_LABELS` + `is_noise_concept`）：
   在晚报精确排除表基础上，叠加行情/通道/风格/重仓等精确状态标签。
3. 板块轮动自动活跃榜默认排除词（`ROTATION_DEFAULT_EXCLUDE_SECTORS`）：
   供板块轮动按名称子串过滤默认属性类标签桶，并透出给前端作为默认配置。
"""
from __future__ import annotations

import re

EVENING_EXCLUSION_LABELS: dict[str, frozenset[str]] = {
    # 与板块轮动既有复盘属性语义一致，但晚报只匹配完整标签。
    "review_attribute": frozenset({"昨日涨停", "昨日连板", "昨日触涨停", "昨日曾涨停"}),
    "region": frozenset({
        "上海自贸区", "中韩自贸区", "天津自贸区", "广东自贸区", "海南自贸区", "福建自贸区",
        "黑龙江自贸区", "新疆振兴", "京津冀一体化", "横琴新区", "海峡两岸", "粤港澳大湾区",
        "长三角一体化", "雄安新区", "自由贸易港", "共同富裕示范区", "西部大开发",
    }),
    "trading_channel": frozenset({"沪股通", "深股通", "融资融券"}),
    "index_constituent": frozenset({
        "沪深300", "沪深300成份股", "沪深300成份", "上证50", "上证180",
        "中证500", "中证1000", "中证2000", "深证100", "深证100R",
        "MSCI概念", "富时罗素概念", "标普道琼斯A股",
    }),
    "style": frozenset({
        "高股息精选", "新股与次新股", "注册制次新股", "科创次新股", "ST板块", "摘帽",
        "中字头股票", "证金持股", "国家大基金持股", "专精特新", "国企改革",
        "央企国企改革", "上海国企改革", "深圳国企改革",
    }),
}

EVENING_EXCLUSION_REASONS: dict[str, str] = {
    "review_attribute": "虚拟复盘属性标签，不作为产业题材",
    "region": "地域或区域政策标签，不作为产业板块",
    "trading_channel": "交易通道或融资资格标签，不作为产业板块",
    "index_constituent": "明确指数成分标签，不作为产业板块",
    "style": "股票风格、所有权或状态标签，不作为产业板块",
}

EARNINGS_FORECAST_CONCEPT_RE = re.compile(r"20\d{2}(一季报|中报|三季报|年报)预增")

# 在晚报精确排除表基础上，补充连板/归因视图常见纯状态/通道/行情标签（严格全等匹配）。
ATTRIBUTION_EXTRA_NOISE_LABELS: frozenset[str] = frozenset({
    "昨日涨停_含一字",
    "昨日连板_含一字",
    "昨日触板",
    "转融券标的",
    "深股通标的",
    "沪股通标的",
    "融资融券标的",
    "百元股",
    "破净股",
    "微盘股",
    "中盘股",
    "大盘股",
    "业绩预增",
    "业绩预亏",
    "业绩预降",
    "送转填权",
    "高送转",
    "股权激励",
    "回购增持再贷款概念",
    "机构重仓",
    "基金重仓",
    "社保重仓",
    "QFII重仓",
    "汇金持股",
    "证金概念",
    "陆股通",
    "深成500",
    "创业板综",
    "上证380",
    "中证500成份股",
    "中证1000成份股",
})

# 板块轮动自动活跃榜默认排除的属性类板块（名称子串匹配，保留既有顺序供 API 透出）。
ROTATION_DEFAULT_EXCLUDE_SECTORS: tuple[str, ...] = (
    "融资融券", "转融券", "转债标的", "含可转债", "沪股通", "深股通",
    "AH股", "B股", "GDR", "MSCI", "富时罗素", "标普道琼斯",
    "上证50", "上证180", "沪深300", "中证500", "中证800", "中证1000", "科创50",
    "重仓", "证金持股", "汇金概念",
    "预盈预增", "预亏预减", "昨日涨停", "昨日连板", "昨日触涨停", "昨日曾涨停",
    "次新", "ST板块", "ST股", "破净", "壳资源", "股权激励", "员工持股", "并购重组",
)


def classify_evening_exclusion(label: str) -> tuple[str, str] | None:
    """晚报精确排除判定：命中返回 ``(category, reason)``，否则返回 ``None``。"""
    for category, labels in EVENING_EXCLUSION_LABELS.items():
        if label in labels:
            return category, EVENING_EXCLUSION_REASONS[category]
    if EARNINGS_FORECAST_CONCEPT_RE.fullmatch(label):
        return "style", EVENING_EXCLUSION_REASONS["style"]
    return None


def is_noise_concept(label: str | None) -> bool:
    """判断概念标签是否属于非产业题材噪音（精确匹配）。"""
    if not label:
        return True
    text = label.strip()
    if not text:
        return True
    if classify_evening_exclusion(text) is not None:
        return True
    return text in ATTRIBUTION_EXTRA_NOISE_LABELS
