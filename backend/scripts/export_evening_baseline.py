"""在同一份冻结行情上导出基线、参数校准与独立验证结果。"""

import argparse
import sys
from datetime import date
from pathlib import Path
from statistics import fmean


def report_days(root, cutoff, *, start=None, end=None):
    from app.services.index_wave_regime import closed_through
    from app.services.trading_day import calendar_status

    calendar = calendar_status(root)
    if cutoff > closed_through().isoformat() or cutoff not in calendar.get("days", []):
        raise ValueError(f"{cutoff} 尚无已确认的收盘交易日历")
    custom_range = start is not None or end is not None
    for dataset in ("kline_daily", "kline_daily_enriched"):
        last = max((p.parent.name for p in (root / dataset).glob("date=*/*.parquet")), default="")
        if not last or (not custom_range and last != f"date={cutoff}") or last < f"date={cutoff}":
            raise ValueError(f"{dataset} 最新分区为 {last or '缺失'}，与冻结日 {cutoff} 不一致")
    sessions = [d for d in calendar["days"] if d <= cutoff]
    if custom_range:
        start_s = start.isoformat() if isinstance(start, date) else (start or sessions[0])
        end_raw = end.isoformat() if isinstance(end, date) else (end or cutoff)
        end_s = min(end_raw, cutoff)
        days = [d for d in sessions if start_s <= d <= end_s]
        if not days:
            raise ValueError(f"区间 {start_s}～{end_s} 内无可用交易日")
        return days
    days = sessions[-66:-6]
    if len(days) != 60:
        raise ValueError("交易日历不足 60 个报告日及评价窗口")
    return days


def metric_rows(samples, cutoff):
    from app.services.evening_report_backtest import summarize

    # 同一报告日可入选多股，同一证券在不同报告日分别计样本。
    members = [dict(s, group="全部") for s in samples]
    for member in members:
        member["windows"] = [
            w if w["date"] and w["date"] <= cutoff else dict(w, net=None, hit=None, broken=None)
            for w in member["windows"]
        ]
    groups = summarize(members)
    rows = []
    for i in range(5):
        window = groups[0]["windows"][i] if groups else {}
        nets = [s["windows"][i]["net"] for s in members if s["windows"][i]["net"] is not None]
        rows.append((i + 1, len(nets), window.get("loss"), fmean(nets) if nets else None,
                     window.get("median"), window.get("hit_count", 0), window.get("hit")))
    return rows


def percent(value):
    return "—" if value is None else f"{value:.3%}"


def is_tradable_sample(sample: dict) -> bool:
    """判断回测样本是否属于综合可交易池 A + B + W + S(T0)。"""
    track = sample.get("track")
    if track in ("A", "B", "W"):
        return True
    return track == "S" and sample.get("slow_climb_grade") == "T0"


def build_current_groups(samples: list[dict]) -> dict[str, list[dict]]:
    """按综合可交易池及分池/分级切分现行引擎回测样本。"""
    groups = {
        "A+B+W+S(T0)": [s for s in samples if is_tradable_sample(s)],
        "A+B": [s for s in samples if s.get("track") in ("A", "B")],
        "A": [s for s in samples if s.get("track") == "A"],
        "B": [s for s in samples if s.get("track") == "B"],
        "W": [s for s in samples if s.get("track") == "W"],
        "S(T0)": [s for s in samples if s.get("track") == "S" and s.get("slow_climb_grade") == "T0"],
        "C": [s for s in samples if s.get("track") == "C"],
    }
    for grade in ("A1", "A2"):
        groups[grade] = [s for s in groups["A"] if s.get("attack_grade") == grade]
    return groups


def evaluation_segments(days, part, *, oos_start=None):
    if oos_start is not None:
        oos_s = oos_start.isoformat() if isinstance(oos_start, date) else str(oos_start)
        insample = [d for d in days if d < oos_s]
        oos = [d for d in days if d >= oos_s]
        if part == "calibration":
            return [("样本内", insample)] if insample else []
        if part == "validation":
            return [("样本外", oos)] if oos else []
        result = [("全部", days)]
        if insample:
            result.append(("样本内", insample))
        if oos:
            result.append(("样本外", oos))
        return result
    if len(days) == 60:
        calibration, validation = ("校准", days[:40]), ("验证", days[40:])
        if part == "calibration":
            return [calibration]
        if part == "validation":
            return [validation]
        return [("全部", days), calibration, validation]
    return [("全部", days)]


def selection_coverage(root, segments):
    from app.services.evening_report_sandbox import sandbox_path
    from app.services.evening_report_store import read_json

    print("| 区间 | 活跃或修复日数 | 日均入选 | 容量中军入选 | 因配额截断的中军 | 分钟可核验 / A位置候选 |")
    print("| --- | ---: | ---: | ---: | ---: | ---: |")
    for label, segment in segments:
        active_counts, truncated = [], []
        capacity = known_minutes = attacks = 0
        for day in segment:
            snapshot = read_json(sandbox_path(root, day))
            if snapshot["regime_route"]["tier"] in ("active_rotation", "ignite_repair"):
                active_counts.append(snapshot["statistics"]["selected_count"])
            capacity += snapshot["statistics"]["niche_counts"].get("core_cap", 0)
            truncated.extend((day, row) for row in snapshot["capacity_exclusions"])
            for row in snapshot["records"]:
                coverage = (row["observation"].get("attack") or {}).get("minute_coverage")
                if coverage:
                    attacks += 1
                    known_minutes += coverage["status"] in ("pass", "fail")
        mean = f"{fmean(active_counts):.2f}" if active_counts else "—"
        print(f"| {label} | {len(active_counts)} | {mean} | {capacity} | {len(truncated)} | {known_minutes} / {attacks} |")
        for day, row in truncated:
            print(f"容量中军配额截断 {day} {row['symbol']} {row['branch']} {row['reason']}", file=sys.stderr)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", required=True, type=Path, help="已冻结的本机行情副本")
    parser.add_argument("--as-of", required=True, type=date.fromisoformat, help="冻结收盘日")
    parser.add_argument("--engine-backend", required=True, type=Path, help="所选实现的 backend 目录")
    parser.add_argument("--selection", choices=("baseline", "current"), default="baseline")
    parser.add_argument("--segment", choices=("calibration", "validation", "all"),
                        help="基线默认全部 60 日，现行引擎默认仅校准 40 日；指定 --start/--end/--oos-start 时默认 all")
    parser.add_argument("--start", type=date.fromisoformat, default=None, help="自定义回放起始交易日（YYYY-MM-DD）")
    parser.add_argument("--end", type=date.fromisoformat, default=None, help="自定义回放截止交易日（YYYY-MM-DD）")
    parser.add_argument("--oos-start", type=date.fromisoformat, default=None, help="样本外起始日期（YYYY-MM-DD）")
    parser.add_argument("--stop-exit", action="store_true", help="启用次日起盘中破止损价退出模拟")
    parser.add_argument(
        "--dip-entry",
        choices=("intraday_dip_5m", "tail_1430", "support_touch"),
        default="intraday_dip_5m",
        help="低吸池(B/W/S-T0)零穿越买入基准",
    )
    parser.add_argument(
        "--stop-slippage-bps",
        type=float,
        default=25.0,
        help="止损破位替代滑点(bps, 0..200, 默认 25.0)",
    )
    parser.add_argument("--pit-only", action="store_true", help="仅统计零前视穿越的点时概念样本")
    args = parser.parse_args()
    engine = args.engine_backend.resolve(strict=True)
    if not (engine / "app/services/evening_report_rules.py").is_file():
        parser.error("引擎目录内缺少晚报规则")
    sys.path.insert(0, str(engine))
    from app.services.evening_report_backtest import analyze
    from app.services.evening_report_rules import SELECTION_POLICY_VERSION
    from app.services.evening_report_sandbox import replay
    from app.tickflow.repository import DataStore, KlineRepository

    allowed_versions = {
        "baseline": ("theme-observation-v2",),
        "current": ("mainline-track-v3", "mainline-track-v4", "mainline-track-v5"),
    }[args.selection]
    if SELECTION_POLICY_VERSION not in allowed_versions:
        parser.error(f"所选引擎 {SELECTION_POLICY_VERSION} 不在允许范围 {allowed_versions} 内")

    root, cutoff = args.data_dir.resolve(), args.as_of.isoformat()
    custom_range = args.start is not None or args.end is not None or args.oos_start is not None
    days = report_days(root, cutoff, start=args.start, end=args.end)
    part = args.segment or ("all" if (args.selection == "baseline" or custom_range) else "calibration")
    segments = evaluation_segments(days, part, oos_start=args.oos_start)
    if not segments:
        parser.error("指定分段内无可用交易日")
    selected = segments[0][1]
    repo = KlineRepository(DataStore(root))

    def progress(stage, pct, message, **kwargs):
        if not kwargs.get("skip_log"):
            print(message, file=sys.stderr, flush=True)

    outcome = replay(repo, date.fromisoformat(selected[0]), date.fromisoformat(selected[-1]), progress)
    if outcome["days"] != len(selected):
        raise ValueError(f"完整报告仅 {outcome['days']}/{len(selected)}：{outcome['unavailable']}")
    # 校准终点的最后六份报告仍生成名单，但其 T+5 需用验证段行情，锁参时不评价。
    evaluation_days = selected[:-6] if (part == "calibration" and not custom_range) else selected
    tables = []
    for basis in (("next_open", "support_touch") if args.selection == "baseline" else ("auto",)):
        result = analyze(
            root, evaluation_days[0], evaluation_days[-1], pool="sandbox", basis=basis, support="either",
            gap_min=-0.04, gap_max=0.02, dimension="wave", benchmark="auto", mode="causal",
            stop_exit=args.stop_exit, dip_entry=args.dip_entry,
            stop_slippage_bps=args.stop_slippage_bps, pit_only=args.pit_only,
        )
        if not args.pit_only and result["reports"] != len(evaluation_days):
            raise ValueError(f"{basis} 读取到 {result['reports']}/{len(evaluation_days)} 份完整报告")
        for note in result["diagnostics"]:
            print(f"{basis} {note['day']} {note['reason']}", file=sys.stderr)
        groups = {"全部": result["samples"]} if args.selection == "baseline" else build_current_groups(result["samples"])
        for group, samples in groups.items():
            for label, segment in segments:
                members = [s for s in samples if segment[0] <= s["day"] <= segment[-1]]
                for n, count, loss, mean, median_net, hit_count, hit in metric_rows(members, cutoff):
                    tables.append(f"| {basis} · {group} | {label} | T+{n} | {count} | {percent(loss)} | "
                                  f"{percent(mean)} | {percent(median_net)} | {hit_count} | {percent(hit)} |")
    if args.oos_start is not None:
        print(f"冻结收盘日 {cutoff}。回放区间 {days[0]}～{days[-1]}（{len(days)} 日），样本外起点 {args.oos_start.isoformat()}。")
    elif len(days) == 60 and not custom_range:
        print(f"冻结收盘日 {cutoff}。校准 {days[0]}～{days[39]}，验证 {days[40]}～{days[-1]}。")
    else:
        print(f"冻结收盘日 {cutoff}。回放区间 {days[0]}～{days[-1]}（{len(days)} 日）。")
    print(f"引擎 {SELECTION_POLICY_VERSION}（stop_exit={args.stop_exit}）。采用冻结时的概念快照回放，次日开盘缺口范围 −4%～+2%。")
    if part == "calibration" and not custom_range:
        print(f"前40日报告均已生成；锁参统计限 {evaluation_days[0]}～{evaluation_days[-1]} 的34份报告，收益截至 {selected[-1]}。")
    print("| 买入基准 | 区间 | 窗口 | 净收益样本 | 大面率 | 净收益均值 | 净收益中位数 | 给肉样本 | 给肉率 |")
    print("| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    print("\n".join(tables))
    if args.selection == "current":
        cov_segments = [(label, days_) for label, days_ in segments if label != "全部"] or segments
        selection_coverage(root, cov_segments)


if __name__ == "__main__":
    main()
