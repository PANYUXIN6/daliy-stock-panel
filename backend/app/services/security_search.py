"""本地证券维表搜索。"""

import logging
from functools import lru_cache

logger = logging.getLogger(__name__)


_MAX_PINYIN_KEYS = 64


@lru_cache(maxsize=8192)
def _name_pinyin_keys(name: str) -> tuple[str, ...]:
    """返回中文名称可能的拼音首字母串 (去重并限制多音字组合上限防长 ETF 名指数膨胀)。

    '平安银行' -> ('PAYH',); '重庆百货' -> ('CQBH', 'CQMH', 'ZQBH', 'ZQMH')。
    非汉字字符原样保留: '万科A' -> ('WKA',)。
    股票名总量有限且不变, lru_cache 命中后单次查询 ≈ dict 查找, 全市场遍历 < 1ms。
    """
    from pypinyin import Style, pinyin

    if not name:
        return ()
    keys = [""]
    for group in pinyin(name, style=Style.FIRST_LETTER, heteronym=True):
        letters = list(dict.fromkeys(g.upper() for g in group if g))
        if not letters:
            continue
        if len(keys) * len(letters) > _MAX_PINYIN_KEYS:
            letters = letters[:1]
        keys = [k + g for k in keys for g in letters][:_MAX_PINYIN_KEYS]
    return tuple(keys)


def _init_pinyin_dict() -> None:
    """加载 A 股高频多音字地名/词组词典, 使常见误读也能命中。

    pypinyin 默认词典对部分地名取常见读音 (如「重」→ chóng), 补充后「重庆」
    同时接受 zhòng/qìng (zq) 与 chóng/qīng (cq) 两种首字母, 与同花顺行为一致。
    幂等: 多次调用安全。
    """
    try:
        from pypinyin import load_phrases_dict

        # value 用二维 list: 每个字给一个或多个读音
        load_phrases_dict(
            {
                "重庆": [["zhòng", "chóng"], ["qīng"]],
                "长安": [["cháng", "zhǎng"], ["ān"]],
                "长春": [["cháng", "zhǎng"], ["chūn"]],
                "长沙": [["cháng", "zhǎng"], ["shā"]],
                "长城": [["cháng", "zhǎng"], ["chéng"]],
                "长江": [["cháng", "zhǎng"], ["jiāng"]],
            }
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "pypinyin phrases dict load failed (polyphone coverage may degrade): %s", exc
        )


_init_pinyin_dict()


def _match_pinyin(name: str, keyword: str) -> bool:
    """keyword 是否匹配 name 任一拼音首字母串的前缀 (支持多音字)。"""
    return any(k.startswith(keyword) for k in _name_pinyin_keys(name))


def search_instruments(repo, q: str, limit: int, types: list[str]):
    if not q.strip():
        return {"results": []}

    import polars as pl

    parts: list[pl.DataFrame] = []
    for t in types:
        df_t = repo.get_instruments_asset(t)
        if df_t.is_empty() or "symbol" not in df_t.columns:
            continue
        # dtype 全部归一到 Utf8: 股票/ETF 两份缓存来源不同 (ETF 含 legacy 合并), 防 concat SchemaError
        parts.append(
            df_t.with_columns(
                [
                    pl.col("symbol").cast(pl.Utf8).alias("symbol"),
                    (pl.col("name").cast(pl.Utf8) if "name" in df_t.columns else pl.lit("")).alias(
                        "name"
                    ),
                    (pl.col("code").cast(pl.Utf8) if "code" in df_t.columns else pl.lit("")).alias(
                        "code"
                    ),
                    pl.lit(t).alias("asset_type"),
                ]
            ).select(["symbol", "name", "code", "asset_type"])
        )
    if not parts:
        return {"results": []}
    df = pl.concat(parts, how="vertical")

    keyword = q.strip().upper()
    is_pinyin_query = keyword.isalpha() and keyword.isascii()

    # code/symbol 前缀优先，再 name 包含匹配
    prefix_mask = pl.col("code").str.starts_with(keyword) | pl.col(
        "symbol"
    ).str.to_uppercase().str.starts_with(keyword)
    contains_mask = (
        pl.col("code").str.contains(keyword, literal=True)
        | pl.col("symbol").str.to_uppercase().str.contains(keyword, literal=True)
        | pl.col("name").str.contains(keyword, literal=True)
    )

    # 分层匹配: ① code/symbol 前缀 → ② 拼音首字母前缀(纯字母输入) → ③ 包含匹配
    prefix_hits = df.filter(prefix_mask).head(limit)
    if prefix_hits.height >= limit:
        matched = prefix_hits
    else:
        collected = [prefix_hits] if prefix_hits.height else []
        seen = set(prefix_hits["symbol"].to_list()) if prefix_hits.height else set()
        remaining = limit - prefix_hits.height

        # ② 拼音首字母前缀: 仅纯字母输入触发 (如 payh → 平安银行); 中文/代码输入零开销跳过
        if is_pinyin_query and remaining > 0:
            pinyin_rows = []
            for row in df.filter(~pl.col("symbol").is_in(seen)).iter_rows(named=True):
                if _match_pinyin(row["name"], keyword):
                    pinyin_rows.append(row)
                    if len(pinyin_rows) >= remaining:
                        break
            if pinyin_rows:
                collected.append(
                    pl.DataFrame(
                        pinyin_rows,
                        schema={
                            "symbol": pl.Utf8,
                            "name": pl.Utf8,
                            "code": pl.Utf8,
                            "asset_type": pl.Utf8,
                        },
                    )
                )
                seen.update(r["symbol"] for r in pinyin_rows)
                remaining -= len(pinyin_rows)

        # ③ 包含匹配补充
        if remaining > 0:
            contain_hits = df.filter(contains_mask & ~pl.col("symbol").is_in(seen)).head(remaining)
            if contain_hits.height:
                collected.append(contain_hits)

        matched = (
            pl.concat(collected, how="vertical")
            if len(collected) > 1
            else (collected[0] if collected else df.head(0))
        )
    rows = matched.select(["symbol", "name", "code", "asset_type"]).to_dicts()
    return {"results": rows}
