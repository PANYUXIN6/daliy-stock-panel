"""短线风向标服务 (fuyao 专有) — 复盘页卡片 + AI 复盘上下文。

非路由数据集: tickflow 无对应能力, 直接经 custom_sources 调 fuyao provider;
fuyao 未配置时返回 source_unavailable 状态, 前端降级提示。

数据契约 (实测 2026-08-30, 60 交易日回测 353 样本):
- 每日 5~6 只, 服务端筛选的竞价异动股, 附概念标签
- 名单当日 (开盘买→收盘卖) 均值 +0.54% vs 全市场 +0.10%, 有真实当日选股能力;
  但高开≥5% 子集当日 -1.97% (追高陷阱) → 前端对高开子集标「追高风险」
- 次日无显著优势 (+0.08%), 定位为「当日观察名单」而非隔夜轮动信号

缓存策略 (与 dragon_tiger 同模式):
- 后台采集按日落 JSON 缓存 (data/auction_benchmark/date=YYYY-MM-DD.json)，包含当日结果
- 查询只读缓存，不触发插件注册表加载或供应商请求
- 收益 enrich (当日oc/全天/次日) 不落缓存 — 次日数据晚到, 读取时现算
- 当日名单由后台刷新；目标日尚未采集时返回 no_data
- 未指定日期时使用北京时间当日，显式日期保持原值。
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date as date_cls
from pathlib import Path

import polars as pl

from app.market_time import cn_today

logger = logging.getLogger(__name__)

_DATE_DIR_RE = re.compile(r"^date=(\d{4}-\d{2}-\d{2})$")


def _local_trading_days(data_dir: Path) -> list[date_cls]:
    """本地日K分区日期 = 已知交易日集合 (升序)。扫描失败返回空。"""
    out: set[date_cls] = set()
    for folder in ("kline_daily", "kline_daily_enriched"):
        root = data_dir / folder
        try:
            for d in root.iterdir():
                m = _DATE_DIR_RE.match(d.name)
                if d.is_dir() and m:
                    try:
                        out.add(date_cls.fromisoformat(m.group(1)))
                    except ValueError:
                        continue
        except OSError:
            continue
    return sorted(out)


def _prev_trading_day(data_dir: Path, d: date_cls) -> date_cls | None:
    days = _local_trading_days(data_dir)
    earlier = [x for x in days if x < d]
    return max(earlier) if earlier else None


def _next_trading_day(data_dir: Path, d: date_cls) -> date_cls | None:
    days = _local_trading_days(data_dir)
    later = [x for x in days if x > d]
    return min(later) if later else None


def _provider():
    from app.data_providers import custom as custom_sources

    if not custom_sources.is_custom_provider("fuyao"):
        return None
    return custom_sources.get_provider("fuyao")


def _cache_path(data_dir: Path, d: date_cls) -> Path:
    return data_dir / "auction_benchmark" / f"date={d.isoformat()}.json"


def _load_cache(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _store_cache(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _raw_items(data: dict) -> list[dict]:
    items = data.get("item")
    return [r for r in items if isinstance(r, dict)] if isinstance(items, list) else []


def _read_day_bars(
    data_dir: Path,
    folder: str,
    d: date_cls,
    symbols: list[str],
) -> pl.DataFrame:
    """读取单日正式成交的 open/close（过滤盘中 quote_ts 与停牌零量/非正价行）。"""
    root = data_dir / folder / f"date={d.isoformat()}"
    try:
        files = sorted(root.glob("*.parquet"))
        if not files:
            return pl.DataFrame()
        frames: list[pl.DataFrame] = []
        for f in files:
            schema = pl.read_parquet_schema(f)
            cols = [c for c in ("symbol", "open", "close", "volume", "quote_ts") if c in schema]
            if not {"symbol", "open", "close"} <= set(cols):
                continue
            df = pl.read_parquet(f, columns=cols)
            if symbols:
                df = df.filter(pl.col("symbol").is_in(symbols))
            if "quote_ts" in df.columns:
                df = df.filter(pl.col("quote_ts").is_null())
            if "volume" in df.columns:
                df = df.filter(pl.col("volume").is_finite() & (pl.col("volume") > 0))
            df = df.filter(
                pl.col("open").is_finite() & (pl.col("open") > 0)
                & pl.col("close").is_finite() & (pl.col("close") > 0)
            )
            if not df.is_empty():
                frames.append(
                    df.select(
                        pl.col("symbol").cast(pl.String),
                        pl.lit(d).cast(pl.Date).alias("date"),
                        pl.col("open").cast(pl.Float64),
                        pl.col("close").cast(pl.Float64),
                    )
                )
        if not frames:
            return pl.DataFrame()
        return pl.concat(frames).unique(subset=["symbol", "date"], keep="last", maintain_order=True)
    except (OSError, pl.exceptions.PolarsError):
        return pl.DataFrame()


def _has_formal_enriched_partition(data_dir: Path, d: date_cls) -> bool:
    """判断指定日期的 kline_daily_enriched 是否存在正式收盘数据（含 quote_ts 为空行）。"""
    root = data_dir / "kline_daily_enriched" / f"date={d.isoformat()}"
    try:
        files = sorted(root.glob("*.parquet"))
    except OSError:
        return False
    if not files:
        return False
    for f in files:
        try:
            schema = pl.read_parquet_schema(f)
            lf = pl.scan_parquet(f)
            if "quote_ts" in schema:
                lf = lf.filter(pl.col("quote_ts").is_null())
            if lf.limit(1).collect().height > 0:
                return True
        except (OSError, pl.exceptions.PolarsError):
            continue
    return False


def _load_qfq_bars(data_dir: Path, dates: list[date_cls], symbols: list[str]) -> dict[tuple[str, date_cls], tuple[float, float]]:
    """加载多日同基准前复权 (open, close)；全窗口均具备正式 enriched 时消费之，否则统一回退 kline_daily + adj_factor。"""
    if not dates or not symbols:
        return {}
    use_enriched = all(_has_formal_enriched_partition(data_dir, d) for d in dates)
    folder = "kline_daily_enriched" if use_enriched else "kline_daily"
    frames = [df for d in dates if not (df := _read_day_bars(data_dir, folder, d, symbols)).is_empty()]
    if not frames and not use_enriched:
        # 仅存在部分日期正式 enriched 而本地无 kline_daily 时（如盘中快照混入次日目录），降级读取正式 enriched 分区
        frames = [df for d in dates if not (df := _read_day_bars(data_dir, "kline_daily_enriched", d, symbols)).is_empty()]
        use_enriched = True
    if not frames:
        return {}
    combined = pl.concat(frames).unique(subset=["symbol", "date"], keep="last", maintain_order=True)
    if not use_enriched:
        factor_path = data_dir / "adj_factor" / "all.parquet"
        if factor_path.is_file():
            try:
                from app.indicators.pipeline import _apply_adj_factor, validated_factor_events

                factors = validated_factor_events(
                    pl.read_parquet(factor_path).filter(pl.col("symbol").is_in(symbols)),
                    through=max(dates),
                )
                combined = _apply_adj_factor(combined, factors)
            except (OSError, pl.exceptions.PolarsError):
                logger.warning("盘前风向标应用复权因子失败，降级使用原价", exc_info=True)
    out: dict[tuple[str, date_cls], tuple[float, float]] = {}
    for sym, d, o, c in combined.select("symbol", "date", "open", "close").iter_rows():
        if o is not None and c is not None and o > 0 and c > 0:
            out[(sym, d)] = (float(o), float(c))
    return out


def _enrich(data_dir: Path, trade_date: date_cls, items: list[dict]) -> list[dict]:
    """名单叠加真实前复权收益: day0_oc (开盘买→收盘卖) / day0_pct (全天) / d1_pct (次日)。

    用相邻前复权分区现算, 不落缓存 — 次日分区晚到时先给 None, 到了自然补上。
    """
    symbols = sorted({str(r.get("thscode") or "") for r in items if r.get("thscode")})
    prev = _prev_trading_day(data_dir, trade_date)
    nxt = _next_trading_day(data_dir, trade_date)
    needed_dates = [d for d in (prev, trade_date, nxt) if d is not None]
    bars = _load_qfq_bars(data_dir, needed_dates, symbols)

    out: list[dict] = []
    for r in items:
        sym = str(r.get("thscode") or "")
        oc = pct = d1 = None
        cur = bars.get((sym, trade_date))
        if cur is not None:
            o, c = cur
            oc = c / o - 1.0
            if prev is not None:
                prev_bar = bars.get((sym, prev))
                if prev_bar is not None and prev_bar[1] > 0:
                    pct = c / prev_bar[1] - 1.0
            if nxt is not None:
                next_bar = bars.get((sym, nxt))
                if next_bar is not None and c > 0:
                    d1 = next_bar[1] / c - 1.0
        out.append({
            "thscode": sym,
            "ticker": r.get("ticker"),
            "name": r.get("name"),
            "auction_pct": r.get("auction_pct"),
            "tags": [str(t) for t in (r.get("tags") or [])],
            "day0_oc": oc,
            "day0_pct": pct,
            "d1_pct": d1,
        })
    return out


def _base_payload(data_dir: Path, trade_date: date_cls, data: dict) -> dict:
    return {
        "state": "ok",
        "requested_date": trade_date.isoformat(),
        "trade_date": str(data.get("date") or trade_date.isoformat()),
        "count": len(_raw_items(data)),
        "raw_items": _raw_items(data),
    }


def get_auction_benchmark(data_dir: Path, target: date_cls | None = None) -> dict:
    """只读后台榜单，收益使用本地日线计算。"""
    day = target or cn_today()
    cached = _load_cache(_cache_path(data_dir, day))
    if cached is None:
        return {"state": "no_data", "requested_date": day.isoformat()}
    if cached.get("state") == "source_unavailable":
        return cached
    return _respond(data_dir, day, cached, cached.get("state") or "ok")


def prepare_auction_benchmark(data_dir: Path, target: date_cls | None = None) -> dict:
    """预取竞价名单，不写缓存、不发布更新，也不读取日线计算收益。

    目标日期随返回值固定，后台取数跨日期后也不会落到另一天的缓存中。
    上游失败继续抛出，调用方可保留既有缓存而不发布半成品。
    """
    day = target or cn_today()
    provider = _provider()
    if provider is None:
        return {"state": "source_unavailable", "requested_date": day.isoformat()}
    data = provider.short_term_benchmark(day.isoformat())
    return _base_payload(data_dir, day, data)


def commit_auction_benchmark(prepared: dict, data_dir: Path) -> dict:
    """由采集主线程提交预取结果，再用已就绪的本地日线计算展示收益。"""
    from app.services.shared_runtime import publish_data_update

    day = date_cls.fromisoformat(prepared["requested_date"])
    payload = prepared
    _store_cache(_cache_path(data_dir, day), payload)
    publish_data_update(data_dir, ["auction_benchmark"])
    return get_auction_benchmark(data_dir, day)


def sync_auction_benchmark(data_dir: Path, target: date_cls | None = None) -> dict:
    """collector 更新当日竞价名单；读取端不隐式拉取或补齐。"""
    return commit_auction_benchmark(prepare_auction_benchmark(data_dir, target), data_dir)


def _respond(
    data_dir: Path,
    trade_date: date_cls,
    base: dict,
    state: str,
) -> dict:
    """缓存原始容器 → 叠加收益 enrich 后的前端容器。"""
    return {
        "state": state,
        "requested_date": base.get("requested_date"),
        "trade_date": base.get("trade_date") or trade_date.isoformat(),
        "count": base.get("count") or 0,
        "items": _enrich(data_dir, trade_date, base.get("raw_items") or []),
    }


def build_recap_context(data_dir: Path, as_of: date_cls | str | None = None) -> str:
    """AI 复盘的盘前风向标摘要段 (纯文本, 失败返回空串不影响复盘)。"""
    try:
        target = date_cls.fromisoformat(as_of) if isinstance(as_of, str) else as_of
        payload = get_auction_benchmark(data_dir, target)
        if payload.get("state") != "ok":
            return ""
        items = payload.get("items") or []
        if not items:
            return ""
        trade_date = payload.get("trade_date") or ""
        lines = [f"(数据日期: {trade_date})"]
        segs = []
        for i in items:
            seg = (f"{i.get('name')}({i.get('thscode')}) 竞价{(i.get('auction_pct') or 0):+.2f}%"
                   f"[{'·'.join(i.get('tags') or [])}]")
            if i.get("day0_oc") is not None:
                seg += f" → 当日开盘买{i['day0_oc']*100:+.2f}%"
            if i.get("d1_pct") is not None:
                seg += f", 次日{i['d1_pct']*100:+.2f}%"
            segs.append(seg)
        lines.append("盘前风向标名单: " + "; ".join(segs))
        ocs = [i["day0_oc"] for i in items if i.get("day0_oc") is not None]
        if ocs:
            lines.append(f"名单当日(开盘买→收盘卖)均值 {sum(ocs)/len(ocs)*100:+.2f}%")
        return "\n".join(lines)
    except Exception as e:  # noqa: BLE001 — 摘要失败不影响复盘主流程
        logger.debug("盘前风向标复盘摘要构建失败: %s", e)
        return ""
