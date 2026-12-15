"""lab_view views for electrical IV testing of silicon modules.

iv_check    diagnosis table: one row per test with the official IV grade and flags
iv_overlay  IV curves of several modules overlaid on the lab's standard axes
iv_summary  IV grade totals for a selection, as a stacked bar chart and table

All three read module_iv_test with the same fixed SELECT (bound parameters
only) and grade every curve with skills.iv_metrics (official IV scheme).
"""

from collections import Counter
from datetime import date, time

import plotting
from skills import (view, Ctx, SkillError, selection, temperature, choice, period_text,
                    temp_class_sql, temp_cond, LATEST_GRADED, iv_metrics,
                    emit_table, draw, emit_chart, reply, median, MAX_ROWS, MAX_FLAGS)

HISTORY_CAP = 300            # tests listed in history mode (newest kept)
OVERLAY_CAP = 40             # curves in one overlay (plotting.MAX_SERIES)
GRADES = ("A", "B", "C", "F")
NOT_GRADABLE = "not gradable"
GRADE_KEYS = GRADES + (NOT_GRADABLE,)
RANK = {g: i for i, g in enumerate(GRADES)}
# lab IV axes: every IV plot runs 0 to 850 V
IV_YMIN, IV_YMAX, IV_XMAX = 1e-8, 1e-3, plotting.IV_XMAX
STAGE_ORDER = ["Completely Bonded", "Bonds Reworked", "Frontside Encapsulated",
               "Completely Encapsulated", "Bolted"]
TEMP_ORDER = ["room", "cold", "other"]
TEMP_WORDS = {"room": "room temperature (> 10 °C)", "cold": "cold (< −30 °C)",
              "all": "all temperatures"}

_CLASS = temp_class_sql("t")
_COLUMNS = f"""t.module_name, t.date_test, t.time_test, t.status_desc, t.comment,
       t.temp_c, t.rel_hum, t.batch_name, t.meas_v, t.meas_i,
       (SELECT max(abs(v)) FROM unnest(t.program_v) v) AS program_v_max,
       mi.sen_thickness, g.iv_grade AS qc_iv_grade, {_CLASS} AS temp_class"""
_FROM = f"""FROM module_iv_test t
LEFT JOIN module_info mi ON mi.module_name = t.module_name
LEFT JOIN ({LATEST_GRADED}) g ON g.module_no = mi.module_no
WHERE t.meas_v IS NOT NULL AND t.meas_i IS NOT NULL
  AND ($1::text[] IS NULL OR t.module_name ILIKE ANY($1::text[]))
  AND ($2::date IS NULL OR t.date_test BETWEEN $2::date AND $3::date)"""
_NEWEST = "t.date_test DESC, t.time_test DESC, t.mod_ivtest_no DESC"


def _sql_latest(temp):
    """Latest test per module in the selection."""
    return (f"SELECT DISTINCT ON (t.module_name) {_COLUMNS}\n{_FROM}{temp_cond('t', temp)}\n"
            f"ORDER BY t.module_name, {_NEWEST}")


def _sql_history(temp):
    """Every test in the selection, newest first, one more than the cap."""
    return (f"SELECT {_COLUMNS}\n{_FROM}{temp_cond('t', temp)}\n"
            f"ORDER BY {_NEWEST}\nLIMIT {HISTORY_CAP + 1}")


def _sql_overlay(temp):
    """Latest test per module, the most recently tested modules first."""
    return (f"SELECT x.*, count(*) OVER () AS n_selected\nFROM (\n{_sql_latest(temp)}\n) x\n"
            f"ORDER BY x.date_test DESC, x.time_test DESC, x.module_name\nLIMIT {OVERLAY_CAP}")


def _sql_per_class(temp):
    """Latest test per module per temperature class."""
    return (f"SELECT DISTINCT ON (t.module_name, {_CLASS}) {_COLUMNS}\n{_FROM}"
            f"{temp_cond('t', temp)}\nORDER BY t.module_name, {_CLASS}, {_NEWEST}")


def _when(r):
    return (r["date_test"] or date.min, r["time_test"] or time.min)


def _truthy(v):
    return v is True or str(v).strip().lower() in ("true", "1", "yes")


def _graded(rows):
    """Dicts for fetched rows with iv_metrics numbers and flag texts added.
    scan_flags: incomplete scan / compliance stop; flags: those plus grade C or F."""
    out = []
    for r in rows:
        d = dict(r)
        m = iv_metrics(d)
        d.update(m)
        d["scan_flags"] = list(m["flags"])
        d["flags"] = list(m["flags"])
        if m["grade"] in ("C", "F"):
            d["flags"].append(f"IV grade {m['grade']} by the official scheme")
        d["grade_key"] = m["grade"] or NOT_GRADABLE
        out.append(d)
    return out


def _grade_counts(rows):
    c = Counter(r["grade_key"] for r in rows)
    return {k: c[k] for k in GRADE_KEYS if c[k]}


FLAG_NOTE = ("compliance stop / incomplete scan = likely dead or damaged; "
             "to be confirmed by the operator")
FULL_FLAGS = 5               # up to this many flag lines are spelled out in full


def _flag_lines(rows, numbers):
    """Put ready-to-quote flag lines into numbers; returns them.
    One line per module: its newest flagged test, plus how many more of its
    tests are flagged. Scan problems first, then grade F, then C; newest first.
    More than FULL_FLAGS lines are shortened, with the caveat given once."""
    flagged = [r for r in rows if r["flags"]]
    flagged.sort(key=_when, reverse=True)
    by_module = {}
    for r in flagged:
        by_module.setdefault(r["module_name"], []).append(r)

    def severity(tests):
        r = tests[0]
        return 0 if r["scan_flags"] else 1 if r["grade"] == "F" else 2
    short = len(by_module) > FULL_FLAGS
    lines = []
    for tests in sorted(by_module.values(), key=severity):
        r = tests[0]
        text = "; ".join(r["flags"])
        if short:
            text = (text.replace(" (likely dead or damaged; to be confirmed by the operator)", "")
                    .replace(" by the official scheme", ""))
        line = (f"{r['module_name']} {r['date_test']} ({r['temp_class']}, {r['status_desc']}): "
                + text)
        if len(tests) > 1:
            line += (f" [+{len(tests) - 1} more flagged test{_s(len(tests) - 1)} of this "
                     f"module since {tests[-1]['date_test']}]")
        lines.append(line)
    numbers["flagged_tests"] = len(flagged)
    numbers["flagged_modules"] = len(by_module)
    numbers["flags"] = lines[:MAX_FLAGS]
    if short and any(r["scan_flags"] for r in flagged):
        numbers["flag_note"] = FLAG_NOTE
    if len(lines) > MAX_FLAGS:
        numbers["flagged_modules_not_listed"] = len(lines) - MAX_FLAGS
    return numbers["flags"]


def _s(n):
    return "" if n == 1 else "s"


def _uA(v):
    """Currents in the tables keep two decimals (cell() would round to 4 digits)."""
    return None if v is None else f"{float(v):.2f}"


def _where(patterns, start, end, spec):
    names = spec.get("modules") or []
    if isinstance(names, str):
        names = [names]
    bits = []
    if patterns:
        bits.append("modules " + ", ".join(str(n) for n in names[:8])
                    + (" …" if len(names) > 8 else ""))
    bits.append(period_text(start, end))
    return ", ".join(bits)


def _unmatched(patterns, names):
    """Requested name patterns that no listed module matches (as typed, without %)."""
    out = []
    for p in patterns or []:
        term = p.strip("%").lower()
        hit = any(term in n.lower() if p.endswith("%") else n.lower().endswith(term)
                  for n in names)
        if not hit:
            out.append(p.strip("%"))
    return out


_MISSING = " No IV tests in this selection and temperature class for: "


def _table_row(r):
    return {"module": r["module_name"], "date": r["date_test"], "time": r["time_test"],
            "stage": r["status_desc"], "comment": r["comment"] or None,
            "temp_C": r["temp_c"], "RH_pct": r["rel_hum"], "MMTS batch": r["batch_name"],
            "max_V": r["vmax_V"], "program_V": r["program_V"], "I500_uA": _uA(r["i500_uA"]),
            "grade": r["grade"], "conditions": _conditions(r),
            "QC iv_grade": r["qc_iv_grade"], "flags": "; ".join(r["flags"]) or None}


def _conditions(r):
    """Whether the test was taken at the official IV grading conditions:
    cold (T < -30 C), or room temperature with RH < 12 %."""
    if r["temp_class"] == "cold":
        return "cold: official"
    try:
        rh = float(str(r["rel_hum"]).strip())
    except (TypeError, ValueError):
        return "RH not recorded"
    if r["temp_class"] == "room":
        return "room, RH < 12 %: official" if rh < 12 else "room, RH >= 12 %: not official"
    return "not official"


CHECK_COLUMNS = ["module", "date", "time", "stage", "comment", "temp_C", "RH_pct",
                 "MMTS batch", "max_V", "program_V", "I500_uA", "grade", "conditions",
                 "QC iv_grade", "flags"]


def _timeline(rows):
    """Essentials of one module's tests (oldest first): grade runs per
    temperature class, and flag lines where the grade got worse."""
    out = {"first_test": str(rows[0]["date_test"]), "last_test": str(rows[-1]["date_test"])}
    flags = []
    for cls in TEMP_ORDER:
        runs = []            # [grade_key, n, first date, last date]
        for r in rows:
            if r["temp_class"] != cls:
                continue
            if runs and runs[-1][0] == r["grade_key"]:
                runs[-1][1] += 1
                runs[-1][3] = r["date_test"]
            else:
                runs.append([r["grade_key"], 1, r["date_test"], r["date_test"]])
        if not runs:
            continue
        texts = [f"{g} x{n} ({a})" if a == b else f"{g} x{n} ({a} to {b})"
                 for g, n, a, b in runs]
        if len(texts) > 12:
            texts = texts[:3] + [f"… {len(texts) - 9} more runs …"] + texts[-6:]
        out[f"grades_{cls}_oldest_to_newest"] = " -> ".join(texts)
        gradable = [run for run in runs if run[0] in RANK]
        worse = [(a, b) for a, b in zip(gradable, gradable[1:]) if RANK[b[0]] > RANK[a[0]]]
        for a, b in worse[-2:]:
            flags.append(f"{rows[0]['module_name']} {cls} tests: grade {a[0]} up to {a[3]}, "
                         f"grade {b[0]} from {b[2]}")
    return out, flags


@view("iv_check",
      "IV test diagnosis table (good/bad): official IV grade, I(500 V), reached vs programmed "
      "voltage and flags (incomplete scan, compliance stop, grade C/F) for the latest test "
      "per module. Params: modules and/or start+end; temperature (default all); "
      "history=true with modules lists every test (a module's IV timeline).")
async def iv_check(spec: dict, ctx: Ctx) -> tuple[str, bool]:
    patterns, start, end = selection(spec)
    temp = temperature(spec, "all")
    history = _truthy(spec.get("history"))
    if history and not patterns:
        raise SkillError("history=true needs modules (names or serials); for a period "
                         "without modules call again without history.")
    sql = _sql_history(temp) if history else _sql_latest(temp)
    fetched = await ctx.fetch(sql, patterns, start, end)
    where = _where(patterns, start, end, spec)
    if not fetched:
        return (f"No IV tests match that selection ({where}; {TEMP_WORDS[temp]}).", True)
    capped = history and len(fetched) > HISTORY_CAP
    rows = _graded(fetched[:HISTORY_CAP] if history else fetched)
    names = sorted({r["module_name"] for r in rows})
    if history:              # each module's tests together, oldest first
        rows.sort(key=lambda r: (r["module_name"],) + _when(r))
    elif len(rows) > MAX_ROWS:
        rows.sort(key=lambda r: not r["flags"])      # flagged tests stay in view

    numbers = {"selection": where, "temperature": temp,
               "rows": "every test" if history else "latest test per module",
               "tests": len(rows), "modules": len(names),
               "grades": _grade_counts(rows),
               "by_temperature": dict(Counter(r["temp_class"] for r in rows))}
    if len(names) <= 12:
        numbers["module_names"] = names
    missing = [] if capped else _unmatched(patterns, names)
    if missing:
        numbers["no_iv_tests_for"] = missing
    off = sum(1 for r in rows if "not official" in _conditions(r))
    if off:
        numbers["tests_outside_official_grading_conditions"] = f"{off} of {len(rows)}"
        numbers["conditions_note"] = (
            "the official IV grade needs a cold test (T < -30 C) or a room-temperature "
            "test at RH < 12 %; grades in the 'grade' column of other tests show what the "
            "curve gives but are not at official conditions — say so when quoting one")
    if history and len(names) == 1:
        numbers["timeline"], changes = _timeline(rows)
        numbers["grade_changes"] = changes
    _flag_lines(rows, numbers)

    await emit_table(ctx, CHECK_COLUMNS, [_table_row(r) for r in rows], sql=sql,
                     label=f"IV tests — {where} — {TEMP_WORDS[temp]}")
    head = (f"Table of IV tests displayed to the user ({len(rows)} test{_s(len(rows))}, "
            f"{'every test' if history else 'the latest per module'}; "
            f"{len(names)} module{_s(len(names))}; {where}; {TEMP_WORDS[temp]}). The grade "
            "column is computed from the curve by the official IV scheme; QC iv_grade is the "
            "stored module grade.")
    if missing:
        head += _MISSING + ", ".join(missing) + "."
    if capped:
        head += (f" Only the {HISTORY_CAP} newest tests are listed; narrow the selection "
                 "for the rest.")
    if not history and len(rows) > MAX_ROWS:
        head += f" The table shows the first {MAX_ROWS} rows, flagged tests first."
    return reply(head, numbers), True


OVERLAY_COLUMNS = ["module", "date", "temp_C", "RH_pct", "stage", "I500_uA", "grade", "flags"]


@view("iv_overlay",
      "Summary plot: IV curves (latest scan per module) of several modules overlaid on the "
      "lab's standard log axes, with a per-module table underneath. Params: modules and/or "
      "start+end; temperature (default room; cold or all on request).")
async def iv_overlay(spec: dict, ctx: Ctx) -> tuple[str, bool]:
    patterns, start, end = selection(spec)
    temp = temperature(spec, "room")
    sql = _sql_overlay(temp)
    fetched = await ctx.fetch(sql, patterns, start, end)
    where = _where(patterns, start, end, spec)
    if not fetched:
        hint = "" if temp == "all" else " Call again with temperature cold or all if wanted."
        return (f"No IV tests match that selection ({where}; {TEMP_WORDS[temp]}).{hint}", True)
    n_selected = fetched[0]["n_selected"]
    left_out = n_selected - len(fetched)
    rows = _graded(fetched)
    rows.sort(key=lambda r: r["module_name"])

    points, vmax = [], 0.0
    for r in rows:
        label = r["module_name"] if temp != "all" else f"{r['module_name']} ({r['temp_class']})"
        for v, i in zip(r["meas_v"], r["meas_i"]):
            if v is None or i is None or float(i) == 0:
                continue     # a log axis cannot show zero current
            points.append({"voltage_V": abs(float(v)), "current_A": abs(float(i)),
                           "module": label})
            vmax = max(vmax, abs(float(v)))
    # measured voltages sit a little off the programmed step (e.g. 850.2 V)
    xmax = IV_XMAX
    title = f"IV curves — {TEMP_WORDS[temp]} — {where}"
    path, _ = await draw(ctx, ["voltage_V", "current_A", "module"], points, {
        "kind": "line", "x": "voltage_V", "y": "current_A", "series": "module",
        "logy": True, "ymin": IV_YMIN, "ymax": IV_YMAX, "xmin": 0, "xmax": xmax,
        "xlabel": "Reverse bias [V]", "ylabel": "Leakage current [A]", "title": title})

    table = [{"module": r["module_name"], "date": r["date_test"], "temp_C": r["temp_c"],
              "RH_pct": r["rel_hum"], "stage": r["status_desc"], "I500_uA": _uA(r["i500_uA"]),
              "grade": r["grade"], "flags": "; ".join(r["flags"]) or None} for r in rows]
    caption = (f"Latest IV scan of each of {len(rows)} module{_s(len(rows))}, "
               f"{TEMP_WORDS[temp]}"
               + (f" (the {len(rows)} most recently tested of {n_selected}; "
                  f"{left_out} left out)" if left_out else "") + ".")
    await emit_chart(ctx, path, title, caption, OVERLAY_COLUMNS, table, sql=sql)

    with_i500 = [r for r in rows if r["i500_uA"] is not None]
    numbers = {"selection": where, "temperature_used": temp,
               "modules_plotted": len(rows), "modules_left_out": left_out,
               "grades": _grade_counts(rows),
               "by_temperature": dict(Counter(r["temp_class"] for r in rows)),
               "median_I500_uA": median(r["i500_uA"] for r in rows),
               "x_axis_max_V": xmax}
    if with_i500:
        top = max(with_i500, key=lambda r: r["i500_uA"])
        numbers["highest_I500"] = {"module": top["module_name"], "I500_uA": top["i500_uA"]}
    if len(rows) <= 12:
        numbers["module_names"] = [r["module_name"] for r in rows]
    _flag_lines(rows, numbers)
    head = (f"IV curve overlay displayed to the user ({len(rows)} module{_s(len(rows))}, "
            f"latest scan each; {where}). Temperature class used: {TEMP_WORDS[temp]}; "
            "tell the user they can "
            + ("ask for cold or all instead." if temp == "room" else
               "ask for room or all instead." if temp == "cold" else
               "ask for room or cold only."))
    missing = [] if left_out else _unmatched(patterns, [r["module_name"] for r in rows])
    if missing:
        numbers["no_iv_tests_for"] = missing
        head += _MISSING + ", ".join(missing) + "."
    if left_out:
        head += (f" {n_selected} modules matched; only the {len(rows)} most recently tested "
                 f"are plotted and {left_out} were left out.")
    return reply(head, numbers), True


SUMMARY_GROUPS = ("temperature", "stage", "month", "thickness")
SUMMARY_COLUMNS = ["group", "modules", "A", "B", "C", "F", NOT_GRADABLE, "flagged scans",
                   "median I500_uA"]


def _group_of(r, group_by):
    if group_by == "temperature":
        return r["temp_class"]
    if group_by == "stage":
        return r["status_desc"] or "no stage"
    if group_by == "month":
        return r["date_test"].strftime("%Y-%m")
    t = r["sen_thickness"]
    return "unknown" if t is None else f"{float(t):.0f} µm"


def _group_order(names, group_by):
    fixed = {"temperature": TEMP_ORDER, "stage": STAGE_ORDER}.get(group_by, [])
    return sorted(names, key=lambda n: (fixed.index(n) if n in fixed else len(fixed), n))


def _group_line(g, brief):
    """One table row as a short text line for the model."""
    grades = ", ".join(f"{k} {g[k]}" for k in GRADE_KEYS if g[k])
    line = f"{g['group']}: {g['modules']} ({grades})"
    if not brief:
        line += f"; flagged scans {g['flagged scans']}"
        if g["median I500_uA"] is not None:
            line += f"; median I500 {g['median I500_uA']} uA"
    return line


@view("iv_summary",
      "Summary: IV grade totals (A/B/C/F/not gradable by the official scheme, latest test "
      "per module per temperature class) as a stacked bar chart and table. Params: modules "
      "and/or start+end (neither = all time); temperature (default all); group_by = "
      "temperature (default) | stage | month | thickness.")
async def iv_summary(spec: dict, ctx: Ctx) -> tuple[str, bool]:
    patterns, start, end = selection(spec, need=False)
    temp = temperature(spec, "all")
    group_by = choice(spec, "group_by", SUMMARY_GROUPS, "temperature")
    sql = _sql_per_class(temp)
    fetched = await ctx.fetch(sql, patterns, start, end)
    where = _where(patterns, start, end, spec)
    if not fetched:
        return (f"No IV tests match that selection ({where}; {TEMP_WORDS[temp]}).", True)
    rows = _graded(fetched)
    buckets = {}
    for r in rows:
        buckets.setdefault(_group_of(r, group_by), []).append(r)
    groups = _group_order(buckets, group_by)

    table, bars = [], []
    for name in groups:
        members = buckets[name]
        c = Counter(r["grade_key"] for r in members)
        table.append({"group": name, "modules": len(members), **{k: c[k] for k in GRADE_KEYS},
                      "flagged scans": sum(1 for r in members if r["scan_flags"]),
                      "median I500_uA": _uA(median(r["i500_uA"] for r in members))})
        bars += [{group_by: name, "grade": k, "modules": c[k]} for k in GRADE_KEYS]

    n_modules = len({r["module_name"] for r in rows})
    twice = len(rows) - n_modules        # extra rows of modules tested in several classes
    unit = "Modules" if not twice else "Tests (latest per module and temperature)"
    top = max(t["modules"] for t in table)
    title = f"IV grades by {group_by} — {TEMP_WORDS[temp]} — {where}"
    path, _ = await draw(ctx, [group_by, "grade", "modules"], bars, {
        "kind": "bar", "stacked": True, "x": group_by, "y": "modules", "series": "grade",
        "xlabel": {"temperature": "Test temperature", "stage": "Assembly stage at test",
                   "month": "Month of test", "thickness": "Sensor thickness"}[group_by],
        "ylabel": unit, "title": title, "ymin": 0, "ymax": top * 1.08})
    caption = ("IV grade by the official scheme for the latest test of each module in each "
               f"temperature class ({len(rows)} tests of {n_modules} modules).")
    if twice:
        caption += (" A module tested in more than one temperature class is counted once "
                    "per class.")
    await emit_chart(ctx, path, title, caption, SUMMARY_COLUMNS, table, sql=sql)

    numbers = {"selection": where, "temperature": temp, "group_by": group_by,
               "tests_counted": len(rows), "distinct_modules": n_modules,
               "grades": _grade_counts(rows),
               "groups": [_group_line(g, brief=len(table) > 8) for g in table[:36]],
               "flagged_scans": sum(1 for r in rows if r["scan_flags"])}
    _flag_lines(rows, numbers)
    head = (f"Stacked bar chart of IV grades by {group_by} displayed to the user, with the "
            f"per-group table under it ({len(rows)} tests = latest test per module per "
            f"temperature class; {n_modules} distinct modules; {where}; {TEMP_WORDS[temp]}). "
            "'flagged scans' counts incomplete scans and compliance stops.")
    if twice:
        head += (" A module tested in more than one temperature class is counted once per "
                 "class, so group counts can add up to more than the distinct modules.")
    missing = _unmatched(patterns, {r["module_name"] for r in rows})
    if missing:
        numbers["no_iv_tests_for"] = missing
        head += _MISSING + ", ".join(missing) + "."
    return reply(head, numbers), True
