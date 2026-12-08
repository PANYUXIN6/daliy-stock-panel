"""在同一份冻结行情上导出基线、参数校准与独立验证结果。"""

import argparse
import sys
from datetime import date
from pathlib import Path
from statistics import fmean


def report_days(root, cutoff):
    from app.services.index_wave_regime import closed_through
    from app.services.trading_day import calendar_status

    calendar = calendar_status(root)
    if cutoff > closed_through().isoformat() or cutoff not in calendar.get("days", []):
        raise ValueError(f"{cutoff} 尚无已确认的收盘交易日历")
    for dataset in ("kline_daily", "kline_daily_enriched"):
        last = max((p.parent.name for p in (root / dataset).glob("date=*/*.parquet")), default="")
        if last != f"date={cutoff}":
            raise ValueError(f"{dataset} 最新分区为 {last or '缺失'}，与冻结日 {cutoff} 不一致")
    sessions = [d for d in calendar["days"] if d <= cutoff]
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


def evaluation_segments(days, part):
    calibration, validation = ("校准", days[:40]), ("验证", days[40:])
    if part == "calibration":
        return [calibration]
    if part == "validation":
        return [validation]
    return [("全部", days), calibration, validation]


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
                        help="基线默认全部 60 日，现行引擎默认仅校准 40 日")
    args = parser.parse_args()
    engine = args.engine_backend.resolve(strict=True)
    if not (engine / "app/services/evening_report_rules.py").is_file():
        parser.error("引擎目录内缺少晚报规则")
    sys.path.insert(0, str(engine))
    from app.services.evening_report_backtest import analyze
    from app.services.evening_report_rules import SELECTION_POLICY_VERSION
    from app.services.evening_report_sandbox import replay
    from app.tickflow.repository import DataStore, KlineRepository

    expected = {"baseline": "theme-observation-v2", "current": "mainline-track-v3"}[args.selection]
    if expected != SELECTION_POLICY_VERSION:
        parser.error(f"所选引擎 {SELECTION_POLICY_VERSION} 与 {expected} 不符")

    root, cutoff = args.data_dir.resolve(), args.as_of.isoformat()
    days = report_days(root, cutoff)
    part = args.segment or ("all" if args.selection == "baseline" else "calibration")
    segments = evaluation_segments(days, part)
    selected = segments[0][1]
    repo = KlineRepository(DataStore(root))

    def progress(stage, pct, message, **kwargs):
        if not kwargs.get("skip_log"):
            print(message, file=sys.stderr, flush=True)

    outcome = replay(repo, date.fromisoformat(selected[0]), date.fromisoformat(selected[-1]), progress)
    if outcome["days"] != len(selected):
        raise ValueError(f"完整报告仅 {outcome['days']}/{len(selected)}：{outcome['unavailable']}")
    # 校准终点的最后六份报告仍生成名单，但其 T+5 需用验证段行情，锁参时不评价。
    evaluation_days = selected[:-6] if part == "calibration" else selected
    tables = []
    for basis in (("next_open", "support_touch") if args.selection == "baseline" else ("auto",)):
        result = analyze(root, evaluation_days[0], evaluation_days[-1], pool="sandbox", basis=basis, support="either",
                         gap_min=-0.04, gap_max=0.02, dimension="wave", benchmark="auto", mode="causal")
        if result["reports"] != len(evaluation_days):
            raise ValueError(f"{basis} 读取到 {result['reports']}/{len(evaluation_days)} 份完整报告")
        for note in result["diagnostics"]:
            print(f"{basis} {note['day']} {note['reason']}", file=sys.stderr)
        groups = {"全部": result["samples"]} if args.selection == "baseline" else {}
        if args.selection == "current":
            for name, pools in (("A+B", "AB"), ("A", "A"), ("B", "B"), ("C", "C")):
                groups[name] = [s for s in result["samples"] if s["track"] in tuple(pools)]
            for grade in ("A1", "A2"):
                groups[grade] = [s for s in groups["A"] if s["attack_grade"] == grade]
        for group, samples in groups.items():
            for label, segment in segments:
                members = [s for s in samples if segment[0] <= s["day"] <= segment[-1]]
                for n, count, loss, mean, median_net, hit_count, hit in metric_rows(members, cutoff):
                    tables.append(f"| {basis} · {group} | {label} | T+{n} | {count} | {percent(loss)} | "
                                  f"{percent(mean)} | {percent(median_net)} | {hit_count} | {percent(hit)} |")
    print(f"冻结收盘日 {cutoff}。校准 {days[0]}～{days[39]}，验证 {days[40]}～{days[-1]}。")
    print(f"引擎 {SELECTION_POLICY_VERSION}。采用冻结时的概念快照回放，次日开盘缺口范围 −4%～+2%。")
    if part == "calibration":
        print(f"前40日报告均已生成；锁参统计限 {evaluation_days[0]}～{evaluation_days[-1]} 的34份报告，收益截至 {selected[-1]}。")
    print("| 买入基准 | 区间 | 窗口 | 净收益样本 | 大面率 | 净收益均值 | 净收益中位数 | 给肉样本 | 给肉率 |")
    print("| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    print("\n".join(tables))
    if args.selection == "current":
        selection_coverage(root, [(label, days_) for label, days_ in segments if label != "全部"])


if __name__ == "__main__":
    main()
