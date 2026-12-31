"""自动跟单规则域 — 监控事件触发模拟盘自动下单 (V2)。

规则匹配: 事件 source=="strategy" 且 strategy_id 相等 (跟策略), 或 rule_id 相等
(跟任意监控规则, 含信号/价格规则)。仓位: 固定金额 或 账户权益百分比。
冷却: 同规则同 symbol 最近一次自动下单后 N 个交易日内不再触发 (按订单
created_at 日期判断, 无独立状态文件 — 可由订单列表重放推导)。

规则按账户存放 (accounts/{account_id}/auto_rules/), 账户间隔离;
on_rule_events 由钩子对每个账户各调一次。

触发链路: quote_service._evaluate_monitors 产出的 rule_events →
paper_auto.on_rule_events → paper.create_order(source=f"auto:{rule_id}")。
所有下单走 paper 域的同一把锁与校验, 账户冻结/资金/涨跌停等约束自动生效。
"""
from __future__ import annotations

import json
import logging
import math
import threading
import uuid
from datetime import date as _date
from datetime import datetime
from datetime import time as _time
from pathlib import Path

import polars as pl

from app.market_time import CN_TZ, cn_now
from app.services.fs_utils import atomic_write_text
from app.services.path_locks import path_lock
from app.services.private_storage import identifier
from app.strategy import paper
from app.strategy.intraday_features import build_feature_frame

logger = logging.getLogger(__name__)
_STOP_LOCK_GUARD = threading.Lock()
_STOP_LOCKED_TODAY: set[tuple[str, str, str, str]] = set()
_BUY_REJECTED_TODAY: set[tuple[str, str, str, str]] = set()

TAIL_SLOT_WINDOW_START = _time(14, 30)
TAIL_SLOT_WINDOW_END = _time(14, 35)
_MORNING_SESSION_START = _time(9, 30)
_MORNING_SESSION_END = _time(11, 30)
_AFTERNOON_SESSION_START = _time(13, 0)
_AFTERNOON_SESSION_END = _time(15, 0)
LIVE_MINUTE_BAR_MAX_LAG_SECONDS = 180.0
LIVE_MINUTE_BAR_MAX_FUTURE_SKEW_SECONDS = 60.0


def _naive_cn_dt(value: datetime | str | None) -> datetime | None:
    """将时间统一为北京时间墙钟 naive datetime（与分钟 K 存储契约一致）。"""
    dt: datetime | None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(CN_TZ).replace(tzinfo=None)
    return dt


def _trading_half_session(t: _time) -> int | None:
    if _MORNING_SESSION_START <= t <= _MORNING_SESSION_END:
        return 0
    if _AFTERNOON_SESSION_START <= t <= _AFTERNOON_SESSION_END:
        return 1
    return None


def is_live_minute_bar_fresh(
    bar_dt: datetime | str | None,
    now_dt: datetime | str | None,
    *,
    max_lag_seconds: float = LIVE_MINUTE_BAR_MAX_LAG_SECONDS,
    max_future_skew_seconds: float = LIVE_MINUTE_BAR_MAX_FUTURE_SKEW_SECONDS,
) -> bool:
    """校验最新 1m bar 对实时评估时刻是否新鲜：同日、同半场交易时段、且采集滞后有界。"""
    bar_naive = _naive_cn_dt(bar_dt)
    now_naive = _naive_cn_dt(now_dt)
    if bar_naive is None or now_naive is None:
        return False
    if bar_naive.date() != now_naive.date():
        return False
    bar_sess = _trading_half_session(bar_naive.time())
    now_sess = _trading_half_session(now_naive.time())
    if bar_sess is None or now_sess is None or bar_sess != now_sess:
        return False
    lag_seconds = (now_naive - bar_naive).total_seconds()
    return -float(max_future_skew_seconds) <= lag_seconds <= float(max_lag_seconds)


def is_tail_slot_window(now: datetime | _time) -> bool:
    """14:30 尾盘先手槽仅在 14:30..14:35 有界窗口内消费，禁止盘尾迟到重放。"""
    if isinstance(now, datetime):
        t = now.astimezone(CN_TZ).time() if now.tzinfo is not None else now.time()
    else:
        t = now
    return TAIL_SLOT_WINDOW_START <= t <= TAIL_SLOT_WINDOW_END


def _dir(data_dir: Path, account_id: str) -> Path:
    d = paper._root(data_dir, account_id) / "auto_rules"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _now_iso() -> str:
    return cn_now().isoformat()


def _new_id() -> str:
    return f"arule_{datetime.now().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}"


def validate_rule(rule: dict) -> None:
    """校验规则字段, 非法抛 ValueError (中文信息)。"""
    if (rule.get("name") or "").strip() == "":
        raise ValueError("规则名称不能为空")
    if rule.get("match_kind") not in ("strategy", "rule", "evening_plan"):
        raise ValueError(f"match_kind 非法: {rule.get('match_kind')!r} (应为 strategy / rule / evening_plan)")
    if not (rule.get("match_id") or "").strip():
        raise ValueError("match_id 不能为空")
    if rule.get("match_kind") == "evening_plan":
        tokens = {t.strip().upper() for t in str(rule.get("match_id")).split(",") if t.strip()}
        if tokens != {"ALL"} and not (tokens and tokens <= {"A", "B", "W", "S"}):
            raise ValueError("evening_plan 的 match_id 应为 all 或 A/B/W/S 组合")
    if rule.get("side") not in ("buy", "sell", "auto"):
        raise ValueError(f"side 非法: {rule.get('side')!r}")
    if rule.get("match_kind") == "evening_plan" and rule.get("side") not in ("buy", "auto"):
        raise ValueError("evening_plan 仅支持 side=buy 或 side=auto（买入跟单并自动止损）")
    if rule.get("side") == "auto" and rule.get("match_kind") not in ("strategy", "evening_plan"):
        raise ValueError("side=auto 仅支持 strategy 或 evening_plan")
    if rule.get("size_mode") not in ("fixed_amount", "pct_equity", "evening_cap"):
        raise ValueError(f"size_mode 非法: {rule.get('size_mode')!r}")
    if rule.get("size_mode") == "evening_cap" and rule.get("match_kind") != "evening_plan":
        raise ValueError("size_mode=evening_cap 仅支持 evening_plan")
    value = rule.get("size_value")
    if rule.get("size_mode") != "evening_cap":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise ValueError("size_value 必须是正数")
        if rule.get("size_mode") == "pct_equity" and value > 100:
            raise ValueError("pct_equity 的 size_value 不能超过 100 (%)")
    if rule.get("order_type") not in ("market", "next_open", "close"):
        raise ValueError(f"order_type 非法: {rule.get('order_type')!r}")
    cooldown = rule.get("cooldown_days", 0)
    if isinstance(cooldown, bool) or not isinstance(cooldown, int) or cooldown < 0:
        raise ValueError("cooldown_days 必须是非负整数")
    max_positions = rule.get("max_positions", 0)
    if isinstance(max_positions, bool) or not isinstance(max_positions, int) or max_positions < 0:
        raise ValueError("max_positions 必须是非负整数 (0 = 不限制)")
    respect_recap = rule.get("respect_recap_warnings", False)
    if not isinstance(respect_recap, bool):
        raise ValueError("respect_recap_warnings 必须是布尔值")


def normalize_rule(rule: dict) -> dict:
    d = dict(rule)
    d["name"] = (d.get("name") or "").strip()
    d["match_id"] = (d.get("match_id") or "").strip()
    # 存量缺字段规则保持原买入语义；新界面显式传 auto。
    d.setdefault("side", "buy")
    d.setdefault("size_mode", "fixed_amount")
    d.setdefault("order_type", "market" if d.get("match_kind") == "evening_plan" else "next_open")
    d.setdefault("cooldown_days", 5)
    d.setdefault("max_positions", 0)   # 0 = 不限制 (对齐回测 max_positions 语义)
    d["respect_recap_warnings"] = bool(d.get("respect_recap_warnings", False))
    d.setdefault("enabled", True)
    d.setdefault("created_at", _now_iso())
    return d


def load_auto_rules(data_dir: Path, account_id: str = paper.DEFAULT_ACCOUNT_ID, enabled_only: bool = False) -> list[dict]:
    out: list[dict] = []
    for f in sorted(_dir(data_dir, account_id).glob("arule_*.json")):
        try:
            r = normalize_rule(json.loads(f.read_text(encoding="utf-8")))
            if enabled_only and not r.get("enabled"):
                continue
            out.append(r)
        except Exception as e:  # noqa: BLE001 - 单条自动交易规则读取与规范化失败按文件隔离。
            logger.warning("paper auto rule load failed %s: %s", f.name, e, exc_info=True)
    return out


def _rule_path(data_dir: Path, account_id: str, rule_id: str) -> Path:
    return _dir(data_dir, account_id) / f"{identifier(rule_id)}.json"


def save_auto_rule(data_dir: Path, rule: dict, account_id: str = paper.DEFAULT_ACCOUNT_ID) -> dict:
    validate_rule(rule)
    p = _rule_path(data_dir, account_id, str(rule["id"]))
    with path_lock(p):
        atomic_write_text(p, json.dumps(rule, ensure_ascii=False, indent=2))
    return rule


def create_auto_rule(data_dir: Path, rule: dict, account_id: str = paper.DEFAULT_ACCOUNT_ID) -> dict:
    rule = normalize_rule({**rule, "id": _new_id()})
    validate_rule(rule)
    return save_auto_rule(data_dir, rule, account_id)


def update_auto_rule(
    data_dir: Path,
    rule_id: str,
    patch: dict,
    account_id: str = paper.DEFAULT_ACCOUNT_ID,
) -> dict | None:
    p = _rule_path(data_dir, account_id, rule_id)
    with path_lock(p):
        if not p.exists():
            return None
        existing = normalize_rule(json.loads(p.read_text(encoding="utf-8")))
        merged = normalize_rule({
            **existing,
            **patch,
            "id": existing["id"],
            "created_at": existing["created_at"],
        })
        validate_rule(merged)
        atomic_write_text(p, json.dumps(merged, ensure_ascii=False, indent=2))
        return merged


def delete_auto_rule(data_dir: Path, rule_id: str, account_id: str = paper.DEFAULT_ACCOUNT_ID) -> bool:
    p = _rule_path(data_dir, account_id, rule_id)
    with path_lock(p):
        if p.exists():
            p.unlink()
            return True
    return False


def set_enabled(data_dir: Path, rule_id: str, enabled: bool, account_id: str = paper.DEFAULT_ACCOUNT_ID) -> dict | None:
    p = _rule_path(data_dir, account_id, rule_id)
    with path_lock(p):
        if not p.exists():
            return None
        rule = normalize_rule(json.loads(p.read_text(encoding="utf-8")))
        rule["enabled"] = enabled
        return save_auto_rule(data_dir, rule, account_id)


def _matches(rule: dict, ev: dict) -> bool:
    if rule["match_kind"] == "strategy":
        return ev.get("source") == "strategy" and ev.get("strategy_id") == rule["match_id"]
    if rule["match_kind"] == "evening_plan":
        return False
    return ev.get("rule_id") == rule["match_id"]


def strategy_monitor_rules(data_dir: Path) -> list[dict]:
    """从启用的策略跟单派生内部事件源，与可见监控规则独立。"""
    strategy_ids: set[str] = set()
    for account_id in paper.list_account_ids(data_dir):
        account = paper.get_account(data_dir, account_id)
        if account is None or account.get("status") != "active":
            continue
        strategy_ids.update(
            rule["match_id"]
            for rule in load_auto_rules(data_dir, account_id, enabled_only=True)
            if rule.get("match_kind") == "strategy"
        )
    return [{
        "id": f"paper_strategy_{strategy_id}", "name": "模拟盘策略跟单",
        "type": "strategy", "strategy_id": strategy_id, "asset_type": "stock",
        "scope": "all", "enabled": True, "cooldown_seconds": 0,
        "notify_events": ["buy_signal", "sell_signal", "pool_entry", "pool_exit"],
        # 普通监控批量合并文案，跟单必须保留每只股票的价格和方向。
        "batch_events": False,
    } for strategy_id in sorted(strategy_ids)]


def _in_cooldown(
    data_dir: Path,
    rule: dict,
    symbol: str,
    cooldown_days: int,
    account_id: str,
    *,
    orders: list[dict] | None = None,
    today_date: _date | None = None,
) -> bool:
    """同规则同 symbol 最近一次有效自动下单是否仍在冷却期 (排除 cancelled/expired)。"""
    if cooldown_days <= 0:
        return False
    prefix = f"auto:{rule['id']}"
    today = today_date or cn_now().date()
    source_orders = orders if orders is not None else paper.load_orders(data_dir, account_id)
    for order in source_orders:
        if order.get("status") in ("cancelled", "expired"):
            continue
        if order.get("source") != prefix or order.get("symbol") != symbol:
            continue
        raw_day = order.get("trade_date") or str(order.get("created_at") or "")[:10]
        try:
            created = _date.fromisoformat(raw_day[:10])
        except (KeyError, ValueError):
            continue
        if (today - created).days < cooldown_days:
            return True
    return False


def _sizing_qty(
    data_dir: Path,
    rule: dict,
    ref_price: float,
    account_id: str,
    *,
    account: dict | None = None,
    nav_rows: list[dict] | None = None,
) -> int:
    if ref_price <= 0:
        return 0
    if rule["size_mode"] == "fixed_amount":
        amount = float(rule["size_value"])
    else:  # pct_equity: 按账户总权益 (现金 + 最新定版持仓市值)
        acc = account if account is not None else paper.get_account(data_dir, account_id)
        if acc is None:
            return 0
        rows = nav_rows if nav_rows is not None else paper.load_nav(data_dir, account_id)
        equity = rows[-1]["nav"] if rows else float(acc["cash"])
        amount = equity * float(rule["size_value"]) / 100.0
    return paper.qty_from_amount(amount, ref_price)


def _position_slots_used(
    data_dir: Path,
    account_id: str,
    *,
    positions: dict[str, dict] | None = None,
    orders: list[dict] | None = None,
) -> set[str]:
    """已占用的持仓槽: 当前持仓标的 + 待成交买单标的 (去重)。
    模拟盘 next_open 单未成交也占槽, 防同日多信号重复开仓超限。"""
    used: set[str] = set()
    pos_map = positions if positions is not None else paper.load_positions(data_dir, account_id)
    for symbol, p in pos_map.items():
        if p["qty"] > 0:
            used.add(symbol)
    order_list = orders if orders is not None else paper.load_orders(data_dir, account_id)
    for o in order_list:
        if o.get("status") == "pending" and o["side"] == "buy":
            used.add(o["symbol"])
    return used


def _sell_capacity_from_snapshot(
    positions: dict[str, dict],
    orders: list[dict],
    symbol: str,
    today_iso: str,
) -> tuple[int, int] | None:
    pos = positions.get(symbol)
    if pos is None or pos["qty"] <= 0:
        return None
    available = paper._available_of(pos, today_iso)
    pending_sell = sum(
        int(o["qty"]) for o in orders
        if o.get("status") == "pending" and o.get("side") == "sell" and o.get("symbol") == symbol
    )
    return available, pending_sell


_AUTO_BUY_TYPES = {"buy_signal", "pool_entry"}


def _resolve_side(rule: dict, ev: dict) -> str | None:
    """规则方向 → 本次事件实际方向。side=auto (跟策略信号): 入场/进池买,
    出场/移出卖; 其余按规则固定方向。返回 None 表示该事件不适用 (如 auto
    收到无方向语义的事件类型)。"""
    side = rule.get("side", "buy")
    if side != "auto":
        return side
    if rule.get("match_kind") == "evening_plan":
        return "sell" if str(ev.get("rule_id") or "").startswith("evening_stop_") else None
    etype = str(ev.get("type") or "")
    if etype in _AUTO_BUY_TYPES:
        return "buy"
    if etype in ("sell_signal", "pool_exit"):
        return "sell"
    return None


def _held_qty(data_dir: Path, symbol: str, account_id: str) -> int:
    p = paper.load_positions(data_dir, account_id).get(symbol)
    return int(p["qty"]) if p else 0


def on_rule_events(data_dir: Path, events: list[dict], account_id: str = paper.DEFAULT_ACCOUNT_ID,
                   *, strategy_events: list[dict] | None = None) -> list[dict]:
    """监控事件 → 自动下单。返回本次创建的订单列表 (被拒订单只记日志)。

    触发条件: 事件带 symbol 与价格、有规则匹配、未冷却; 下单复用 paper.create_order
    (冻结/资金/T+1/涨跌停等校验自动生效), ref_price 用事件价格 (当前快照价)。
    买入信号受 max_positions 约束 (对齐回测口径): 已持仓 + 待成交买单的标的数
    达到上限后, 新标的开仓被跳过; 已持仓标的加仓与卖出信号不受限。
    """
    created: list[dict] = []
    if not events and not strategy_events:
        return created
    rules = load_auto_rules(data_dir, account_id, enabled_only=True)
    if not rules:
        return created
    batches = [(events, False)]
    if strategy_events is not None:
        batches.append((strategy_events, True))
    ordered: set[tuple[str, str, str]] = set()
    with paper.PAPER_LOCK:
        # 锁内单次预加载订单/持仓/账户/净值快照，避免事件×规则循环重复全目录读盘
        orders_snap = paper.load_orders(data_dir, account_id)
        positions_snap = paper.load_positions(data_dir, account_id)
        acc_snap = paper.get_account(data_dir, account_id)
        nav_snap = paper.load_nav(data_dir, account_id)
        today_iso = paper.cn_today().isoformat()
        for ev, internal in ((ev, internal) for batch, internal in batches for ev in batch):
            symbol = (ev.get("symbol") or "").strip()
            price = ev.get("price")
            if not symbol or price is None or price <= 0:
                continue
            for rule in rules:
                # 独立来源接线后，策略跟单仅消费内部事件；按规则跟单仍消费公开规则。
                if strategy_events is not None and (rule["match_kind"] == "strategy") != internal:
                    continue
                if not _matches(rule, ev):
                    continue
                side = _resolve_side(rule, ev)
                if side is None:
                    continue
                order_key = (rule["id"], symbol, side)
                if order_key in ordered:
                    continue
                # 自动出场不受入场冷却限制，否则默认五天冷却会吞掉退出信号。
                if not (rule.get("side") == "auto" and side == "sell") and _in_cooldown(
                    data_dir, rule, symbol, int(rule.get("cooldown_days", 0)), account_id,
                    orders=orders_snap,
                ):
                    continue
                if side == "buy":
                    max_positions = int(rule.get("max_positions", 0))
                    if max_positions > 0:
                        used = _position_slots_used(
                            data_dir, account_id, positions=positions_snap, orders=orders_snap,
                        )
                        if len(used) >= max_positions and symbol not in used:
                            logger.info(
                                "paper auto %s: %s 跳过开仓 — 已达最大持仓 %d (%s)",
                                rule["name"], symbol, max_positions, ", ".join(sorted(used)) or "空",
                            )
                            continue
                    qty = _sizing_qty(
                        data_dir, rule, float(price), account_id,
                        account=acc_snap, nav_rows=nav_snap,
                    )
                else:
                    # 统一复用 T+1 与 pending 卖出额度，避免 auto 卖出无视 T+1 或挂单超卖
                    held = _sell_capacity_from_snapshot(positions_snap, orders_snap, symbol, today_iso)
                    if held is None:
                        continue
                    available, pending_sell = held
                    sellable = paper.normalize_qty(available - pending_sell)
                    if rule.get("side") == "auto":
                        qty = sellable
                        if qty <= 0:
                            continue
                    else:
                        qty = _sizing_qty(
                            data_dir, rule, float(price), account_id,
                            account=acc_snap, nav_rows=nav_snap,
                        )
                        qty = min(qty, sellable)
                if qty <= 0:
                    logger.info("paper auto %s: %s 金额不足以一手 (价 %s)", rule["name"], symbol, price)
                    continue
                order, err = paper.create_order(
                    data_dir, symbol, side,
                    account_id=account_id,
                    qty=qty,
                    order_type=rule["order_type"],
                    ref_price=float(price),
                    source=f"auto:{rule['id']}",
                )
                if err:
                    logger.info("paper auto %s: %s 下单被拒: %s", rule["name"], symbol, err)
                    continue
                created.append(order)
                orders_snap.append(order)
                ordered.add(order_key)
                logger.info("paper auto %s: %s 触发 %s %d 股 (%s)", rule["name"], symbol, side, qty, order["id"])
    return created


_ORDER_TYPE_LABEL = {"market": "即时", "next_open": "次日开盘", "close": "当日收盘"}


def auto_order_events(created: list[dict], account_id: str = paper.DEFAULT_ACCOUNT_ID) -> list[dict]:
    """自动跟单创建的订单 → 推送事件。与成交事件同构 (source=paper 对齐
    AlertEvent), 走同一推送通道; rule_id 从 order.source (auto:{rule_id}) 还原。
    """
    events: list[dict] = []
    for o in created:
        source = str(o.get("source", ""))
        rule_id = source.removeprefix("auto:") if source.startswith("auto:") else ""
        side_label = "买入" if o["side"] == "buy" else "卖出"
        type_label = _ORDER_TYPE_LABEL.get(o["order_type"], o["order_type"])
        events.append({
            "source": "paper",
            "type": "auto_order",
            "severity": "info",
            "ts": int(cn_now().timestamp() * 1000),
            "symbol": o["symbol"],
            "rule_id": rule_id,
            "side": o["side"],
            "qty": o["qty"],
            "account_id": account_id,
            "message": f"自动跟单触发{side_label}下单 ({type_label}) {o['qty']}股",
        })
    return events


def _evening_plan_pools(match_id: str) -> set[str]:
    tokens = {t.strip().upper() for t in str(match_id or "all").split(",") if t.strip()}
    return {"A", "B", "W", "S"} if not tokens or "ALL" in tokens else tokens


def _order_trade_day(order: dict) -> str:
    raw = order.get("trade_date") or str(order.get("created_at") or "")[:10]
    return str(raw)[:10]


def _pending_buy_notional(orders: list[dict], prices: dict[str, float], *, symbol: str | None = None) -> float:
    total = 0.0
    for order in orders:
        if order.get("status") != "pending" or order.get("side") != "buy":
            continue
        if symbol is not None and order.get("symbol") != symbol:
            continue
        px = _positive_finite(prices.get(order["symbol"])) or _positive_finite(order.get("ref_price")) or 0.0
        total += max(0.0, px * int(order.get("qty") or 0))
    return total


def _stop_lock_key(data_dir: Path, account_id: str, day_str: str, symbol: str) -> tuple[str, str, str, str]:
    scope_root = str(paper._root(data_dir, account_id).resolve())
    return (scope_root, account_id, day_str, symbol)


def _mark_stop_locked(data_dir: Path, account_id: str, day_str: str, symbol: str) -> None:
    key = _stop_lock_key(data_dir, account_id, day_str, symbol)
    with _STOP_LOCK_GUARD:
        if any(item[2] != day_str for item in _STOP_LOCKED_TODAY):
            stale = {item for item in _STOP_LOCKED_TODAY if item[2] != day_str}
            _STOP_LOCKED_TODAY.difference_update(stale)
        _STOP_LOCKED_TODAY.add(key)


def _mark_buy_rejected(data_dir: Path, account_id: str, day_str: str, symbol: str) -> None:
    key = _stop_lock_key(data_dir, account_id, day_str, symbol)
    with _STOP_LOCK_GUARD:
        if any(item[2] != day_str for item in _BUY_REJECTED_TODAY):
            stale = {item for item in _BUY_REJECTED_TODAY if item[2] != day_str}
            _BUY_REJECTED_TODAY.difference_update(stale)
        _BUY_REJECTED_TODAY.add(key)


def _is_buy_rejected_today(data_dir: Path, account_id: str, day_str: str, symbol: str) -> bool:
    key = _stop_lock_key(data_dir, account_id, day_str, symbol)
    with _STOP_LOCK_GUARD:
        return key in _BUY_REJECTED_TODAY


def _is_stop_locked_today(
    data_dir: Path,
    account_id: str,
    day_str: str,
    symbol: str,
    orders: list[dict],
    evening_sources: set[str],
) -> bool:
    key = _stop_lock_key(data_dir, account_id, day_str, symbol)
    with _STOP_LOCK_GUARD:
        if key in _STOP_LOCKED_TODAY:
            return True
    for order in orders:
        if (
            order.get("side") == "sell"
            and order.get("status") != "cancelled"
            and order.get("symbol") == symbol
            and order.get("source") in evening_sources
            and _order_trade_day(order) == day_str
        ):
            return True
    return False


def confirm_evening_attack_5m_entry(
    feature_frame: pl.DataFrame | None,
    *,
    eps: float = 1e-10,
) -> dict | None:
    """内置 A 池 5 分钟弱转强入场纯函数（不依赖管理员私有 custom_signals）。

    对齐 evening_attack_5m 契约（min_bars=5）：
      1) vol_ratio_5m_today >= 2.0
      2) price > vwap（且 vwap > 0）
      3) pct_vs_prev_close > 0.0
    """
    if feature_frame is None or feature_frame.is_empty():
        return None
    needed = {"price", "vwap", "vol_ratio_5m_today", "pct_vs_prev_close"}
    feats = feature_frame
    if not needed.issubset(feats.columns):
        raw = feats if "symbol" in feats.columns else feats.with_columns(pl.lit("_").alias("symbol"))
        feats = build_feature_frame(raw)
    if feats.is_empty() or not needed.issubset(feats.columns):
        return None
    hits = (
        feats.with_row_index("_idx")
        .filter(
            (pl.col("_idx") >= 4)
            & pl.col("price").is_not_null()
            & pl.col("vwap").is_not_null()
            & (pl.col("vwap") > 0.0)
            & pl.col("vol_ratio_5m_today").is_not_null()
            & pl.col("pct_vs_prev_close").is_not_null()
            & (pl.col("vol_ratio_5m_today") >= 2.0 - eps)
            & (pl.col("price") > pl.col("vwap") + eps)
            & (pl.col("pct_vs_prev_close") > 0.0)
        )
    )
    if hits.is_empty():
        return None
    row = hits.row(0, named=True)
    px = row.get("price")
    if isinstance(px, bool) or not isinstance(px, (int, float)) or not math.isfinite(float(px)) or float(px) <= 0:
        return None
    return {
        "price": float(px),
        "datetime": row.get("datetime"),
        "idx": int(row["_idx"]),
    }


def _finite_num(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if math.isfinite(val) else None


def _positive_finite(value) -> float | None:
    val = _finite_num(value)
    return val if (val is not None and val > 0.0) else None


def _prepare_live_feature_frame(
    feature_frame: pl.DataFrame | None,
    needed: set[str],
) -> pl.DataFrame | None:
    if feature_frame is None or feature_frame.is_empty():
        return None
    feats = feature_frame
    if not needed.issubset(feats.columns):
        raw = feats if "symbol" in feats.columns else feats.with_columns(pl.lit("_").alias("symbol"))
        feats = build_feature_frame(raw)
    if feats.is_empty() or not needed.issubset(feats.columns):
        return None
    if "datetime" in feats.columns:
        feats = feats.sort("datetime")
    return feats


def confirm_live_evening_attack_5m_entry(
    feature_frame: pl.DataFrame | None,
    *,
    stop_price: float | None = None,
    live_price: float | None = None,
    now: datetime | None = None,
    max_lag_seconds: float = LIVE_MINUTE_BAR_MAX_LAG_SECONDS,
    eps: float = 1e-10,
) -> dict | None:
    """盘中实时 A 池 5m 弱转强确认：仅检查同半场新鲜最新 bar 并以现价复核止损/VWAP。"""
    feats = _prepare_live_feature_frame(
        feature_frame, {"datetime", "price", "vwap", "vol_ratio_5m_today", "pct_vs_prev_close"},
    )
    if feats is None or feats.height < 5:
        return None
    row = feats.row(-1, named=True)
    now_dt = now if now is not None else cn_now()
    if not is_live_minute_bar_fresh(row.get("datetime"), now_dt, max_lag_seconds=max_lag_seconds):
        return None
    bar_px = _positive_finite(row.get("price"))
    vwap = _positive_finite(row.get("vwap"))
    vol_ratio = _finite_num(row.get("vol_ratio_5m_today"))
    pct_prev = _finite_num(row.get("pct_vs_prev_close"))
    if (
        bar_px is None
        or vwap is None
        or vol_ratio is None
        or pct_prev is None
        or vol_ratio < 2.0 - eps
        or bar_px <= vwap + eps
        or pct_prev <= 0.0
    ):
        return None
    stp = _positive_finite(stop_price)
    if stp is not None and bar_px < stp - eps:
        return None
    if live_price is not None:
        cur_px = _positive_finite(live_price)
        if cur_px is None or cur_px <= vwap + eps:
            return None
        if stp is not None and cur_px < stp - eps:
            return None
    return {
        "price": bar_px,
        "datetime": row.get("datetime"),
        "idx": feats.height - 1,
        "vwap": vwap,
    }


def confirm_live_intraday_dip_5m_entry(
    feature_frame: pl.DataFrame | None,
    support_price: float,
    stop_price: float,
    *,
    live_price: float | None = None,
    now: datetime | None = None,
    max_lag_seconds: float = LIVE_MINUTE_BAR_MAX_LAG_SECONDS,
    eps: float = 1e-10,
) -> dict | None:
    """盘中实时低吸 5m 右侧企稳确认：仅检查同半场新鲜最新 bar 并以现价复核止损与支撑。"""
    support = _positive_finite(support_price)
    stop = _positive_finite(stop_price)
    if support is None or stop is None:
        return None
    feats = _prepare_live_feature_frame(
        feature_frame, {"datetime", "price", "vwap", "day_low", "ret_5m"},
    )
    if feats is None or feats.height < 5:
        return None
    row = feats.row(-1, named=True)
    now_dt = now if now is not None else cn_now()
    if not is_live_minute_bar_fresh(row.get("datetime"), now_dt, max_lag_seconds=max_lag_seconds):
        return None
    bar_px = _positive_finite(row.get("price"))
    vwap = _positive_finite(row.get("vwap"))
    day_low = _positive_finite(row.get("day_low"))
    ret_5m = _finite_num(row.get("ret_5m"))
    if bar_px is None or vwap is None or day_low is None or ret_5m is None:
        return None
    entry_floor = min(vwap, support)
    if (
        day_low > support * 1.01 + eps
        or bar_px < stop - eps
        or ret_5m <= 0.0
        or bar_px < entry_floor - eps
    ):
        return None
    if live_price is not None:
        cur_px = _positive_finite(live_price)
        if cur_px is None or cur_px < stop - eps or cur_px < entry_floor - eps:
            return None
    return {
        "price": bar_px,
        "datetime": row.get("datetime"),
        "idx": feats.height - 1,
        "vwap": vwap,
        "day_low": day_low,
        "ret_5m": ret_5m,
    }


def _latest_frame_vwap(
    feature_frame: pl.DataFrame | None,
    *,
    now: datetime | None = None,
) -> float | None:
    if feature_frame is None or feature_frame.is_empty() or "vwap" not in feature_frame.columns:
        return None
    frame = feature_frame.sort("datetime") if "datetime" in feature_frame.columns else feature_frame
    if now is not None and (
        "datetime" not in frame.columns
        or not is_live_minute_bar_fresh(frame["datetime"][-1], now)
    ):
        return None
    return _positive_finite(frame["vwap"][-1])


def _validate_tail_1430_live_candidate(
    cand: dict,
    *,
    prices: dict[str, float],
    feature_frames: dict[str, pl.DataFrame],
    is_pullback: bool,
    now: datetime | None = None,
    eps: float = 1e-10,
) -> tuple[float, float | None] | None:
    """14:30 尾盘买单下单前强制要求有效实时原始价并复核止损、VWAP 与（回踩轨）支撑上界。"""
    sym = str(cand.get("symbol") or "")
    if not sym:
        return None
    px = _positive_finite(prices.get(sym))
    if px is None:
        return None
    stop_px = _positive_finite(cand.get("stop_price"))
    if stop_px is not None and px < stop_px - eps:
        return None
    vwap = _latest_frame_vwap(feature_frames.get(sym), now=now) or _positive_finite(cand.get("vwap"))
    if vwap is not None and px < vwap * 0.99 - eps:
        return None
    if is_pullback:
        support_px = _positive_finite(cand.get("support_price"))
        if support_px is not None and px > support_px * 1.02 + eps:
            return None
    return px, stop_px


def _evaluate_account_evening_stops(
    data_dir: Path,
    day_str: str,
    prices: dict[str, float],
    account_id: str,
    auto_stop_rules: list[dict],
    *,
    prev_close_map: dict[str, float] | None = None,
) -> list[dict]:
    """跨日破位止损（side=='auto'）：按实时 sell_capacity 全平（含除权碎股），封跌停静默待机防刷废单。"""
    if not auto_stop_rules:
        return []
    stop_rule_id = str(auto_stop_rules[0]["id"])
    events: list[dict] = []
    # 锁外预筛并预热前收盘价，避免在 PAPER_LOCK 内扫描日线 Parquet。
    with paper.PAPER_LOCK:
        pre_positions = paper.load_positions(data_dir, account_id)
    candidates: list[tuple[str, float, str, float | None]] = []
    for sym, pos in sorted(pre_positions.items()):
        if (pos.get("qty") or 0) <= 0:
            continue
        stop_px = _positive_finite(pos.get("evening_stop_price"))
        raw_px = _positive_finite(prices.get(sym))
        if stop_px is None or raw_px is None or raw_px >= stop_px - 1e-10:
            continue
        asset_type = pos.get("asset_type", "stock")
        prev_c = (prev_close_map or {}).get(sym)
        if prev_c is None:
            prev_c = paper._prev_close(data_dir, sym, asset_type, day_str)
        candidates.append((sym, raw_px, asset_type, prev_c))

    for sym, raw_px, asset_type, prev_c in candidates:
        created_order: dict | None = None
        with paper.PAPER_LOCK:
            pos = paper.load_positions(data_dir, account_id).get(sym) or {}
            if (pos.get("qty") or 0) <= 0:
                continue
            stop_val = _positive_finite(pos.get("evening_stop_price"))
            if stop_val is None or raw_px >= stop_val - 1e-10:
                continue
            held = paper.sell_capacity(data_dir, sym, account_id, today=day_str)
            if held is None:
                continue
            available, pending_sell = held
            sellable = available - pending_sell
            if sellable <= 0:
                continue
            _mark_stop_locked(data_dir, account_id, day_str, sym)
            if prev_c is not None and prev_c > 0:
                _, down_px = paper.limit_prices(float(prev_c), sym, asset_type)
                if raw_px <= down_px + 1e-9:
                    logger.info(
                        "paper evening_stop %s(%s): 现价 %.2f 封死跌停 %.2f，静默待机等待翘板/次日开板",
                        sym, account_id, raw_px, down_px,
                    )
                    continue
            order, err = paper.create_order(
                data_dir,
                sym,
                "sell",
                account_id=account_id,
                qty=int(sellable),
                order_type="market",
                asset_type=asset_type,
                ref_price=raw_px,
                source=f"auto:{stop_rule_id}",
                allow_odd_lot_sell=True,
                trade_date=day_str,
            )
            if err:
                logger.info("paper evening_stop %s(%s) 下单被拒: %s", sym, account_id, err)
                continue
            created_order = order
        if created_order is not None:
            events.extend(auto_order_events([created_order], account_id))
            events.extend(
                paper.evaluate_intraday(data_dir, {sym: raw_px}, account_id=account_id, today=day_str)
            )
    return events


def _has_same_day_evening_buy_attempt(
    orders: list[dict],
    day_str: str,
    symbol: str,
    evening_sources: set[str],
) -> bool:
    return any(
        o.get("side") == "buy"
        and o.get("status") != "cancelled"
        and o.get("symbol") == symbol
        and o.get("source") in evening_sources
        and _order_trade_day(o) == day_str
        for o in orders
    )


def _try_create_evening_buy_order(
    data_dir: Path,
    day_date: _date,
    day_str: str,
    prices: dict[str, float],
    account_id: str,
    acc: dict,
    rule: dict,
    evening_sources: set[str],
    *,
    sym: str,
    px: float,
    stop_price: float | None,
    position_cap: float,
    n_eligible: int,
) -> tuple[dict | None, bool]:
    """在 paper.PAPER_LOCK 临界区内原子读取账户/持仓/订单快照、复核去重与仓位上限并创建买单（撮合留在锁外）。"""
    max_positions = int(rule.get("max_positions", 0))
    # 锁外预热未在实时快照中的持仓估值价，避免在 PAPER_LOCK 内扫描历史日线 Parquet。
    valuation_prices = dict(prices)
    with paper.PAPER_LOCK:
        pre_positions = paper.load_positions(data_dir, account_id)
    unpriced_positions = {
        p_sym: pos
        for p_sym, pos in pre_positions.items()
        if (pos.get("qty") or 0) > 0 and _positive_finite(valuation_prices.get(p_sym)) is None
    }
    if unpriced_positions:
        valuation_prices.update(paper._last_daily_closes(data_dir, unpriced_positions, day_str))

    with paper.PAPER_LOCK:
        acc_snap = paper.get_account(data_dir, account_id)
        if acc_snap is None or acc_snap.get("status") != "active":
            return None, True
        orders_snap = paper.load_orders(data_dir, account_id)
        positions_snap = paper.load_positions(data_dir, account_id)
        held_total_mv = 0.0
        for p_sym, pos in positions_snap.items():
            p_qty = float(pos.get("qty") or 0.0)
            if p_qty <= 0:
                continue
            p_px = _positive_finite(valuation_prices.get(p_sym))
            last_px = p_px if p_px is not None else float(pos.get("avg_cost") or 0.0)
            held_total_mv += p_qty * last_px
        equity = round(float(acc_snap.get("cash") or 0.0) + held_total_mv, 2)
        if equity <= 0:
            return None, True
        used_notional = round(held_total_mv, 2) + _pending_buy_notional(orders_snap, valuation_prices)
        remaining = max(0.0, equity * position_cap - used_notional)
        if remaining <= 0:
            return None, True
        if (positions_snap.get(sym) or {}).get("qty", 0) > 0:
            return None, False
        if any(
            o.get("status") == "pending" and o.get("side") == "buy" and o.get("symbol") == sym
            for o in orders_snap
        ):
            return None, False
        if _has_same_day_evening_buy_attempt(orders_snap, day_str, sym, evening_sources):
            return None, False
        if _is_buy_rejected_today(data_dir, account_id, day_str, sym):
            return None, False
        if _is_stop_locked_today(data_dir, account_id, day_str, sym, orders_snap, evening_sources):
            return None, False
        if _in_cooldown(
            data_dir, rule, sym, int(rule.get("cooldown_days", 0)), account_id,
            orders=orders_snap, today_date=day_date,
        ):
            return None, False
        if max_positions > 0:
            used_slots = _position_slots_used(
                data_dir, account_id, positions=positions_snap, orders=orders_snap,
            )
            if len(used_slots) >= max_positions and sym not in used_slots:
                return None, False
        per_stock_cap = min(equity * 0.15, equity * position_cap / max(n_eligible, 2))
        held_mv = max(0.0, float((positions_snap.get(sym) or {}).get("qty") or 0) * px)
        pending_sym = _pending_buy_notional(orders_snap, valuation_prices, symbol=sym)
        cap_left = max(0.0, per_stock_cap - held_mv - pending_sym)
        budget = min(cap_left, remaining)
        if rule["size_mode"] == "fixed_amount":
            budget = min(budget, float(rule["size_value"]))
        elif rule["size_mode"] == "pct_equity":
            budget = min(budget, equity * float(rule["size_value"]) / 100.0)
        qty = paper.qty_from_amount(budget, px)
        if qty <= 0 or held_mv + pending_sym + qty * px > per_stock_cap + 1e-6:
            return None, False
        order, err = paper.create_order(
            data_dir,
            sym,
            "buy",
            account_id=account_id,
            qty=qty,
            order_type="market",
            ref_price=px,
            source=f"auto:{rule['id']}",
            evening_stop_price=stop_price,
            trade_date=day_str,
        )
        if err:
            _mark_buy_rejected(data_dir, account_id, day_str, sym)
            logger.info("paper evening_plan %s(%s): %s 下单被拒: %s", rule["name"], account_id, sym, err)
            return None, False
        return order, False


def _evaluate_account_evening_buys(
    data_dir: Path,
    day_date: _date,
    day_str: str,
    prices: dict[str, float],
    account_id: str,
    acc: dict,
    buy_rules: list[dict],
    evening_sources: set[str],
    *,
    now_dt: datetime,
    is_tail_slot: bool,
    feature_frames: dict[str, pl.DataFrame],
    slot_0925: dict | None,
    slot_1430: dict | None,
    report: dict | None,
) -> list[dict]:
    from app.services import evening_report_intraday, evening_report_monitor

    if is_tail_slot:
        if slot_1430 is None:
            return []
        decision = slot_1430.get("decision") or {}
    else:
        # 09:25 盘前网关槽缺失时早盘新开仓严格 fail-closed，绝不回退昨日收盘心法。
        if report is None or slot_0925 is None:
            return []
        decision = slot_0925.get("decision") or {}

    position_cap = float(decision.get("position_cap") or 0.0)
    if decision.get("pre_ok") is False or decision.get("no_open") or position_cap <= 0:
        return []

    slot_0925_items = ((slot_0925 or {}).get("payload") or {}).get("items") or []
    blocked_0925 = {
        str(item["symbol"])
        for item in slot_0925_items
        if item.get("symbol") and item.get("action") in evening_report_monitor.NEGATIVE_0925_ACTIONS
    }
    recap_risk_map: dict[str, dict] = {
        str(item["symbol"]).strip().upper(): (item.get("recap_risk") or {})
        for item in slot_0925_items
        if item.get("symbol")
    }
    payload_1430 = (slot_1430 or {}).get("payload") or {}
    raw_tail_w = payload_1430.get("gem_washout_candidates") or []
    raw_tail_pb = payload_1430.get("pullback_candidates") or []
    if is_tail_slot and any(bool(r.get("respect_recap_warnings", False)) for r in buy_rules):
        needs_archive_risk = slot_0925 is None or any(
            not isinstance(c.get("recap_risk"), dict) for c in (*raw_tail_w, *raw_tail_pb)
        )
        if needs_archive_risk:
            prev_day = (
                (slot_1430 or {}).get("previous_trade_date")
                or (slot_0925 or {}).get("previous_trade_date")
                or (report or {}).get("trade_date")
                or evening_report_intraday._previous_trade_date(data_dir, day_str)
            )
            tail_syms = {
                str(c["symbol"]).strip().upper()
                for c in (*raw_tail_w, *raw_tail_pb)
                if c.get("symbol")
            }
            archive_risks = evening_report_intraday.resolve_recap_risk_map(
                data_dir, prev_day, report=report, extra_symbols=tail_syms,
            )
            for sym_u, risk in archive_risks.items():
                recap_risk_map.setdefault(sym_u, risk)

    report_tradable = [
        row for row in ((report or {}).get("records") or [])
        if evening_report_intraday._is_tradable_record(row)
    ]

    def _recap_blocked(sym: str, respect: bool, cand_risk: dict | None = None) -> bool:
        if not respect:
            return False
        risk = (
            cand_risk
            if isinstance(cand_risk, dict)
            else (recap_risk_map.get(str(sym).strip().upper()) or {})
        )
        return bool(risk.get("branch_falsified") or risk.get("stock_warned"))

    events: list[dict] = []
    for rule in buy_rules:
        allowed_pools = _evening_plan_pools(rule.get("match_id", "all"))
        respect_recap = bool(rule.get("respect_recap_warnings", False))
        morning_eligible = [
            row for row in report_tradable
            if ((row.get("observation") or {}).get("pool") or {}).get("id") in allowed_pools
            and row["symbol"] not in blocked_0925
            and not _recap_blocked(row["symbol"], respect_recap)
        ]

        triggered: list[tuple[str, float, float | None]] = []
        if is_tail_slot:
            tail_w = [
                cand for cand in raw_tail_w
                if "W" in allowed_pools
                and cand.get("symbol")
                and not _recap_blocked(str(cand["symbol"]), respect_recap, cand.get("recap_risk"))
            ]
            tail_pb = [
                cand for cand in raw_tail_pb
                if cand.get("pool") in allowed_pools
                and cand.get("symbol")
                and str(cand["symbol"]) not in blocked_0925
                and not _recap_blocked(str(cand["symbol"]), respect_recap, cand.get("recap_risk"))
            ]
            n_eligible = len({r["symbol"] for r in morning_eligible} | {str(c["symbol"]) for c in tail_w})
            for cand, is_pb in (
                *((c, False) for c in tail_w),
                *((c, True) for c in tail_pb),
            ):
                validated = _validate_tail_1430_live_candidate(
                    cand, prices=prices, feature_frames=feature_frames, is_pullback=is_pb, now=now_dt,
                )
                if validated is not None:
                    px, stop_px = validated
                    triggered.append((str(cand["symbol"]), px, stop_px))
        else:
            n_eligible = len(morning_eligible)
            for row in morning_eligible:
                sym = str(row["symbol"])
                obs = row.get("observation") or {}
                pool_id = (obs.get("pool") or {}).get("id")
                plan = obs.get("next_day_plan") or {}
                sup = plan.get("support_price")
                stp = plan.get("stop_price")
                live_px = _positive_finite(prices.get(sym))
                if live_px is None:
                    continue
                hit = (
                    confirm_live_evening_attack_5m_entry(
                        feature_frames.get(sym), stop_price=stp, live_price=live_px, now=now_dt,
                    )
                    if pool_id == "A"
                    else confirm_live_intraday_dip_5m_entry(
                        feature_frames.get(sym), sup, stp, live_price=live_px, now=now_dt,
                    )
                )
                if hit is None:
                    continue
                stp_val = _positive_finite(stp)
                if stp_val is None or live_px >= stp_val - 1e-10:
                    triggered.append((sym, live_px, stp_val))

        if not triggered:
            continue
        for sym, px, stop_price in triggered:
            order, exhausted = _try_create_evening_buy_order(
                data_dir,
                day_date,
                day_str,
                prices,
                account_id,
                acc,
                rule,
                evening_sources,
                sym=sym,
                px=px,
                stop_price=stop_price,
                position_cap=position_cap,
                n_eligible=n_eligible,
            )
            if exhausted:
                break
            if order is None:
                continue
            events.extend(auto_order_events([order], account_id))
            events.extend(
                paper.evaluate_intraday(
                    data_dir, {sym: px}, account_id=account_id, today=day_str,
                )
            )
    return events


def evaluate_evening_intraday_for_user(
    data_dir: Path,
    day: _date | str,
    prices: dict[str, float],
    *,
    feature_frames: dict[str, pl.DataFrame] | None = None,
    now: datetime | None = None,
    slot_0925: dict | None = None,
    slot_1430: dict | None = None,
    report: dict | None = None,
    prev_close_map: dict[str, float] | None = None,
    account_ids: list[str] | None = None,
) -> list[dict]:
    """共享每分钟晚报盘中评估器（在当前 user_scope 内对所有活跃模拟盘账户评估止损与买卖）。"""
    from app.services import evening_report_intraday
    from app.services.evening_report_store import EveningReportStore

    day_date = day if isinstance(day, _date) else _date.fromisoformat(str(day))
    day_str = day_date.isoformat()
    now_dt = now or cn_now()
    now_naive = _naive_cn_dt(now_dt) or cn_now().replace(tzinfo=None)
    now_time = now_naive.time()
    is_morning_buy = now_time < TAIL_SLOT_WINDOW_START
    is_tail_buy = is_tail_slot_window(now_time)
    frames = feature_frames or {}

    target_accounts = account_ids if account_ids is not None else paper.list_account_ids(data_dir)
    if not target_accounts:
        return []

    active_accounts: list[tuple[str, dict, list[dict]]] = []
    for acc_id in target_accounts:
        acc = paper.get_account(data_dir, acc_id)
        if acc is None or acc.get("status") != "active":
            continue
        ev_rules = [
            r for r in load_auto_rules(data_dir, acc_id, enabled_only=True)
            if r.get("match_kind") == "evening_plan" and r.get("side") in ("buy", "auto")
        ]
        if ev_rules:
            active_accounts.append((acc_id, acc, ev_rules))
    if not active_accounts:
        return []

    if (is_morning_buy or is_tail_buy) and slot_0925 is None:
        slot_0925 = evening_report_intraday.load_intraday_slot(data_dir, day_str, "0925")
    if is_tail_buy and slot_1430 is None:
        slot_1430 = evening_report_intraday.load_intraday_slot(data_dir, day_str, "1430")
    if (is_morning_buy or is_tail_buy) and report is None:
        prev = (
            (slot_0925 or {}).get("previous_trade_date")
            or (slot_1430 or {}).get("previous_trade_date")
            or evening_report_intraday._previous_trade_date(data_dir, day_str)
        )
        report = EveningReportStore(data_dir).get(prev, view=False) if prev else None

    all_events: list[dict] = []
    for acc_id, acc, ev_rules in active_accounts:
        evening_sources = {f"auto:{r['id']}" for r in ev_rules}
        auto_stop_rules = [r for r in ev_rules if r.get("side") == "auto"]
        all_events.extend(
            _evaluate_account_evening_stops(
                data_dir,
                day_str,
                prices,
                acc_id,
                auto_stop_rules,
                prev_close_map=prev_close_map,
            )
        )
        if is_morning_buy or is_tail_buy:
            all_events.extend(
                _evaluate_account_evening_buys(
                    data_dir,
                    day_date,
                    day_str,
                    prices,
                    acc_id,
                    acc,
                    ev_rules,
                    evening_sources,
                    now_dt=now_dt,
                    is_tail_slot=is_tail_buy,
                    feature_frames=frames,
                    slot_0925=slot_0925,
                    slot_1430=slot_1430,
                    report=report,
                )
            )
    return all_events


def execute_evening_1430_for_all_accounts(
    data_dir: Path,
    day: _date | str,
    prices: dict[str, float],
    *,
    slot_1430: dict | None = None,
    slot_0925: dict | None = None,
    report: dict | None = None,
    prev_close_map: dict[str, float] | None = None,
) -> dict[str, list[dict]]:
    """14:30 尾盘槽完成后为所有活跃用户立即触发一次尾盘评估（同日幂等，与行情轮询防重）。"""
    from app.services import auth
    from app.services.user_context import UserContext, current_user, user_scope

    day_date = day if isinstance(day, _date) else _date.fromisoformat(str(day))
    tail_now = datetime.combine(day_date, _time(14, 30, 5), tzinfo=CN_TZ)
    results: dict[str, list[dict]] = {}

    if current_user(required=False) is not None:
        evs = evaluate_evening_intraday_for_user(
            data_dir, day_date, prices, now=tail_now,
            slot_0925=slot_0925, slot_1430=slot_1430, report=report, prev_close_map=prev_close_map,
        )
        if evs:
            results["current"] = evs
        return results

    for account in auth.get_store(data_dir).list_active_users():
        if account.get("deletion_pending") or not account.get("is_active", True):
            continue
        user = UserContext(account["id"], account["role"], data_dir)
        try:
            with user_scope(user):
                evs = evaluate_evening_intraday_for_user(
                    data_dir, day_date, prices, now=tail_now,
                    slot_0925=slot_0925, slot_1430=slot_1430, report=report, prev_close_map=prev_close_map,
                )
                if evs:
                    results[account["id"]] = evs
        except Exception:
            logger.exception("用户 %s 14:30 晚报模拟盘尾盘跟单失败", account["id"])
    return results
