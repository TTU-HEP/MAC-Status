"""
Chart rendering for the MAC database web agent.

The model never writes plotting code: it sends a small declarative spec
(chart kind + which result columns go where), validated here and drawn with
matplotlib's object API (no pyplot, so it is safe to call from a thread).
"""

import contextlib
import os
import textwrap
import secrets
import threading
import time
from datetime import date, datetime
from decimal import Decimal

import matplotlib
matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.style  # noqa: E402
from matplotlib.figure import Figure  # noqa: E402

try:
    import mplhep as hep  # CMS/HEP style, same as the CLI sketches
except ImportError:  # still draws, in the plain fallback style
    hep = None

KINDS = ("bar", "line", "scatter", "hist", "box")
MAX_SERIES = 40
MAX_BAR_CATEGORIES = 150
FIGSIZE = (10, 7)
LAB_LABEL = "APD Lab"
LABEL_SIZE, TICK_SIZE, TITLE_SIZE = 22, 18, 17
# CMS-recommended colour cycles: 6 colours, then 10; beyond that a colormap.
CMS_6 = ["#5790fc", "#f89c20", "#e42536", "#964a8b", "#9c9ca1", "#7a21dd"]
CMS_10 = ["#3f90da", "#ffa90e", "#bd1f01", "#94a4a2", "#832db6", "#a96b59",
          "#e76300", "#b9ac70", "#717581", "#92dadd"]

# Styles are process-global rcParams, and the report builder sets its own.
# Every render in this process takes this lock (server.py shares it with the
# report), so two styles never mix in one figure.
STYLE_LOCK = threading.RLock()


@contextlib.contextmanager
def lab_style():
    """Draw inside this: the lab's CMS/HEP style on a clean slate, restored
    afterwards whatever another renderer left in rcParams."""
    with STYLE_LOCK, matplotlib.rc_context():
        matplotlib.style.use("default")
        if hep:
            matplotlib.style.use(hep.style.CMS)
        yield


@contextlib.contextmanager
def plain_style():
    """Matplotlib's default look on a clean slate (the lab's IV-set format)."""
    with STYLE_LOCK, matplotlib.rc_context():
        matplotlib.style.use("default")
        yield


def lab_label(ax):
    """HEP-style experiment label, top-left above the axes."""
    ax.set_title(LAB_LABEL, loc="left", fontweight="bold", fontsize=20, pad=6)


def chart_title(fig, title):
    if title:
        fig.suptitle(textwrap.fill(str(title), 72), fontsize=TITLE_SIZE)


def outside_legend(ax, title=None):
    """Legend in the margin right of the axes, top-aligned with them: it can
    cover neither the data nor the figure title, and the layout makes room."""
    handles, labels = ax.get_legend_handles_labels()
    if not handles:
        return None
    n = len(labels)
    size, ncol = (13, 1) if n <= 16 else (10, 1) if n <= 32 else (9, 2)
    return ax.legend(handles, labels, loc="upper left", bbox_to_anchor=(1.02, 1),
                     borderaxespad=0, frameon=False, title=title, fontsize=size,
                     title_fontsize=size, ncol=ncol, handlelength=1.6,
                     labelspacing=0.5 if n <= 16 else 0.3)


def series_colors(n):
    if n <= len(CMS_6):
        return CMS_6
    if n <= len(CMS_10):
        return CMS_10
    cmap = matplotlib.colormaps["turbo"]
    return [matplotlib.colors.to_hex(cmap(0.05 + 0.9 * i / (n - 1))) for i in range(n)]

PLOT_TOOL = {
    # Same name and option names as nl_query_agent.MAKE_PLOT_TOOL, so the shared
    # system prompt's sketching rules apply; plus box charts, stacked bars,
    # several y columns, and a real date axis.
    "name": "make_plot",
    "description": (
        "Sketch a plot from a read-only SELECT and show it to the user on the web page. "
        "The query is validated and run like run_sql (up to 20,000 rows for plotting). "
        "Return tidy columns, one row per point, and do aggregation (GROUP BY, "
        "date_trunc, width_bucket) in SQL where sensible. Kinds: 'line', 'scatter', "
        "'bar' (categories or dates on x; stacked=true to stack series), 'hist' "
        "(distribution of y; x unused), 'box' (distribution of y per x category). "
        "Use series to get one line/bar group per value of that column."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "sql": {"type": "string", "description": "SELECT returning the data to plot."},
            "kind": {"type": "string", "enum": list(KINDS)},
            "x": {"type": "string", "description": "x column (not needed for hist)."},
            "y": {"anyOf": [{"type": "string"},
                            {"type": "array", "items": {"type": "string"}}],
                  "description": "y column (values column for hist); a list of "
                                 "columns plots several y columns."},
            "series": {"type": "string",
                       "description": "Optional column: one series per distinct value."},
            "title": {"type": "string"},
            "xlabel": {"type": "string"},
            "ylabel": {"type": "string"},
            "logx": {"type": "boolean"},
            "logy": {"type": "boolean"},
            "xmin": {"type": "number"},
            "xmax": {"type": "number"},
            "ymin": {"type": "number"},
            "ymax": {"type": "number"},
            "stacked": {"type": "boolean", "description": "Stack bars (bar only)."},
            "bins": {"type": "integer", "description": "Histogram bins (default 30)."},
        },
        "required": ["sql", "kind", "y"],
    },
}


def _num(v):
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, Decimal):
        return float(v)
    return "bad"


def _numeric_column(rows, col):
    out = []
    for r in rows:
        v = _num(r[col])
        if v == "bad":
            raise ValueError(
                f"Column {col!r} is not numeric (found {type(r[col]).__name__} value "
                f"{str(r[col])[:40]!r}). Cast or aggregate it in SQL, or use a different column."
            )
        out.append(v)
    return out


def _x_values(rows, col):
    """Return (values, kind) with kind in {'num', 'date', 'cat'}."""
    vals = [r[col] for r in rows]
    present = [v for v in vals if v is not None]
    if present and all(isinstance(v, (date, datetime)) for v in present):
        return vals, "date"
    if present and all(_num(v) not in (None, "bad") for v in present):
        return [_num(v) for v in vals], "num"
    return ["∅" if v is None else str(v) for v in vals], "cat"


def _groups(rows, group_by):
    if not group_by:
        return [(None, rows)]
    order, buckets = [], {}
    for r in rows:
        key = "∅" if r[group_by] is None else str(r[group_by])
        if key not in buckets:
            order.append(key)
            buckets[key] = []
        buckets[key].append(r)
    if len(order) > MAX_SERIES:
        raise ValueError(
            f"series column {group_by!r} has {len(order)} distinct values; at most "
            f"{MAX_SERIES} series fit in one chart. Filter or bucket it in SQL."
        )
    try:  # numeric groups in numeric order, else alphabetical
        order.sort(key=float)
    except ValueError:
        order.sort()
    return [(k, buckets[k]) for k in order]


def _fmt(v):
    return f"{v:.4g}" if isinstance(v, float) else str(v)


def _date_axis(ax, maxticks):
    """Concise date ticks without the offset text, which would land on top
    of the right-aligned x label."""
    loc = mdates.AutoDateLocator(maxticks=maxticks)
    ax.xaxis.set_major_locator(loc)
    ax.xaxis.set_major_formatter(mdates.ConciseDateFormatter(loc, show_offset=False))


def _category_ticks(ax, labels):
    """Size and tilt category tick labels so they stay legible and apart."""
    n = len(labels)
    longest = max((len(str(s)) for s in labels), default=0)
    size = TICK_SIZE if n <= 8 else 15 if n <= 16 else 11 if n <= 30 else 9 if n <= 60 else 7
    tilt = n > 8 or longest > 8
    for t in ax.get_xticklabels():
        t.set_fontsize(size)
        if tilt:
            t.set_rotation(45)
            t.set_horizontalalignment("right")
            t.set_rotation_mode("anchor")


def render_chart(columns, rows, spec, out_dir):
    """Draw the chart. Returns (png_path, summary_for_model).
    Raises ValueError with a model-readable message for a bad spec."""
    with lab_style():
        return _draw_chart(columns, rows, spec, out_dir)


def _draw_chart(columns, rows, spec, out_dir):
    kind = spec.get("kind")
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}.")
    # PostgreSQL lowercases unquoted aliases: match column names ignoring case
    by_lower = {c.lower(): c for c in columns}
    fix = lambda c: by_lower.get(c.lower(), c) if isinstance(c, str) and c else c  # noqa: E731
    ys = spec.get("y") or []
    if isinstance(ys, str):
        ys = [ys]
    ys = [fix(c) for c in ys]
    x = fix(spec.get("x"))
    group_by = fix(spec.get("series") or spec.get("group_by"))
    x_label = spec.get("xlabel") or spec.get("x_label")
    y_label = spec.get("ylabel") or spec.get("y_label")
    needed = list(ys) + ([x] if x and kind != "hist" else []) + ([group_by] if group_by else [])
    missing = [c for c in needed if c not in columns]
    if missing:
        raise ValueError(f"Columns {missing} are not in the query result {columns}.")
    if not ys:
        raise ValueError("Give at least one y column.")
    if kind != "hist" and not x:
        raise ValueError(f"A {kind} chart needs an x column.")
    if kind == "box" and len(ys) != 1:
        raise ValueError("A box chart takes exactly one y column (categories go on x).")
    if group_by and len(ys) > 1 and kind != "hist":
        raise ValueError("Use either several y columns or series, not both.")
    if not rows:
        raise ValueError("The query returned no rows, so there is nothing to plot.")

    fig = Figure(figsize=FIGSIZE, dpi=110, layout="constrained")
    ax = fig.add_subplot()
    ax.grid(True, alpha=0.3)
    ax.set_axisbelow(True)
    groups = _groups(rows, group_by)
    series = []  # (label, x_list, y_list)
    for gname, grows in groups:
        for ycol in ys:
            label = gname if gname is not None else (ycol if len(ys) > 1 else None)
            series.append((label, grows, ycol))
    if len(series) > MAX_SERIES:
        raise ValueError(f"That is {len(series)} series; at most {MAX_SERIES} fit in one chart.")

    summary = []
    xkind = None
    colors = series_colors(len(series))
    categorical_x = False
    if kind == "hist":
        bins = max(5, min(int(spec.get("bins") or 30), 200))
        for i, (label, grows, ycol) in enumerate(series):
            vals = [v for v in _numeric_column(grows, ycol) if v is not None]
            if not vals:
                continue
            ax.hist(vals, bins=bins, alpha=0.55 if len(series) > 1 else 0.9,
                    color=colors[i], label=label, edgecolor="white", linewidth=0.4)
            summary.append(f"{label or ycol}: n={len(vals)}, min={_fmt(min(vals))}, "
                           f"max={_fmt(max(vals))}, mean={_fmt(sum(vals) / len(vals))}")
        ax.set_ylabel(y_label or "count")
        ax.set_xlabel(x_label or (ys[0] if len(ys) == 1 else "value"))
    elif kind == "box":
        xs, xkind = _x_values(rows, x)
        yvals = _numeric_column(rows, ys[0])
        cats = {}
        for xv, yv in zip(xs, yvals):
            if yv is not None:
                cats.setdefault(str(xv), []).append(yv)
        if len(cats) > MAX_BAR_CATEGORIES:
            raise ValueError(f"{len(cats)} categories is too many for a box chart.")
        names = list(cats)
        try:  # numeric categories in numeric order, else alphabetical
            names.sort(key=float)
        except ValueError:
            names.sort()
        ax.boxplot([cats[n] for n in names], tick_labels=names, patch_artist=True,
                   boxprops={"facecolor": CMS_6[0], "alpha": 0.35},
                   medianprops={"color": CMS_6[2], "linewidth": 2})
        for n in names:
            v = sorted(cats[n])
            summary.append(f"{n}: n={len(v)}, median={_fmt(v[len(v) // 2])}, "
                           f"min={_fmt(v[0])}, max={_fmt(v[-1])}")
        ax.set_xlabel(x_label or x)
        ax.set_ylabel(y_label or ys[0])
        categorical_x = True
        _category_ticks(ax, names)
    else:
        xs_all, xkind = _x_values(rows, x)
        if kind == "scatter" and xkind == "cat":
            raise ValueError(f"Scatter needs a numeric or date x column; {x!r} is categorical.")
        if kind == "bar":
            cats = list(dict.fromkeys(xs_all))
            if xkind == "date":
                cats = sorted(c for c in cats if c is not None)
            if len(cats) > MAX_BAR_CATEGORIES:
                raise ValueError(f"{len(cats)} bar categories is too many; aggregate in SQL.")
            if xkind == "date":
                labels = [v.isoformat()[:10] for v in cats]
                # real time axis, so empty periods show as gaps
                xpos = list(mdates.date2num(cats))
                gaps = [b - a for a, b in zip(xpos, xpos[1:]) if b > a]
                slot = min(gaps) if gaps else 1.0
            else:
                labels = [_fmt(v) for v in cats]
                xpos, slot = list(range(len(cats))), 1.0
            pos = {c: i for i, c in enumerate(cats)}
            n = len(series)
            stacked = bool(spec.get("stacked")) and n > 1
            width = (0.8 if stacked or n == 1 else 0.8 / n) * slot
            bottom = [0.0] * len(cats)
            for i, (label, grows, ycol) in enumerate(series):
                gx, _ = _x_values(grows, x)
                gy = _numeric_column(grows, ycol)
                heights = [0.0] * len(cats)
                for xv, yv in zip(gx, gy):
                    if yv is not None and xv in pos:
                        heights[pos[xv]] += yv
                offs = 0 if stacked or n == 1 else (i - (n - 1) / 2) * width
                ax.bar([p + offs for p in xpos], heights, width,
                       bottom=bottom if stacked else None, label=label,
                       color=colors[i])
                if stacked:
                    bottom = [b + h for b, h in zip(bottom, heights)]
                summary.append(f"{label or ycol}: total={_fmt(sum(heights))}, "
                               f"max={_fmt(max(heights))} at {labels[heights.index(max(heights))]}")
            if xkind == "date":
                _date_axis(ax, maxticks=12)
            else:
                ax.set_xticks(xpos, labels)
                categorical_x = True
                _category_ticks(ax, labels)
        else:
            for i, (label, grows, ycol) in enumerate(series):
                gx, _ = _x_values(grows, x)
                gy = _numeric_column(grows, ycol)
                pts = [(a, b) for a, b in zip(gx, gy) if a is not None and b is not None]
                if kind == "line" and xkind != "cat":
                    pts.sort(key=lambda p: p[0])
                if not pts:
                    continue
                px, py = zip(*pts)
                color = colors[i]
                if kind == "line":
                    ax.plot(px, py, marker="o" if len(pts) <= 60 else None, markersize=5,
                            linewidth=2, label=label, color=color)
                else:
                    ax.scatter(px, py, s=18 if len(pts) > 300 else 36, alpha=0.8,
                               label=label, color=color, edgecolors="none")
                summary.append(f"{label or ycol}: n={len(pts)}, y min={_fmt(min(py))}, "
                               f"y max={_fmt(max(py))}, x from {_fmt(px[0]) if kind == 'line' else _fmt(min(px))} "
                               f"to {_fmt(px[-1]) if kind == 'line' else _fmt(max(px))}")
            if xkind == "date":
                _date_axis(ax, maxticks=10)
            elif xkind == "cat":
                categorical_x = True
                _category_ticks(ax, list(dict.fromkeys(xs_all)))
        ax.set_xlabel(x_label or x)
        ax.set_ylabel(y_label or (ys[0] if len(ys) == 1 else "value"))

    if not summary:
        raise ValueError("All plotted values are NULL, so there is nothing to draw.")
    if spec.get("logy") or spec.get("log_y"):
        ax.set_yscale("log")
    if spec.get("logx") and kind in ("line", "scatter"):
        ax.set_xscale("log")
    numeric_x = kind == "hist" or (kind in ("line", "scatter") and xkind == "num")
    if numeric_x and (spec.get("xmin") is not None or spec.get("xmax") is not None):
        ax.set_xlim(spec.get("xmin"), spec.get("xmax"))
    if spec.get("ymin") is not None or spec.get("ymax") is not None:
        ax.set_ylim(spec.get("ymin"), spec.get("ymax"))
    if categorical_x or (kind == "bar" and xkind == "date"):
        # minor ticks between categories or days carry no meaning
        ax.tick_params(axis="x", which="minor", bottom=False, top=False)
    ax.xaxis.label.set_size(LABEL_SIZE)
    ax.yaxis.label.set_size(LABEL_SIZE)
    ax.tick_params(axis="y", labelsize=TICK_SIZE)
    if not categorical_x:
        ax.tick_params(axis="x", labelsize=TICK_SIZE)
    outside_legend(ax, title=group_by or None)
    lab_label(ax)
    chart_title(fig, spec.get("title"))

    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"chart_{time.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(3)}.png")
    fig.savefig(path, facecolor="white")
    return path, "\n".join(summary)


def cleanup(out_dir, max_age_days=30):
    """Delete charts older than max_age_days."""
    if not os.path.isdir(out_dir):
        return
    cutoff = time.time() - max_age_days * 86400
    for name in os.listdir(out_dir):
        p = os.path.join(out_dir, name)
        if name.startswith("chart_") and os.path.getmtime(p) < cutoff:
            os.remove(p)


PARTICLE_CHANNELS = [("p500", "≥0.5 µm"), ("p1000", "≥1 µm"), ("p5000", "≥5 µm")]
# ISO 14644-1 class limits for particles ≥0.5 µm, per m³ (same as the report)
ISO_05UM = {"ISO 6": 35_200, "ISO 7": 352_000}
ENV_TEXT = 15


def render_env(source, rows, hours, part_rows=None, title=None):
    """Quick-link plot, same panels as the local UI (web_ui.py). Lab:
    temperature, humidity and, given part_rows, particle counts. MMTS:
    temperature, dew point and system status. Returns PNG bytes."""
    with lab_style():
        return _draw_env(source, rows, hours, part_rows, title)


def _break_at_gaps(pts, factor=6.0):
    """Insert a NaN wherever logging paused (a step much longer than the
    usual one), so the line breaks instead of running straight across."""
    if len(pts) < 4:
        return pts
    steps = sorted((b[0] - a[0]).total_seconds() for a, b in zip(pts, pts[1:]))
    usual = steps[len(steps) // 2]
    if usual <= 0:
        return pts
    out = [pts[0]]
    for a, b in zip(pts, pts[1:]):
        if (b[0] - a[0]).total_seconds() > factor * usual:
            out.append((a[0] + (b[0] - a[0]) / 2, float("nan")))
        out.append(b)
    return out


def _draw_env(source, rows, hours, part_rows, title=None):
    import io
    if source == "lab":
        panels = [("Temperature (°C)", "temp"), ("Relative humidity (%)", "rh")]
        key, suptitle = "loc", f"Lab environment — past {hours} h"
    else:
        panels = [("Temperature (°C)", "temperature_C"), ("Dew point (°C)", "dewpoint_C"),
                  ("System status", "system_C")]
        key, suptitle = "dev", f"MMTS status — past {hours} h"
    n_panels = len(panels) + (1 if part_rows is not None else 0)
    fig = Figure(figsize=(10, 3.8 * n_panels), dpi=110, layout="constrained")
    axes = fig.subplots(n_panels, 1, sharex=True)
    locator = mdates.AutoDateLocator()
    formatter = mdates.ConciseDateFormatter(locator)

    def finish(ax, label, has_data, empty_text):
        ax.set_ylabel(label, fontsize=ENV_TEXT)
        ax.tick_params(labelsize=ENV_TEXT)
        ax.xaxis.get_offset_text().set_size(ENV_TEXT)
        ax.grid(alpha=0.25)
        ax.xaxis.set_major_locator(locator)
        ax.xaxis.set_major_formatter(formatter)
        if has_data:
            ax.legend(fontsize=11, frameon=False, loc="upper left", bbox_to_anchor=(1.02, 1),
                      borderaxespad=0)
        else:
            ax.text(0.5, 0.5, empty_text, transform=ax.transAxes, ha="center", color="#999")

    for ax, (label, sel) in zip(axes, panels):
        groups = {}
        for r in rows:
            if source == "lab":
                val = r[sel]
            else:
                if r["metric"] != sel:
                    continue
                val = r["v"]
            if val is not None:
                groups.setdefault(r[key], []).append((r["t"], float(val)))
        is_status = sel == "system_C"
        colors = series_colors(len(groups))
        for i, name in enumerate(sorted(groups, key=str)):
            pts = _break_at_gaps(groups[name])
            ax.plot([p[0] for p in pts], [p[1] for p in pts], linewidth=1.2, label=name,
                    color=colors[i], drawstyle="steps-post" if is_status else "default")
        if is_status:
            ax.set_ylim(-0.3, 5.5)
            ax.set_yticks(range(6))
            ax.tick_params(axis="y", which="minor", left=False, right=False)
        finish(ax, label, groups, "no data in window")

    if part_rows is not None:
        ax = axes[-1]
        locs = sorted({r["loc"] for r in part_rows}, key=str)
        colors = series_colors(len(locs) * len(PARTICLE_CHANNELS))
        n = 0
        for loc in locs:
            for col, label in PARTICLE_CHANNELS:
                # log scale: a zero count is drawn at 1
                pts = [(r["t"], max(float(r[col]), 1.0)) for r in part_rows
                       if r["loc"] == loc and r[col] is not None]
                name = f"{label} · {loc}" if len(locs) > 1 else label
                if pts:
                    ax.plot(*zip(*pts), marker="o", markersize=3.5, linewidth=1.2,
                            label=name, color=colors[n])
                n += 1
        ax.set_yscale("log")
        ax.set_ylim(0.8, max(ISO_05UM.values()) * 4)
        for name, limit in ISO_05UM.items():
            ax.axhline(limit, color="#777", linewidth=0.9, linestyle="--")
            ax.annotate(f"{name} limit (≥0.5 µm)", (0.01, limit), xycoords=("axes fraction", "data"),
                        xytext=(0, 3), textcoords="offset points", fontsize=10, color="#777")
        finish(ax, "Particles (per m³)", part_rows, "no particle data in window")

    lab_label(axes[0])
    fig.suptitle(title or suptitle, fontsize=16)
    buf = io.BytesIO()
    # bbox_inches="tight" grows the canvas around the outside legends
    fig.savefig(buf, format="png", facecolor="white", bbox_inches="tight")
    return buf.getvalue()


# ----------------------------------------
# Per-module IV curve sets: one panel per test date, in the lab's own format
# ("<module> module IV Curve Set <date>", conditions in the legend, grade and
# I(500V) of the last curve in the corner).
# ----------------------------------------
IV_YMIN, IV_YMAX = 1e-9, 1e-3
IV_YMAX_EXT = 1e-2                       # when a scan runs above 1 mA (compliance plateau)
IV_XMAX = 850                            # every IV plot: 0 to 850 V
IV_MAX_SETS = 9
# Official IV grading scheme (nl_query_agent.GRADING_SCHEME)
IV_GRADE_A, IV_GRADE_B, IV_EARLY = 100e-6, 0.995e-3, 10e-6
IV_VDEP = {120: 50, 200: 110, 300: 240}  # sensor thickness (um) -> depletion voltage (V)


def _iv_points(test):
    """(voltage, current) pairs as magnitudes, sorted by voltage."""
    return sorted((abs(float(v)), abs(float(i))) for v, i in zip(test["meas_v"], test["meas_i"])
                  if v is not None and i is not None)


def _current_at(points, volts, tol=3.0):
    """Measured current at the point nearest `volts`, if one is within tol."""
    near = min(points, key=lambda p: abs(p[0] - volts), default=None)
    return near[1] if near and abs(near[0] - volts) <= tol else None


def _current_interp(points, volts):
    """Current at `volts`, linearly interpolated between the two neighbours."""
    for (v0, i0), (v1, i1) in zip(points, points[1:]):
        if v0 <= volts <= v1:
            return i0 if v1 == v0 else i0 + (i1 - i0) * (volts - v0) / (v1 - v0)
    return None


def iv_grade(points, thickness):
    """Grade a curve by the official IV scheme. Returns (grade or None, I(500 V) or None)."""
    if not points:
        return None, None
    i500 = _current_at(points, 500)
    if i500 is not None and i500 < IV_GRADE_A:
        return "A", i500
    if i500 is not None and i500 < IV_GRADE_B:
        return "B", i500
    if i500 is None and max(p[1] for p in points) < IV_GRADE_B:
        return None, None            # stopped short of 500 V without hitting the limit
    vdep = IV_VDEP.get(int(round(float(thickness)))) if thickness is not None else None
    if not vdep:
        return None, i500
    if points[-1][0] < vdep / 2:
        return "F", i500             # hit the limit before even reaching V_dep/2
    early = _current_interp(points, vdep / 2)
    if early is None:
        return None, i500
    return ("C" if early < IV_EARLY else "F"), i500


def _clear_of_curves(ax, artist, renderer):
    box = artist.get_window_extent(renderer).expanded(1.04, 1.10)
    for line in ax.get_lines():
        path = line.get_transform().transform_path(line.get_path())
        if path.intersects_bbox(box, filled=False) or any(
                box.contains(x, y) for x, y in path.vertices):
            return False
    return True


def render_iv_sets(module_name, tests, out_dir):
    """Draw one module's IV tests, one panel per test date. `tests` are rows
    with date_test, time_test, rel_hum, temp_c, grade, status_desc, comment,
    meas_v, meas_i and sen_thickness, oldest first. Returns (png_path, sets),
    where sets describes each panel for the model and the data table."""
    with plain_style():
        return _draw_iv_sets(module_name, tests, out_dir)


def _draw_iv_sets(module_name, tests, out_dir):
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    days = {}
    for t in tests:
        pts = _iv_points(t)
        if pts:
            days.setdefault(t["date_test"], []).append((t, pts))
    if not days:
        raise ValueError("None of the selected IV tests has measured points to plot.")
    ncol = min(len(days), 3)
    nrow = -(-len(days) // ncol)
    fig = Figure(figsize=(6.6, 5.2) if len(days) == 1 else (5.6 * ncol, 4.9 * nrow),
                 dpi=110, layout="constrained")
    canvas = FigureCanvasAgg(fig)
    if nrow > 1:   # keep a row's stage caption clear of the next row's title
        fig.get_layout_engine().set(h_pad=0.22)
    axes = fig.subplots(nrow, ncol, squeeze=False).ravel()
    for ax in axes[len(days):]:
        ax.set_axis_off()

    # one current range for the whole figure; it grows a decade only when a
    # scan goes above 1 mA, so a compliance plateau stays visible
    peak = max(p[1] for curves in days.values() for _, pts in curves for p in pts)
    ymax = IV_YMAX if peak <= IV_YMAX else IV_YMAX_EXT
    sets, notes = [], []
    for ax, (day, curves) in zip(axes, days.items()):
        many = len(curves) > 1
        for t, pts in curves:
            label = f"{t['rel_hum'] if t['rel_hum'] not in (None, '') else '?'}% RH; " \
                    f"{t['temp_c'] if t['temp_c'] not in (None, '') else '?'}ºC"
            if many and t["time_test"] is not None:
                label += f" ({t['time_test'].strftime('%H:%M')})"
            ax.plot([p[0] for p in pts], [max(p[1], IV_YMIN) for p in pts], marker="o",
                    markersize=3, linewidth=1, label=label)
        last, last_pts = curves[-1]
        computed, i500 = iv_grade(last_pts, last["sen_thickness"])
        stored = (last["grade"] or "").strip()
        grade = stored or computed
        vmax = max(p[0] for _, pts in curves for p in pts)
        ax.set_yscale("log")
        ax.set_ylim(IV_YMIN, ymax)
        ax.set_xlim(0, IV_XMAX)
        ax.set_xlabel("Reverse Bias [V]")
        ax.set_ylabel("Leakage Current [A]")
        ax.set_title(f"{module_name} module IV Curve Set {day}")
        tags = list(dict.fromkeys(str(x).strip() for t, _ in curves
                                  for x in (t["status_desc"], t["comment"]) if x and str(x).strip()))
        stage = " · ".join(tags)
        note = (f"IV Grade (last curve): {grade or 'none'}\n" +
                (f"I(500V) = {i500 * 1e6:.2f} µA" if i500 is not None
                 else f"I(500V): scan stops at {last_pts[-1][0]:.0f} V"))
        notes.append((ax, note, stage))
        sets.append({
            "date": day.isoformat(), "curves": len(curves), "stage": stage,
            "conditions": [f"{t['rel_hum']}% RH, {t['temp_c']} C" for t, _ in curves],
            "last_curve_grade": grade, "grade_source": "stored" if stored else
            ("computed from the official IV grading scheme" if computed else "not gradable"),
            "last_curve_I_500V_uA": None if i500 is None else round(i500 * 1e6, 2),
            "last_curve_max_voltage_V": round(last_pts[-1][0], 1),
            "last_curve_final_current_uA": round(last_pts[-1][1] * 1e6, 3),
        })

    # Legend and note go inside the axes, as in the lab format, but only where
    # they are clear of every curve; otherwise the legend moves below the panel
    # (under the stage caption — beside the panel it would squeeze the row and
    # push the titles into each other) and the note joins the caption.
    legend_spots = ["upper left", "upper right", "center left"]
    note_spots = [(0.96, 0.05, "right", "bottom"), (0.04, 0.05, "left", "bottom"),
                  (0.04, 0.60, "left", "center")]
    pending = [{"ax": ax, "note": note, "stage": stage, "leg": 0, "txt": 0, "text": None,
                "redo_leg": True, "redo_txt": True,
                # stage caption under the panel; drawn first so the checks see the final layout
                "cap": ax.text(0.5, -0.19, textwrap.fill(stage, 52), transform=ax.transAxes,
                               ha="center", va="top", fontsize=12)}
               for ax, note, stage in notes]
    # Moving one legend outside reflows every panel, so each round re-checks
    # all of them; a spot index only ever advances, so this terminates.
    for _ in range(2 * (len(legend_spots) + len(note_spots)) + 2):
        for p in pending:
            ax = p["ax"]
            if p["redo_leg"]:
                if p["leg"] < len(legend_spots):
                    ax.legend(loc=legend_spots[p["leg"]], fontsize=9)
                else:
                    below = -0.21 - 0.065 * (p["cap"].get_text().count("\n") + 1
                                             if p["cap"].get_text() else 0)
                    ax.legend(loc="upper center", bbox_to_anchor=(0.5, below), fontsize=9,
                              ncol=2, borderaxespad=0)
            if p["redo_txt"]:
                if p["text"] is not None:
                    p["text"].remove()
                    p["text"] = None
                if p["txt"] < len(note_spots):
                    x, y, ha, va = note_spots[p["txt"]]
                    p["text"] = ax.text(x, y, p["note"], transform=ax.transAxes, ha=ha, va=va,
                                        fontsize=9.5, linespacing=1.5, multialignment=ha)
                else:   # no clear corner: the note joins the caption under the panel
                    p["cap"].set_text(textwrap.fill(" · ".join(
                        x for x in (p["stage"], p["note"].replace("\n", "; ")) if x), 52))
            p["redo_leg"] = p["redo_txt"] = False
        fig.draw_without_rendering()
        renderer = canvas.get_renderer()
        for p in pending:
            if p["leg"] < len(legend_spots) and not _clear_of_curves(
                    p["ax"], p["ax"].get_legend(), renderer):
                p["leg"] += 1
                p["redo_leg"] = True
            if p["text"] is not None and not _clear_of_curves(p["ax"], p["text"], renderer):
                p["txt"] += 1
                p["redo_txt"] = True
        if not any(p["redo_leg"] or p["redo_txt"] for p in pending):
            break

    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"chart_{time.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(3)}.png")
    fig.savefig(path, facecolor="white")
    return path, sets
