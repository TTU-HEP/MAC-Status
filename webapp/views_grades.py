"""Grade view: the final grade of modules, the sub-grade(s) that set it, and
any recorded manual-grade reason. Covers "what grade did X get", "why is X
an F" and "which modules are broken / graded F" without free SQL."""

from collections import Counter

from skills import (view, Ctx, SkillError, selection, period_text, emit_table, reply,
                    MAX_ROWS)

ORDER = "ABCDF"                       # best to worst
SUBGRADES = (("proto_grade", "protomodule"), ("module_grade", "module assembly"),
             ("iv_grade", "IV"), ("readout_grade", "readout"))
NAMES_LISTED = 12
FILTERS = ("A", "B", "C", "D", "F", "bad", "graded", "ungraded", "all")

# Latest GRADED run per module (any grade overrules no grade), with the reason
# an operator typed when entering a grade by hand.
SQL_GRADES = r"""
SELECT i.module_name, i.assembled, i.thermal_cycle_count, i.shipped_datetime,
       i.damage_to_module,
       g.final_grade, g.proto_grade, g.module_grade, g.iv_grade, g.readout_grade,
       g.grade_timestamp, g.count_bad_cells,
       NULLIF(btrim(substring(g.comments_all from
           'manually entered grade [A-F]; reason given:\s*([^\n]*)')), '') AS manual_reason,
       (g.comments_all ILIKE '%manually entered grade%') AS manual
FROM module_info i
LEFT JOIN (
    SELECT DISTINCT ON (module_no) *
    FROM module_qc_summary
    WHERE final_grade IS NOT NULL
    ORDER BY module_no, grade_timestamp DESC NULLS LAST, mod_qc_no DESC
) g ON g.module_no = i.module_no
WHERE ($1::text[] IS NULL OR i.module_name ILIKE ANY($1::text[]))
  AND ($2::date IS NULL OR i.assembled >= $2)
  AND ($3::date IS NULL OR i.assembled <= $3)
ORDER BY g.grade_timestamp DESC NULLS LAST, i.module_name"""

COLUMNS = ["module", "assembled", "final", "set by", "proto", "module asm", "IV", "readout",
           "manual reason", "graded on", "thermal cycles"]


def _g(v):
    v = (v or "").strip().upper()
    return v or None


def _set_by(r):
    """Which sub-grade(s) carry the final grade (the final grade is the worst
    sub-grade). A hand-entered grade is named as such."""
    final = _g(r["final_grade"])
    if final is None:
        return None
    if r["manual"]:
        return "manual grade" + (f": {r['manual_reason']}" if r["manual_reason"] else "")
    parts = [label for col, label in SUBGRADES if _g(r[col]) == final]
    if parts:
        return " + ".join(parts)
    return "no sub-grade equals the final grade"


def _wanted(spec, has_modules):
    raw = str(spec.get("grade") or "").strip()
    if not raw:
        return "all" if has_modules else "F"
    for f in FILTERS:
        if raw.lower() == f.lower():
            return f
    raise SkillError("grade must be one of: " + ", ".join(FILTERS)
                     + " (bad = C, D or F; default F, or all when modules are given).")


def _keep(final, want):
    if want == "all":
        return True
    if want == "ungraded":
        return final is None
    if want == "graded":
        return final is not None
    if want == "bad":
        return final in ("C", "D", "F")
    return final == want


@view("grade_check",
      "final grade of modules and WHY: the latest graded run per module, its four "
      "sub-grades, which sub-grade(s) set the final grade, and any reason typed with a "
      "manual grade. Use for 'what grade did X get', 'why is X an F', 'which modules are "
      "broken / graded F'. Params: modules and/or start+end (assembly date); grade = "
      "A|B|C|D|F|bad|graded|ungraded|all (default F, or all when modules are given).")
async def grade_check(spec: dict, ctx: Ctx) -> tuple[str, bool]:
    patterns, start, end = selection(spec, need=False)
    want = _wanted(spec, bool(patterns))
    fetched = await ctx.fetch(SQL_GRADES, patterns, start, end)
    where = ("all modules" if not patterns else "modules "
             + ", ".join(str(x)[:30] for x in (spec.get("modules") if isinstance(
                 spec.get("modules"), list) else [spec.get("modules")])[:4]))
    where += ", all time" if start is None else f", assembled {period_text(start, end)}"
    if not fetched:
        return f"No modules match that selection ({where}). Check the name or serial.", True

    totals = Counter(_g(r["final_grade"]) or "ungraded" for r in fetched)
    damaged = sorted(r["module_name"] for r in fetched if r["damage_to_module"])
    rows = [r for r in fetched if _keep(_g(r["final_grade"]), want)
            or (want in ("F", "bad") and r["damage_to_module"])]
    numbers = {"selection": where, "grade_filter": want,
               "modules_in_selection": len(fetched),
               "final_grades_in_selection": {k: totals[k] for k in
                                             ("A", "B", "C", "D", "F", "ungraded")
                                             if totals[k]},
               "rows_shown": len(rows),
               "marked_damaged_in_module_info": (
                   {"count": len(damaged), "modules": damaged[:NAMES_LISTED]} if damaged
                   else "0 — no module in this selection has damage_to_module set (already "
                        "checked here; no further query needed)"),
               "rule": "latest GRADED run per module; the final grade is the worst of the "
                       "four sub-grades unless a grade was entered by hand"}
    if not rows:
        return reply(f"No module in that selection has grade filter '{want}' ({where}). "
                     "Nothing was displayed.", numbers), True

    table = []
    for r in rows:
        table.append({"module": r["module_name"], "assembled": r["assembled"],
                      "final": _g(r["final_grade"]) or "ungraded", "set by": _set_by(r),
                      "proto": _g(r["proto_grade"]), "module asm": _g(r["module_grade"]),
                      "IV": _g(r["iv_grade"]), "readout": _g(r["readout_grade"]),
                      "manual reason": r["manual_reason"],
                      "graded on": r["grade_timestamp"].date() if r["grade_timestamp"] else None,
                      "thermal cycles": r["thermal_cycle_count"]})
    await emit_table(ctx, COLUMNS, table, sql=SQL_GRADES, label=f"Module grades — {where}"
                     + ("" if want == "all" else f" — {want}"))

    graded = [t for t in table if t["final"] != "ungraded"]
    by_cause = Counter(t["set by"].split(":")[0] for t in graded)
    numbers["set_by_counts"] = dict(by_cause.most_common())
    manual = [t for t in graded if t["set by"].startswith("manual grade")]
    if manual:
        numbers["manual_grades"] = len(manual)
        numbers["manual_reasons"] = dict(Counter(
            t["manual reason"] or "no reason recorded" for t in manual).most_common(8))
    readout_d = [t["module"] for t in table if t["readout"] == "D"]
    if readout_d:
        numbers["readout_grade_D"] = len(readout_d)
    if len(table) <= NAMES_LISTED:
        numbers["modules"] = [
            {k: t[k] for k in ("module", "final", "set by", "proto", "module asm", "IV",
                               "readout", "manual reason", "graded on", "thermal cycles")
             if t[k] is not None} for t in table]
    else:
        numbers["newest_graded_first"] = [f"{t['module']} ({t['final']}, {t['set by']})"
                                          for t in table[:NAMES_LISTED]]
        numbers["not_listed_here"] = len(table) - NAMES_LISTED
    numbers["notes"] = [
        "'set by' names the sub-grade(s) equal to the final grade; state it as recorded "
        "and give no physical cause beyond a recorded manual reason",
        "readout grade D is a defined readout grade (worse than C: grade C without the "
        "dead-cell ceiling), not an outlier",
        "for a module whose IV sets the grade, lab_view iv_check with history=true shows "
        "when it changed; mmts shows its thermal cycling"]
    head = (f"Grade table displayed to the user ({len(table)} module"
            f"{'' if len(table) == 1 else 's'}; {where}; filter {want}; newest graded "
            "first). Counts below are exact; quote them as given.")
    if len(table) > MAX_ROWS:
        head += f" The table shows the first {MAX_ROWS} rows."
    return reply(head, numbers), True
