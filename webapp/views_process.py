"""Process views: wirebonding / encapsulation status per module, and the
production summary (modules assembled, how far they got, final grades)."""

from datetime import date, timedelta

from skills import (view, Ctx, SkillError, selection, choice, period_text, LATEST_GRADED,
                    emit_table, draw, emit_chart, reply, MAX_ROWS, MAX_FLAGS)

NAMES_IN_FLAG = 10          # module names quoted in one flag sentence


def _names(names, limit=NAMES_IN_FLAG):
    """'a, b, c (+N more)' for a flag sentence."""
    names = list(names)
    more = len(names) - limit
    return ", ".join(names[:limit]) + (f" (+{more} more)" if more > 0 else "")


def _plural(n, word="module"):
    return f"{n} {word}" + ("" if n == 1 else "s")


# ----------------------------------------
# wirebond_encap
# ----------------------------------------
def _latest(table, key, date_col, time_col, fields):
    """LATERAL subquery: latest row of a step table for m.module_name, plus the
    number of rows the module has in it (n > 1 = rework / repeated entry)."""
    return f"""(
    SELECT {fields}, count(*) OVER () AS n
    FROM {table} s
    WHERE s.module_name = m.module_name
    ORDER BY s.{date_col} DESC NULLS LAST, s.{time_col} DESC NULLS LAST, s.{key} DESC
    LIMIT 1)"""


def _in_period(table, date_col):
    return (f"EXISTS (SELECT 1 FROM {table} s WHERE s.module_name = m.module_name "
            f"AND s.{date_col} BETWEEN $2::date AND $3::date)")


SQL_WB_ENCAP = f"""
SELECT m.module_name,
       m.wb_back AS mi_bw, m.encap_back AS mi_be, m.wb_front AS mi_fw, m.encap_front AS mi_fe,
       bw.date_bond AS bw_date, bw.technician AS bw_by, bw.wb_bk_marked_done AS bw_done, bw.n AS bw_n,
       be.date_encap AS be_date, be.technician AS be_by, be.n AS be_n,
       fw.date_bond AS fw_date, fw.technician AS fw_by, fw.wb_fr_marked_done AS fw_done,
       cardinality(fw.list_unbonded_cells) AS unbonded,
       cardinality(fw.list_grounded_cells) AS grounded, fw.n AS fw_n,
       fe.date_encap AS fe_date, fe.technician AS fe_by, fe.cure_temp_c AS cure_c,
       round((extract(epoch FROM fe.cure_end - fe.cure_start) / 3600.0)::numeric, 1) AS cure_h,
       fe.temp_c AS fe_temp, fe.rel_hum AS fe_rh, fe.n AS fe_n,
       pt.avg_pull_strg_g AS pull_avg, pt.std_pull_strg_g AS pull_std, pt.n AS pt_n
FROM module_info m
LEFT JOIN LATERAL {_latest("back_wirebond", "bkwirebond_no", "date_bond", "time_bond",
                           "s.date_bond, s.technician, s.wb_bk_marked_done")} bw ON true
LEFT JOIN LATERAL {_latest("back_encap", "bkencap_no", "date_encap", "time_encap",
                           "s.date_encap, s.technician")} be ON true
LEFT JOIN LATERAL {_latest("front_wirebond", "frwirebond_no", "date_bond", "time_bond",
                           "s.date_bond, s.technician, s.wb_fr_marked_done, "
                           "s.list_unbonded_cells, s.list_grounded_cells")} fw ON true
LEFT JOIN LATERAL {_latest("front_encap", "frencap_no", "date_encap", "time_encap",
                           "s.date_encap, s.technician, s.cure_temp_c, s.cure_start, "
                           "s.cure_end, s.temp_c, s.rel_hum")} fe ON true
LEFT JOIN LATERAL {_latest("bond_pull_test", "pulltest_no", "date_bond", "time_bond",
                           "s.avg_pull_strg_g, s.std_pull_strg_g")} pt ON true
WHERE ($1::text[] IS NULL OR m.module_name ILIKE ANY($1::text[]))
  AND ($2::date IS NULL
       OR {_in_period("back_wirebond", "date_bond")}
       OR {_in_period("back_encap", "date_encap")}
       OR {_in_period("front_wirebond", "date_bond")}
       OR {_in_period("front_encap", "date_encap")})
ORDER BY GREATEST(bw.date_bond, be.date_encap, fw.date_bond, fe.date_encap) DESC NULLS LAST,
         m.module_name DESC
"""

WB_COLUMNS = ["module", "back WB", "BW by", "BW done", "back encap", "BE by",
              "front WB", "FW by", "FW done", "unbonded", "grounded",
              "front encap", "FE by", "cure °C", "cure h", "encap T/RH",
              "pull avg g", "pull std g", "entries"]
STEPS = (("bw", "back wirebond"), ("be", "back encapsulation"),
         ("fw", "front wirebond"), ("fe", "front encapsulation"))


def _who(v):
    return v.strip() if isinstance(v, str) and v.strip() else None


def _climate(temp, rh):
    """'21 °C / 16 %' from the free-text temp_c / rel_hum of an encap row."""
    t = str(temp or "").strip().rstrip("Cc° ").strip()
    h = str(rh or "").strip().rstrip("% ").strip()
    if not t and not h:
        return None
    return f"{t + ' °C' if t else '—'} / {h + ' %' if h else '—'}"


def _fixed(v, digits):
    return None if v is None else f"{float(v):.{digits}f}"


def _entries(r):
    """'bw2 fw3' for the steps with more than one row; None when there are none."""
    parts = [f"{k}{r[k + '_n']}" for k, _ in STEPS if (r[k + "_n"] or 0) > 1]
    return " ".join(parts) or None


@view("wirebond_encap",
      "Table: wirebonding and encapsulation per module — latest back/front wirebond and "
      "back/front encapsulation entry (date, who, marked done), unbonded/grounded cells, "
      "cure, encap climate, bond pull test, repeated (rework) entries. Params: modules "
      "and/or start+end (period = any of the four steps dated in it).")
async def wirebond_encap(spec: dict, ctx: Ctx) -> tuple[str, bool]:
    patterns, start, end = selection(spec)
    rows = await ctx.fetch(SQL_WB_ENCAP, patterns, start, end)
    if not rows:
        if start is not None:
            return (f"No modules{' with those names' if patterns else ''} had a wirebonding "
                    f"or encapsulation step dated {period_text(start, end)}."), True
        return "No modules in module_info match that selection.", True

    table = [{
        "module": r["module_name"],
        "back WB": r["bw_date"], "BW by": _who(r["bw_by"]), "BW done": r["bw_done"],
        "back encap": r["be_date"], "BE by": _who(r["be_by"]),
        "front WB": r["fw_date"], "FW by": _who(r["fw_by"]), "FW done": r["fw_done"],
        "unbonded": r["unbonded"], "grounded": r["grounded"],
        "front encap": r["fe_date"], "FE by": _who(r["fe_by"]),
        "cure °C": r["cure_c"], "cure h": _fixed(r["cure_h"], 1),
        "encap T/RH": _climate(r["fe_temp"], r["fe_rh"]),
        "pull avg g": _fixed(r["pull_avg"], 2), "pull std g": _fixed(r["pull_std"], 2),
        "entries": _entries(r),
    } for r in rows]
    await emit_table(ctx, WB_COLUMNS, table, sql=SQL_WB_ENCAP)

    n = len(rows)
    has = {k: [r for r in rows if r[k + "_n"]] for k, _ in STEPS}
    flags = []
    if n > MAX_ROWS:
        flags.append(f"The table shows the {MAX_ROWS} modules with the most recent step, "
                     f"of {n} selected; the counts below cover all {n}.")

    # marked-done box: only meaningful together with "no later step recorded"
    done_note = {}
    for wb, encap, label, col in (("fw", "fe", "front", "wb_fr_marked_done"),
                                  ("bw", "be", "back", "wb_bk_marked_done")):
        not_done = [r for r in has[wb] if r[wb + "_done"] is not True]
        moved_on = [r for r in not_done if r[encap + "_n"]]
        still_open = [r["module_name"] for r in not_done if not r[encap + "_n"]]
        done_note[label] = {"wirebond_rows": len(has[wb]), "not_marked_done": len(not_done),
                            "of_those_already_encapsulated": len(moved_on),
                            "not_done_and_not_encapsulated": still_open[:MAX_FLAGS]}
        if still_open:
            flags.append(f"{_plural(len(still_open))} with a {label} wirebond entry not marked "
                         f"done and no {label} encapsulation row yet: {_names(still_open)}.")
        if len(moved_on) >= 3 and len(moved_on) >= 0.5 * len(not_done):
            flags.append(f"{col} is False on the latest {label} wirebond entry of "
                         f"{len(not_done)} of {len(has[wb])} modules, but {len(moved_on)} of "
                         f"those already have a {label} encapsulation row: 'done = no' alone "
                         "does not mean unfinished work.")

    # data-lineage gaps
    fe_no_fw = [r["module_name"] for r in has["fe"] if not r["fw_n"]]
    be_no_bw = [r["module_name"] for r in has["be"] if not r["bw_n"]]
    if fe_no_fw:
        flags.append(f"{_plural(len(fe_no_fw))} with a front encapsulation row but no row in "
                     f"front_wirebond: {_names(fe_no_fw)}.")
    if be_no_bw:
        flags.append(f"{_plural(len(be_no_bw))} with a back encapsulation row but no row in "
                     f"back_wirebond: {_names(be_no_bw)}.")
    info_only = [r["module_name"] for r in rows
                 if any(r["mi_" + k] is not None and not r[k + "_n"] for k, _ in STEPS)]
    if info_only:
        flags.append(f"{_plural(len(info_only))} with a step date in module_info but no row in "
                     f"that step's table (shown as —): {_names(info_only, 5)}.")
    no_rows = [r["module_name"] for r in rows if not any(r[k + "_n"] for k, _ in STEPS)]
    if no_rows:
        flags.append(f"{_plural(len(no_rows))} with no row in any of the four step tables: "
                     f"{_names(no_rows, 5)}.")

    unbonded = sorted(((r["module_name"], r["unbonded"]) for r in rows if r["unbonded"]),
                      key=lambda p: -p[1])
    if unbonded:
        flags.append(f"{_plural(len(unbonded))} with unbonded cells in the latest front "
                     "wirebond entry: "
                     + _names([f"{name} ({cnt})" for name, cnt in unbonded], 5) + ".")
    grounded = [r for r in rows if r["grounded"]]

    repeated = sorted(((r["module_name"], _entries(r),
                        sum(r[k + "_n"] or 0 for k, _ in STEPS)) for r in rows if _entries(r)),
                      key=lambda p: -p[2])
    if repeated:
        flags.append(f"{_plural(len(repeated))} with more than one entry for a step "
                     "(rework / repeated entry; bw, be, fw, fe = back/front wirebond/encap): "
                     + _names([f"{name} {what}" for name, what, _ in repeated], 5) + ".")

    # pull test: rows with 0 g average (and 0 g spread) carry no measurement, so
    # the statistics are over values above 0 and the zeros are counted apart
    pulls = [(float(r["pull_avg"]), r["module_name"]) for r in rows if r["pull_avg"]]
    zero = [r["module_name"] for r in rows if r["pull_avg"] is not None and not r["pull_avg"]]
    pull = None
    if pulls or zero:
        pull = {"modules_with_value": len(pulls), "modules_recorded_as_0_g": len(zero)}
    if pulls:
        vals = [v for v, _ in pulls]
        lo, hi = min(pulls), max(pulls)
        pull.update(avg_g=round(sum(vals) / len(vals), 2), min_g=round(lo[0], 2),
                    min_module=lo[1], max_g=round(hi[0], 2), max_module=hi[1])
        if len(pulls) == 1:
            flags.append(f"Bond pull test with a value for 1 module of {n}: average "
                         f"{lo[0]:.2f} g ({lo[1]}).")
        else:
            flags.append(f"Bond pull test (latest per module, values above 0 g: "
                         f"{len(pulls)} of {n} modules): average {pull['avg_g']:.2f} g, "
                         f"min {pull['min_g']:.2f} g ({lo[1]}), max {pull['max_g']:.2f} g "
                         f"({hi[1]}).")
    if zero:
        flags.append(f"{_plural(len(zero))} with a pull-test average recorded as 0 g "
                     f"(left out of the pull statistics): {_names(zero, 5)}.")

    numbers = {
        "selection": {"modules": (spec.get("modules") or [])[:12] or None,
                      "period": period_text(start, end) if start else None},
        "modules": n, "rows_shown": min(n, MAX_ROWS),
        "recorded": {label: len(has[k]) for k, label in STEPS},
        "all_four_steps": sum(1 for r in rows if all(r[k + "_n"] for k, _ in STEPS)),
        "no_step_rows": len(no_rows),
        "marked_done": done_note,
        "front_encap_without_front_wirebond_row": fe_no_fw[:MAX_FLAGS],
        "back_encap_without_back_wirebond_row": be_no_bw[:MAX_FLAGS],
        "with_unbonded_cells": len(unbonded),
        "unbonded": [f"{name} ({cnt})" for name, cnt in unbonded[:MAX_FLAGS]],
        "with_grounded_cells": len(grounded),
        "with_repeated_entries": len(repeated),
        "repeated": [f"{name} {what}" for name, what, _ in repeated[:MAX_FLAGS]],
        "pull_test": pull,
        "note": "Each row is the module's LATEST entry per step (it can be later than the "
                "requested period); 'entries' counts rows per step when > 1.",
        "flags": flags,
    }
    shown = f"{n} modules" if n <= MAX_ROWS else f"first {MAX_ROWS} of {n} modules"
    return reply(f"Table of wirebonding and encapsulation per module displayed to the user "
                 f"({shown}, newest step first).", numbers), True


# ----------------------------------------
# production_summary
# ----------------------------------------
GROUPS = ("type", "month", "week", "day")
GROUP_KEY = {  # fixed SQL fragments, chosen by name
    "type": "left(m.module_name, 9)",
    "month": "date_trunc('month', m.assembled)::date",
    "week": "date_trunc('week', m.assembled)::date",
    "day": "m.assembled",
}
GROUP_HEADER = {"type": "type", "month": "month", "week": "week of", "day": "day"}
GROUP_XLABEL = {"type": "module type", "month": "month assembled",
                "week": "week assembled (starting Monday)", "day": "day assembled"}
MAX_DAY_SPAN = 92
MAX_BARS = 150              # plotting.MAX_BAR_CATEGORIES
MAX_GROUPS_IN_REPLY = 12
GRADES = ("A", "B", "C", "F")

SQL_PRODUCTION = """
SELECT {key} AS grp,
       count(*) AS assembled,
       count(*) FILTER (WHERE m.wb_back IS NOT NULL AND m.wb_front IS NOT NULL) AS wirebonded,
       count(*) FILTER (WHERE m.encap_back IS NOT NULL AND m.encap_front IS NOT NULL) AS encapsulated,
       count(m.test_iv) AS iv_tested,
       count(m.test_ped) AS ped_tested,
       count(g.module_no) AS graded,
       count(*) FILTER (WHERE g.final_grade = 'A') AS a,
       count(*) FILTER (WHERE g.final_grade = 'B') AS b,
       count(*) FILTER (WHERE g.final_grade = 'C') AS c,
       count(*) FILTER (WHERE g.final_grade = 'F') AS f,
       count(*) FILTER (WHERE g.final_grade NOT IN ('A', 'B', 'C', 'F')) AS other,
       count(*) FILTER (WHERE g.module_no IS NULL) AS ungraded,
       count(*) FILTER (WHERE m.damage_to_module) AS damaged,
       count(m.shipped_datetime) AS shipped,
       count(*) FILTER (WHERE m.assembled IS NULL) AS no_date,
       array_agg(m.module_name ORDER BY m.module_name)
           FILTER (WHERE g.final_grade = 'F') AS f_names,
       array_agg(m.module_name || ' (' || g.final_grade || ')' ORDER BY m.module_name)
           FILTER (WHERE g.final_grade NOT IN ('A', 'B', 'C', 'F')) AS other_names,
       array_agg(DISTINCT g.final_grade)
           FILTER (WHERE g.final_grade NOT IN ('A', 'B', 'C', 'F')) AS other_grades,
       array_agg(m.module_name ORDER BY m.module_name)
           FILTER (WHERE g.module_no IS NULL) AS ungraded_names,
       array_agg(m.module_name ORDER BY m.module_name)
           FILTER (WHERE m.damage_to_module) AS damaged_names
FROM module_info m
LEFT JOIN (""" + LATEST_GRADED + """
) g ON g.module_no = m.module_no
WHERE ($1::text[] IS NULL OR m.module_name ILIKE ANY($1::text[]))
  AND ($2::date IS NULL OR m.assembled BETWEEN $2::date AND $3::date)
GROUP BY 1
ORDER BY 1 NULLS LAST
"""

SQL_NO_ASSEMBLY_DATE = """
SELECT count(*) AS n
FROM module_info m
WHERE ($1::text[] IS NULL OR m.module_name ILIKE ANY($1::text[]))
  AND m.assembled IS NULL
"""

COUNT_KEYS = ("assembled", "wirebonded", "encapsulated", "iv_tested", "ped_tested", "graded",
              "a", "b", "c", "f", "other", "ungraded", "damaged", "shipped", "no_date")
COUNT_HEADER = {"assembled": "assembled", "wirebonded": "wirebonded",
                "encapsulated": "encapsulated", "iv_tested": "IV tested",
                "ped_tested": "ped tested", "graded": "graded", "a": "A", "b": "B", "c": "C",
                "f": "F", "other": "other grade", "ungraded": "ungraded", "damaged": "damaged",
                "shipped": "shipped"}


def _group_label(value, group):
    if value is None:
        return "no assembly date" if group != "type" else "(no name)"
    if group == "month":
        return value.strftime("%Y-%m")
    return str(value)


def _bucket(d, group):
    """First day of the week (Monday) / month holding d, as date_trunc gives it."""
    if group == "week":
        return d - timedelta(days=d.weekday())
    return d.replace(day=1) if group == "month" else d


def _shift(d, group, n):
    """The bucket n (+1 / -1) steps from bucket d."""
    if group == "month":
        m = d.year * 12 + d.month - 1 + n
        return date(m // 12, m % 12 + 1, 1)
    return d + timedelta(days=n * (7 if group == "week" else 1))


def _axis_buckets(group, present, start, end):
    """Every day / week / month bucket the chart's time axis should span: the
    whole period (or first to last bucket with data), empty ones included, so
    the bars keep their true width and gaps show as gaps. One bucket alone is
    padded with its neighbours, else the date axis would zoom into hours."""
    lo = min(present + ([_bucket(start, group)] if start else []))
    hi = max(present + ([_bucket(end, group)] if end else []))
    if lo == hi:
        lo, hi = _shift(lo, group, -1), _shift(hi, group, 1)
    out, d = [], lo
    while d <= hi:
        out.append(d)
        if len(out) > MAX_BARS:
            return sorted(present)
        d = _shift(d, group, 1)
    return out


@view("production_summary",
      "Chart + table: modules assembled in a time frame, how far they got (wirebonded, "
      "encapsulated, IV / pedestal tested, graded, damaged, shipped) and final grade totals "
      "A/B/C/F/ungraded. Params: start+end (optional, on the assembly date; none = all "
      "time), modules (optional name or type filter, e.g. MLF3TD), group_by "
      "type|month|week|day (default type).")
async def production_summary(spec: dict, ctx: Ctx) -> tuple[str, bool]:
    patterns, start, end = selection(spec, need=False)
    group = choice(spec, "group_by", GROUPS, "type")
    if group == "day" and (start is None or (end - start).days + 1 > MAX_DAY_SPAN):
        raise SkillError(f"group_by day needs start and end at most {MAX_DAY_SPAN} days "
                         "apart; use group_by week (or month) for a longer period.")
    sql = SQL_PRODUCTION.format(key=GROUP_KEY[group])
    rows = await ctx.fetch(sql, patterns, start, end)
    undated = (await ctx.fetch(SQL_NO_ASSEMBLY_DATE, patterns))[0]["n"]
    period = period_text(start, end)
    names = spec.get("modules") or []
    names = [names] if isinstance(names, str) else [str(x)[:30] for x in names]
    which = f" matching {', '.join(names[:3])}" if patterns else ""
    if not rows:
        text = (f"No modules{which} were assembled {period}." if start is not None
                else f"No modules{which} in module_info.")
        if start is not None and undated:
            text += (f" {_plural(undated)}{which} have no assembly date and cannot be "
                     "placed in a period.")
        return text, True
    if len(rows) > MAX_BARS:
        raise SkillError(f"{len(rows)} {group} groups is too many for one chart; use "
                         "group_by month or a shorter period.")

    total = {k: sum(r[k] for r in rows) for k in COUNT_KEYS}
    show_other = total["other"] > 0
    keys = [k for k in COUNT_KEYS if k != "no_date" and (k != "other" or show_other)]
    head = GROUP_HEADER[group]
    columns = [head] + [COUNT_HEADER[k] for k in keys]
    table = [{head: _group_label(r["grp"], group), **{COUNT_HEADER[k]: r[k] for k in keys}}
             for r in rows]
    table.append({head: "TOTAL", **{COUNT_HEADER[k]: total[k] for k in keys}})

    # chart: one stacked bar per group, one segment per final grade
    other_names = [x for r in rows for x in (r["other_names"] or [])]
    other_label = "other (" + ", ".join(
        sorted({x for r in rows for x in (r["other_grades"] or [])})) + ")"
    series = [("A", "a"), ("B", "b"), ("C", "c"), ("F", "f"), ("ungraded", "ungraded")]
    if show_other:
        series.append((other_label, "other"))
    if group == "type":
        chart_rows = [{head: _group_label(r["grp"], group),
                       **{label: r[k] for label, k in series}} for r in rows]
    else:
        dated = {r["grp"]: r for r in rows if r["grp"] is not None}
        if not dated:
            raise SkillError("none of these modules has an assembly date; use group_by type.")
        # a week's bar is drawn over its own seven days (centred on the Thursday)
        offset = timedelta(days=3 if group == "week" else 0)
        chart_rows = [{head: d + offset,
                       **{label: dated[d][k] if d in dated else 0 for label, k in series}}
                      for d in _axis_buckets(group, sorted(dated), start, end)]
    title = (f"Modules{which} assembled {'(all time)' if start is None else period} "
             f"by {group} and final grade")
    path, _ = await draw(ctx, [head] + [label for label, _ in series], chart_rows, {
        "kind": "bar", "x": head, "y": [label for label, _ in series], "stacked": True,
        "title": title, "xlabel": GROUP_XLABEL[group], "ylabel": "modules",
        "ymin": 0, "ymax": 1.08 * max(r["assembled"] for r in rows)})

    n = total["assembled"]
    pct = round(100.0 * total["graded"] / n, 1) if n else None
    caption = (f"{_plural(n)}; {total['graded']} graded ({pct} %): "
               + ", ".join(f"{g} {total[g.lower()]}" for g in GRADES)
               + (f", {other_label} {total['other']}" if show_other else "")
               + f"; {total['ungraded']} ungraded; {total['shipped']} shipped.")
    await emit_chart(ctx, path, title, caption, columns, table, sql=sql)

    flags = []
    where = "in this period" if start is not None else "(all time)"
    ungraded_names = [x for r in rows for x in (r["ungraded_names"] or [])]
    if ungraded_names:
        flags.append(f"{_plural(len(ungraded_names))} assembled {where} "
                     f"{'is' if len(ungraded_names) == 1 else 'are'} not graded yet"
                     + (f": {_names(ungraded_names)}."
                        if len(ungraded_names) <= NAMES_IN_FLAG else "."))
    f_names = [x for r in rows for x in (r["f_names"] or [])]
    if f_names:
        flags.append(f"{len(f_names)} graded F: {_names(f_names)}.")
    if other_names:
        flags.append(f"{_plural(len(other_names))} with a final grade outside A/B/C/F: "
                     f"{_names(other_names)}.")
    damaged_names = [x for r in rows for x in (r["damaged_names"] or [])]
    if damaged_names:
        flags.append(f"{len(damaged_names)} marked damaged: {_names(damaged_names)}.")
    undated_note = None
    if undated:
        if start is None:
            undated_note = (f"{_plural(undated)}{which} have no assembly date; they are "
                            "counted in the totals"
                            + ("" if group == "type" else " (row 'no assembly date', not "
                                                          "drawn in the chart)") + ".")
        else:
            undated_note = (f"{_plural(undated)}{which} have no assembly date and are "
                            "excluded from this period.")
        flags.append(undated_note)

    numbers = {
        "period": period, "period_is_on": "module_info.assembled",
        "name_filter": names[:3] if patterns else None,
        "group_by": group, "groups": len(rows),
        "totals": {"assembled": n, "wirebonded": total["wirebonded"],
                   "encapsulated": total["encapsulated"], "iv_tested": total["iv_tested"],
                   "pedestal_tested": total["ped_tested"], "graded": total["graded"],
                   "A": total["a"], "B": total["b"], "C": total["c"], "F": total["f"],
                   **({"other_grade": total["other"]} if show_other else {}),
                   "ungraded": total["ungraded"], "damaged": total["damaged"],
                   "shipped": total["shipped"]},
        "percent_graded": pct,
        "modules_without_assembly_date": undated,
        "flags": flags,
    }
    if len(rows) <= MAX_GROUPS_IN_REPLY:
        numbers["by_" + group] = [
            {group: _group_label(r["grp"], group), "assembled": r["assembled"],
             "wirebonded": r["wirebonded"], "encapsulated": r["encapsulated"],
             "graded": r["graded"], "A": r["a"], "B": r["b"], "C": r["c"], "F": r["f"],
             **({"other_grade": r["other"]} if r["other"] else {}),
             "ungraded": r["ungraded"], "shipped": r["shipped"]} for r in rows]
    else:
        top = max(rows, key=lambda r: r["assembled"])
        numbers["busiest_" + group] = {group: _group_label(top["grp"], group),
                                       "assembled": top["assembled"]}
    return reply(f"Stacked bar chart of modules assembled {period} by {group} and final "
                 f"grade displayed to the user, with the per-{group} table (and a TOTAL "
                 f"row) folded under it ({_plural(n)}, {_plural(len(rows), group + ' group')}).",
                 numbers), True
