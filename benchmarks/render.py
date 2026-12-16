# /// script
# requires-python = ">=3.10"
# dependencies = ["matplotlib>=3.7,<4"]
# ///
"""绘制每轮成绩或各宿主的正式版本趋势。"""

import argparse
import json
import math
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D
from matplotlib.ticker import MaxNLocator
from matplotlib import font_manager

STYLES = {
    "pass": ("#006e60", "o", "通过"),
    "fail": ("#b44829", "X", "未通过"),
    "unknown": ("#69617b", "D", "未判分"),
    "absent": ("#9ca8b0", "_", "未收件"),
}


def use_chinese_font():
    installed = {item.name for item in font_manager.fontManager.ttflist}
    preferred = [
        "PingFang SC",
        "Noto Sans CJK SC",
        "Source Han Sans SC",
        "Microsoft YaHei",
        "Heiti TC",
        "Songti SC",
        "Arial Unicode MS",
    ]
    font = next((name for name in preferred if name in installed), None)
    if font is None:
        raise ValueError("绘制中文成绩图需要中文字体，例如 Noto Sans CJK SC")
    plt.rcParams["font.family"] = [font, "DejaVu Sans"]


def render(record, destination):
    use_chinese_font()
    runs = record["runs"]
    hosts = list(dict.fromkeys(r["host"] for r in runs))
    if not hosts:
        raise ValueError("no runs to plot")
    height = max(2.2, 1.5 + 0.42 * len(runs) + 0.7 * len(hosts))
    figure, axes = plt.subplots(
        len(hosts),
        1,
        figsize=(11.5, height),
        squeeze=False,
        gridspec_kw={
            "height_ratios": [sum(r["host"] == h for r in runs) for h in hosts]
        },
    )
    labels = {"standard": "标准", "repl": "REPL"}
    campaign_names = {
        "A": "发布故障 A",
        "B": "多仓升级 B",
        "C": "费用对账 C",
    }
    for axis, host in zip(axes[:, 0], hosts):
        rows = sorted(
            (r for r in runs if r["host"] == host),
            key=lambda r: (r["campaign"], r["mode"] != "standard"),
        )
        axis.set_title(host.upper(), loc="left", fontweight="normal", fontsize=13, pad=10)
        axis.set_xticks(range(1, 17))
        axis.xaxis.tick_top()
        axis.set_yticks(
            range(len(rows)),
            [
                f"{campaign_names.get(r['campaign'], r['campaign'])} · {labels[r['mode']]}"
                for r in rows
            ],
        )
        for y, row in enumerate(rows):
            scores = {t["turn"]: t.get("passed") for t in row["turns"]}
            for turn in range(1, 17):
                if turn not in scores:
                    state = "absent"
                elif scores[turn] is None:
                    state = "unknown"
                else:
                    state = "pass" if scores[turn] else "fail"
                color, symbol, _ = STYLES[state]
                axis.scatter(
                    turn, y, c=color, marker=symbol, s=72, linewidths=1.6, zorder=2
                )
            if y and rows[y - 1]["campaign"] != row["campaign"]:
                axis.axhline(y - 0.5, color="#e0e6e8", linewidth=0.8, zorder=0)
            passed = sum(v is True for v in scores.values())
            graded = sum(v is not None for v in scores.values())
            axis.text(
                16.8,
                y,
                f"{passed}/{graded}" if graded else "—",
                va="center",
                ha="left",
                fontsize=9,
                color="#31424a",
            )
        axis.set_xlim(0.35, 18.0)
        axis.set_ylim(len(rows) - 0.35, -0.65)
        axis.tick_params(axis="both", length=0, labelsize=9, pad=5, colors="#31424a")
        for spine in axis.spines.values():
            spine.set_visible(False)
    handles = [
        Line2D([0], [0], marker=s, markersize=7, linestyle="none", color=c, label=label)
        for c, s, label in STYLES.values()
    ]
    figure.legend(handles=handles, ncol=4, loc="lower center", frameon=False)
    title = (
        "DSH 逐轮完整交付成绩"
        if hosts == ["dsh"]
        else f"{' 与 '.join(h.upper() for h in hosts)} 的逐轮成绩"
    )
    figure.suptitle(
        title,
        x=0.02,
        y=0.995,
        ha="left",
        fontsize=17,
        fontweight="normal",
        color="#20343d",
    )
    figure.tight_layout(rect=(0, 0.06, 1, 0.95), h_pad=1.5)
    figure.savefig(destination, dpi=150, bbox_inches="tight", facecolor="white")
    plt.close(figure)


TREND_KEYS = ("passed", "elapsed_s")
REPL_COLOR = "#006e63"
BASELINE_COLOR = "#905b2f"
TEXT_COLOR = "#20343d"


def has_score(point):
    return bool(point["run_ids"]) and any(point["values"][key] is not None for key in TREND_KEYS)


def latest_comparisons(data):
    batch_order = {batch: index for index, batch in enumerate(data["batches"])}

    def last_score(series):
        dates = [batch_order[p["batch"]] for p in series["points"] if has_score(p)]
        baseline = series["baseline"]
        return (
            max(dates, default=-1),
            baseline is not None,
            batch_order[baseline["batch"]] if baseline else -1,
            series["series_id"],
        )

    selected = {}
    for series in data["comparisons"]:
        if series["scope"] != "all" or series.get("reference_review"):
            continue
        host = series["host"]
        if host not in selected or last_score(series) > last_score(selected[host]):
            selected[host] = series
    return selected


def version_ticks(points, batches):
    count = len(points)
    ticks = list(range(count)) if count <= 4 else [round(i * (count - 1) / 3) for i in range(4)]
    labels = []
    for index in ticks:
        point = points[index]
        batch = point["batch"]
        if len(batch) > 10:
            batch = f"批次 {batches.index(batch) + 1}"
        labels.append(f"{point['commit'][:7]}\n{batch}")
    return ticks, labels


def plot_metric(axis, series, key, total_turns):
    points = series["points"]
    values = [p["values"][key] if p["run_ids"] else None for p in points]
    baseline = series["baseline"]
    reference = baseline["values"][key] if baseline else None

    def label(value):
        if key == "passed":
            return f"{value}/{total_turns}"
        if 0 < value < 0.1:
            return f"{value:.2g}"
        return f"{value:,.1f}".removesuffix(".0")

    axis.set_xlim(-0.5, max(0, len(points) - 1) + 0.5)
    axis.grid(axis="y", color="#dce4e5", linewidth=0.8, zorder=0)
    axis.set_axisbelow(True)
    for spine in axis.spines.values():
        spine.set_visible(False)
    axis.tick_params(length=0, pad=5, labelsize=10, colors="#465b63", labelleft=True)
    axis.plot(range(len(points)), values, color=REPL_COLOR, linewidth=2.5, zorder=2)
    if reference is not None:
        # Draw the dashes above the solid segment and below the markers when both scores coincide.
        axis.axhline(
            reference, color=BASELINE_COLOR, linewidth=1.6, linestyle=(0, (4, 3)), zorder=3
        )
        axis.annotate(
            f"标准\n{label(reference)}", (1, reference), xycoords=("axes fraction", "data"),
            xytext=(5, 0), textcoords="offset points", va="center", color=BASELINE_COLOR,
            fontsize=10,
        )
    else:
        axis.text(1.01, 0.5, "标准缺测", transform=axis.transAxes, color=BASELINE_COLOR, fontsize=10)
    axis.scatter(
        range(len(points)), values, s=76, color=REPL_COLOR, edgecolor="white", linewidth=1.4, zorder=4
    )
    observed = [i for i, value in enumerate(values) if value is not None]
    if observed:
        last = observed[-1]
        align_right = last > (len(points) - 1) / 2
        axis.annotate(
            label(values[last]), (last, values[last]), xytext=(-7 if align_right else 7, 7),
            textcoords="offset points", ha="right" if align_right else "left", fontsize=12,
            fontfamily="DejaVu Sans", fontweight="bold", color=REPL_COLOR, zorder=5,
        )
    else:
        axis.text(
            0.5, 0.5, "暂无该项 REPL 成绩", transform=axis.transAxes,
            ha="center", va="center", color="#596b72", fontsize=10,
        )


def trend_figure(data):
    selected = latest_comparisons(data)
    total_turns = sum(len(data["campaigns"][k]["titles"]) for k in ("A", "B", "C"))
    hosts = ("dsh", "agy")
    figure, axes = plt.subplots(2, 2, figsize=(10.2, 6.5), sharey="row", sharex="col")
    figure.subplots_adjust(left=0.073, right=0.90, top=0.71, bottom=0.155, wspace=0.42, hspace=0.63)
    figure.text(0.045, 0.947, "Python REPL 各版本表现", fontsize=22, color=TEXT_COLOR)
    seeds = {series["seed"] for series in selected.values()}
    seed_note = f"固定种子 {next(iter(seeds))}" if len(seeds) == 1 and all(seeds) else "按种子分别比较"
    figure.text(0.045, 0.888, f"三项工作流共 {total_turns} 轮  ·  {seed_note}", fontsize=12, color=TEXT_COLOR)
    handles = [
        Line2D([], [], color=REPL_COLOR, linestyle="none", marker="o", markersize=7, label="REPL 实测"),
        Line2D([], [], color=BASELINE_COLOR, linewidth=1.6, linestyle=(0, (4, 3)), label="标准模式首次观测"),
    ]
    figure.legend(
        handles=handles, loc="upper right", bbox_to_anchor=(0.983, 0.985), ncol=2,
        frameon=False, fontsize=11, handlelength=2.1, columnspacing=1.2,
    )
    for column, host in enumerate(hosts):
        series = selected.get(host)
        left = axes[0, column].get_position().x0
        figure.text(
            left, 0.811, host.upper(), fontfamily="DejaVu Sans", fontsize=16,
            fontweight="bold", color=TEXT_COLOR,
        )
        if series is None:
            held = any(s["host"] == host and s.get("reference_review") for s in data["comparisons"])
            note = "暂停比较 · 首轮仅供复盘" if held else "暂无三项工作流汇总"
            figure.text(left, 0.76, note, fontsize=12, color="#596b72")
            if held:
                figure.text(left, 0.65, "等待修复后同条件的完整测评。", fontsize=10, color="#596b72")
            for axis in axes[:, column]:
                axis.set_axis_off()
            continue
        figure.text(left + 0.065, 0.813, series["model"], fontsize=10, color="#465b63")
        for axis, key in zip(axes[:, column], TREND_KEYS):
            name, unit = data["metrics"][key]
            title = f"正式交付 · {name}" if key == "passed" else f"累计{name}（{unit}）"
            axis.set_title(title, loc="left", fontsize=12, color=TEXT_COLOR, pad=6)
            plot_metric(axis, series, key, total_turns)
        ticks, labels = version_ticks(series["points"], data["batches"])
        axes[1, column].set_xticks(ticks, labels=labels)

    axes[0, 0].set_yticks([round(i * total_turns / 3) for i in range(4)])
    axes[0, 0].set_ylim(-0.13 * total_turns, 1.19 * total_turns)
    bounds = (axis.dataLim.ymax for axis in axes[1])
    max_time = max((v for v in bounds if math.isfinite(v) and v > 0), default=1)
    axes[1, 0].yaxis.set_major_locator(MaxNLocator(nbins=4))
    axes[1, 0].set_ylim(-0.13 * max_time, 1.19 * max_time)
    note = "横轴为受测提交，按批次先后排列。耗时为各轮用时之和。"
    if len(selected) == 2 and all(sum(map(has_score, s["points"])) == 1 for s in selected.values()):
        note = "图中两个宿主各有一次正式 REPL 观测。" + note
    if any(len(s["points"]) > 4 for s in selected.values()):
        note += "横轴只标部分版本。"
    figure.text(0.045, 0.025, note, fontsize=10, color="#465b63")
    return figure


def render_trends(source, destination):
    from dashboard import load_data

    data = load_data(source, destination, "")
    use_chinese_font()
    figure = trend_figure(data)
    try:
        figure.savefig(destination, dpi=150, facecolor="white")
    finally:
        plt.close(figure)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trends", action="store_true", help="从结果目录生成版本趋势图")
    parser.add_argument("source", type=Path, help="逐轮记录，或 --trends 使用的结果目录")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.trends:
        render_trends(args.source, args.output)
    else:
        render(json.loads(args.source.read_text(encoding="utf-8")), args.output)
