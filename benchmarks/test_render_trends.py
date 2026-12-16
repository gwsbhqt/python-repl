"""Static version charts preserve real gaps, unchanged scores and zero measurements."""

import importlib.util
import unittest

if importlib.util.find_spec("matplotlib") is not None:
    import render
else:
    render = None


def point(index, passed, seconds, *, observed=True):
    return {
        "batch": f"batch-{index:02d}",
        "commit": f"{index:07x}" + "0" * 33,
        "values": {"passed": passed, "elapsed_s": seconds},
        "run_ids": [f"run-{index}"] if observed else [],
    }


def series(host, points, baseline):
    return {
        "host": host,
        "scope": "all",
        "model": "example-model",
        "seed": "42",
        "conditions": "example-settings",
        "series_id": host,
        "label": host,
        "points": points,
        "baseline": baseline,
    }


def data(*comparisons):
    return {
        "comparisons": comparisons,
        "batches": sorted({p["batch"] for s in comparisons for p in s["points"]}),
        "metrics": {"passed": ["通过回合", "回合"], "elapsed_s": ["耗时", "秒"]},
        "campaigns": {k: {"titles": {str(i): "example" for i in range(1, 17)}} for k in "ABC"},
    }


@unittest.skipIf(render is None, "requires the plotting script's matplotlib dependency")
class TrendRenderTest(unittest.TestCase):
    def figure(self, *comparisons):
        figure = render.trend_figure(data(*comparisons))
        self.addCleanup(render.plt.close, figure)
        return figure

    def test_single_version_shows_zero_and_a_tied_standard(self):
        dsh = series("dsh", [point(1, 0, 12)], point(1, 2, 8))
        agy = series("agy", [point(1, 48, 10)], point(1, 48, 10))
        figure = self.figure(dsh, agy)
        for axis, measured, reference in zip(figure.axes[:2], (0, 48), (2, 48)):
            solid, standard = axis.lines
            markers, = axis.collections
            self.assertEqual(solid.get_xdata().tolist(), [0])
            self.assertEqual(markers.get_offsets().tolist(), [[0, measured]])
            self.assertEqual(list(standard.get_ydata()), [reference, reference])
            self.assertTrue(standard.is_dashed())
            self.assertLess(solid.get_zorder(), standard.get_zorder())
            self.assertLess(standard.get_zorder(), markers.get_zorder())
            self.assertLess(axis.get_ylim()[0], measured)
            self.assertGreater(axis.get_ylim()[1], measured)
            self.assertIn(f"标准\n{reference}/48", [t.get_text() for t in axis.texts])
            self.assertIn(f"{measured}/48", [t.get_text() for t in axis.texts])

    def test_held_reference_is_visible_without_plotting_a_performance_line(self):
        held = dict(series("dsh", [point(1, 0, 12)], point(1, 2, 8)), reference_review={"reason": "format"})
        agy = series("agy", [point(1, 48, 10)], point(1, 48, 10))
        figure = self.figure(held, agy)
        self.assertEqual(len(figure.axes[0].lines), 0)
        self.assertGreater(len(figure.axes[1].lines), 0)
        self.assertTrue(any("暂停比较" in item.get_text() for item in figure.texts))

    def test_missing_metrics_break_only_their_own_line(self):
        from matplotlib.path import Path

        points = [point(i, i, 10 * i) for i in range(1, 11)]
        points[2] = point(3, None, 30)
        points[5] = point(6, None, None, observed=False)
        figure = self.figure(series("dsh", points, None))
        for axis, starts in zip(figure.axes[::2], ([0, 3, 6], [0, 6])):
            line, = axis.lines
            moves = [
                xy[0] for xy, code in line.get_path().iter_segments(simplify=False) if code == Path.MOVETO
            ]
            self.assertEqual(moves, starts)
        ticks = figure.axes[2].get_xticks().tolist()
        self.assertEqual((ticks[0], ticks[-1]), (0, len(points) - 1))
        self.assertLess(len(ticks), len(points))
        self.assertIn(points[-1]["commit"][:7], figure.axes[2].get_xticklabels()[-1].get_text())

    def test_latest_series_uses_scored_aggregate_and_its_own_standard(self):
        older = dict(series("dsh", [point(1, 40, 120)], point(1, 30, 100)), series_id="older", seed="41")
        latest = series("dsh", [point(2, 0, None)], point(1, 1, 99))
        unknown = dict(series("dsh", [point(3, None, None)], point(3, 45, 5)), series_id="later", seed="43")
        single = dict(unknown, scope="A", points=[point(4, 16, 3)])
        tied = dict(latest, baseline=None, series_id="other-settings")
        selected = render.latest_comparisons(data(older, latest, unknown, single, tied))
        self.assertIs(selected["dsh"], latest)
