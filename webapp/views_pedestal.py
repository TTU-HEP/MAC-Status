"""Pedestal (readout noise) views for the lab_view tool.

  pedestal_check    diagnosis table: one graded run per module, or a module's history
  pedestal_hexmaps  the stored hexmap images of one module
  pedestal_noise    per-channel noise / pedestal of one module's test session
  pedestal_summary  distribution of the per-module median noise

Noise is judged the way the official grading scheme does it (GRADING_SCHEME in
nl_query_agent.py, READOUT GRADE): on the module's latest 500 V run, falling
back to the latest 300 V run, then to the latest run at any bias >= 100 V.
Runs below 100 V list most cells as noisy on healthy modules, so their noisy
counts are never flagged.

module_pedestal_test holds ~27k rows of 234-element arrays: every query here
picks the test ids first and unnests the arrays of the picked rows only.
"""

import math
from datetime import date, time as dtime

import nl_query_agent as base
from skills import (view, Ctx, SkillError, selection, temperature, choice, period_text,
                    temp_num, temp_class_sql, temp_cond, LATEST_GRADED, emit_table, draw, emit_chart,
                    reply, median, one_module, MAX_ROWS, MAX_FLAGS)

# ----------------------------------------
# Grading-scheme numbers (READOUT GRADE)
# ----------------------------------------
JUDGED_BIAS_V = 100          # noisy cells are only judged on runs at or above this
DEAD_F_COUNT = 33            # F: > 33 dead cells ...
DEAD_F_PCT = 8.0             # ... or fraction of dead cells >= 8 %
BAD_C_PCT = 8.0              # C: fraction of bad cells >= 8 %
BAD_B_PCT = 2.0              # B: 2 % <= fraction < 8 %
# Noisy threshold (ADC) by (resolution, sensor thickness in um); + 1 for partials
NOISY_ADC = {("HD", 120): 3.0, ("HD", 200): 2.5, ("LD", 200): 5.0, ("LD", 300): 4.0}

HISTORY_CAP = 120            # rows in pedestal_check history mode
HEXMAP_CAP = 6               # image rows in pedestal_hexmaps
HIST_BINS = 30

PCT_NOTE = ("bad_pct divides by the run's normal readout channels (channeltype 0); the "
            "official grade divides by the module's cell count, so the fractions are "
            "approximate")
RULE_TEXT = "latest 500 V run, else latest 300 V, else latest run at >= 100 V"

# 500 V first, then 300 V, then any other bias (the WHERE keeps it >= 100 V)
_RANK = "(CASE WHEN t.bias_vol = 500 THEN 0 WHEN t.bias_vol = 300 THEN 1 ELSE 2 END)"

# Per-run numbers from the arrays of ONE test row `t` (normal channels only)
_STATS = """
LEFT JOIN LATERAL (
    SELECT count(*) FILTER (WHERE u.ct = 0) AS channels,
           percentile_cont(0.5) WITHIN GROUP (ORDER BY u.sd)
               FILTER (WHERE u.ct = 0) AS median_noise
    FROM unnest(t.channeltype, t.adc_stdd) AS u(ct, sd)) s ON true"""


def _picked_graded(temp):
    """CTE body: one graded run per module. $1 name patterns or NULL, $2/$3
    period or NULL, $4 a forced bias or NULL (then the 500/300/>=100 V rule)."""
    return f"""
    SELECT DISTINCT ON (t.module_name) t.mod_pedtest_no
    FROM module_pedestal_test t
    WHERE ($1::text[] IS NULL OR t.module_name ILIKE ANY($1::text[]))
      AND ($2::date IS NULL OR t.date_test BETWEEN $2::date AND $3::date)
      AND (CASE WHEN $4::real IS NULL THEN t.bias_vol >= {JUDGED_BIAS_V}
                ELSE t.bias_vol = $4::real END){temp_cond("t", temp)}
    ORDER BY t.module_name, {_RANK}, t.date_test DESC, t.time_test DESC,
             t.mod_pedtest_no DESC"""


def _picked_history(temp):
    """CTE body: every run of the named modules, newest first, capped."""
    return f"""
    SELECT t.mod_pedtest_no
    FROM module_pedestal_test t
    WHERE t.module_name ILIKE ANY($1::text[])
      AND ($2::date IS NULL OR t.date_test BETWEEN $2::date AND $3::date)
      AND ($4::real IS NULL OR t.bias_vol = $4::real){temp_cond("t", temp)}
    ORDER BY t.date_test DESC, t.time_test DESC, t.mod_pedtest_no DESC
    LIMIT {HISTORY_CAP + 1}"""


def _check_sql(picked):
    # grades hang on module_info.module_no: module_pedestal_test.module_no is
    # NULL or stale on some rows
    return f"""
WITH picked AS ({picked})
SELECT t.module_name, t.date_test, t.time_test, t.bias_vol, t.status_desc, t.comment,
       t.temp_c, t.rel_hum, t.count_bad_cells,
       cardinality(t.list_dead_cells) AS dead,
       cardinality(t.list_noisy_cells) AS noisy,
       cardinality(t.list_disconnected_cells) AS disconnected,
       s.channels, s.median_noise, g.readout_grade
FROM picked p
JOIN module_pedestal_test t USING (mod_pedtest_no){_STATS}
LEFT JOIN module_info i ON i.module_name = t.module_name
LEFT JOIN ({LATEST_GRADED}) g ON g.module_no = i.module_no
ORDER BY t.date_test DESC, t.time_test DESC, t.mod_pedtest_no DESC"""


# ----------------------------------------
# Small helpers
# ----------------------------------------
def _bias(spec):
    """The bias parameter as a float, or None when absent."""
    v = spec.get("bias")
    if v is None or v == "":
        return None
    try:
        b = float(v)
    except (TypeError, ValueError):
        raise SkillError("bias must be a number of volts, e.g. 500.")
    if b != b or abs(b) > 2000:
        raise SkillError("bias must be a number of volts, e.g. 500.")
    return b


def _v(bias):
    """A bias voltage for display: 500, 2.5, or None."""
    if bias is None:
        return None
    b = float(bias)
    return int(b) if b == int(b) else round(b, 1)


def _hms(t):
    """Runs of one session are seconds apart, so show the seconds."""
    return t.strftime("%H:%M:%S") if isinstance(t, dtime) else None


def _pct(part, whole):
    if part is None or not whole:
        return None
    return 100.0 * float(part) / float(whole)


def _round(v, n=3):
    return None if v is None else round(float(v), n)


def _run_flags(r, graded):
    """(flags, severity) for one run. Severity: 3 grade-F criterion, 2 grade-C
    range or stored C/F, 1 grade-B range, 0 none. `graded` = the row is the
    module's graded run picked by the 500/300/>=100 V rule (not a history row
    and not a forced bias)."""
    flags, sev = [], 0
    judged = r["bias_vol"] is not None and r["bias_vol"] >= JUDGED_BIAS_V
    dead = r["dead"] or 0
    dead_pct = _pct(dead, r["channels"])
    if dead > DEAD_F_COUNT:
        flags.append(f"{dead} dead cells (> {DEAD_F_COUNT} dead cells: grade-F criterion)")
        sev = 3
    elif dead_pct is not None and dead_pct >= DEAD_F_PCT:
        flags.append(f"dead-cell fraction ≈ {dead_pct:.1f} % (>= 8 %: grade-F criterion)")
        sev = 3
    if judged:
        bad_pct = _pct(r["count_bad_cells"], r["channels"])
        if sev == 3:
            pass                     # an F criterion already says it
        elif bad_pct is not None and bad_pct >= BAD_C_PCT:
            flags.append(f"bad-cell fraction ≈ {bad_pct:.1f} % (>= 8 %: grade C range)")
            sev = max(sev, 2)
        elif bad_pct is not None and bad_pct >= BAD_B_PCT:
            flags.append(f"bad-cell fraction ≈ {bad_pct:.1f} % (2–8 %: grade B range)")
            sev = max(sev, 1)
    else:
        flags.append("low-bias run: noise not judged")
    if graded:
        grade = (r["readout_grade"] or "").strip().upper()
        if grade and grade not in ("A", "B"):
            flags.append(f"stored readout grade {grade}")
            sev = max(sev, 2)
        if judged and r["bias_vol"] != 500:
            flags.append(f"run at {_v(r['bias_vol'])} V, not 500 V (fallback)")
    return flags, sev


def _selection_numbers(patterns, start, end, temp):
    out = {"period": period_text(start, end)}
    if patterns:
        out["name_patterns"] = patterns
    if temp != "all":
        out["temperature"] = temp
    return out


# ----------------------------------------
# 1. pedestal_check
# ----------------------------------------
CHECK_COLUMNS = ["module", "date", "time", "bias_V", "stage", "comment", "temp_C", "RH_pct",
                 "bad_cells", "dead", "noisy", "disconnected", "channels", "bad_pct",
                 "median_noise_ADC", "QC_readout_grade", "flags"]


@view("pedestal_check",
      "Pedestal/readout-noise DIAGNOSIS table (good or bad?): per module the graded run "
      "(latest 500 V, else 300 V, else >= 100 V) with bad/dead/noisy/disconnected cell "
      "counts, bad-cell fraction, median noise, stored QC readout grade and ready-made "
      "flags. Params: modules and/or start+end; temperature; history=true (needs modules) "
      "for every run at every bias, newest first; bias to force one bias voltage.")
async def pedestal_check(spec: dict, ctx: Ctx) -> tuple[str, bool]:
    patterns, start, end = selection(spec)
    temp = temperature(spec)
    bias = _bias(spec)
    history = spec.get("history") is True or str(spec.get("history")).strip().lower() in ("true", "1", "yes")
    if history and not patterns:
        raise SkillError("history=true needs modules (names or serials).")
    graded = not history and bias is None
    sql = _check_sql(_picked_history(temp) if history else _picked_graded(temp))
    rows = await ctx.fetch(sql, patterns, start, end, bias)
    if not rows:
        what = (f"pedestal runs at {_v(bias)} V" if bias is not None
                else "pedestal runs" if history else "pedestal runs at >= 100 V")
        cold = (" Cold means below -30 C; nearly all pedestal runs are stored at about 20 C."
                if temp == "cold" else "")
        names = f"name patterns {', '.join(patterns)}; " if patterns else ""
        return (f"No {what} match that selection ({names}{period_text(start, end)}"
                f"{', temperature ' + temp if temp != 'all' else ''}).{cold}"), True
    capped = history and len(rows) > HISTORY_CAP
    rows = rows[:HISTORY_CAP] if history else list(rows)

    table, per_module = [], {}
    for r in rows:
        flags, sev = _run_flags(r, graded)
        judged = r["bias_vol"] >= JUDGED_BIAS_V
        bad_pct = _pct(r["count_bad_cells"], r["channels"]) if judged else None
        table.append({
            "module": r["module_name"], "date": r["date_test"], "time": _hms(r["time_test"]),
            "bias_V": _v(r["bias_vol"]), "stage": r["status_desc"], "comment": r["comment"],
            "temp_C": r["temp_c"], "RH_pct": r["rel_hum"],
            "bad_cells": r["count_bad_cells"], "dead": r["dead"], "noisy": r["noisy"],
            "disconnected": r["disconnected"], "channels": r["channels"],
            "bad_pct": None if bad_pct is None else f"{bad_pct:.1f}",
            "median_noise_ADC": _round(r["median_noise"]),
            "QC_readout_grade": r["readout_grade"], "flags": "; ".join(flags),
            "_sev": sev,
        })
        m = per_module.setdefault(r["module_name"], {"dead": False, "noisy": False,
                                                    "sev": 0, "flags": [], "fallback": False})
        m["dead"] |= bool(r["dead"])
        m["noisy"] |= judged and bool(r["noisy"])
        m["fallback"] |= graded and judged and r["bias_vol"] != 500
        if sev > m["sev"] or (sev and not m["flags"]):
            # the model gets each module's worst run, quality flags only
            where = "" if graded else f" [{r['date_test']} {_v(r['bias_vol'])} V]"
            m["flags"] = [f for f in flags if "fallback" not in f and "low-bias" not in f]
            m["where"] = where
        m["sev"] = max(m["sev"], sev)

    if not history:
        # findings first, so a long list keeps them inside the displayed rows
        table.sort(key=lambda t: (-t["_sev"], t["module"]))
    await emit_table(ctx, CHECK_COLUMNS, table, sql=sql)

    flagged = sorted((n for n, m in per_module.items() if m["sev"]),
                     key=lambda n: (-per_module[n]["sev"], n))
    listed = [f"{n}{per_module[n].get('where', '')}: " + "; ".join(per_module[n]["flags"])
              for n in flagged[:MAX_FLAGS]]
    judged_rows = [r for r in rows if r["bias_vol"] >= JUDGED_BIAS_V]
    numbers = {
        "selection": _selection_numbers(patterns, start, end, temp),
        "mode": ((f"every run at {_v(bias)} V, newest first" if bias is not None
                  else "every run, all biases, newest first") if history else
                 f"latest run at {_v(bias)} V per module" if bias is not None else
                 f"one graded run per module ({RULE_TEXT})"),
        "runs": len(rows),
        "modules": len(per_module),
        "modules_with_dead_cells": sum(m["dead"] for m in per_module.values()),
        "modules_with_noisy_cells_at_100V_or_more": sum(m["noisy"]
                                                        for m in per_module.values()),
        "modules_flagged": len(flagged),
        "modules_without_flags": len(per_module) - len(flagged),
        "median_of_median_noise_ADC": _round(median(
            r["median_noise"] for r in (judged_rows or rows))),
        "flags": listed,
    }
    if len(flagged) > MAX_FLAGS:
        numbers["flagged_modules_not_listed"] = len(flagged) - MAX_FLAGS
    ungraded = sorted({r["module_name"] for r in rows
                       if not (r["readout_grade"] or "").strip()})
    if ungraded:
        numbers["modules_with_no_stored_QC_readout_grade"] = len(ungraded)
        if len(ungraded) <= 8:
            numbers["no_stored_QC_readout_grade"] = ungraded
        numbers["stored_grade_note"] = ("a '—' in QC_readout_grade means no readout grade "
                                        "is stored yet for that module — say so; do not "
                                        "call it a stored grade")
    if graded:
        fallback = sorted(n for n, m in per_module.items() if m["fallback"])
        numbers["modules_judged_on_a_fallback_bias_not_500V"] = len(fallback)
        if 0 < len(fallback) <= 8:
            numbers["fallback_modules"] = fallback
    notes = [PCT_NOTE]
    if any(r["bias_vol"] < JUDGED_BIAS_V for r in rows):
        notes.append("runs below 100 V: their noisy-cell counts are not judged (most cells "
                     "read as noisy at low bias on healthy modules)")
    if capped:
        notes.append(f"only the newest {HISTORY_CAP} runs are shown; narrow it with "
                     "start/end or bias")
    if len(table) > MAX_ROWS:
        notes.append(f"the table shows the first {MAX_ROWS} of {len(table)} modules, "
                     "flagged ones first")
    numbers["notes"] = notes
    n_mod = len(per_module)
    head = (f"Pedestal run history displayed to the user ({len(rows)} runs of {n_mod} "
            f"module{'s' if n_mod != 1 else ''})." if history else
            f"Pedestal check table displayed to the user ({n_mod} "
            f"module{'s' if n_mod != 1 else ''}, one run each: "
            f"{'latest ' + str(_v(bias)) + ' V run' if bias is not None else RULE_TEXT}).")
    return reply(head, numbers), True


# ----------------------------------------
# 2. pedestal_hexmaps
# ----------------------------------------
# Only ~1 in 6 module plot rows carries a test date/time (tests from 2026-11 on);
# those all join to their test row. The rest have NULL date_test/time_test.
SQL_HEX_PLOTS = """
SELECT mod_plottest_no, status_desc, comment_plot_test, trim_bias_voltage,
       date_test, time_test
FROM module_pedestal_plots
WHERE module_name = $1
ORDER BY mod_plottest_no"""

SQL_HEX_TESTS = """
SELECT mod_pedtest_no, status_desc, comment, trim_bias_voltage, bias_vol,
       date_test, time_test, count_bad_cells,
       cardinality(list_dead_cells) AS dead, cardinality(list_noisy_cells) AS noisy,
       cardinality(list_disconnected_cells) AS disconnected
FROM module_pedestal_test
WHERE module_name = $1
ORDER BY mod_pedtest_no"""

SQL_HEX_IMAGES = """
SELECT p.mod_plottest_no, p.module_name, p.date_test, p.time_test, t.bias_vol,
       p.status_desc, p.adc_mean_hexmap, p.adc_std_hexmap
FROM module_pedestal_plots p
LEFT JOIN module_pedestal_test t
       ON t.module_name = p.module_name AND t.date_test = p.date_test
      AND t.time_test = p.time_test
WHERE p.mod_plottest_no = ANY($1::int[])"""

HEX_COLUMNS = ["module", "date", "time", "bias_V", "stage", "adc_mean_hexmap",
               "adc_std_hexmap"]


def _blocks(rows, comment_col):
    """Consecutive rows with the same (stage, comment), as lists of indexes."""
    out = []
    for i, r in enumerate(rows):
        key = (r["status_desc"], r[comment_col])
        if out and out[-1][0] == key:
            out[-1][1].append(i)
        else:
            out.append((key, [i]))
    return out


def _order_links(plots, tests):
    """{plot index: test row} by storage order, for plot rows that carry no test
    date/time. Both lists are cut into blocks of consecutive rows with the same
    stage and comment (one or more test sessions); walking back from the newest
    block, a plot block is paired with the test block while stage, comment, the
    number of rows and every row's trim bias agree, and the walk stops at the
    first block that differs. On the plot rows that do carry a date/time this
    pairing gives the same test row as the date/time match."""
    links = {}
    for (pkey, pidx), (tkey, tidx) in zip(reversed(_blocks(plots, "comment_plot_test")),
                                          reversed(_blocks(tests, "comment"))):
        if pkey != tkey or len(pidx) != len(tidx) or any(
                plots[i]["trim_bias_voltage"] != tests[j]["trim_bias_voltage"]
                for i, j in zip(pidx, tidx)):
            break
        links.update((i, tests[j]) for i, j in zip(pidx, tidx))
    return links


def _link_plots(plots, tests):
    """Attach each stored plot row to its test row (for bias, date and counts):
    on test date/time when the plot row has them, else by storage order
    (_order_links). Anything else stays unlinked (bias unknown)."""
    by_key = {(t["date_test"], t["time_test"]): t for t in tests}
    by_order = (_order_links(plots, tests)
                if any(p["date_test"] is None for p in plots) else {})
    runs = []
    for i, p in enumerate(plots):
        test, how = None, None
        if p["date_test"] is not None:
            test = by_key.get((p["date_test"], p["time_test"]))
            how = "date and time" if test else None
        elif i in by_order:
            test, how = by_order[i], "storage order"
        runs.append({
            "no": p["mod_plottest_no"], "stage": p["status_desc"],
            "comment": p["comment_plot_test"],
            "date": test["date_test"] if test else p["date_test"],
            "time": test["time_test"] if test else p["time_test"],
            "bias": test["bias_vol"] if test else None, "test": test, "how": how,
        })
    # storage order is run order; undated, unlinked rows are the oldest ones
    runs.sort(key=lambda r: (r["date"] or date.min, r["time"] or dtime.min, r["no"]))
    return runs


def _session_key(r):
    return (r["date"], r["stage"], r["comment"])


@view("pedestal_hexmaps",
      "Stored pedestal hexmap IMAGES (mean ADC and noise maps) of ONE module. Params: "
      "modules (one module); bias (default 500 V; falls back to the latest stored plot); "
      "start/end to pick a test date; history=true for every bias of the latest test "
      "session (up to 6 rows).")
async def pedestal_hexmaps(spec: dict, ctx: Ctx) -> tuple[str, bool]:
    patterns, start, end = selection(spec, need=False)
    name = await one_module(ctx, "module_pedestal_plots", patterns)
    want = _bias(spec)
    history = spec.get("history") is True or str(spec.get("history")).strip().lower() in ("true", "1", "yes")
    runs = _link_plots(await ctx.fetch(SQL_HEX_PLOTS, name),
                       await ctx.fetch(SQL_HEX_TESTS, name))
    stored = len(runs)
    unlinked = sum(1 for r in runs if r["bias"] is None)
    notes = []
    if start is not None:
        in_period = [r for r in runs if r["date"] and start <= r["date"] <= end]
        if not in_period:
            dates = sorted({str(r["date"]) for r in runs if r["date"]})[-8:]
            known = ("Test dates with stored plots: " + ", ".join(dates) + "."
                     if dates else "Its stored plots carry no test date, so they cannot "
                                   "be picked by date; call again without start/end.")
            return (f"No stored hexmaps of {name} are dated {period_text(start, end)}. "
                    + known), True
        runs = in_period

    if history:
        session = [r for r in runs if _session_key(r) == _session_key(runs[-1])]
        latest = {}
        for r in session:                      # oldest first: the last run per bias wins
            latest[r["bias"] if r["bias"] is not None else ("no", r["no"])] = r
        shown = sorted(latest.values(), key=lambda r: (r["date"] or date.min,
                                                       r["time"] or dtime.min, r["no"]))
        if len(shown) > HEXMAP_CAP:
            notes.append(f"the session has {len(shown)} stored plots; the latest "
                         f"{HEXMAP_CAP} are shown")
            shown = shown[-HEXMAP_CAP:]
        if all(r["bias"] is not None for r in shown):
            shown.sort(key=lambda r: r["bias"])
    else:
        target = 500.0 if want is None else want
        at_bias = [r for r in runs if r["bias"] == target]
        if at_bias:
            shown = [at_bias[-1]]
        else:
            shown = [runs[-1]]
            got = shown[0]["bias"]
            notes.append(f"no stored plot is linked to a {_v(target)} V run; showing the "
                         "latest stored plot instead"
                         + (f" ({_v(got)} V)" if got is not None else " (bias unknown)"))

    images = {r["mod_plottest_no"]: r for r in
              await ctx.fetch(SQL_HEX_IMAGES, [r["no"] for r in shown])}
    # the normal table path: bytea PNGs are saved and replaced by placeholders
    display = base.materialize(
        ["module_name", "adc_mean_hexmap", "adc_std_hexmap"],
        [dict(images[r["no"]]) for r in shown])
    table = []
    for r, d in zip(shown, display):
        table.append({
            "module": name, "date": r["date"], "time": _hms(r["time"]),
            "bias_V": _v(r["bias"]), "stage": r["stage"],
            "adc_mean_hexmap": ctx.webify(d["adc_mean_hexmap"]),
            "adc_std_hexmap": ctx.webify(d["adc_std_hexmap"]),
        })
    await emit_table(ctx, HEX_COLUMNS, table, sql=SQL_HEX_IMAGES)

    shown_runs = []
    for r in shown:
        item = {"date": r["date"], "time": _hms(r["time"]), "bias_V": _v(r["bias"]),
                "stage": r["stage"], "comment": r["comment"]}
        t = r["test"]
        if t is not None:
            item.update(bad_cells=t["count_bad_cells"], dead=t["dead"], noisy=t["noisy"],
                        disconnected=t["disconnected"])
            if t["bias_vol"] < JUDGED_BIAS_V:
                item["note"] = "low-bias run: noise not judged"
        shown_runs.append(item)
    if any(r["how"] == "storage order" for r in shown):
        notes.append("these plot rows carry no test date/time: bias, date and cell counts "
                     "come from the module's test rows matched by storage order")
    if any(r["bias"] is None for r in shown):
        notes.append("plot rows shown with bias '—' carry no test date/time and could not "
                     "be linked to a row in module_pedestal_test")
    numbers = {"module": name, "images_shown": len(shown) * 2, "runs_shown": shown_runs,
               "stored_plot_rows_for_module": stored,
               "stored_plot_rows_not_linked_to_a_test": unlinked,
               "columns": "adc_mean_hexmap = mean ADC (pedestal) per cell, "
                          "adc_std_hexmap = noise per cell",
               "flags": notes}
    head = (f"Hexmap images of {name} displayed to the user ({len(shown)} "
            f"run{'s' if len(shown) != 1 else ''}, mean-ADC and noise map each).")
    return reply(head, numbers), True


# ----------------------------------------
# 3. pedestal_noise
# ----------------------------------------
# quantity -> (column of SQL_NOISE, words for the title, y label)
QUANTITIES = {
    "noise": ("noise", "pedestal noise", "noise (ADC counts)"),
    "pedestal": ("pedestal", "pedestal (mean ADC)", "pedestal (ADC counts)"),
}

# $1 module name, $2/$3 period or NULL, $4 bias or NULL. The session is the
# latest run's (date, stage, comment); one run per bias, the latest.
SQL_NOISE = """
WITH last AS (
    SELECT date_test, status_desc, comment
    FROM module_pedestal_test
    WHERE module_name = $1
      AND ($2::date IS NULL OR date_test BETWEEN $2::date AND $3::date)
      AND ($4::real IS NULL OR bias_vol = $4::real)
    ORDER BY date_test DESC, time_test DESC, mod_pedtest_no DESC
    LIMIT 1),
runs AS (
    SELECT DISTINCT ON (t.bias_vol) t.mod_pedtest_no
    FROM module_pedestal_test t
    JOIN last l ON t.date_test = l.date_test
               AND t.status_desc IS NOT DISTINCT FROM l.status_desc
               AND t.comment IS NOT DISTINCT FROM l.comment
    WHERE t.module_name = $1
      AND ($4::real IS NULL OR t.bias_vol = $4::real)
    ORDER BY t.bias_vol, t.time_test DESC, t.mod_pedtest_no DESC)
SELECT t.bias_vol, t.date_test, t.time_test, t.status_desc, t.comment, t.temp_c,
       u.idx, u.chip, u.channel, u.sd AS noise, u.mean AS pedestal
FROM runs r
JOIN module_pedestal_test t USING (mod_pedtest_no)
CROSS JOIN LATERAL unnest(t.channeltype, t.adc_stdd, t.adc_mean, t.chip, t.channel)
     WITH ORDINALITY AS u(ct, sd, mean, chip, channel, idx)
WHERE u.ct = 0
ORDER BY t.bias_vol, u.idx"""

SQL_MODULE_TYPE = """
SELECT resolution, sen_thickness, geometry FROM module_info WHERE module_name = $1"""


def _noisy_threshold(info):
    """(threshold in ADC or None, how it was chosen) from the grading scheme."""
    if info is None:
        return None, "no row in module_info, so the module type is unknown"
    res = (info["resolution"] or "").strip().upper()
    try:
        thick = int(round(float(info["sen_thickness"])))
    except (TypeError, ValueError):
        thick = None
    geom = (info["geometry"] or "").strip()
    base_thr = NOISY_ADC.get((res, thick))
    if base_thr is None:
        return None, (f"no noisy threshold in the grading scheme for {res or '?'} "
                      f"{thick if thick is not None else '?'} um")
    partial = geom.lower() != "full"
    thr = base_thr + (1.0 if partial else 0.0)
    return thr, (f"{res} {thick} um {geom or '?'}: {base_thr:g} ADC"
                 + (" + 1 for a partial" if partial else ""))


@view("pedestal_noise",
      "Per-channel pedestal NOISE PLOT of ONE module: noise (or pedestal) versus channel "
      "for the latest test session, one series per bias voltage, with a per-bias table "
      "(median, max, zero-noise channels, channels above the noisy threshold). Params: "
      "modules (one module); quantity = noise (default) | pedestal; bias for one bias "
      "only; start/end to pick the session by date.")
async def pedestal_noise(spec: dict, ctx: Ctx) -> tuple[str, bool]:
    patterns, start, end = selection(spec, need=False)
    quantity = choice(spec, "quantity", tuple(QUANTITIES), "noise")
    want = _bias(spec)
    name = await one_module(ctx, "module_pedestal_test", patterns)
    rows = await ctx.fetch(SQL_NOISE, name, start, end, want)
    if not rows:
        return (f"No pedestal run of {name} matches that selection "
                f"({period_text(start, end)}"
                f"{', bias ' + str(_v(want)) + ' V' if want is not None else ''})."), True
    thr, thr_basis = _noisy_threshold(
        next(iter(await ctx.fetch(SQL_MODULE_TYPE, name)), None))
    ycol, words, ylabel = QUANTITIES[quantity]
    first = rows[0]
    day, stage, comment = first["date_test"], first["status_desc"], first["comment"]

    by_bias = {}
    for r in rows:
        by_bias.setdefault(r["bias_vol"], []).append(r)
    biases = sorted(by_bias)
    # right-aligned labels sort like the numbers ("  1 V" < " 10 V" < "500 V")
    width = max(len(str(_v(b))) for b in biases)
    label = {b: f"{str(_v(b)).rjust(width)} V" for b in biases}

    points = [{"channel_index": r["idx"], ycol: r[ycol], "bias": label[r["bias_vol"]]}
              for r in rows]
    title = f"{name} {words} per channel — {day}"
    path, _ = await draw(ctx, ["channel_index", ycol, "bias"], points, {
        "kind": "scatter", "x": "channel_index", "y": ycol, "series": "bias",
        "title": title, "xlabel": "channel index (normal readout channels)",
        "ylabel": ylabel, "ymin": 0 if quantity == "noise" else None})

    med_col, max_col = f"median_{ycol}_ADC", f"max_{ycol}_ADC"
    columns = ["bias_V", "time", "channels", med_col, max_col, "zero_noise_channels",
               "channels_above_noisy_threshold"]
    table, zero_sets = [], []
    for b in biases:
        chans = by_bias[b]
        vals = [c[ycol] for c in chans if c[ycol] is not None]
        zero = {c["idx"] for c in chans if c["noise"] == 0}
        zero_sets.append(zero)
        above = None
        if thr is not None and b >= JUDGED_BIAS_V:
            above = sum(1 for c in chans if c["noise"] is not None and c["noise"] > thr)
        table.append({
            "bias_V": _v(b), "time": _hms(chans[0]["time_test"]), "channels": len(chans),
            med_col: _round(median(vals)), max_col: _round(max(vals)) if vals else None,
            "zero_noise_channels": len(zero),
            "channels_above_noisy_threshold": above,
        })
    caption = (f"{stage or 'stage not recorded'}, {comment or 'no comment'}; "
               f"{len(biases)} bias voltage{'s' if len(biases) != 1 else ''}; "
               "calibration and common-mode channels left out.")
    await emit_chart(ctx, path, title, caption, columns, table, sql=SQL_NOISE)

    flags = []
    always_zero = sorted(set.intersection(*zero_sets)) if zero_sets else []
    if always_zero:
        where = {c["idx"]: f"chip {c['chip']} ch {c['channel']}" for c in by_bias[biases[0]]}
        some = ", ".join(where[i] for i in always_zero[:10])
        flags.append(f"{len(always_zero)} channel{'s' if len(always_zero) != 1 else ''} "
                     f"with zero noise in {'all ' + str(len(biases)) + ' runs' if len(biases) > 1 else 'this run'}"
                     f": {some}{', …' if len(always_zero) > 10 else ''}")
    for t in table:
        n = t["channels_above_noisy_threshold"]
        if n:
            flags.append(f"{n} channel{'s' if n != 1 else ''} above the {thr:g} ADC noisy "
                         f"threshold at {t['bias_V']} V")
    notes = ["hot-cell and masked-cell adjustments of the grading scheme are not applied "
             "to the noisy threshold",
             "channels above the threshold are only counted for runs at >= 100 V"]
    numbers = {
        "module": name, "date": day, "stage": stage, "comment": comment,
        "temp_C": first["temp_c"], "quantity": quantity, "per_bias": table,
        "noisy_threshold_ADC": thr, "noisy_threshold_basis": thr_basis,
        "flags": flags, "notes": notes,
    }
    head = (f"Chart of {quantity} per channel for {name} ({day}, "
            f"{len(biases)} bias voltage{'s' if len(biases) != 1 else ''}) displayed to "
            "the user, with a per-bias table under it.")
    return reply(head, numbers), True


# ----------------------------------------
# 4. pedestal_summary
# ----------------------------------------
GROUPINGS = {
    "none": "'all'",
    "temperature": (f"(CASE WHEN {temp_num('t')} IS NULL THEN 'not recorded' "
                    f"ELSE {temp_class_sql('t')} END)"),
    "stage": "coalesce(t.status_desc, '(no stage)')",
    "month": "to_char(t.date_test, 'YYYY-MM')",
}


def _summary_sql(temp, group_by):
    return f"""
WITH picked AS ({_picked_graded(temp)})
SELECT t.module_name, t.bias_vol, t.count_bad_cells,
       cardinality(t.list_dead_cells) AS dead, s.median_noise,
       {GROUPINGS[group_by]} AS grp
FROM picked p
JOIN module_pedestal_test t USING (mod_pedtest_no){_STATS}
ORDER BY t.module_name"""


def _n(count):
    return f"{count} module has" if count == 1 else f"{count} modules have"


def _group_row(label, rows):
    return {
        "group": label, "modules": len(rows),
        "median_noise_ADC": _round(median(r["median_noise"] for r in rows)),
        "modules_with_bad_cells": sum(1 for r in rows if r["count_bad_cells"]),
        "modules_with_dead_cells": sum(1 for r in rows if r["dead"]),
        "modules_over_33_dead": sum(1 for r in rows if (r["dead"] or 0) > DEAD_F_COUNT),
        "total_bad_cells": sum(r["count_bad_cells"] or 0 for r in rows),
    }


SUMMARY_COLUMNS = ["group", "modules", "median_noise_ADC", "modules_with_bad_cells",
                   "modules_with_dead_cells", "modules_over_33_dead", "total_bad_cells"]


@view("pedestal_summary",
      "Pedestal noise SUMMARY PLOT across modules: histogram of the per-module median "
      "noise (one graded run per module: latest 500 V, else 300 V, else >= 100 V), or one "
      "box per group when group_by is set, with a table of modules, median noise and "
      "bad/dead-cell counts per group. Params: modules and/or start+end (neither = all "
      "time); temperature; group_by = none (default) | temperature | stage | month.")
async def pedestal_summary(spec: dict, ctx: Ctx) -> tuple[str, bool]:
    patterns, start, end = selection(spec, need=False)
    temp = temperature(spec)
    group_by = choice(spec, "group_by", tuple(GROUPINGS), "none")
    sql = _summary_sql(temp, group_by)
    rows = await ctx.fetch(sql, patterns, start, end, None)
    if not rows:
        return (f"No pedestal runs at >= 100 V match that selection "
                f"({period_text(start, end)}"
                f"{', temperature ' + temp if temp != 'all' else ''})."), True

    groups = {}
    for r in rows:
        groups.setdefault(r["grp"], []).append(r)
    labels = sorted(groups)
    table = [_group_row(g, groups[g]) for g in labels]
    total = _group_row("all", rows)
    if len(labels) > 1:
        table.append(total)

    # A few modules sit far above the rest; the axis stops at 3x the overall
    # median and those modules are drawn at the cap, so the bulk stays readable.
    overall = total["median_noise_ADC"] or 0.0
    cap = float(max(1, math.ceil(3 * overall)))
    over = [r for r in rows if r["median_noise"] is not None and r["median_noise"] > cap]
    period = period_text(start, end)
    title = f"Pedestal noise per module — {period}"
    if temp != "all":
        title += f", {temp}"
    if len(labels) > 1:
        title += f", by {group_by}"
    if over:
        title += f" (above {cap:g} ADC drawn at {cap:g})"
    axis = "median noise per module (ADC)"
    if len(labels) > 1:
        # One box per group: overlaid histograms hide the small groups behind
        # the big one, and the renderer bins every series on its own edges.
        tick = {g: f"{g} ({len(groups[g])})" for g in labels}
        points = [{"median_noise": min(float(r["median_noise"]), cap),
                   "group": tick[r["grp"]]}
                  for r in rows if r["median_noise"] is not None]
        chart = {"kind": "box", "x": "group", "y": "median_noise", "title": title,
                 "xlabel": f"{group_by} (modules)", "ylabel": axis, "ymin": 0}
    else:
        points = [{"median_noise": min(float(r["median_noise"]), cap)}
                  for r in rows if r["median_noise"] is not None]
        chart = {"kind": "hist", "y": "median_noise", "bins": HIST_BINS, "title": title,
                 "xlabel": axis, "ylabel": "modules"}
        if over:
            chart["xmax"] = cap
    path, _ = await draw(ctx, list(points[0]) if points else ["median_noise"], points,
                         chart)
    n_fallback = sum(1 for r in rows if r["bias_vol"] != 500)
    caption = (f"{len(rows)} modules, one graded run each ({RULE_TEXT}); "
               f"{n_fallback} judged on a fallback bias.")
    await emit_chart(ctx, path, chart["title"], caption, SUMMARY_COLUMNS, table, sql=sql)

    worst = sorted((r for r in rows if r["count_bad_cells"]),
                   key=lambda r: (-r["count_bad_cells"], r["module_name"]))
    flags = []
    if total["modules_over_33_dead"]:
        flags.append(f"{_n(total['modules_over_33_dead'])} more than 33 dead cells "
                     "(grade-F criterion)")
    if over:
        names = sorted(over, key=lambda r: -r["median_noise"])
        flags.append(f"{_n(len(over))} a median noise above {cap:g} ADC "
                     f"(overall median {overall:.3g}), highest: "
                     + ", ".join(f"{r['module_name']} {r['median_noise']:.3g}"
                                 for r in names[:5]))
    zero = [r["module_name"] for r in rows if r["median_noise"] == 0]
    if zero:
        flags.append(f"{_n(len(zero))} a median noise of exactly 0 ADC: "
                     + ", ".join(zero[:5]) + (", …" if len(zero) > 5 else ""))
    numbers = {
        "selection": _selection_numbers(patterns, start, end, temp),
        "graded_run_rule": RULE_TEXT,
        "group_by": group_by,
        "chart": "box per group" if chart["kind"] == "box" else "histogram",
        "modules": total["modules"],
        "median_noise_ADC": total["median_noise_ADC"],
        "modules_with_bad_cells": total["modules_with_bad_cells"],
        "modules_with_dead_cells": total["modules_with_dead_cells"],
        "modules_over_33_dead": total["modules_over_33_dead"],
        "total_bad_cells": total["total_bad_cells"],
        "modules_judged_on_a_fallback_bias_not_500V": n_fallback,
        "most_bad_cells": [f"{r['module_name']}: {r['count_bad_cells']}"
                           for r in worst[:MAX_FLAGS]],
        "flags": flags,
    }
    if len(labels) > 1 and len(labels) <= 12:
        numbers["groups"] = [{k: t[k] for k in ("group", "modules", "median_noise_ADC",
                                                "modules_with_bad_cells")}
                             for t in table[:-1]]
    elif len(labels) > 12:
        numbers["groups"] = f"{len(labels)} groups, see the table under the chart"
    head = (f"Chart of the per-module median pedestal noise displayed to the user "
            f"({total['modules']} modules, {period}"
            f"{', by ' + group_by if group_by != 'none' else ''}), with a table per group "
            "under it.")
    return reply(head, numbers), True
