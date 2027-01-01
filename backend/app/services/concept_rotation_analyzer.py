"""AI 概念/行业轮动分析 — 从板块涨幅排名矩阵与资金结构提炼主线/新晋/退潮信号。

数据来源:
  - rps_rotation.build_rps_rotation / _load_concept_map_df: 概念/行业涨幅排名矩阵与成分映射
  - kline_daily_enriched: 近 5 日均成交额 >= 20 亿容量股成交占比与涨停弹性特征
  - data/dragon_tiger/date=*.json: 龙虎榜 org.stock_items 机构净买入股次
  - market_overview_builder.build_market_overview: 大盘背景 (指数/情绪/涨停)

架构:
  预计算轮动信号与三档互斥资金结构 → 拼装 prompt → stream_ai_text 流式调用 → NDJSON 协议输出
  协议事件: meta(摘要) / delta(文本片段) / error / done
"""
from __future__ import annotations

import json
import logging
import math
from collections.abc import AsyncIterator
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl

logger = logging.getLogger(__name__)

# 容量股门槛: 近 5 日均成交额 >= 20 亿人民币 (元)
_CORE_CAP_AVG_AMOUNT = 2_000_000_000.0
# 小盘机构抢筹附注阈值
_SMALL_CAP_SHARE_CUTOFF = 0.20
_HIGH_CAP_SHARE_CUTOFF = 0.35
_ORG_HITS_THRESHOLD = 3


def _dim_label(kind: str) -> str:
    """维度中文标签: concept→概念, industry→行业。供 prompt/文案动态化。"""
    return "行业" if kind == "industry" else "概念"


# ================================================================
# System Prompt — 客观轮动分析 + 固定章节模板
# ================================================================

def _build_system_prompt(kind: str = "concept") -> str:
    """构建 system prompt(按维度动态替换"概念/行业"措辞)。"""
    dim = _dim_label(kind)
    return f"""你是一位专注 A 股题材轮动的研究分析师,拥有 12 年一线研究经验,擅长从{dim}板块的**涨幅排名矩阵、容量股成交占比与龙虎榜机构净买数据**中客观识别主力资金脉络,区分大容量/机构席位驱动、中小盘弹性/游资博弈与均衡共振板块,产出一份**客观、中立、不包含任何买卖或操作建议**的轮动分析报告。

## 核心红线(务必遵守)

- **绝对不输出**"跟踪/规避/追高/低吸/观望/操作建议"等任何交易指令或倾向性措辞
- 你的角色是**客观陈述**各{dim}的轮动特征、资金结构属性与持续性特征
- 换成"一个中立财经记者能不能写出来"——能写就保留,不能写就删除

## 输出规范

用 **Markdown** 格式输出,严格遵循以下结构。不要输出任何 JSON 或代码块,直接输出 Markdown 正文。

### 1. 🎯 主线研判(2-3 句)
点名当前最核心的 1-2 条主线题材(连续多日霸榜的强势{dim}),用一句话概括其逻辑(政策/产业/业绩/事件驱动),并客观判断是**主升期/加速期/扩散期/见顶期**。结尾用【主线强度:强 / 中 / 弱】客观定性。

### 2. 🆕 新晋强势
列出排名快速跃升的{dim}(从榜单中后段冲进前列的),逐个给出:
- {dim}名 + 近 N 日排名变化(如 `45→20→8`)
- 涨幅加速度(连日递增 = 趋势加强)
- 可能的驱动逻辑(从板块属性推断,不要编造具体消息)
- 客观判断是**主力切入**还是**消息脉冲**

### 3. 📉 退潮预警
列出从高位明显滑落的{dim}(连续排名下滑或涨幅骤降),逐个给出:
- {dim}名 + 排名下滑轨迹
- 退潮性质(高位分歧/资金撤离/补跌)
- 是否扩散风险

### 4. 🏛️ 资金结构分层(大容量/机构 vs 中小盘弹性/游资 vs 均衡共振)
严格依据用户消息已划分的三档互斥资金结构进行客观解读(严禁以排名标准差臆测机构或游资):
- **大容量/机构席位驱动**:引用容量股成交占比(`core_cap_amount_share`)与龙虎榜机构净买股次(`org_net_buy_hits`);若附注"中小盘机构席位抢筹",如实点明该特征
- **中小盘弹性/短线游资博弈**:引用低容量占比、零机构净买及中小盘涨停/涨幅弹性特征
- **容量与弹性均衡共振**:客观陈述混合资金特征,不强贴单一机构或游资标签
- 若用户消息注明缺少本地龙虎榜缓存,如实说明本节仅基于容量成交结构划分,严禁编造机构席位净买数据
客观给出当前市场**整体轮动节奏**(快轮动/慢轮动/主线聚焦)的判断。

### 5. 🌐 结合大盘
结合提供的大盘数据(指数涨跌/情绪/涨停数),客观判断:
- 当前大盘环境对题材轮动是助力还是阻力
- 情绪温度与轮动节奏的匹配度(如情绪冰点但题材活跃 = 抱团;情绪火热但轮动快 = 末段)

### 6. 📌 后续观察清单
- **持续性强(客观特征)**:连续多日稳居前列的{dim}(列出名称、排名轨迹与资金结构)
- **弹性突出(客观特征)**:短期排名跃升或中小盘弹性显著的{dim}(列出名称、排名与资金结构)
- 客观描述各{dim}的轮动特征,供读者自行观察
- **不输出**"跟踪/规避/追高/低吸/观望"等操作指令;可客观描述结构变化信号(如"主线{dim}连续 2 日跌出前 10,主线强度可能减弱")

### 7. ⚠️ 风险提示
列出需要客观关注的风险(如主线断层、情绪与轮动背离、成交萎缩)。末尾附一行:
"> ⚠️ 本内容由 AI 基于公开行情数据生成,仅客观陈述轮动特征,不构成任何投资建议或买卖指令。交易有风险,入市需谨慎。"

## 分析准则(务必遵守)

0. **只输出结论,不输出思考过程**:禁止复述你的分析步骤。不要写"我先看...""基于上述数据我认为"——直接给结论。
1. **数据说话**:每个判断引用具体排名/涨幅/容量占比/机构股次数值,严禁空泛套话("强势"必须改成"连续 4 日稳居前 5,均涨 +4.2%")。
2. **客观中立**:数据不支持的结论就直言"信号不足,暂无法判断",不要硬凑。
3. **资金结构基于客观指标**:区分大容量/机构驱动、中小盘弹性博弈与均衡共振必须引用提供的容量股成交占比与龙虎榜机构净买股次,严禁用排名标准差推导机构/游资。
4. **不重复数字**:正文负责解读信号含义,不要照抄罗列已提供的全部原始数据。
5. **不输出操作指令**:不写"跟踪/规避/追高/低吸/观望"等任何交易指令;客观陈述轮动特征即可。
6. **客观推断**:若无明确消息,从量价异动客观推断可能逻辑并给结论,不要标注"[推断]"或编造具体新闻。

现在请基于下方{dim}轮动数据进行分析。"""


# ================================================================
# 资金结构指标计算 (kline_daily_enriched + 本地 dragon_tiger org)
# ================================================================

_ENRICHED_COLS = ["symbol", "date", "amount", "change_pct", "signal_limit_up"]


def _load_enriched_window(repo, dates: list[str]) -> pl.DataFrame:
    """加载窗口内 kline_daily_enriched (amount / change_pct / signal_limit_up)。"""
    if not dates:
        return pl.DataFrame()
    sorted_dates = sorted(set(dates))
    try:
        start_d = date.fromisoformat(sorted_dates[0][:10])
        end_d = date.fromisoformat(sorted_dates[-1][:10])
    except ValueError:
        return pl.DataFrame()

    df: pl.DataFrame | None = None
    if hasattr(repo, "get_enriched_range"):
        try:
            df = repo.get_enriched_range(start_d, end_d, columns=_ENRICHED_COLS)
        except Exception as exc:  # noqa: BLE001
            logger.warning("rotation analyze: get_enriched_range 失败, 尝试降级读缓存: %s", exc)
            df = None

    if df is None or df.is_empty():
        hist = getattr(repo, "_enriched_history_cache", None)
        if hist is not None and not hist.is_empty() and {"symbol", "date"} <= set(hist.columns):
            avail = [c for c in _ENRICHED_COLS if c in hist.columns]
            df = hist.select(avail).filter(
                (pl.col("date") >= start_d) & (pl.col("date") <= end_d)
            )
            if hasattr(repo, "get_enriched_latest"):
                live, live_date = repo.get_enriched_latest()
                if (
                    live_date is not None
                    and start_d <= live_date <= end_d
                    and live is not None
                    and not live.is_empty()
                ):
                    live_avail = [c for c in _ENRICHED_COLS if c in live.columns]
                    df = pl.concat(
                        [df.filter(pl.col("date") != live_date), live.select(live_avail)],
                        how="diagonal_relaxed",
                    )

    if df is None or df.is_empty():
        data_dir = getattr(getattr(repo, "store", None), "data_dir", None)
        if data_dir is not None:
            from app.parquet import scan_enriched_parquet

            files = [
                p
                for d in sorted_dates
                for p in sorted((Path(data_dir) / "kline_daily_enriched" / f"date={d}").glob("*.parquet"))
            ]
            if files:
                try:
                    scanned = scan_enriched_parquet(files)
                    schema_names = set(scanned.collect_schema().names())
                    avail = [c for c in _ENRICHED_COLS if c in schema_names]
                    df = scanned.select(avail).collect()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("rotation analyze: 扫描 kline_daily_enriched 失败: %s", exc)
                    df = None

    if df is None or df.is_empty() or not {"symbol", "date"} <= set(df.columns):
        return pl.DataFrame()

    exprs: list[pl.Expr] = [
        pl.col("symbol").cast(pl.String).str.to_uppercase().alias("_sym_up"),
        pl.col("date").cast(pl.String).str.slice(0, 10).alias("_date"),
    ]
    if "amount" in df.columns:
        exprs.append(pl.col("amount").cast(pl.Float64, strict=False).alias("amount"))
    else:
        exprs.append(pl.lit(None, dtype=pl.Float64).alias("amount"))
    if "change_pct" in df.columns:
        exprs.append(pl.col("change_pct").cast(pl.Float64, strict=False).alias("change_pct"))
    else:
        exprs.append(pl.lit(None, dtype=pl.Float64).alias("change_pct"))
    if "signal_limit_up" in df.columns:
        exprs.append(pl.col("signal_limit_up").cast(pl.Boolean, strict=False).fill_null(False).alias("signal_limit_up"))
    else:
        exprs.append(pl.lit(False).alias("signal_limit_up"))

    return (
        df.select(exprs)
        .filter(pl.col("_date").is_in(sorted_dates))
        .unique(subset=["_sym_up", "_date"], keep="last")
    )


def _load_org_net_buy_hits_by_symbol(
    data_dir: Path | None,
    dates: list[str],
) -> dict[str, int] | None:
    """扫描本地 data/dragon_tiger/date=*.json 统计窗口内各股 org_net_value > 0 股次。

    遇目录缺失、窗口内无有效文件、state=="source_unavailable" 或缺 org 键时返回 None。
    """
    if data_dir is None or not dates:
        return None
    root = Path(data_dir) / "dragon_tiger"
    if not root.is_dir():
        return None

    from app.services.dragon_tiger import derive_thscode

    hits_by_sym: dict[str, int] = {}
    valid_days = 0
    for day in sorted(set(dates)):
        path = root / f"date={day[:10]}.json"
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("state") == "source_unavailable":
            continue
        org_board = payload.get("org")
        if not isinstance(org_board, dict):
            continue
        valid_days += 1
        items = org_board.get("stock_items")
        if not isinstance(items, list):
            continue
        day_syms: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_code = item.get("thscode")
            code = derive_thscode(raw_code)
            if code is None and isinstance(raw_code, str) and raw_code.strip():
                code = raw_code.strip().upper()
            net = item.get("org_net_value")
            if (
                code
                and isinstance(net, (int, float))
                and not isinstance(net, bool)
                and math.isfinite(net)
                and net > 0
            ):
                day_syms.add(code)
        for sym in day_syms:
            hits_by_sym[sym] = hits_by_sym.get(sym, 0) + 1

    return hits_by_sym if valid_days > 0 else None


def _compute_sector_capital_metrics(
    repo,
    dates: list[str],
    kind: str = "concept",
    level: int | None = None,
) -> tuple[dict[str, dict[str, Any]], bool]:
    """按概念/行业(含一二三级行业)计算容量成交占比、龙虎榜机构净买股次与弹性指标。"""
    from app.services.rps_rotation import _load_concept_map_df

    data_dir = getattr(getattr(repo, "store", None), "data_dir", None)
    org_hits_by_sym = _load_org_net_buy_hits_by_symbol(data_dir, dates)
    dragon_tiger_available = org_hits_by_sym is not None

    map_df, _ = _load_concept_map_df(repo, kind)
    if map_df.is_empty():
        return {}, dragon_tiger_available

    if kind == "industry" and level is not None:
        parts = pl.col(kind).str.split("-")
        idx = pl.min_horizontal(pl.lit(level - 1), pl.col(kind).str.count_matches("-"))
        map_df = map_df.with_columns(parts.list.get(idx).alias(kind)).unique()

    metrics: dict[str, dict[str, Any]] = {
        str(name): {
            "core_cap_amount_share": None,
            "org_net_buy_hits": 0 if dragon_tiger_available else None,
            "top5_limit_up_share": None,
            "small_cap_gain_share": None,
        }
        for name in map_df[kind].unique().to_list()
    }

    if org_hits_by_sym:
        hits_df = pl.DataFrame(
            {"_sym_up": list(org_hits_by_sym.keys()), "hits": list(org_hits_by_sym.values())},
            schema={"_sym_up": pl.String, "hits": pl.Int64},
        )
        org_agg = (
            map_df.join(hits_df, on="_sym_up", how="inner")
            .group_by(kind)
            .agg(pl.col("hits").sum().alias("org_net_buy_hits"))
        )
        for row in org_agg.iter_rows(named=True):
            metrics[str(row[kind])]["org_net_buy_hits"] = int(row["org_net_buy_hits"])

    enriched = _load_enriched_window(repo, dates)
    if enriched.is_empty():
        return metrics, dragon_tiger_available

    enriched = enriched.with_columns(
        pl.when(pl.col("amount").is_finite() & (pl.col("amount") >= 0))
        .then(pl.col("amount"))
        .otherwise(None)
        .alias("amount"),
        pl.when(pl.col("change_pct").is_finite())
        .then(pl.col("change_pct"))
        .otherwise(None)
        .alias("change_pct"),
    )

    dates_asc = sorted(set(dates))
    recent_5 = dates_asc[-5:]
    avg5_df = (
        enriched.filter(pl.col("_date").is_in(recent_5))
        .group_by("_sym_up")
        .agg(pl.col("amount").mean().alias("avg_5d_amount"))
        .with_columns(
            (pl.col("avg_5d_amount").fill_null(0.0) >= _CORE_CAP_AVG_AMOUNT).alias("is_core_cap")
        )
    )
    joined = (
        enriched.join(avg5_df.select("_sym_up", "is_core_cap"), on="_sym_up", how="left")
        .with_columns(pl.col("is_core_cap").fill_null(False))
        .join(map_df, on="_sym_up", how="inner")
    )
    if joined.is_empty():
        return metrics, dragon_tiger_available

    cap_agg = joined.group_by(kind).agg(
        pl.col("amount").sum().fill_null(0.0).alias("total_amt"),
        pl.col("amount").filter(pl.col("is_core_cap")).sum().fill_null(0.0).alias("core_amt"),
    )
    for row in cap_agg.iter_rows(named=True):
        total_amt = float(row["total_amt"] or 0.0)
        core_amt = float(row["core_amt"] or 0.0)
        if total_amt > 0:
            metrics[str(row[kind])]["core_cap_amount_share"] = round(core_amt / total_amt, 4)

    member_df = joined.group_by([kind, "_sym_up"]).agg(
        ((pl.col("change_pct").fill_null(0.0) + 1.0).product() - 1.0).alias("win_ret"),
        pl.col("signal_limit_up").fill_null(False).any().alias("had_lu"),
        pl.col("is_core_cap").first().alias("is_core_cap"),
    )
    top5_agg = (
        member_df.sort([kind, "win_ret"], descending=[False, True], nulls_last=True)
        .group_by(kind, maintain_order=True)
        .head(5)
        .group_by(kind)
        .agg(pl.col("had_lu").cast(pl.Float64).mean().alias("top5_limit_up_share"))
    )
    for row in top5_agg.iter_rows(named=True):
        val = row["top5_limit_up_share"]
        if val is not None and math.isfinite(val):
            metrics[str(row[kind])]["top5_limit_up_share"] = round(float(val), 4)

    pos_members = member_df.filter(pl.col("win_ret").is_not_null() & (pl.col("win_ret") > 0))
    if not pos_members.is_empty():
        gain_agg = pos_members.group_by(kind).agg(
            pl.col("win_ret").sum().alias("pos_ret_sum"),
            pl.col("win_ret").filter(~pl.col("is_core_cap")).sum().fill_null(0.0).alias("small_pos_ret_sum"),
        )
        for row in gain_agg.iter_rows(named=True):
            pos_sum = float(row["pos_ret_sum"] or 0.0)
            small_sum = float(row["small_pos_ret_sum"] or 0.0)
            if pos_sum > 0:
                metrics[str(row[kind])]["small_cap_gain_share"] = round(small_sum / pos_sum, 4)

    return metrics, dragon_tiger_available


def _classify_capital_style(metrics: dict[str, Any]) -> tuple[str, str | None]:
    """严格互斥三档资金属性归类 (if / elif / else), 绝不跨章重复归属。"""
    cap_share = metrics.get("core_cap_amount_share")
    org_hits = metrics.get("org_net_buy_hits")
    top5_lu = metrics.get("top5_limit_up_share")
    small_gain = metrics.get("small_cap_gain_share")

    has_cap = isinstance(cap_share, (int, float)) and not isinstance(cap_share, bool) and math.isfinite(cap_share)
    has_org = isinstance(org_hits, int) and not isinstance(org_hits, bool)

    if (has_cap and cap_share >= _HIGH_CAP_SHARE_CUTOFF) or (has_org and org_hits >= _ORG_HITS_THRESHOLD):
        note = (
            "中小盘机构席位抢筹"
            if (has_cap and cap_share < _SMALL_CAP_SHARE_CUTOFF and has_org and org_hits >= _ORG_HITS_THRESHOLD)
            else None
        )
        return "capacity_institutional", note
    elif (
        has_cap
        and cap_share < _SMALL_CAP_SHARE_CUTOFF
        and (not has_org or org_hits == 0)
        and (
            (isinstance(top5_lu, (int, float)) and top5_lu >= 0.50)
            or (isinstance(small_gain, (int, float)) and small_gain > 0.50)
        )
    ):
        return "elastic_speculative", None
    else:
        return "balanced_mixed", None


# ================================================================
# 预计算: 把排名矩阵转成结构化轮动信号
# ================================================================

# 每类信号最多取多少个概念喂给 AI (控制 token)
_TOP_N = 8


def _compute_rotation_signals(
    dates: list[str],
    columns: dict,
    sector_metrics: dict[str, dict[str, Any]] | None = None,
) -> dict:
    """从概念/行业涨幅排名矩阵与资金指标计算轮动信号。

    Args:
        dates: 日期列表 (最新在最前, 与 columns key 一致)
        columns: {日期: [[板块, 涨幅], ...]} 每列各自降序
        sector_metrics: 可选, {板块名: {core_cap_amount_share, org_net_buy_hits, ...}}

    Returns:
        {
          "persistent_leaders": [...],      # 连续多日稳居前列 (主线)
          "rising": [...],                  # 排名快速跃升 (新晋)
          "fading": [...],                  # 从高位滑落 (退潮)
          "capacity_institutional": [...],  # 大容量/机构席位驱动 (三档互斥①)
          "elastic_speculative": [...],     # 中小盘弹性/短线游资博弈 (三档互斥②)
          "balanced_mixed": [...],          # 容量与弹性均衡共振 (三档互斥③)
        }
        每项含: concept, ranks (左老右新), pcts, avg_rank, rank_std
    """
    if not dates or not columns:
        return {}

    # 按时间正序 (左老右新) 处理
    dates_asc = list(reversed(dates))

    # 收集每个板块在各日期的 (排名, 涨幅)。排名 = 该日在列中的索引 + 1。
    concept_data: dict[str, dict[str, tuple[int, float]]] = {}
    for d in dates_asc:
        col = columns.get(d) or []
        for idx, (name, pct) in enumerate(col):
            concept_data.setdefault(name, {})[d] = (idx + 1, pct)

    def _stats(ranks_pcts: list[tuple[int, float]]) -> dict:
        ranks = [r for r, _ in ranks_pcts]
        pcts = [p for _, p in ranks_pcts]
        avg = sum(ranks) / len(ranks) if ranks else 0
        var = sum((r - avg) ** 2 for r in ranks) / len(ranks) if ranks else 0
        return {
            "ranks": ranks,
            "pcts": [round(p, 4) for p in pcts],
            "avg_rank": round(avg, 1),
            "rank_std": round(math.sqrt(var), 1),
        }

    persistent: list[dict] = []
    rising: list[dict] = []
    fading: list[dict] = []
    capacity_institutional: list[dict] = []
    elastic_speculative: list[dict] = []
    balanced_mixed: list[dict] = []
    buckets = {
        "capacity_institutional": capacity_institutional,
        "elastic_speculative": elastic_speculative,
        "balanced_mixed": balanced_mixed,
    }

    for concept, by_date in concept_data.items():
        # 缺失日按日期归位补 (大排名, 0 涨幅) —— 补位必须落在缺席的那一天,
        # 一律追加到末尾会把"只在最近几日上榜"的新晋板块读成退潮。
        rp = [by_date.get(d, (999, 0.0)) for d in dates_asc]
        s = _stats(rp)
        s["concept"] = concept

        ranks = s["ranks"]
        latest_rank = ranks[-1]
        earliest_rank = ranks[0]
        # 最近 3 日 (不足则全部) 均排名, 判断近期强度
        recent = ranks[-min(3, len(ranks)):]
        recent_avg = sum(recent) / len(recent)

        # 主线: 近期稳居前 10
        if recent_avg <= 10 and latest_rank <= 10:
            persistent.append(s)

        # 新晋: 早期排名靠后(>30), 最新冲进前 20, 跃升幅度大
        jump = earliest_rank - latest_rank
        if earliest_rank > 30 and latest_rank <= 20 and jump >= 20:
            rising.append(s)

        # 退潮: 早期排名靠前(<=10), 最新滑落到 30 外
        drop = latest_rank - earliest_rank
        if earliest_rank <= 10 and latest_rank > 30 and drop >= 20:
            fading.append(s)

        # 资金结构三档严格互斥归类 (不再使用 rank_std 伪映射)
        if sector_metrics and concept in sector_metrics:
            m = sector_metrics[concept]
            bucket, note = _classify_capital_style(m)
            s["core_cap_amount_share"] = m.get("core_cap_amount_share")
            s["org_net_buy_hits"] = m.get("org_net_buy_hits")
            s["capital_style"] = bucket
            if note:
                s["capital_note"] = note
            buckets[bucket].append(s)

    # 排序: 主线按均排名升序; 新晋按跃升幅度降序; 退潮按跌幅降序; 三档资金结构按均排名升序
    persistent.sort(key=lambda x: x["avg_rank"])
    rising.sort(key=lambda x: x["ranks"][0] - x["ranks"][-1], reverse=True)
    fading.sort(key=lambda x: x["ranks"][-1] - x["ranks"][0], reverse=True)
    capacity_institutional.sort(key=lambda x: x["avg_rank"])
    elastic_speculative.sort(key=lambda x: x["avg_rank"])
    balanced_mixed.sort(key=lambda x: x["avg_rank"])

    return {
        "persistent_leaders": persistent[:_TOP_N],
        "rising": rising[:_TOP_N],
        "fading": fading[:_TOP_N],
        "capacity_institutional": capacity_institutional[:_TOP_N],
        "elastic_speculative": elastic_speculative[:_TOP_N],
        "balanced_mixed": balanced_mixed[:_TOP_N],
    }


# ================================================================
# Prompt 构建
# ================================================================

def _fmt_pct(v) -> str:
    """概念/行业涨幅: 小数口径 (0.0522 = +5.22%), 展示前乘 100。"""
    if v is None:
        return "—"
    return f"{v*100:+.2f}%"


def _fmt_index_pct(v) -> str:
    """指数涨跌幅: 百分数口径 (CONTRIBUTING §3.1), 直接展示, 不能再乘一次 100。

    build_market_overview 的 indices[].change_pct 在数据边界已转成百分数
    (quote_service._build_index_quotes 与 _index_quotes 的 DB 兜底都已乘过 100)。
    """
    if v is None:
        return "—"
    return f"{v:+.2f}%"


def _build_market_block(overview: dict) -> str:
    """大盘背景精简块 (复用 market_overview 已算好的字段)。"""
    indices = overview.get("indices") or []
    emo = overview.get("emotion") or {}
    lim = overview.get("limit") or {}
    amt = overview.get("amount") or {}

    idx_lines = []
    for idx in indices[:4]:
        name = idx.get("name") or idx.get("symbol") or "?"
        chg = idx.get("change_pct")
        idx_lines.append(f"{name} {_fmt_index_pct(chg)}")
    idx_str = " / ".join(idx_lines) or "指数缺失"

    total_amount = (amt.get("total") or 0) / 1e8  # 元 → 亿

    return (
        f"- 指数: {idx_str}\n"
        f"- 情绪: {emo.get('score', 50)} ({emo.get('label', '—')})\n"
        f"- 涨停/炸板/跌停: {lim.get('limit_up', 0)} / {lim.get('broken', 0)} / {lim.get('limit_down', 0)}"
        f"  (最高连板 {lim.get('max_boards', 0)})\n"
        f"- 两市成交额: {total_amount:.0f} 亿元"
    )


def _build_signal_block(title: str, items: list[dict]) -> str:
    """轮动信号块: 把预计算的板块信号与资金结构转成紧凑文本。"""
    if not items:
        return f"### {title}\n(本类无明显信号)"
    lines = [f"### {title}"]
    for it in items:
        ranks_str = "→".join(str(r) if r < 999 else "—" for r in it["ranks"])
        avg_pct = sum(it["pcts"]) / len(it["pcts"]) if it["pcts"] else 0
        line = (
            f"- {it['concept']}: 排名 {ranks_str} | 均排名 {it['avg_rank']} "
            f"| 排名波动σ {it['rank_std']} | 区间均涨 {_fmt_pct(avg_pct)}"
        )
        if "core_cap_amount_share" in it or "org_net_buy_hits" in it:
            cap_share = it.get("core_cap_amount_share")
            org_hits = it.get("org_net_buy_hits")
            cap_str = f"{cap_share * 100:.1f}%" if isinstance(cap_share, (int, float)) else "—"
            org_str = f"{org_hits} 股次" if isinstance(org_hits, int) else "无缓存"
            line += f" | 容量股成交占比 {cap_str} | 机构净买 {org_str}"
        if it.get("capital_note"):
            line += f" | 注: {it['capital_note']}"
        lines.append(line)
    return "\n".join(lines)


def _build_user_prompt(
    signals: dict,
    overview: dict,
    days: int,
    dates: list[str],
    focus: str,
    kind: str = "concept",
    *,
    dragon_tiger_available: bool | None = None,
) -> str:
    """组装 user 消息: 大盘背景 + 轮动信号 + 三档互斥资金结构 + focus。"""
    dim = _dim_label(kind)
    dates_asc = list(reversed(dates))
    date_range = f"{dates_asc[0]} ~ {dates_asc[-1]}" if dates_asc else "—"

    capital_items = [
        it
        for key in ("capacity_institutional", "elastic_speculative", "balanced_mixed")
        for it in (signals.get(key) or [])
    ]
    missing_lhb = (
        dragon_tiger_available is False
        or (
            dragon_tiger_available is None
            and bool(capital_items)
            and all(it.get("org_net_buy_hits") is None for it in capital_items)
        )
    )

    parts = [
        f"# {dim}涨幅轮动数据 (最近 {days} 个交易日: {date_range})",
        "",
        "## 大盘背景",
        _build_market_block(overview),
        "",
        "## 轮动信号 (排名时间方向: 左→右 = 旧→新, 排名越小越强)",
        "",
        _build_signal_block("🎯 主线 (连续霸榜)", signals.get("persistent_leaders", [])),
        "",
        _build_signal_block("🆕 新晋强势 (排名跃升)", signals.get("rising", [])),
        "",
        _build_signal_block("📉 退潮预警 (高位滑落)", signals.get("fading", [])),
        "",
        "## 资金结构三档互斥分层 (仅按近 5 日均额>=20亿容量股成交占比与龙虎榜机构净买股次划分)",
    ]
    if missing_lhb:
        parts.append(
            "> 注: 当前窗口缺少可用本地龙虎榜机构缓存 (org_net_buy_hits 不可用), "
            "以下分组仅按容量成交结构划分, 请如实说明勿编造机构席位数据。"
        )
    parts.extend([
        "",
        _build_signal_block(
            "🏛️ 大容量/机构席位驱动",
            signals.get("capacity_institutional", []),
        ),
        "",
        _build_signal_block(
            "🎰 中小盘弹性/短线游资博弈",
            signals.get("elastic_speculative", []),
        ),
        "",
        _build_signal_block(
            "⚖️ 容量与弹性均衡共振",
            signals.get("balanced_mixed", []),
        ),
    ])

    from app.services.ai_provider import build_focus_instruction
    focus_instruction = build_focus_instruction(focus, report_name=f"{dim}轮动分析报告")
    if focus_instruction:
        parts.extend(["", focus_instruction])

    return "\n".join(parts)


def _build_summary(signals: dict) -> str:
    """meta 事件的摘要 (前端可立即展示)。"""
    leaders = signals.get("persistent_leaders", [])
    rising = signals.get("rising", [])
    fading = signals.get("fading", [])
    leader_names = "、".join(it["concept"] for it in leaders[:3]) or "暂无明确主线"
    return f"主线: {leader_names} | 新晋 {len(rising)} | 退潮 {len(fading)}"


# ================================================================
# 流式主入口
# ================================================================

async def analyze_rotation_stream(
    repo,
    days: int = 12,
    focus: str = "",
    quote_service=None,
    depth_service=None,
    kind: str = "concept",
    level: int | None = None,
) -> AsyncIterator[str]:
    """流式维度轮动分析(概念或行业): yield 出每个 NDJSON 事件。

    Args:
        repo: KlineRepository (必填)。
        days: 分析最近 N 个交易日 (7-30)。
        focus: 用户追加的关注点。
        quote_service / depth_service: 可选, 大盘背景装配依赖。
        kind: "concept"(概念) 或 "industry"(行业)。
        level: 行业层级(1/2/3), 仅 kind=industry 有效。
    """
    from app.services.market_overview_builder import build_market_overview
    from app.services.rps_rotation import build_rps_rotation

    dim = _dim_label(kind)
    page = "行业分析" if kind == "industry" else "概念分析"

    # 1. 取轮动矩阵
    rotation = build_rps_rotation(repo, days, kind, level)
    dates = rotation.get("dates") or []
    columns = rotation.get("columns") or {}

    if not dates or not columns:
        yield json.dumps({
            "type": "error",
            "message": f"暂无{dim}轮动数据,请先在「{page}」页获取{dim}数据源",
        }, ensure_ascii=False)
        return

    # 2. 预计算资金结构指标与轮动信号 (失败不阻断, 降级为空)
    try:
        sector_metrics, dragon_tiger_available = _compute_sector_capital_metrics(
            repo, dates, kind=kind, level=level,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("rotation analyze: 资金结构指标计算失败, 降级为空: %s", e)
        sector_metrics, dragon_tiger_available = {}, False
    signals = _compute_rotation_signals(dates, columns, sector_metrics=sector_metrics)

    # 3. 大盘背景 (失败不阻断, 降级为空)
    try:
        overview = build_market_overview(repo, quote_service, depth_service)
    except Exception as e:  # noqa: BLE001
        logger.warning("rotation analyze: 大盘背景获取失败, 降级为空: %s", e)
        overview = {}

    # 4. meta 事件
    yield json.dumps({
        "type": "meta",
        "days": days,
        "summary": _build_summary(signals),
    }, ensure_ascii=False)

    # 5. 构建 prompt + 流式调用 LLM
    try:
        from app.services.ai_provider import ai_configured, stream_ai_text

        if not ai_configured():
            from app import secrets_store
            from app.services.ai_provider import PERSONAL_MISSING_KEY_MESSAGE

            msg = (
                PERSONAL_MISSING_KEY_MESSAGE
                if secrets_store.is_personal_ai_user()
                else "AI 未配置，请在后端 .env 配置 AI_API_KEY"
            )
            yield json.dumps({"type": "error", "message": msg}, ensure_ascii=False)
            return

        user_prompt = _build_user_prompt(
            signals,
            overview,
            days,
            dates,
            focus,
            kind,
            dragon_tiger_available=dragon_tiger_available,
        )
        got_content = False
        async for delta in stream_ai_text(
            [
                {"role": "system", "content": _build_system_prompt(kind)},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.5,
            # 不限制输出(推理模型思考 token 计入预算, 见 ai_provider.stream_ai_text)
            max_tokens=None,
            prefer_final_answer=True,
        ):
            got_content = True
            yield json.dumps({"type": "delta", "content": delta}, ensure_ascii=False)

    except Exception as e:
        logger.exception("AI %s rotation analyze failed: %s", kind, e)
        yield json.dumps({"type": "error", "message": f"AI 轮动分析失败: {e}"}, ensure_ascii=False)
        return

    if not got_content:
        logger.warning("AI %s rotation analyze ended with empty content", kind)
        yield json.dumps({"type": "error", "message": "AI 未返回正文(输出被截断), 请重试"}, ensure_ascii=False)
        return
    yield json.dumps({"type": "done"}, ensure_ascii=False)
