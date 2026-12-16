#!/usr/bin/env python3
"""Generate dark/light + zh/en SVG evolution charts from Python REPL benchmark records."""

from __future__ import annotations

import argparse
import html
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RESULTS_DIR = Path(__file__).resolve().parent / "results"
ASSETS_DIR = ROOT / "docs" / "assets"

MILESTONES = {
    "714e9ff": {
        "zh": "首轮长程基线",
        "en": "First REPL baseline",
    },
    "df9407e": {
        "zh": "短工具名·合cell·内核态",
        "en": "Batch cells · in-kernel state",
    },
    "f3dba25": {
        "zh": "15s防抖·快照瘦身",
        "en": "15s debounce · lean snapshots",
    },
    "d3e2068": {
        "zh": "持久复用·紧凑输出",
        "en": "Persistent reuse · compact stdout",
    },
}

THEMES = {
    "dark": {
        "bg": "#0D1117",
        "card": "#161B22",
        "card_alt": "#11161D",
        "border": "#30363D",
        "grid": "#21262D",
        "eyebrow": "#818CF8",
        "title": "#F0F6FC",
        "subtitle": "#B1BAC4",
        "muted": "#8B949E",
        "baseline": "#F59E0B",
        "baseline_bg": "#2B2110",
        "baseline_border": "#78490E",
        "line": "#60A5FA",
        "line_fill_top": "#60A5FA",
        "accent_green": "#34D399",
        "green_bg": "#0D261E",
        "green_border": "#065F46",
        "accent_purple": "#A78BFA",
        "purple_bg": "#1F1635",
        "purple_border": "#4C1D95",
        "accent_cyan": "#38BDF8",
        "point_stroke": "#0D1117",
    },
    "light": {
        "bg": "#FAFAFA",
        "card": "#FFFFFF",
        "card_alt": "#F8FAFC",
        "border": "#E2E8F0",
        "grid": "#EDF2F7",
        "eyebrow": "#4F46E5",
        "title": "#0F172A",
        "subtitle": "#475569",
        "muted": "#64748B",
        "baseline": "#B45309",
        "baseline_bg": "#FEF3C7",
        "baseline_border": "#F59E0B",
        "line": "#2563EB",
        "line_fill_top": "#3B82F6",
        "accent_green": "#047857",
        "green_bg": "#ECFDF5",
        "green_border": "#A7F3D0",
        "accent_purple": "#6D28D9",
        "purple_bg": "#F5F3FF",
        "purple_border": "#DDD6FE",
        "accent_cyan": "#0369A1",
        "point_stroke": "#FFFFFF",
    },
}

FONT_SANS = "-apple-system, BlinkMacSystemFont, 'PingFang SC', 'Segoe UI', 'Noto Sans SC', Helvetica, Arial, sans-serif"
FONT_MONO = "'SF Mono', Menlo, Consolas, 'Liberation Mono', monospace"


def round_order(path: Path) -> int:
    m = re.search(r"round-(\d+)", path.parent.name)
    return int(m.group(1)) if m else 9999


def agg_runs(runs: list[dict]) -> dict:
    turns = [t for r in runs for t in r.get("turns", [])]
    return {
        "passed": sum(1 for t in turns if t.get("passed")),
        "total": len(turns),
        "model_steps": sum(t.get("model_steps") or 0 for t in turns),
        "tool_actions": sum(t.get("tool_actions") or 0 for t in turns),
        "tool_errors": sum(t.get("tool_errors") or 0 for t in turns),
        "input_tokens": sum(t.get("input_tokens") or 0 for t in turns),
        "cache_read_tokens": sum(t.get("cache_read_tokens") or 0 for t in turns),
        "output_tokens": sum(t.get("output_tokens") or 0 for t in turns),
        "elapsed_s": round(sum(t.get("elapsed_s") or 0.0 for t in turns), 1),
    }


def load_evolution(results_dir: Path, host: str = "agy", model: str = "gemini-4-hydrogen-high") -> dict:
    manifests = sorted(results_dir.glob("round-*/records.json"), key=round_order)
    baseline = None
    points = []
    dsh_summary = None

    for mf in manifests:
        data = json.loads(mf.read_text(encoding="utf-8"))
        round_name = data.get("round", mf.parent.name)
        hv_map = data.get("host_version") or {}
        hv = hv_map.get(host) if isinstance(hv_map, dict) else None

        # Capture DSH round-002 summary for footer reference
        dsh_std = [r for r in data.get("runs", []) if r.get("host") == "dsh" and r.get("mode") == "standard" and r.get("status") == "completed"]
        dsh_rep = [r for r in data.get("runs", []) if r.get("host") == "dsh" and r.get("mode") == "repl" and r.get("status") == "completed"]
        if len(dsh_std) == 3 and len(dsh_rep) == 3:
            s_agg, r_agg = agg_runs(dsh_std), agg_runs(dsh_rep)
            if r_agg["passed"] == 48:
                dsh_summary = {"round": round_name, "std": s_agg, "repl": r_agg}

        std_runs = [
            r for r in data.get("runs", [])
            if r.get("host") == host and r.get("mode") == "standard" and r.get("model") == model and r.get("status") == "completed"
        ]
        if len(std_runs) == 3 and baseline is None:
            baseline = {
                "round": round_name,
                "host_version": hv,
                "metrics": agg_runs(std_runs),
            }

        repl_runs = [
            r for r in data.get("runs", [])
            if r.get("host") == host and r.get("mode") == "repl" and r.get("model") == model and r.get("status") == "completed"
        ]
        if len(repl_runs) == 3:
            commit_full = repl_runs[0].get("plugin_commit") or data.get("tested_plugin_commit") or ""
            points.append({
                "round": round_name,
                "commit": commit_full[:7],
                "commit_full": commit_full,
                "host_version": hv,
                "metrics": agg_runs(repl_runs),
            })

    if not points:
        raise ValueError(f"No completed {host} REPL runs found in {results_dir}")
    return {
        "host": host,
        "model": model,
        "seed": 234942809,
        "baseline": baseline,
        "points": points,
        "dsh": dsh_summary,
    }


def fmt_val(key: str, v: float) -> str:
    if key == "cache_read_tokens":
        return f"{v / 1_000_000:.2f}M"
    if key in ("output_tokens", "input_tokens"):
        return f"{v / 1_000:.1f}k"
    if key == "elapsed_s":
        return f"{int(round(v)):,}s"
    return f"{int(round(v)):,}"


def fmt_pct(curr: float, ref: float) -> str:
    if not ref:
        return "0%"
    pct = (curr - ref) / ref * 100.0
    sign = "+" if pct > 0 else ""
    return f"{sign}{pct:.1f}%"


def esc(text: str) -> str:
    return html.escape(str(text), quote=True)


def render_svg(evo: dict, theme_name: str, lang: str) -> str:
    c = THEMES[theme_name]
    zh = lang == "zh"
    pts = evo["points"]
    base = evo["baseline"]["metrics"] if evo["baseline"] else None
    first = pts[0]["metrics"]
    latest = pts[-1]["metrics"]
    latest_pt = pts[-1]

    W, H = 1120, 748
    out: list[str] = []
    out.append(
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" '
        f'role="img" aria-label="{esc("Python REPL 随 Commit 演进趋势" if zh else "Python REPL Evolution Across Commits")}">'
    )
    # Gradients for area fills
    out.append("<defs>")
    for idx, color in enumerate([c["line"], c["accent_purple"], c["accent_cyan"], c["accent_green"]]):
        out.append(
            f'<linearGradient id="area-{idx}" x1="0" y1="0" x2="0" y2="1">'
            f'<stop offset="0%" stop-color="{color}" stop-opacity="0.22"/>'
            f'<stop offset="100%" stop-color="{color}" stop-opacity="0.01"/>'
            f"</linearGradient>"
        )
    out.append("</defs>")

    # Background
    out.append(f'<rect x="0" y="0" width="{W}" height="{H}" rx="16" fill="{c["bg"]}"/>')

    # Header
    eyebrow = "PYTHON REPL EVOLUTION · 48-TURN BENCHMARK ACROSS COMMITS"
    title = "Python REPL 随 Commit 演进趋势（开销与效率）" if zh else "Python REPL Evolution Across Commits (Cost & Efficiency)"
    sub = (
        f"固定 48 轮工作流（A/B/C 各 16 轮 · 种子 {evo['seed']}）· AGY ({evo['model']}) · 虚线为标准模式基线，曲线越低越好"
        if zh else
        f"Fixed 48-turn suite (A/B/C × 16 · seed {evo['seed']}) · AGY ({evo['model']}) · Dashed line = Standard baseline, lower is better"
    )
    out.append(f'<text x="40" y="38" fill="{c["eyebrow"]}" font-family="{FONT_MONO}" font-size="11" font-weight="700" letter-spacing="1.5">{esc(eyebrow)}</text>')
    out.append(f'<text x="40" y="70" fill="{c["title"]}" font-family="{FONT_SANS}" font-size="25" font-weight="800">{esc(title)}</text>')
    out.append(f'<text x="40" y="95" fill="{c["subtitle"]}" font-family="{FONT_SANS}" font-size="13">{esc(sub)}</text>')

    # Top-right latest commit badge
    badge_txt = f"LATEST · {latest_pt['commit']} ({latest_pt['round']})"
    out.append(f'<rect x="850" y="34" width="230" height="28" rx="14" fill="{c["green_bg"]}" stroke="{c["green_border"]}" stroke-width="1"/>')
    out.append(f'<text x="965" y="49" fill="{c["accent_green"]}" font-family="{FONT_MONO}" font-size="11" font-weight="700" text-anchor="middle" dominant-baseline="central">{esc(badge_txt)}</text>')

    # Top KPI Strip (4 cards)
    kpis = [
        (
            "交付质量底线" if zh else "QUALITY GATE",
            f"{latest['passed']}/{latest['total']} · {latest['tool_errors']} err",
            (f"标准 {base['tool_errors']} err → 首版 {first['tool_errors']} → 现 {latest['tool_errors']}" if zh else f"Std {base['tool_errors']} err → v1 {first['tool_errors']} → now {latest['tool_errors']}") if base else "",
            c["accent_green"],
        ),
        (
            "顶层工具调用" if zh else "TOP-LEVEL TOOL CALLS",
            f"{latest['tool_actions']}",
            (f"较标准 {fmt_pct(latest['tool_actions'], base['tool_actions'])} · 较首版 {fmt_pct(latest['tool_actions'], first['tool_actions'])}" if zh else f"vs Std {fmt_pct(latest['tool_actions'], base['tool_actions'])} · vs v1 {fmt_pct(latest['tool_actions'], first['tool_actions'])}"),
            c["line"],
        ),
        (
            "缓存读取 Token" if zh else "CACHE-READ TOKENS",
            fmt_val("cache_read_tokens", latest["cache_read_tokens"]),
            (f"较标准 {fmt_pct(latest['cache_read_tokens'], base['cache_read_tokens'])} · 较首版 {fmt_pct(latest['cache_read_tokens'], first['cache_read_tokens'])}" if zh else f"vs Std {fmt_pct(latest['cache_read_tokens'], base['cache_read_tokens'])} · vs v1 {fmt_pct(latest['cache_read_tokens'], first['cache_read_tokens'])}"),
            c["accent_purple"],
        ),
        (
            "端到端累计耗时" if zh else "TOTAL WALL TIME",
            fmt_val("elapsed_s", latest["elapsed_s"]),
            (f"较首版 {fmt_pct(latest['elapsed_s'], first['elapsed_s'])} · 输出 {fmt_pct(latest['output_tokens'], base['output_tokens'])}" if zh else f"vs v1 {fmt_pct(latest['elapsed_s'], first['elapsed_s'])} · output {fmt_pct(latest['output_tokens'], base['output_tokens'])}"),
            c["accent_cyan"],
        ),
    ]
    kpi_w = 248
    kpi_gap = 16
    for i, (label, val, delta, accent) in enumerate(kpis):
        x = 40 + i * (kpi_w + kpi_gap)
        y = 114
        out.append(f'<rect x="{x}" y="{y}" width="{kpi_w}" height="74" rx="10" fill="{c["card"]}" stroke="{c["border"]}" stroke-width="1"/>')
        out.append(f'<rect x="{x}" y="{y}" width="4" height="74" rx="2" fill="{accent}"/>')
        out.append(f'<text x="{x + 16}" y="{y + 21}" fill="{c["muted"]}" font-family="{FONT_SANS}" font-size="11" font-weight="600">{esc(label)}</text>')
        out.append(f'<text x="{x + 16}" y="{y + 45}" fill="{c["title"]}" font-family="{FONT_MONO}" font-size="20" font-weight="800">{esc(val)}</text>')
        out.append(f'<text x="{x + 16}" y="{y + 64}" fill="{accent}" font-family="{FONT_SANS}" font-size="11" font-weight="600">{esc(delta)}</text>')

    # 2x2 Trend Cards
    charts = [
        (
            "tool_actions",
            "交互效率 · 顶层工具调用次数" if zh else "Efficiency · Top-level Tool Calls",
            "越低越紧凑（单 cell 批处理 + 内核复用）" if zh else "Lower = tighter batching & state reuse",
            c["line"],
            0,
        ),
        (
            "cache_read_tokens",
            "上下文开销 · 缓存读取 Token" if zh else "Context Cost · Cache-Read Tokens",
            "越低越省（长程 48 轮累计读取量）" if zh else "Lower = less context bloat over 48 turns",
            c["accent_purple"],
            1,
        ),
        (
            "output_tokens",
            "生成开销 · 输出 Token" if zh else "Generation Cost · Output Tokens",
            "越低越精炼（消除整文件脚本重写与冗余打印）" if zh else "Lower = concise cells, no script rewrites",
            c["accent_cyan"],
            2,
        ),
        (
            "elapsed_s",
            "响应速度 · 端到端累计耗时（秒）" if zh else "Latency · Cumulative Wall Time (s)",
            "48 轮累计用时（越低越快）" if zh else "Total 48-turn elapsed time (lower = faster)",
            c["accent_green"],
            3,
        ),
    ]

    card_w, card_h = 510, 232
    col_gap, row_gap = 20, 18
    grid_y0 = 206

    for idx, (key, ctitle, csub, line_color, grad_idx) in enumerate(charts):
        col = idx % 2
        row = idx // 2
        cx = 40 + col * (card_w + col_gap)
        cy = grid_y0 + row * (card_h + row_gap)
        out.append(f'<rect x="{cx}" y="{cy}" width="{card_w}" height="{card_h}" rx="12" fill="{c["card"]}" stroke="{c["border"]}" stroke-width="1"/>')
        out.append(f'<text x="{cx + 18}" y="{cy + 26}" fill="{c["title"]}" font-family="{FONT_SANS}" font-size="14" font-weight="700">{esc(ctitle)}</text>')
        out.append(f'<text x="{cx + 18}" y="{cy + 44}" fill="{c["muted"]}" font-family="{FONT_SANS}" font-size="11">{esc(csub)}</text>')

        # Latest vs first delta pill in top-right of card
        ref_val = base[key] if (base and key != "elapsed_s") else first[key]
        ref_lbl = ("较标准 " if zh else "vs Std ") if (base and key != "elapsed_s") else ("较首版 " if zh else "vs v1 ")
        pill_txt = f"{ref_lbl}{fmt_pct(latest[key], ref_val)}"
        out.append(f'<rect x="{cx + card_w - 118}" y="{cy + 14}" width="102" height="22" rx="11" fill="{c["green_bg"]}" stroke="{c["green_border"]}" stroke-width="1"/>')
        out.append(f'<text x="{cx + card_w - 67}" y="{cy + 25}" fill="{c["accent_green"]}" font-family="{FONT_MONO}" font-size="10.5" font-weight="700" text-anchor="middle" dominant-baseline="central">{esc(pill_txt)}</text>')

        # Plot area
        px0, px1 = cx + 56, cx + card_w - 28
        py0, py1 = cy + 66, cy + card_h - 44
        pw, ph = px1 - px0, py1 - py0

        vals = [p["metrics"][key] for p in pts]
        all_vals = list(vals) + ([base[key]] if base else [])
        vmax = max(all_vals) * 1.26
        vmin = 0.0

        def map_y(v: float) -> float:
            return py1 - (v - vmin) / max(vmax - vmin, 1e-9) * ph

        # Horizontal grid lines (3 ticks)
        for frac in (0.0, 0.5, 1.0):
            gy = py1 - frac * ph
            gv = vmin + frac * (vmax - vmin)
            out.append(f'<line x1="{px0}" y1="{gy:.1f}" x2="{px1}" y2="{gy:.1f}" stroke="{c["grid"]}" stroke-width="1"/>')
            out.append(f'<text x="{px0 - 8}" y="{gy + 3.5:.1f}" fill="{c["muted"]}" font-family="{FONT_MONO}" font-size="10" text-anchor="end">{esc(fmt_val(key, gv))}</text>')

        # Standard baseline dashed line
        if base:
            by = map_y(base[key])
            out.append(f'<line x1="{px0}" y1="{by:.1f}" x2="{px1}" y2="{by:.1f}" stroke="{c["baseline"]}" stroke-width="1.5" stroke-dasharray="5,4"/>')
            blbl = f"{'标准' if zh else 'Std'} {fmt_val(key, base[key])}"
            blbl_y = by - 20 if key != "elapsed_s" else by + 5
            out.append(f'<rect x="{px0 + 4}" y="{blbl_y:.1f}" width="94" height="16" rx="4" fill="{c["baseline_bg"]}" stroke="{c["baseline_border"]}" stroke-width="0.8"/>')
            out.append(f'<text x="{px0 + 51}" y="{blbl_y + 8:.1f}" fill="{c["baseline"]}" font-family="{FONT_MONO}" font-size="9.5" font-weight="700" text-anchor="middle" dominant-baseline="central">{esc(blbl)}</text>')

        # X positions for commit points
        n = len(pts)
        if n == 1:
            xs = [px0 + pw * 0.5]
        else:
            pad_x = pw * 0.14
            xs = [px0 + pad_x + i * (pw - 2 * pad_x) / (n - 1) for i in range(n)]
        ys = [map_y(p["metrics"][key]) for p in pts]

        # Area polygon + polyline
        if n >= 2:
            poly_pts = " ".join(f"{x:.1f},{y:.1f}" for x, y in zip(xs, ys))
            area_pts = f"{xs[0]:.1f},{py1:.1f} " + poly_pts + f" {xs[-1]:.1f},{py1:.1f}"
            out.append(f'<polygon points="{area_pts}" fill="url(#area-{grad_idx})"/>')
            out.append(f'<polyline points="{poly_pts}" fill="none" stroke="{line_color}" stroke-width="2.8" stroke-linecap="round" stroke-linejoin="round"/>')

        # Points, value labels, and commit X labels
        for i, (pt, x, y) in enumerate(zip(pts, xs, ys)):
            v = pt["metrics"][key]
            out.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="5.5" fill="{line_color}" stroke="{c["point_stroke"]}" stroke-width="2"/>')
            lbl_y = y - 12
            out.append(f'<text x="{x:.1f}" y="{lbl_y:.1f}" fill="{c["title"]}" font-family="{FONT_MONO}" font-size="12" font-weight="800" text-anchor="middle">{esc(fmt_val(key, v))}</text>')

            # X-axis commit & round label
            out.append(f'<text x="{x:.1f}" y="{py1 + 16:.1f}" fill="{c["title"]}" font-family="{FONT_MONO}" font-size="11" font-weight="700" text-anchor="middle">{esc(pt["commit"])}</text>')
            sub_x = f"{pt['round']} · {pt['metrics']['passed']}/{pt['metrics']['total']}"
            out.append(f'<text x="{x:.1f}" y="{py1 + 31:.1f}" fill="{c["muted"]}" font-family="{FONT_MONO}" font-size="9.5" text-anchor="middle">{esc(sub_x)}</text>')

    # Footer milestone strip
    fy = grid_y0 + 2 * card_h + row_gap + 14
    out.append(f'<rect x="40" y="{fy}" width="1040" height="58" rx="10" fill="{c["card_alt"]}" stroke="{c["border"]}" stroke-width="1"/>')
    parts = []
    for pt in pts:
        m = MILESTONES.get(pt["commit"], {}).get(lang, pt["round"])
        hv_s = f" · AGY {pt['host_version']}" if pt.get("host_version") else ""
        parts.append(f"{pt['commit']} ({pt['round']}{hv_s}): {m}")
    line1 = ("里程碑：" if zh else "Milestones: ") + "   →   ".join(parts)
    out.append(f'<text x="58" y="{fy + 22}" fill="{c["title"]}" font-family="{FONT_SANS}" font-size="11.5" font-weight="600">{esc(line1)}</text>')

    if evo.get("dsh"):
        ds = evo["dsh"]
        d_std, d_rep = ds["std"], ds["repl"]
        line2 = (
            f"DSH 参照（{ds['round']} · DeepSeek V4.1 Flash）：通过率 {d_std['passed']}/48 → {d_rep['passed']}/48 · 输出 Token {fmt_pct(d_rep['output_tokens'], d_std['output_tokens'])} · 输入 Token {fmt_pct(d_rep['input_tokens'], d_std['input_tokens'])} · 由 render_evolution.py 从 records.json 自动生成"
            if zh else
            f"DSH reference ({ds['round']} · DeepSeek V4.1 Flash): pass {d_std['passed']}/48 → {d_rep['passed']}/48 · output {fmt_pct(d_rep['output_tokens'], d_std['output_tokens'])} · input {fmt_pct(d_rep['input_tokens'], d_std['input_tokens'])} · auto-generated from records.json"
        )
    else:
        line2 = "由 render_evolution.py 从 benchmarks/python-repl/results/round-*/records.json 自动生成" if zh else "Auto-generated by render_evolution.py from benchmarks/python-repl/results/round-*/records.json"
    out.append(f'<text x="58" y="{fy + 43}" fill="{c["muted"]}" font-family="{FONT_SANS}" font-size="11">{esc(line2)}</text>')

    out.append("</svg>\n")
    return "\n".join(out)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, default=RESULTS_DIR)
    parser.add_argument("--output-dir", type=Path, default=ASSETS_DIR)
    args = parser.parse_args()

    evo = load_evolution(args.results)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    targets = [
        ("dark", "zh", "repl-evolution-dark.svg"),
        ("light", "zh", "repl-evolution-light.svg"),
        ("dark", "en", "repl-evolution-dark.en.svg"),
        ("light", "en", "repl-evolution-light.en.svg"),
    ]
    for theme, lang, fname in targets:
        dest = args.output_dir / fname
        dest.write_text(render_svg(evo, theme, lang), encoding="utf-8")
        print(f"wrote {dest}")


if __name__ == "__main__":
    main()
