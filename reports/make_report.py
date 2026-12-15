#!/usr/bin/env python3
"""
MAC production report (PDF) for a date range.

Runs a fixed set of read-only queries (as `viewer`, inside a READ ONLY
transaction, with nl_query_agent's connection settings) and draws the pages
with matplotlib. No model tokens are used.

Slides (16:9, styled after the lab's lecture deck; fonts and logos in reports/assets):
  title        "TTU MAC Report <start> to <end>", author Dobby, generated date
  at a glance  six stat cards and plain-language highlights
  production   modules assembled by type, finished (graded) vs half-way, current
               stage; day-by-day chart and activity vs the previous period
  IV           curves (latest test per module, cold preferred), I(500 V), flagged
               incomplete / compliance-stop / high-current scans
  testing      per-module grade grid (proto / module / IV / readout / final) and
               the C/D/F modules with what failed
  alignment    standard "accuracy plot" (50 / 100 um boxes, 0.02 / 0.04 deg) and
               offset / rotation distributions
  environment  temperature and humidity per room; particle counts
  backup       alignment outliers with their assembly tray, position, part tray
               and pickup tool

CLI:
  venv/bin/python reports/make_report.py --period weekly
  venv/bin/python reports/make_report.py --start 2026-11-01 --end 2026-11-30
Dobby (webapp/server.py) calls build_report() through its make_report tool.
"""

import argparse
import asyncio
import json
import math
import os
import re
import threading
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)

import asyncpg  # noqa: E402

import nl_query_agent as base  # noqa: E402

DEFAULT_OUT_DIR = os.path.join(HERE, "output")
MAX_DAYS = 400                # longest period a single report may cover

# Production stages, in the lab's workflow order (back side is done first).
STAGES = ["Assembled", "Back wirebonded", "Back encapsulated",
          "Front wirebonded", "Front encapsulated", "Testing", "Graded"]
# Grades in use in module_qc_summary. D is not in the written scheme but is used
# (readout and final grades); X (rare) and anything else show as "other".
GRADES = ["A", "B", "C", "D", "F"]
FAIL_GRADES = ("C", "D", "F")

IV_GRADE_A_LIMIT = 100e-6     # I(500 V) below this is IV grade A
COMPLIANCE_A = 0.5e-3         # last current above this on a short scan: compliance stop
IV_XMAX, IV_YMIN, IV_YMAX = 850, 1e-8, 1e-3   # lab IV axes (x to 850 for cold scans)

# Assembly accuracy tolerances, as in the inspection "accuracy plot"
OFFSET_GOOD, OFFSET_LIMIT = 50, 100          # um (blue / red box)
ANGLE_GOOD, ANGLE_LIMIT = 0.02, 0.04         # deg (blue / red marks)
INK, TITLE, MUTED, TINT, LINE = "#1a1a1a", "#30498d", "#6b7280", "#eef3fa", "#6fa8dc"
AXIS, RULE = "#c9d2e0", "#d8dfeb"
RED, BLUE, ORANGE, GREEN, MAG = "#e3242b", "#2747c9", "#f08a24", "#1e9b3c", "#c83bc8"
SENSOR_COLOR, PCB_COLOR = ORANGE, GREEN

SIZES = {"p500": "≥0.5 µm", "p1000": "≥1 µm", "p5000": "≥5 µm"}
# ISO 14644-1 cleanroom class limits for particles >= 0.5 um, per m^3
ISO_05UM = {"ISO 6": 35_200, "ISO 7": 352_000}

COLORS = [BLUE, RED, GREEN, ORANGE, MAG, "#2b8fd6", TITLE, "#8c6d46", "#5b6b7b", "#9aa63a"]
GRADE_COLORS = {"A": GREEN, "B": BLUE, "C": ORANGE, "D": MAG, "F": RED, None: "#cfd6e0"}
# Module types: calm blues / teals only, so no type reads as a warning (red is for problems)
TYPE_COLORS = [BLUE, LINE, "#2aa1a6", TITLE, "#9cc3e6", "#1f6f8b", "#7fb7b2", "#5b6b7b"]


# ----------------------------------------
# Period
# ----------------------------------------
def period_range(period: str, today: date | None = None) -> tuple[date, date]:
    """Default (start, end) dates, both inclusive, for a named period."""
    today = today or date.today()
    if period == "daily":
        return today, today
    if period == "weekly":
        return today - timedelta(days=6), today
    if period == "monthly":
        return today.replace(day=1), today
    raise ValueError(f"unknown period {period!r} (daily, weekly, monthly)")


def check_range(start: date, end: date):
    if end < start:
        raise ValueError(f"end date {end} is before start date {start}")
    if (end - start).days + 1 > MAX_DAYS:
        raise ValueError(f"period is longer than {MAX_DAYS} days")


# ----------------------------------------
# Data (fixed read-only SQL; $1/$2 = start / end-exclusive)
# ----------------------------------------
LATEST_GRADE = """
  SELECT DISTINCT ON (module_no) module_no, final_grade
  FROM module_qc_summary WHERE final_grade IS NOT NULL
  ORDER BY module_no, grade_timestamp DESC NULLS LAST, mod_qc_no DESC"""

SQL_MODULES = f"""
WITH latest AS ({LATEST_GRADE})
SELECT m.module_no, m.module_name, left(m.module_name, 9) AS type, m.assembled,
       m.wb_back, m.encap_back, m.wb_front, m.encap_front, m.test_iv, m.test_ped,
       coalesce(m.damage_to_module, false) AS damaged, l.final_grade
FROM module_info m LEFT JOIN latest l USING (module_no)
WHERE m.assembled >= $1 AND m.assembled < $2
ORDER BY m.assembled, m.module_name"""

# Lab-wide work in progress: modules assembled in the 90 days before the end
# of the period, not yet graded, shipped or marked damaged.
SQL_IN_PROGRESS = f"""
WITH latest AS ({LATEST_GRADE})
SELECT m.module_name, m.assembled, m.wb_back, m.encap_back, m.wb_front,
       m.encap_front, m.test_iv, m.test_ped, false AS damaged, NULL AS final_grade
FROM module_info m LEFT JOIN latest l USING (module_no)
WHERE m.assembled >= $1::date - 90 AND m.assembled < $1
  AND l.module_no IS NULL AND m.shipped_datetime IS NULL
  AND NOT coalesce(m.damage_to_module, false)"""

STEP_UNION = """
  SELECT ass_run_date AS d, 'Protomodules assembled' AS step, proto_name AS item FROM proto_assembly
  UNION ALL SELECT assembled, 'Modules assembled', module_name FROM module_info
  UNION ALL SELECT date_bond, 'Back wirebonded', module_name FROM back_wirebond
  UNION ALL SELECT date_encap, 'Back encapsulated', module_name FROM back_encap
  UNION ALL SELECT date_bond, 'Front wirebonded', module_name FROM front_wirebond
  UNION ALL SELECT date_encap, 'Front encapsulated', module_name FROM front_encap
  UNION ALL SELECT date_test, 'IV tested', module_name FROM module_iv_test
  UNION ALL SELECT date_test, 'Pedestal tested', module_name FROM module_pedestal_test
  UNION ALL SELECT grade_timestamp::date, 'Graded', module_name
            FROM module_qc_summary WHERE final_grade IS NOT NULL"""
STEPS = ["Protomodules assembled", "Modules assembled", "Back wirebonded",
         "Back encapsulated", "Front wirebonded", "Front encapsulated",
         "IV tested", "Pedestal tested", "Graded"]

# distinct items per step: current period ($1..$2) and previous ($3..$1)
SQL_STEP_TOTALS = f"""
SELECT step,
       count(DISTINCT item) FILTER (WHERE d >= $1 AND d < $2) AS cur,
       count(DISTINCT item) FILTER (WHERE d >= $3 AND d < $1) AS prev
FROM ({STEP_UNION}) t
WHERE d >= $3 AND d < $2
GROUP BY step"""

SQL_IV_TEST_COUNT = """
SELECT count(*) AS tests, count(DISTINCT module_no) AS modules
FROM module_iv_test WHERE date_test >= $1 AND date_test < $2"""

SQL_IV = """
SELECT DISTINCT ON (module_no) module_no, module_name, date_test, temp_c, rel_hum,
       meas_v, meas_i, program_v
FROM module_iv_test
WHERE date_test >= $1 AND date_test < $2 AND cardinality(meas_v) > 0
ORDER BY module_no,
         (CASE WHEN temp_c ~ '^\\s*-?[0-9.]+\\s*$' AND temp_c::numeric < -30 THEN 0 ELSE 1 END),
         date_test DESC, time_test DESC NULLS LAST, mod_ivtest_no DESC"""

# Latest cold (< -30 C) and latest room-temperature (> 10 C) scan per module,
# for the cold-vs-room I(500 V) correlation
_TEMP_NUM = "(CASE WHEN temp_c ~ '^\\s*-?[0-9.]+\\s*$' THEN temp_c::numeric END)"
SQL_IV_AT = """
SELECT DISTINCT ON (module_no) module_no, module_name, date_test, temp_c, rel_hum,
       meas_v, meas_i, program_v
FROM module_iv_test
WHERE date_test >= $1 AND date_test < $2 AND cardinality(meas_v) > 0 AND {cond}
ORDER BY module_no, date_test DESC, time_test DESC NULLS LAST, mod_ivtest_no DESC"""
SQL_IV_COLD = SQL_IV_AT.format(cond=_TEMP_NUM + " < -30")
SQL_IV_ROOM = SQL_IV_AT.format(cond=_TEMP_NUM + " > 10")

SQL_PROTO_INSPECT = """
SELECT DISTINCT ON (i.proto_no) i.proto_name AS name, i.grade, i.x_offset_mu, i.y_offset_mu,
       i.ang_offset_deg, i.flatness, i.date_inspect, a.ass_run_date, a.ass_tray_id AS tray,
       a.sen_position AS position, a.pos_col, a.pos_row, a.sen_tray_id AS part_tray,
       a.sen_put_id AS put_id
FROM proto_inspect i
LEFT JOIN LATERAL (SELECT * FROM proto_assembly p WHERE p.proto_no = i.proto_no
                   ORDER BY p.ass_run_date DESC NULLS LAST LIMIT 1) a ON true
WHERE i.date_inspect >= $1 AND i.date_inspect < $2
ORDER BY i.proto_no, i.date_inspect DESC, i.time_inspect DESC NULLS LAST, i.proto_row_no DESC"""

SQL_MODULE_INSPECT = """
SELECT DISTINCT ON (i.module_no) i.module_name AS name, i.grade, i.x_offset_mu, i.y_offset_mu,
       i.ang_offset_deg, i.flatness, i.date_inspect, a.ass_run_date, a.ass_tray_id AS tray,
       a.pml_position AS position, a.pos_col, a.pos_row, a.hxb_tray_id AS part_tray,
       a.hxb_put_id AS put_id
FROM module_inspect i
LEFT JOIN LATERAL (SELECT * FROM module_assembly m WHERE m.module_no = i.module_no
                   ORDER BY m.ass_run_date DESC NULLS LAST LIMIT 1) a ON true
WHERE i.date_inspect >= $1 AND i.date_inspect < $2
ORDER BY i.module_no, i.date_inspect DESC, i.time_inspect DESC NULLS LAST, i.module_row_no DESC"""

# Modules whose latest graded QC row was graded in the period
SQL_GRADED = """
WITH latest AS (
  SELECT DISTINCT ON (module_no) module_no, module_name, final_grade, proto_grade,
         module_grade, iv_grade, readout_grade, count_bad_cells,
         cardinality(list_dead_cells) AS dead, cardinality(list_noisy_cells) AS noisy,
         cardinality(list_cells_unbonded) AS unbonded, i_at_ref_a, ref_volt_a,
         final_grade_reason, grade_timestamp
  FROM module_qc_summary WHERE final_grade IS NOT NULL
  ORDER BY module_no, grade_timestamp DESC NULLS LAST, mod_qc_no DESC)
SELECT l.*, m.assembled FROM latest l LEFT JOIN module_info m USING (module_no)
WHERE l.grade_timestamp >= $1::date AND l.grade_timestamp < $2::date
ORDER BY m.assembled NULLS LAST, l.module_name"""

SQL_PED_COUNT = """
SELECT count(*) AS runs, count(DISTINCT module_no) AS modules
FROM module_pedestal_test WHERE date_test >= $1 AND date_test < $2"""

SQL_TEMP_HUM = """
SELECT date_trunc('hour', log_timestamp) AS t, log_location AS loc,
       avg(temp_c)::float AS temp, avg(rel_hum)::float AS rh
FROM temp_humidity
WHERE log_timestamp >= $1::date AND log_timestamp < $2::date
GROUP BY 1, 2 ORDER BY 1"""

SQL_PARTICLES = """
SELECT date_trunc('hour', log_timestamp) AS t, log_location AS loc,
       avg(prtcls_per_cubic_m_500nm)::float AS p500,
       avg(prtcls_per_cubic_m_1um)::float AS p1000,
       avg(prtcls_per_cubic_m_5um)::float AS p5000
FROM particulate_counts
WHERE log_timestamp >= $1::date AND log_timestamp < $2::date
GROUP BY 1, 2 ORDER BY 1"""


async def fetch_data(conn_kwargs: dict, start: date, end: date) -> dict:
    end_x = end + timedelta(days=1)
    prev_start = start - (end_x - start)
    conn = await asyncpg.connect(**conn_kwargs)
    try:
        async with conn.transaction(readonly=True):
            return {
                "modules": await conn.fetch(SQL_MODULES, start, end_x),
                "in_progress": await conn.fetch(SQL_IN_PROGRESS, end_x),
                "steps": await conn.fetch(SQL_STEP_TOTALS, start, end_x, prev_start),
                "step_days": await conn.fetch(
                    f"SELECT d, step, count(DISTINCT item) AS n FROM ({STEP_UNION}) t "
                    "WHERE d >= $1 AND d < $2 GROUP BY 1, 2", start, end_x),
                "iv_count": await conn.fetchrow(SQL_IV_TEST_COUNT, start, end_x),
                "iv": await conn.fetch(SQL_IV, start, end_x),
                "iv_cold": await conn.fetch(SQL_IV_COLD, start, end_x),
                "iv_room": await conn.fetch(SQL_IV_ROOM, start, end_x),
                "proto_inspect": await conn.fetch(SQL_PROTO_INSPECT, start, end_x),
                "module_inspect": await conn.fetch(SQL_MODULE_INSPECT, start, end_x),
                "graded": await conn.fetch(SQL_GRADED, start, end_x),
                "ped_count": await conn.fetchrow(SQL_PED_COUNT, start, end_x),
                "temp_hum": await conn.fetch(SQL_TEMP_HUM, start, end_x),
                "particles": await conn.fetch(SQL_PARTICLES, start, end_x),
            }
    finally:
        await conn.close()


# ----------------------------------------
# Analysis
# ----------------------------------------
def stage_of(r) -> str:
    if r["damaged"]:
        return "Damaged"
    if r["final_grade"]:
        return "Graded"
    if r["test_iv"] or r["test_ped"]:
        return "Testing"
    for col, name in (("encap_front", "Front encapsulated"), ("wb_front", "Front wirebonded"),
                      ("encap_back", "Back encapsulated"), ("wb_back", "Back wirebonded")):
        if r[col]:
            return name
    return "Assembled"


def _temp(text):
    try:
        return float(str(text).strip())
    except (TypeError, ValueError):
        return None


def analyze_iv(rows):
    """Per module: curve, I(500 V), flags. Current is taken as |I|."""
    out = []
    for r in rows:
        pts = sorted((float(v), abs(float(i))) for v, i in zip(r["meas_v"] or [], r["meas_i"] or [])
                     if v is not None and i is not None)
        if not pts:
            continue
        vs, cur = [p[0] for p in pts], [p[1] for p in pts]
        vmax = vs[-1]
        prog = max((float(p) for p in (r["program_v"] or []) if p is not None), default=None)
        i500 = None
        if vmax >= 495:
            for (v0, i0), (v1, i1) in zip(pts, pts[1:]):
                if v0 <= 500 <= v1:
                    i500 = i0 if v1 == v0 else i0 + (i1 - i0) * (500 - v0) / (v1 - v0)
                    break
            if i500 is None:
                i500 = cur[-1]
        t = _temp(r["temp_c"])
        flags = []
        if prog and vmax < 0.95 * prog:
            if cur[-1] >= COMPLIANCE_A:
                flags.append(f"compliance stop at {vmax:.0f} of {prog:.0f} V")
            else:
                flags.append(f"incomplete scan: {vmax:.0f} of {prog:.0f} V")
        if i500 is not None and i500 >= IV_GRADE_A_LIMIT:
            flags.append(f"I(500 V) {i500 * 1e6:.0f} µA")
        out.append({"name": r["module_name"], "date": r["date_test"], "temp": t,
                    "cold": t is not None and t < -30, "v": vs, "i": cur,
                    "vmax": vmax, "program_v": prog, "i500": i500, "flags": flags})
    return out


T_ROOM_C, T_COLD_C = 20.0, -40.0   # nominal room / cold test temperatures
E_EFF_EV, K_B_EV = 1.21, 8.617e-5  # effective band gap for bulk leakage, Boltzmann const.


def bulk_scaling(t_from_c, t_to_c):
    """Expected bulk leakage-current ratio I(t_to)/I(t_from):
    I ~ T^2 exp(-E_eff / 2kT)."""
    t1, t2 = t_from_c + 273.15, t_to_c + 273.15
    return (t2 / t1) ** 2 * math.exp(-E_EFF_EV / (2 * K_B_EV) * (1 / t2 - 1 / t1))


def _num(v):
    return None if v is None else float(v)


def inspection_stats(rows):
    g = Counter((r["grade"] or "none") for r in rows)
    xy = [(abs(_num(r["x_offset_mu"])), abs(_num(r["y_offset_mu"]))) for r in rows
          if r["x_offset_mu"] is not None and r["y_offset_mu"] is not None]
    ang = [abs(_num(r["ang_offset_deg"])) for r in rows if r["ang_offset_deg"] is not None]
    return {"n": len(rows), "grades": dict(sorted(g.items())),
            "within_50um": sum(max(p) <= 50 for p in xy),
            "within_100um": sum(max(p) <= 100 for p in xy),
            "outside_100um": [r["name"] for r in rows
                              if r["x_offset_mu"] is not None and r["y_offset_mu"] is not None
                              and max(abs(_num(r["x_offset_mu"])),
                                      abs(_num(r["y_offset_mu"]))) > 100],
            "with_offsets": len(xy),
            "within_0.02deg": sum(a <= ANGLE_GOOD for a in ang),
            "within_0.04deg": sum(a <= ANGLE_LIMIT for a in ang),
            "with_angle": len(ang),
            "grade_c": [r["name"] for r in rows if (r["grade"] or "") == "C"]}


# Alignment diagnosis (provisional thresholds; the grading scheme only defines
# the 50 / 100 um and 0.02 / 0.04 deg tolerances):
#  - "suspect": a value 10x the good tolerance or more, or NaN — so far out
#    of the grading range that the MEASUREMENT or its entry should be checked
#    before reading it as a placement error.
#  - "shift": the mean offset of a set, when it is large against the tolerance.
OFFSET_SUSPECT, ANGLE_SUSPECT = 10 * 50, 10 * 0.02     # um, deg
SHIFT_MIN_N, SHIFT_OFFSET, SHIFT_ANGLE = 10, 20.0, 0.01  # assemblies, um, deg
POSITION_MIN_N, POSITION_SHIFT = 5, 30.0                 # assemblies, um


def alignment_diagnosis(rows):
    """Flags for one set of inspection rows (protomodules OR modules)."""
    suspect, clean = [], []
    for r in rows:
        vals = {k: (None if r[k] is None else _num(r[k]))
                for k in ("x_offset_mu", "y_offset_mu", "ang_offset_deg")}
        why = []
        if any(v is not None and v != v for v in vals.values()):
            why.append("NaN stored")
        for k, unit, lim in (("x_offset_mu", "um", OFFSET_SUSPECT),
                             ("y_offset_mu", "um", OFFSET_SUSPECT),
                             ("ang_offset_deg", "deg", ANGLE_SUSPECT)):
            v = vals[k]
            if v is not None and v == v and abs(v) >= lim:
                why.append(f"{k.split('_')[0]} = {v:.4g} {unit}")
        if why:
            suspect.append({"name": r["name"], "values": ", ".join(why)})
        else:
            clean.append((r, vals))
    out = {"suspect_measurements": suspect, "mean_offset": {}, "shifts": [],
           "positions": []}
    for k, label, lim, nd in (("x_offset_mu", "x_um", SHIFT_OFFSET, 1),
                              ("y_offset_mu", "y_um", SHIFT_OFFSET, 1),
                              ("ang_offset_deg", "angle_deg", SHIFT_ANGLE, 4)):
        v = [vals[k] for _, vals in clean if vals[k] is not None]
        if not v:
            continue
        mean = sum(v) / len(v)
        std = (sum((x - mean) ** 2 for x in v) / len(v)) ** 0.5
        out["mean_offset"][label] = {"mean": round(mean, nd), "std": round(std, nd),
                                     "n": len(v)}
        if len(v) >= SHIFT_MIN_N and abs(mean) >= lim and abs(mean) > 3 * std / len(v) ** 0.5:
            out["shifts"].append(f"mean {label.replace('_', ' [')}] = {mean:+.{nd}f} "
                                 f"over {len(v)} assemblies (std {std:.{nd}f})")
    groups = defaultdict(list)
    for r, vals in clean:
        if "tray" in r.keys() and r["tray"] is not None and r["position"] is not None:
            groups[(str(r["tray"]), str(r["position"]))].append(vals)
    for (tray, pos), items in groups.items():
        for k, label in (("x_offset_mu", "x"), ("y_offset_mu", "y")):
            v = [i[k] for i in items if i[k] is not None]
            if len(v) >= POSITION_MIN_N and abs(sum(v) / len(v)) >= POSITION_SHIFT:
                out["positions"].append({"tray": tray, "position": pos, "axis": label,
                                         "mean_um": round(sum(v) / len(v), 1), "n": len(v)})
    out["positions"] = sorted(out["positions"], key=lambda g: -abs(g["mean_um"]))[:6]
    return out


def analyze(data, start, end):
    mods = data["modules"]
    stages = Counter(stage_of(r) for r in mods)
    by_type = defaultdict(Counter)
    for r in mods:
        by_type[r["type"]][stage_of(r)] += 1
    grades = Counter(r["final_grade"] for r in mods if r["final_grade"])
    finished = stages["Graded"]
    halfway = len(mods) - finished - stages["Damaged"]
    steps = {r["step"]: (r["cur"], r["prev"]) for r in data["steps"]}
    iv = analyze_iv(data["iv"])
    cold = {c["name"]: c for c in analyze_iv(data["iv_cold"]) if c["i500"]}
    room = {c["name"]: c for c in analyze_iv(data["iv_room"]) if c["i500"]}
    pairs = [(n, room[n], cold[n]) for n in sorted(set(cold) & set(room))]
    ratios = sorted(c["i500"] / r["i500"] for _n, r, c in pairs if r["i500"] > 0)
    inprog = Counter(stage_of(r) for r in data["in_progress"])

    insp = inspection_stats

    graded = data["graded"]
    sub = {k: Counter(r[k] for r in graded if r[k])
           for k in ("proto_grade", "module_grade", "iv_grade", "readout_grade", "final_grade")}
    problems = []
    for r in graded:
        if r["final_grade"] not in FAIL_GRADES:
            continue
        failed = [f"{k.split('_')[0]} {r[k]}" for k in ("proto_grade", "module_grade",
                                                         "iv_grade", "readout_grade")
                  if r[k] in FAIL_GRADES]
        problems.append({"module": r["module_name"], "final": r["final_grade"],
                         "failed_subgrades": failed, "bad_cells": r["count_bad_cells"],
                         "dead": r["dead"], "noisy": r["noisy"],
                         "i_at_ref_uA": (round(float(r["i_at_ref_a"]) * 1e6, 2)
                                         if r["i_at_ref_a"] is not None else None),
                         "reason": (r["final_grade_reason"] or "").strip()[:80]})

    env = {}
    for r in data["temp_hum"]:
        e = env.setdefault(r["loc"], {"temp": [], "rh": []})
        if r["temp"] is not None:
            e["temp"].append(r["temp"])
        if r["rh"] is not None:
            e["rh"].append(r["rh"])

    def stats(xs, nd=1):
        return ({"mean": round(sum(xs) / len(xs), nd), "min": round(min(xs), nd),
                 "max": round(max(xs), nd)} if xs else None)

    parts = defaultdict(lambda: defaultdict(list))
    for r in data["particles"]:
        for col in ("p500", "p1000", "p5000"):
            if r[col] is not None:
                parts[r["loc"]][col].append(r[col])

    i500_cold = sorted(c["i500"] for c in iv if c["cold"] and c["i500"] is not None)
    i500_room = sorted(c["i500"] for c in iv if not c["cold"] and c["i500"] is not None)

    def median(xs):
        return xs[len(xs) // 2] if xs else None

    return {
        "period": {"start": start.isoformat(), "end": end.isoformat(),
                   "days": (end - start).days + 1},
        "modules_assembled": len(mods),
        "finished_graded": finished,
        "half_way": halfway,
        "damaged": stages["Damaged"],
        "by_stage": {s: stages[s] for s in STAGES + ["Damaged"] if stages[s]},
        "by_type": {t: {"assembled": sum(c.values()), "finished": c["Graded"],
                        "half_way": sum(c.values()) - c["Graded"] - c["Damaged"]}
                    for t, c in sorted(by_type.items(), key=lambda kv: -sum(kv[1].values()))},
        "final_grades": {g: grades[g] for g in GRADES if grades[g]},
        "grade_f_modules": [r["module_name"] for r in mods if r["final_grade"] == "F"],
        "steps_this_vs_previous_period": {s: {"this": steps.get(s, (0, 0))[0],
                                              "previous": steps.get(s, (0, 0))[1]} for s in STEPS},
        "lab_in_progress_last_90_days": {"total": sum(inprog.values()),
                                         **{s: inprog[s] for s in STAGES if inprog[s]}},
        "iv": {
            "tests": data["iv_count"]["tests"], "modules": len(iv),
            "cold_curves": sum(c["cold"] for c in iv),
            "median_i500_uA_cold": round(median(i500_cold) * 1e6, 3) if i500_cold else None,
            "median_i500_uA_room": round(median(i500_room) * 1e6, 3) if i500_room else None,
            "flagged": [{"module": c["name"], "issues": c["flags"]} for c in iv if c["flags"]],
            "cold_vs_room": {
                "modules_with_both": len(pairs),
                "median_cold_over_room": (round(ratios[len(ratios) // 2], 4) if ratios
                                          else None),
                "expected_bulk_scaling": round(bulk_scaling(T_ROOM_C, T_COLD_C), 5),
            },
        },
        "testing": {
            "pedestal_runs": data["ped_count"]["runs"],
            "pedestal_modules": data["ped_count"]["modules"],
            "modules_graded": len(graded),
            "grades": {k: {g: c[g] for g in GRADES if c[g]} for k, c in sub.items()},
            "grade_c_or_f": problems,
            # exact counts for the model: the list above is shortened before it is
            # handed over, and a shortened list invites guessing
            "grade_c_or_f_counts": {
                "modules": len(problems),
                "by_final_grade": dict(Counter(p["final"] for p in problems)),
                "by_failed_subgrade": dict(Counter(
                    f.split()[0] for p in problems for f in p["failed_subgrades"])),
                "note": "a module can fail more than one sub-grade; names beyond the "
                        "listed ones are in the PDF — do not name or characterise "
                        "modules that are not listed",
            },
        },
        "alignment": {"protomodules_sensor_wrt_baseplate": insp(data["proto_inspect"]),
                      "modules_pcb_wrt_baseplate": insp(data["module_inspect"])},
        "environment": {
            "temperature_C": {loc: stats(e["temp"]) for loc, e in sorted(env.items())},
            "humidity_pct": {loc: stats(e["rh"]) for loc, e in sorted(env.items())},
            "particles_per_m3_hourly": {
                loc: {SIZES[c]: stats(v, 0) for c, v in cols.items()}
                for loc, cols in sorted(parts.items())},
        },
        "_iv_curves": iv,  # for drawing; dropped from the JSON summary
        "_iv_pairs": pairs,
    }


# ----------------------------------------
# Drawing: 16:9 slides in the style of the lab's lecture deck (white slides,
# serif titles in deep blue, sans body, light-blue cards and outlined labels).
# Layout is written on a 1600 x 900 px grid, like the deck; font sizes are px.
# ----------------------------------------
W, H = 1600, 900
FIGSIZE = (W / 120, H / 120)          # 13.33 x 7.5 in
ASSETS = os.path.join(HERE, "assets")
FONT_FILES = {"serif": "DMSerifDisplay-Regular.ttf", "sans": "SourceSans3-Regular.ttf",
              "semi": "SourceSans3-Semibold.ttf", "bold": "SourceSans3-Bold.ttf"}
FONTS = {}
SLIDES = ["title", "at a glance", "production", "production by day", "IV curves",
          "IV flagged scans", "grades per module", "what failed", "alignment accuracy",
          "alignment distributions", "temperature and humidity", "particle counts",
          "backup", "backup: alignment outliers"]


def _px(v):
    """Font size on the 1600 px grid -> points (the page is 960 pt wide)."""
    return v * 0.6


def _setup():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib import font_manager as fm
    from matplotlib.font_manager import FontProperties
    for key, name in FONT_FILES.items():
        path = os.path.join(ASSETS, "fonts", name)
        FONTS[key] = (FontProperties(fname=path) if os.path.exists(path) else
                      FontProperties(family="DejaVu Serif" if key == "serif" else "DejaVu Sans",
                                     weight="normal" if key == "sans" else "bold"))
    family = "DejaVu Sans"
    reg = os.path.join(ASSETS, "fonts", FONT_FILES["sans"])
    if os.path.exists(reg):
        fm.fontManager.addfont(reg)
        family = FontProperties(fname=reg).get_name()
    plt.rcParams.update({
        "font.family": family, "font.size": _px(17), "pdf.fonttype": 42,
        "axes.edgecolor": AXIS, "axes.labelcolor": INK, "axes.labelsize": _px(19),
        "text.color": INK, "xtick.color": MUTED, "ytick.color": MUTED,
        "xtick.labelsize": _px(16), "ytick.labelsize": _px(16),
        "axes.spines.top": False, "axes.spines.right": False, "axes.grid": True,
        "grid.color": "#edf1f7", "grid.linewidth": 0.8, "legend.frameon": False,
        "axes.axisbelow": True,   # grid behind bars, never striped across them
        "legend.fontsize": _px(16),
    })
    return plt


def _t(fig, x, y, s, kind="sans", size=19, color=None, **kw):
    fp = FONTS[kind].copy()
    fp.set_size(_px(size))
    kw.setdefault("va", "top")
    return fig.text(x / W, 1 - y / H, s, fontproperties=fp, color=color or INK, **kw)


def _rect(fig, x, y, w, h, color, r=0, z=-1):
    from matplotlib.patches import FancyBboxPatch, Rectangle
    xy, ww, hh = (x / W, 1 - (y + h) / H), w / W, h / H
    if r:
        p = FancyBboxPatch(xy, ww, hh, boxstyle=f"round,pad=0,rounding_size={r / W}",
                           mutation_aspect=W / H, transform=fig.transFigure,
                           facecolor=color, edgecolor="none", zorder=z)
    else:
        p = Rectangle(xy, ww, hh, transform=fig.transFigure, facecolor=color,
                      edgecolor="none", zorder=z)
    fig.add_artist(p)


def _pill(fig, x, y, s, size=18, ha="left"):
    return _t(fig, x, y, s, "sans", size, TITLE, ha=ha,
              bbox=dict(boxstyle="round,pad=0.32,rounding_size=0.45", fc="white", ec=LINE, lw=1.3))


def _wrap(s, width_px, size):
    import textwrap
    return "\n".join(textwrap.wrap(str(s), max(8, int(width_px / (size * 0.48)))))


def _stat(fig, x, y, value, label, w=240, vsize=46, lsize=18, color=None):
    _t(fig, x, y, str(value), "serif", vsize, color or TITLE)
    _t(fig, x, y + vsize * 1.2, _wrap(label, w, lsize), "sans", lsize, MUTED, linespacing=1.25)


def _table(fig, x, y, w, header, rows, widths=None, size=18, row_h=None):
    """Deck-style table: blue header, striped rows, first column left-aligned.
    Returns the y (px) just below it."""
    from matplotlib.lines import Line2D
    n = len(header)
    widths = widths or [1 / n] * n
    row_h = row_h or size * 1.9
    lefts = [x + w * sum(widths[:i]) for i in range(n)]

    def cell(i, yc, s, kind, color):
        cw = w * widths[i]
        s = "" if s is None else str(s)
        maxc = max(3, int((cw - 18) / (size * 0.5)))
        if len(s) > maxc:
            s = s[:maxc - 1] + "…"
        if i == 0:
            _t(fig, lefts[i] + 10, yc, s, kind, size, color, va="center", ha="left")
        else:
            _t(fig, lefts[i] + cw / 2, yc, s, kind, size, color, va="center", ha="center")

    _rect(fig, x, y, w, row_h, TITLE, z=0)
    for i, h in enumerate(header):
        cell(i, y + row_h / 2, h, "semi", "white")
    for r, row in enumerate(rows):
        top = y + row_h * (r + 1)
        if r % 2:
            _rect(fig, x, top, w, row_h, TINT, z=0)
        fig.add_artist(Line2D([x / W, (x + w) / W], [1 - (top + row_h) / H] * 2,
                              transform=fig.transFigure, color=RULE, lw=0.8))
        for i, v in enumerate(row):
            cell(i, top + row_h / 2, v, "sans", INK)
    return y + row_h * (len(rows) + 1)


def _axes(fig, x, y, w, h, title=None, title_x=None):
    ax = fig.add_axes([x / W, 1 - (y + h) / H, w / W, h / H])
    ax.patch.set_alpha(0)
    if title:
        _t(fig, title_x if title_x is not None else x, y - 14, title, "semi", 21, TITLE,
           va="bottom")
    return ax


def _empty(ax, msg="No data in this period."):
    ax.set_axis_off()
    ax.text(0.5, 0.5, msg, transform=ax.transAxes, ha="center", va="center", color=MUTED,
            fontsize=_px(20))


def _change(cur, prev):
    if not prev:
        return "new" if cur else "–"
    d = cur - prev
    return f"{'+' if d >= 0 else ''}{d} ({d / prev:+.0%})"


def _date_axis(ax, days):
    import matplotlib.dates as mdates
    n = len(days)
    step = 1 if n <= 10 else 2 if n <= 20 else 7 if n <= 70 else 30
    ax.xaxis.set_major_locator(mdates.DayLocator(interval=step) if step < 30
                               else mdates.MonthLocator())
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%b %d" if step < 30 else "%b %Y"))
    first = datetime.combine(days[0], datetime.min.time())
    last = datetime.combine(days[-1], datetime.min.time())
    ax.set_xlim(first - timedelta(hours=14), last + timedelta(hours=14))
    ax.grid(axis="x", visible=False)


class Deck:
    def __init__(self, plt, pdf, label, total):
        self.plt, self.pdf, self.label, self.total, self.page = plt, pdf, label, total, 0

    def slide(self, title, section=None, caption=None):
        fig = self.plt.figure(figsize=FIGSIZE)
        fig.patch.set_facecolor("white")
        self.page += 1
        if title:
            _t(fig, 64, 38, title, "serif", 50, TITLE)
        if section:
            _pill(fig, 1536, 50, section, 18, ha="right")
        if caption is None:
            caption = f"TTU MAC Report {self.label}"
        if caption:
            _t(fig, 64, 880, _wrap(caption, 1380, 15), "sans", 15, MUTED, va="bottom")
        if self.page > 1:
            _t(fig, 1572, 882, str(self.page), "sans", 16, "#9aa1ad", ha="right", va="bottom")
        _rect(fig, 0, H - 4, W * self.page / self.total, 4, LINE)
        return fig

    def save(self, fig):
        self.pdf.savefig(fig)
        self.plt.close(fig)


def highlights(s):
    """Plain-language bullets for the summary slide, from the numbers only."""
    out = []
    days = s["period"]["days"]
    st = s["steps_this_vs_previous_period"]["Modules assembled"]
    diff = st["this"] - st["previous"]
    out.append(f"{s['modules_assembled']} modules assembled, {'+' if diff >= 0 else ''}{diff} "
               f"vs the previous {days} day{'s' if days > 1 else ''}.")
    if s["modules_assembled"]:
        out.append(f"{s['finished_graded']} finished and graded, {s['half_way']} still half-way.")
    t = s["testing"]
    bad = t["grade_c_or_f"]
    if bad:
        c = Counter(f.split()[0] for p in bad for f in p["failed_subgrades"])
        stages = ", ".join(f"{'IV' if k == 'iv' else k} {v}" for k, v in c.most_common(3))
        out.append(f"{len(bad)} of {t['modules_graded']} graded modules are C/D/F"
                   + (f" (failing stage: {stages})." if stages else "."))
    elif t["modules_graded"]:
        out.append(f"All {t['modules_graded']} modules graded in the period are A or B.")
    fl = s["iv"]["flagged"]
    if fl:
        names = ", ".join(f["module"] for f in fl[:3]) + (" …" if len(fl) > 3 else "")
        out.append(f"{len(fl)} IV scan{'s' if len(fl) > 1 else ''} flagged for the operator: {names}.")
    al = s["alignment"]
    outs = al["protomodules_sensor_wrt_baseplate"]["outside_100um"] + \
        al["modules_pcb_wrt_baseplate"]["outside_100um"]
    if outs:
        out.append(f"{len(outs)} assembl{'ies' if len(outs) > 1 else 'y'} outside 100 µm: "
                   + ", ".join(outs[:3]) + (" …" if len(outs) > 3 else "") + ".")
    elif al["modules_pcb_wrt_baseplate"]["with_offsets"]:
        out.append("Every inspected assembly is within 100 µm.")
    env = s["environment"]
    rh = [v for v in env["humidity_pct"].values() if v]
    if rh:
        line = f"Humidity {min(v['min'] for v in rh):.0f}–{max(v['max'] for v in rh):.0f}% across rooms"
        p05 = [sz[SIZES["p500"]]["max"] for sz in env["particles_per_m3_hourly"].values()
               if sz.get(SIZES["p500"])]
        if p05:
            line += f"; particle peak {max(p05):,.0f}/m³ (≥0.5 µm, hourly)"
        out.append(line + ".")
    return [b[:-1] if b.endswith("….") else b for b in out[:6]]


# ---------------- slides ----------------
def s_title(d, s, generated):
    plt = d.plt
    fig = d.slide(None, caption="")
    for name, x, left in (("ttu_logo.png", 32, True), ("lab_logo.png", 1568, False)):
        path = os.path.join(ASSETS, name)
        if os.path.exists(path):
            img = plt.imread(path)
            h = 118
            w = h * img.shape[1] / img.shape[0]
            ax = fig.add_axes([(x if left else x - w) / W, 1 - (26 + h) / H, w / W, h / H])
            ax.imshow(img)
            ax.set_axis_off()
    p = s["period"]
    _t(fig, 800, 300, "TTU MAC Report", "serif", 80, INK, ha="center")
    _t(fig, 800, 410, f"{p['start']} to {p['end']}", "sans", 32, TITLE, ha="center")
    _t(fig, 800, 540, "Dobby", "sans", 40, INK, ha="center")
    _t(fig, 800, 605, f"Generated {generated:%Y-%m-%d %H:%M}", "sans", 32, MUTED, ha="center")
    d.save(fig)


def s_glance(d, s):
    fig = d.slide("At a Glance")
    days = s["period"]["days"]
    steps = s["steps_this_vs_previous_period"]
    t, iv = s["testing"], s["iv"]
    pa = s["alignment"]["protomodules_sensor_wrt_baseplate"]
    ma = s["alignment"]["modules_pcb_wrt_baseplate"]
    grades = " · ".join(f"{g} {n}" for g, n in s["final_grades"].items())
    cards = [
        (s["modules_assembled"], "modules assembled",
         f"previous {days} day{'s' if days > 1 else ''}: {steps['Modules assembled']['previous']}"),
        (s["finished_graded"], "finished (graded)", grades or "none graded yet"),
        (s["half_way"], "half-way (not graded yet)",
         f"lab-wide in progress: {s['lab_in_progress_last_90_days']['total']}"),
        (iv["modules"], "modules IV-tested", f"{len(iv['flagged'])} scans flagged"),
        (len(t["grade_c_or_f"]), "graded C, D or F", f"of {t['modules_graded']} graded in the period"),
        (f"{ma['within_100um']}/{ma['with_offsets']}" if ma["with_offsets"] else "–",
         "PCB within 100 µm",
         f"sensor: {pa['within_100um']}/{pa['with_offsets']}" if pa["with_offsets"]
         else "no sensor inspections"),
    ]
    cw, ch, gap, x0, y0 = 300, 300, 24, 64, 150
    for k, (v, lab, sub) in enumerate(cards):
        x, y = x0 + (k % 3) * (cw + gap), y0 + (k // 3) * (ch + gap)
        _rect(fig, x, y, cw, ch, TINT, r=16)
        _t(fig, x + 28, y + 28, str(v), "serif", 64, TITLE)
        _t(fig, x + 28, y + 130, _wrap(lab, cw - 56, 23), "semi", 23, INK, linespacing=1.2)
        _t(fig, x + 28, y + ch - 28, _wrap(sub, cw - 56, 18), "sans", 18, MUTED, va="bottom")
    hx = x0 + 3 * (cw + gap) + 20
    hw, hh = 1536 - hx, 2 * ch + gap
    _rect(fig, hx, y0, hw, hh, TINT, r=12)
    _rect(fig, hx, y0, 5, hh, TITLE, z=0)
    _t(fig, hx + 32, y0 + 26, "Highlights", "serif", 34, TITLE)
    y = y0 + 96
    for b in highlights(s):
        txt = _wrap(b, hw - 80, 19)
        _t(fig, hx + 32, y + 4, "■", "sans", 13, TITLE)
        _t(fig, hx + 54, y, txt, "sans", 19, INK, linespacing=1.3)
        y += (txt.count("\n") + 1) * 19 * 1.3 + 18
    d.save(fig)


def s_production(d, s):
    fig = d.slide("Production: Modules Assembled", "Production",
                  caption="Modules selected by assembly date. Finished = has a final grade; "
                  "half-way = not graded yet.")
    for k, (v, lab) in enumerate(((s["modules_assembled"], "modules assembled"),
                                  (s["finished_graded"], "finished (graded)"),
                                  (s["half_way"], "half-way"))):
        _stat(fig, 64 + k * 230, 150, v, lab, w=200, vsize=58, lsize=19)
    _pill(fig, 64, 330, "By module type")
    rows = [[t, v["assembled"], v["finished"], v["half_way"]] for t, v in s["by_type"].items()]
    yb = _table(fig, 64, 378, 640, ["Type", "Assembled", "Finished", "Half-way"], rows[:8],
                [0.37, 0.21, 0.21, 0.21], size=20)
    lab = s["lab_in_progress_last_90_days"]["total"]
    note = (f"Lab-wide, {lab} module{'s' if lab != 1 else ''} assembled within 90 days of the "
            "period end {} still in progress (not graded yet).".format("are" if lab != 1 else "is"))
    if s["damaged"]:
        note += f" {s['damaged']} marked damaged."
    _t(fig, 64, yb + 26, _wrap(note, 640, 18), "sans", 18, MUTED, linespacing=1.3)

    names = [st for st in STAGES + ["Damaged"] if s["by_stage"].get(st)]
    ax = _axes(fig, 1010, 190, 500, 580, "Where the period's modules are now", title_x=790)
    if names:
        vals = [s["by_stage"][n] for n in names]
        colors = [GREEN if n == "Graded" else RED if n == "Damaged" else LINE for n in names]
        bars = ax.barh(names[::-1], vals[::-1], color=colors[::-1], height=0.62)
        ax.bar_label(bars, padding=4, fontsize=_px(18), color=INK)
        ax.set_xlim(0, max(vals) * 1.15)
        ax.set_xlabel("modules")
        ax.tick_params(axis="y", labelsize=_px(18), labelcolor=INK, length=0)
        ax.grid(axis="y", visible=False)
    else:
        _empty(ax, "No modules assembled in this period.")
    d.save(fig)


def s_daily(d, s, data, start, end):
    fig = d.slide("Production: Day by Day", "Production")
    days = [start + timedelta(days=k) for k in range((end - start).days + 1)]
    ax = _axes(fig, 130, 200, 820, 560, "Modules assembled per day, by type")
    per = defaultdict(Counter)
    for r in data["modules"]:
        per[r["type"]][r["assembled"]] += 1
    if per:
        bottom = [0] * len(days)
        xs = [datetime.combine(dd, datetime.min.time()) for dd in days]
        for k, (t, cnt) in enumerate(sorted(per.items(), key=lambda kv: -sum(kv[1].values()))):
            vals = [cnt[dd] for dd in days]
            ax.bar(xs, vals, bottom=bottom, color=TYPE_COLORS[k % len(TYPE_COLORS)], label=t,
                   width=0.75 if len(days) > 1 else 0.4)
            bottom = [b + v for b, v in zip(bottom, vals)]
        ax.legend(loc="upper left", ncol=3)
        ax.set_ylim(0, max(bottom) * 1.3 + 1)
        ax.set_ylabel("modules")
        _date_axis(ax, days)
    else:
        _empty(ax, "No modules assembled in this period.")
    n = s["period"]["days"]
    _t(fig, 1030, 186, f"Activity vs the previous {n} day{'s' if n > 1 else ''}", "semi", 21,
       TITLE, va="bottom")
    steps = s["steps_this_vs_previous_period"]
    rows = [[st, v["this"], v["previous"], _change(v["this"], v["previous"])]
            for st, v in steps.items()]
    yb = _table(fig, 1030, 200, 506, ["Step", "This", "Prev.", "Change"], rows,
                [0.46, 0.13, 0.14, 0.27], size=17)
    _t(fig, 1030, yb + 18, _wrap("Distinct modules (or protomodules) with that step dated in "
                                 "the period.", 506, 16), "sans", 16, MUTED, linespacing=1.3)
    d.save(fig)


def s_iv(d, s):
    iv, info = s["_iv_curves"], s["iv"]
    fig = d.slide("IV Curves", "IV", caption="One curve per module: its latest IV test in the "
                  "period, cold (< −30 °C) preferred. Standard lab axes.")
    ax = _axes(fig, 150, 150, 960, 620)
    if iv:
        for c in iv:
            if not c["flags"]:
                ax.plot(c["v"], [max(i, IV_YMIN) for i in c["i"]], lw=0.9, alpha=0.55,
                        color=BLUE if c["cold"] else ORANGE)
        for c in iv:
            if c["flags"]:
                ax.plot(c["v"], [max(i, IV_YMIN) for i in c["i"]], lw=2, color=RED)
                ax.annotate(c["name"], (c["v"][-1], max(c["i"][-1], IV_YMIN)), fontsize=_px(14),
                            color=RED, xytext=(4, 3), textcoords="offset points")
        ax.set_yscale("log")
        ax.set_ylim(IV_YMIN, IV_YMAX)
        ax.set_xlim(0, IV_XMAX)
        ax.axhline(IV_GRADE_A_LIMIT, color=MUTED, lw=0.9, ls="--")
        ax.text(12, IV_GRADE_A_LIMIT * 1.3, "100 µA: grade A limit at 500 V", fontsize=_px(15),
                color=MUTED)
        ax.set_xlabel("Bias voltage [V]")
        ax.set_ylabel("Leakage current [A]")
        from matplotlib.lines import Line2D
        ax.legend(handles=[Line2D([], [], color=BLUE, label=f"cold ({info['cold_curves']})"),
                           Line2D([], [], color=ORANGE,
                                  label=f"room temperature ({len(iv) - info['cold_curves']})"),
                           Line2D([], [], color=RED, lw=2,
                                  label=f"flagged ({len(info['flagged'])})")],
                  loc="lower right", ncol=3, framealpha=0.9, frameon=True, edgecolor=RULE)
    else:
        _empty(ax, "No IV tests in this period.")
    x = 1190
    _stat(fig, x, 160, info["tests"], "IV tests in the period", w=320, vsize=46)
    _stat(fig, x, 300, info["modules"], "modules tested", w=320, vsize=46)
    _stat(fig, x, 440, len(info["flagged"]), "scans flagged", w=320, vsize=46,
          color=RED if info["flagged"] else None)
    med = []
    if info["median_i500_uA_cold"] is not None:
        med.append(f"cold: {info['median_i500_uA_cold']:.3g} µA")
    if info["median_i500_uA_room"] is not None:
        med.append(f"room T: {info['median_i500_uA_room']:.3g} µA")
    if med:
        _pill(fig, x, 590, "Median I(500 V)")
        _t(fig, x, 640, "\n".join(med), "sans", 21, INK, linespacing=1.4)
    d.save(fig)


def s_iv_flags(d, s):
    iv, info = s["_iv_curves"], s["iv"]
    fig = d.slide("IV: Cold vs Room Temperature, Flagged Scans", "IV",
                  caption="Left: each module's latest cold (< −30 °C) and room-temperature "
                  "scans; red = flagged in either. Flagged: scan stopped short of its programmed "
                  "voltage (compliance stop if the last current ≥ 0.5 mA), or I(500 V) ≥ 100 µA. "
                  "Operator to confirm.")
    pairs = s["_iv_pairs"]
    cvr = info["cold_vs_room"]
    ax = _axes(fig, 150, 200, 540, 540,
               f"I(500 V): cold vs room temperature ({len(pairs)} modules)", title_x=64)
    if pairs:
        lo, hi = IV_YMIN, IV_YMAX
        ax.plot([lo, hi], [lo, hi], color=MUTED, lw=1, ls="--", label="cold = room")
        k = cvr["expected_bulk_scaling"]
        ax.plot([lo, hi], [lo * k, hi * k], color=MUTED, lw=1.2, ls=":",
                label=f"bulk scaling 20 → −40 °C (×{k:.2g})")
        ax.axhline(IV_GRADE_A_LIMIT, color=AXIS, lw=0.9)
        ax.axvline(IV_GRADE_A_LIMIT, color=AXIS, lw=0.9)
        ok = [(r["i500"], c["i500"]) for _n, r, c in pairs if not (r["flags"] or c["flags"])]
        bad = [(n, r["i500"], c["i500"]) for n, r, c in pairs if r["flags"] or c["flags"]]
        if ok:
            ax.scatter(*zip(*ok), s=22, color=BLUE, alpha=0.75, zorder=3,
                       label=f"modules ({len(ok)})")
        for n, x, y in bad:
            ax.scatter([x], [y], s=34, color=RED, zorder=4)
            right = x > 3e-5   # near the right edge: label on the left of the point
            ax.annotate(n, (x, y), fontsize=_px(13), color=RED, xytext=(-5 if right else 5, 3),
                        textcoords="offset points", ha="right" if right else "left")
        ax.set_xscale("log")
        ax.set_yscale("log")
        ax.set_xlim(lo, hi)
        ax.set_ylim(lo, hi)
        ax.set_aspect("equal")
        ax.set_xlabel("I(500 V), room temperature [A]")
        ax.set_ylabel("I(500 V), cold [A]")
        ax.legend(loc="upper left", fontsize=_px(14))
        if cvr["median_cold_over_room"] is not None:
            ax.text(0.97, 0.04, f"median cold / room = {cvr['median_cold_over_room']:.2g}",
                    transform=ax.transAxes, ha="right", fontsize=_px(15), color=MUTED)
    else:
        _empty(ax, "No module has both a cold and a room-temperature\nscan reaching 500 V "
               "in this period.")
    rows = [[c["name"], c["date"].isoformat(),
             "cold" if c["cold"] else (f"{c['temp']:g} °C" if c["temp"] is not None else "?"),
             "; ".join(c["flags"])] for c in iv if c["flags"]]
    _t(fig, 780, 186, f"Flagged scans ({len(rows)})", "semi", 21, TITLE, va="bottom")
    if rows:
        yb = _table(fig, 780, 200, 756, ["Module", "Date", "T", "Issue"], rows[:13],
                    [0.25, 0.15, 0.08, 0.52], size=17)
        if len(rows) > 13:
            _t(fig, 780, yb + 12, f"+{len(rows) - 13} more", "sans", 16, MUTED)
    else:
        _t(fig, 780, 220, _wrap("None: every scan reached its programmed voltage and stayed "
                                "under 100 µA at 500 V." if iv else "No IV tests in this period.",
                                700, 20), "sans", 20, MUTED, linespacing=1.3)
    d.save(fig)


GRID_ROWS = [("proto_grade", "Proto (sensor)"), ("module_grade", "Module (hexaboard)"),
             ("iv_grade", "IV"), ("readout_grade", "Readout"), (None, ""),
             ("final_grade", "Final")]


def _grade_grid(ax, graded):
    """One column per module, one row per grading stage, so a column reads down
    one module. Columns in assembly-date order, oldest on the left; dates on top,
    C/D/F modules named underneath."""
    import numpy as np
    from matplotlib.colors import ListedColormap
    from matplotlib.patches import Patch
    order = {g: k for k, g in enumerate(GRADES)}

    def key(r):
        return (r["assembled"] is None, r["assembled"] or date.min, r["module_name"])

    mods = sorted(graded, key=key)
    n = len(mods)
    grid = np.full((len(GRID_ROWS), n), np.nan)
    for j, r in enumerate(mods):
        for i, (k, _) in enumerate(GRID_ROWS):
            if k:
                grid[i, j] = order.get(r[k], len(GRADES))
    cmap = ListedColormap([GRADE_COLORS[g] for g in GRADES] + [GRADE_COLORS[None]])
    cmap.set_bad("white")
    ax.imshow(np.ma.masked_invalid(grid), aspect="auto", cmap=cmap, vmin=-0.5,
              vmax=len(GRADES) + 0.5, interpolation="nearest")
    ax.grid(False)
    for side in ("top", "right", "left", "bottom"):
        ax.spines[side].set_visible(False)
    ax.set_yticks([i for i, (k, _) in enumerate(GRID_ROWS) if k])
    ax.set_yticklabels([name for k, name in GRID_ROWS if k])
    ax.tick_params(axis="y", length=0, labelsize=_px(19), labelcolor=INK)
    if n <= 150:  # thin white gaps so neighbouring modules stay distinguishable
        for j in range(1, n):
            ax.axvline(j - 0.5, color="white", lw=0.6 if n <= 60 else 0.3)
    # assembly dates along the top: a tick where a new day starts, thinned so labels
    # never collide; faint day boundaries when there are few enough days to show
    starts = [j for j, r in enumerate(mods)
              if j == 0 or r["assembled"] != mods[j - 1]["assembled"]]
    if len({r["assembled"] for r in mods}) <= 40:
        for j in starts[1:]:
            ax.axvline(j - 0.5, color=INK, lw=0.8, alpha=0.55)
    years = {r["assembled"].year for r in mods if r["assembled"]}
    fmt = "%b %d" if len(years) <= 1 else "%Y-%m-%d"   # show the year when it changes
    ticks, last = [], None
    for j in starts:
        if last is None or j - last >= max(1, n * (0.055 if len(years) <= 1 else 0.085)):
            ticks.append(j)
            last = j
    top = ax.secondary_xaxis("top")
    top.set_xticks(ticks)
    top.set_xticklabels([format(mods[j]["assembled"], fmt) if mods[j]["assembled"] else "no date"
                         for j in ticks], fontsize=_px(14), color=MUTED, ha="left")
    top.tick_params(length=4, color=AXIS, pad=2)
    top.spines["top"].set_visible(False)
    named = list(enumerate(r["module_name"] for r in mods))
    if n > 30:
        named = [(j, r["module_name"]) for j, r in enumerate(mods)
                 if r["final_grade"] in FAIL_GRADES]
    if len(named) > 25:
        named = []
    ax.set_xticks([j for j, _ in named])
    ax.set_xticklabels([nm for _, nm in named], rotation=90, fontsize=_px(13))
    ax.tick_params(axis="x", length=0)
    ax.set_xlim(-0.5, n - 0.5)
    finals = Counter(r["final_grade"] for r in mods)
    ax.legend(handles=[Patch(color=GRADE_COLORS[g], label=f"{g} ({finals[g]})") for g in GRADES]
              + [Patch(color=GRADE_COLORS[None], label="no grade / other")], loc="lower right",
              bbox_to_anchor=(1, 1.16), ncol=6, handlelength=1, columnspacing=1)


def s_grid(d, s, data):
    t = s["testing"]
    fig = d.slide("Testing Results: Grades per Module", "Testing",
                  caption="Each column is one module (its latest grading run in the period), "
                  "in assembly-date order: oldest on the left, newest on the right. Read down a "
                  "column to see which stage set its grade.")
    _t(fig, 64, 196, "Final grade and subgrades, by assembly date →", "semi", 21, TITLE,
       va="bottom")
    ax = _axes(fig, 300, 250, 1236, 290)
    if t["modules_graded"]:
        _grade_grid(ax, data["graded"])
    else:
        _empty(ax, "No modules graded in this period.")
    finals = t["grades"]["final_grade"]
    y = 680
    _stat(fig, 64, y, t["modules_graded"], "modules graded", w=170, vsize=46)
    for k, g in enumerate(GRADES):
        _stat(fig, 300 + k * 170, y, finals.get(g, 0), f"final {g}", w=150, vsize=46,
              color=GRADE_COLORS[g])
    _stat(fig, 1180, y, t["pedestal_runs"], f"pedestal runs on {t['pedestal_modules']} modules",
          w=340, vsize=46)
    d.save(fig)


def s_failures(d, s, data):
    t = s["testing"]
    fig = d.slide("Testing Results: What Failed", "Testing",
                  caption="Failed subgrades are those at C, D or F. Bad cells from the grading "
                  "record (dead / noisy shown). I at ref = leakage at the reference voltage.")
    ax = _axes(fig, 130, 200, 460, 540, "Bad cells per module")
    vals = [r["count_bad_cells"] for r in data["graded"] if r["count_bad_cells"] is not None]
    if vals:
        hi = max(vals)
        ax.hist(vals, bins=range(0, hi + 2) if hi < 40 else 30, color=BLUE, alpha=0.75,
                align="left")
        if hi >= 40:
            ax.set_yscale("log")
        ax.set_xlabel("bad cells")
        ax.set_ylabel("modules")
        ax.text(0.97, 0.96, f"median {sorted(vals)[len(vals) // 2]}, max {hi}",
                transform=ax.transAxes, ha="right", va="top", fontsize=_px(16), color=MUTED)
    else:
        _empty(ax)

    def cur(p):
        v = p["i_at_ref_uA"]
        return "–" if v is None else f"{v:,.3g}" if v < 100 else f"{v:,.0f}"

    probs = t["grade_c_or_f"]
    _t(fig, 680, 186, f"Modules graded C, D or F ({len(probs)})", "semi", 21, TITLE,
       va="bottom")
    with_reason = any(p["reason"] for p in probs)
    rows = [[p["module"], p["final"], ", ".join(p["failed_subgrades"]) or "–",
             f"{p['bad_cells'] if p['bad_cells'] is not None else '–'} "
             f"({p['dead'] or 0}/{p['noisy'] or 0})", cur(p)]
            + ([p["reason"]] if with_reason else []) for p in probs]
    if rows:
        header = ["Module", "Final", "Failed subgrades", "Bad (dead/noisy)", "I at ref [µA]"]
        widths = [0.24, 0.09, 0.27, 0.2, 0.2]
        if with_reason:
            header.append("Reason")
            widths = [0.2, 0.07, 0.2, 0.16, 0.14, 0.23]
        yb = _table(fig, 680, 200, 856, header, rows[:13], widths, size=17)
        if len(rows) > 13:
            _t(fig, 680, yb + 12, f"+{len(rows) - 13} more", "sans", 16, MUTED)
    else:
        _t(fig, 680, 220, "None: every module graded in this period is A or B."
           if t["modules_graded"] else "No modules graded in this period.", "sans", 20, MUTED)
    d.save(fig)


def _accuracy_plot(ax, protos, mods, legend_outside=False):
    """The inspection 'accuracy plot', with every inspection of the period:
    offsets w.r.t. the baseplate, 50 / 100 um boxes and the angle gauge."""
    import numpy as np
    from matplotlib.patches import Rectangle
    ax.add_patch(Rectangle((-120, -120), 240, 240, facecolor="pink", edgecolor="none", zorder=0))
    ax.add_patch(Rectangle((-OFFSET_LIMIT, -OFFSET_LIMIT), 2 * OFFSET_LIMIT, 2 * OFFSET_LIMIT,
                           facecolor="white", edgecolor="red", lw=1.5, zorder=1))
    ax.add_patch(Rectangle((-OFFSET_GOOD, -OFFSET_GOOD), 2 * OFFSET_GOOD, 2 * OFFSET_GOOD,
                           facecolor="none", edgecolor="blue", lw=1.5, zorder=2))
    ax.text(-OFFSET_LIMIT + 3, OFFSET_LIMIT + 4, "100 µm", color="red", fontsize=_px(16))
    ax.text(-OFFSET_GOOD + 3, OFFSET_GOOD + 4, "50 µm", color="blue", fontsize=_px(16))
    ax.scatter([0], [0], color="black", s=30, zorder=5, label="Baseplate")
    for rows, color, name in ((protos, SENSOR_COLOR, "Sensor w.r.t. Baseplate"),
                              (mods, PCB_COLOR, "PCB w.r.t. Baseplate")):
        pts = [(_num(r["x_offset_mu"]), _num(r["y_offset_mu"])) for r in rows
               if r["x_offset_mu"] is not None and r["y_offset_mu"] is not None]
        pts = [p for p in pts if p[0] == p[0] and p[1] == p[1]]      # NaN: nothing to draw
        inside = [(x, y) for x, y in pts if -195 <= x <= 295 and -195 <= y <= 295]
        ax.scatter([x for x, _ in inside], [y for _, y in inside],
                   color=color, s=16, alpha=0.75, zorder=4, label=f"{name} ({len(pts)})")
        # off-scale points sit on the edge as an arrow, with their real value
        for x, y in pts:
            if (x, y) in inside:
                continue
            cx_, cy_ = min(max(x, -195), 295), min(max(y, -195), 295)
            marker = ("<" if x < -195 else ">") if cx_ != x else ("v" if y < -195 else "^")
            ax.scatter([cx_], [cy_], color=color, s=46, marker=marker, zorder=5,
                       edgecolor="black", linewidth=0.5)
            ax.annotate(f"off scale ({x:.0f}, {y:.0f})", (cx_, cy_),
                        xytext=(8 if cx_ < 0 else -8, -11), textcoords="offset points",
                        ha="left" if cx_ < 0 else "right", fontsize=_px(11.5), color=color,
                        zorder=6)
    ax.set_xlim(-200, 300)
    ax.set_ylim(-200, 300)
    ax.set_aspect("equal")
    ax.grid(False)
    for side in ("top", "right"):
        ax.spines[side].set_visible(True)
    ax.set_xlabel("Δx [µm]")
    ax.set_ylabel("Δy [µm]")
    if legend_outside:   # above the axes: cannot hide a point drawn at the edge
        ax.legend(loc="lower left", bbox_to_anchor=(0, 1.01), borderaxespad=0, ncol=3,
                  fontsize=_px(14), frameon=False, columnspacing=1.4, handletextpad=0.3)
    else:
        ax.legend(loc="upper left", fontsize=_px(14), frameon=True, framealpha=0.9,
                  edgecolor=RULE)

    cx, cy, r0, r1, span = 170, 140, 55, 120, 0.05   # gauge, +0.05 deg on the left

    def at(theta, r):
        phi = math.radians(90 + theta / span * 50)
        return cx + r * math.cos(phi), cy + r * math.sin(phi)

    for lo, hi in ((ANGLE_LIMIT, span), (-span, -ANGLE_LIMIT)):
        th = np.linspace(lo, hi, 20)
        ax.fill(*zip(*([at(v, r1) for v in th] + [at(v, r0) for v in th[::-1]])),
                color="pink", zorder=2)
    for r in (r0, r1):
        ax.plot(*zip(*[at(v, r) for v in np.linspace(-span, span, 60)]), color="black",
                lw=0.8, zorder=3)
    for side in (-span, span):
        ax.plot(*zip(at(side, r0), at(side, r1)), color="black", lw=0.8, zorder=3)
    for v, color in ((ANGLE_GOOD, "blue"), (-ANGLE_GOOD, "blue"),
                     (ANGLE_LIMIT, "red"), (-ANGLE_LIMIT, "red")):
        ax.plot(*zip(at(v, r0), at(v, r1)), color=color, lw=0.8, ls=":", zorder=3)
    for v in (0.04, 0.02, 0.0, -0.02, -0.04):
        x, y = at(v, r1 + 13)
        ax.text(x, y, f"{v:g}°", fontsize=_px(13), ha="center", va="center")
    for rows, color in ((protos, SENSOR_COLOR), (mods, PCB_COLOR)):
        for r in rows:
            if r["ang_offset_deg"] is not None:
                v = max(-span, min(span, _num(r["ang_offset_deg"])))
                ax.plot(*zip((cx, cy - 25), at(v, r1)), color=color, lw=0.7, alpha=0.45,
                        zorder=4)


# ----------------------------------------
# Stand-alone accuracy plot (the webapp's make_alignment_plot tool): the same
# drawing as the report slide, for chosen modules and/or an inspection period.
# ----------------------------------------
_PERIOD = "WHERE i.date_inspect >= $1 AND i.date_inspect < $2"
_PICK = ("WHERE ($1::text[] IS NULL OR {named}) AND ($2::date IS NULL OR i.date_inspect >= $2) "
         "AND ($3::date IS NULL OR i.date_inspect < $3)")
assert _PERIOD in SQL_PROTO_INSPECT and _PERIOD in SQL_MODULE_INSPECT
SQL_PROTO_ALIGNMENT = SQL_PROTO_INSPECT.replace(_PERIOD, _PICK.format(
    named="i.proto_name ILIKE ANY($1) OR i.proto_name IN "
          "(SELECT proto_name FROM module_info WHERE module_name ILIKE ANY($1))"))
SQL_MODULE_ALIGNMENT = SQL_MODULE_INSPECT.replace(_PERIOD, _PICK.format(
    named="i.module_name ILIKE ANY($1)"))
MAX_ALIGNMENT_NAMES = 60
MAX_ALIGNMENT_LATEST = 60
# The N most recently INSPECTED module assemblies: ranked by the date and time
# of each module's latest inspection (module_inspect.date_inspect, time_inspect)
# — not by serial number or assembly date — optionally among name matches
# and/or inspections dated inside a period.
SQL_LATEST_INSPECTED = """
SELECT module_name FROM (
  SELECT DISTINCT ON (i.module_no) i.module_name, i.date_inspect, i.time_inspect
  FROM module_inspect i
  WHERE i.date_inspect IS NOT NULL
    AND ($2::text[] IS NULL OR i.module_name ILIKE ANY($2))
    AND ($3::date IS NULL OR i.date_inspect >= $3)
    AND ($4::date IS NULL OR i.date_inspect < $4)
  ORDER BY i.module_no, i.date_inspect DESC, i.time_inspect DESC NULLS LAST, i.module_row_no DESC
) x
ORDER BY date_inspect DESC, time_inspect DESC NULLS LAST, module_name DESC
LIMIT $1"""
ANNOTATE_UP_TO = 8            # label the points when this few assemblies are drawn


def name_patterns(names) -> list[str]:
    """ILIKE patterns for part names: a bare number is the serial at the end
    of the name (119 -> '%0119'), anything else matches as a fragment."""
    out = []
    for raw in list(names or [])[:MAX_ALIGNMENT_NAMES]:
        term = re.sub(r"[^A-Za-z0-9-]", "", str(raw))
        if term:
            out.append("%" + term.zfill(4) if term.isdigit() else f"%{term}%")
    return out


async def fetch_alignment(conn_kwargs: dict, patterns=None, start: date | None = None,
                          end: date | None = None, latest: int | None = None):
    """Latest inspection of each protomodule and module matching the name
    patterns and/or inspected in [start, end]. With latest=N, only the N
    modules with the most recent inspection date/time among that selection
    (and their protomodules). Returns (protos, modules)."""
    args = (patterns or None, start, end + timedelta(days=1) if end else None)
    conn = await asyncpg.connect(**conn_kwargs)
    try:
        async with conn.transaction(readonly=True):
            if latest:
                names = await conn.fetch(SQL_LATEST_INSPECTED,
                                         max(1, min(int(latest), MAX_ALIGNMENT_LATEST)),
                                         *args)
                if not names:
                    return [], []
                args = ([r["module_name"] for r in names], None, None)   # exact names
            return (await conn.fetch(SQL_PROTO_ALIGNMENT, *args),
                    await conn.fetch(SQL_MODULE_ALIGNMENT, *args))
    finally:
        await conn.close()


def render_accuracy_png(protos, mods, title, subtitle="") -> bytes:
    """The accuracy plot as a PNG, in the report's formatting."""
    import io
    import matplotlib
    from matplotlib.figure import Figure
    with RENDER_LOCK, matplotlib.rc_context():
        matplotlib.rcdefaults()
        _setup()
        fig = Figure(figsize=(7.6, 8.0), dpi=150, facecolor="white")
        fig.text(0.06, 0.955, title, fontproperties=FONTS["serif"], fontsize=22, color=TITLE,
                 va="center")
        if subtitle:
            fig.text(0.06, 0.912, subtitle, fontproperties=FONTS["sans"], fontsize=10.5,
                     color=MUTED, va="center")
        ax = fig.add_axes([0.14, 0.075, 0.80, 0.76])
        _accuracy_plot(ax, protos, mods, legend_outside=True)
        if len({r["name"][-4:] for r in list(protos) + list(mods)}) <= ANNOTATE_UP_TO:
            # serial alone, unless two different types share it (then type code + serial)
            types = defaultdict(set)
            for r in list(protos) + list(mods):
                types[r["name"][-4:]].add(r["name"][4:9])
            for rows, color in ((protos, SENSOR_COLOR), (mods, PCB_COLOR)):
                for r in rows:
                    if (r["x_offset_mu"] is not None and r["y_offset_mu"] is not None
                            and _num(r["x_offset_mu"]) == _num(r["x_offset_mu"])):
                        tag = r["name"][-4:]
                        if len(types[tag]) > 1:
                            tag = f"{r['name'][4:9]} {tag}"
                        ax.annotate(tag,
                                    (min(max(_num(r["x_offset_mu"]), -195), 295),
                                     min(max(_num(r["y_offset_mu"]), -195), 295)),
                                    xytext=(5, 4), textcoords="offset points",
                                    fontsize=_px(13), color=color, zorder=6)
        buf = io.BytesIO()
        fig.savefig(buf, format="png")
        return buf.getvalue()


def s_accuracy(d, s, data):
    a = s["alignment"]
    pa, ma = a["protomodules_sensor_wrt_baseplate"], a["modules_pcb_wrt_baseplate"]
    fig = d.slide("Alignment: Assembly Accuracy", "Alignment",
                  caption="Latest inspection of each assembly in the period. Boxes: 50 µm (blue) "
                  "and 100 µm (red); angle gauge: 0.02° and 0.04°.")
    ax = _axes(fig, 150, 140, 640, 640)
    _accuracy_plot(ax, data["proto_inspect"], data["module_inspect"])
    x, w = 880, 656

    def frac(k, n):
        return f"{k}/{n}" if n else "–"
    _pill(fig, x, 160, "Within tolerance")
    yb = _table(fig, x, 210, w, ["", "≤ 50 µm", "≤ 100 µm", "≤ 0.04°"],
                [[name, frac(st["within_50um"], st["with_offsets"]),
                  frac(st["within_100um"], st["with_offsets"]),
                  frac(st["within_0.04deg"], st["with_angle"])]
                 for name, st in (("Sensor (protomodule)", pa), ("PCB (module)", ma))],
                [0.34, 0.22, 0.22, 0.22], size=19)
    _pill(fig, x, yb + 40, "Inspection grades")

    def g(st, k):
        return st["grades"].get(k, 0)
    yb = _table(fig, x, yb + 90, w, ["", "A", "B", "C", "other"],
                [[name, g(st, "A"), g(st, "B"), g(st, "C"),
                  sum(v for k, v in st["grades"].items() if k not in ("A", "B", "C"))]
                 for name, st in (("Sensor (protomodule)", pa), ("PCB (module)", ma))],
                [0.34, 0.165, 0.165, 0.165, 0.165], size=19)
    out = pa["outside_100um"] + ma["outside_100um"]
    if out:
        _t(fig, x, yb + 40, f"Outside 100 µm ({len(out)})", "semi", 20, RED)
        _t(fig, x, yb + 76, _wrap(", ".join(out[:10]) + (f" (+{len(out) - 10} more)"
                                                          if len(out) > 10 else ""), w, 18),
           "sans", 18, INK, linespacing=1.3)
    d.save(fig)


def _tol_hist(ax, sets, col, xlabel, good, limit):
    vals = [[_num(r[col]) for r in rows if r[col] is not None] for rows, _c, _n in sets]
    allv = [v for vs in vals for v in vs]
    if not allv:
        _empty(ax)
        return
    lo, hi = min(min(allv), -limit * 1.2), max(max(allv), limit * 1.2)
    bins = [lo + (hi - lo) * k / 30 for k in range(31)]
    for vs, (_rows, color, name) in zip(vals, sets):
        if vs:
            ax.hist(vs, bins=bins, color=color, alpha=0.6, label=name)
    for v, color in ((good, "blue"), (-good, "blue"), (limit, "red"), (-limit, "red")):
        ax.axvline(v, color=color, lw=1, ls="--")
    ax.set_xlabel(xlabel)
    ax.set_ylabel("count")
    ax.legend(loc="upper right")


def s_distributions(d, s, data):
    fig = d.slide("Alignment: Offsets and Rotation", "Alignment",
                  caption="Dashed lines: 50 µm / 0.02° (blue) and 100 µm / 0.04° (red).")
    sets = ((data["proto_inspect"], SENSOR_COLOR, "sensor w.r.t. baseplate"),
            (data["module_inspect"], PCB_COLOR, "PCB w.r.t. baseplate"))
    for k, (col, title, xlabel, good, limit) in enumerate((
            ("x_offset_mu", "Δx", "Δx [µm]", OFFSET_GOOD, OFFSET_LIMIT),
            ("y_offset_mu", "Δy", "Δy [µm]", OFFSET_GOOD, OFFSET_LIMIT),
            ("ang_offset_deg", "Rotation", "angle offset [deg]", ANGLE_GOOD, ANGLE_LIMIT))):
        ax = _axes(fig, 120 + k * 490, 220, 410, 500, title)
        _tol_hist(ax, sets, col, xlabel, good, limit)
    d.save(fig)


def _time_axis(ax, start, end):
    import matplotlib.dates as mdates
    days = (end - start).days + 1
    ax.set_xlim(datetime.combine(start, datetime.min.time()),
                datetime.combine(end + timedelta(days=1), datetime.min.time()))
    ax.xaxis.set_major_locator(mdates.HourLocator(byhour=[0, 6, 12, 18]) if days <= 2
                               else mdates.DayLocator(interval=1 if days <= 10 else 7))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%b %d %H:%M" if days <= 2 else "%b %d"))


def s_climate(d, s, data, start, end):
    fig = d.slide("Environment: Temperature and Humidity", "Environment",
                  caption="Hourly averages from the lab's temperature / humidity sensors.")
    th = data["temp_hum"]
    locs = sorted({r["loc"] for r in th})
    axes = []
    for k, (col, ylabel) in enumerate((("temp", "Temperature [°C]"), ("rh", "Rel. humidity [%]"))):
        ax = _axes(fig, 130, 190 + k * 320, 900, 270)
        axes.append(ax)
        if not locs:
            _empty(ax, "No sensor data in this period.")
            continue
        for j, loc in enumerate(locs):
            pts = [(r["t"], r[col]) for r in th if r["loc"] == loc and r[col] is not None]
            if pts:
                ax.plot(*zip(*pts), lw=1.3, color=COLORS[j % len(COLORS)], label=loc)
        ax.set_ylabel(ylabel)
        _time_axis(ax, start, end)
        if k == 0:
            ax.legend(loc="lower left", bbox_to_anchor=(0, 1.02), ncol=len(locs))
            ax.tick_params(labelbottom=False)
    env = s["environment"]
    x, w = 1110, 426
    y = 190
    for title, key in (("Temperature [°C]", "temperature_C"), ("Humidity [%]", "humidity_pct")):
        _pill(fig, x, y, title)
        rows = [[loc, st["mean"], st["min"], st["max"]] for loc, st in env[key].items() if st]
        y = _table(fig, x, y + 48, w, ["Room", "Mean", "Min", "Max"], rows,
                   [0.43, 0.19, 0.19, 0.19], size=17) + 50
    d.save(fig)


def s_particles(d, s, data, start, end):
    fig = d.slide("Environment: Particle Counts", "Environment",
                  caption="Hourly averages from the particle counter. Dashed lines: ISO 14644-1 "
                  "class limits for particles ≥ 0.5 µm, for reference.")
    parts = data["particles"]
    plocs = sorted({r["loc"] for r in parts})
    ax = _axes(fig, 130, 170, 900, 600)
    if plocs:
        for j, (c, name) in enumerate(SIZES.items()):
            for loc in plocs:
                pts = [(r["t"], max(r[c], 1)) for r in parts
                       if r["loc"] == loc and r[c] is not None]
                if pts:
                    ax.plot(*zip(*pts), lw=1.3, color=(BLUE, ORANGE, RED)[j],
                            label=name + (f" · {loc}" if len(plocs) > 1 else ""))
        ax.set_yscale("log")
        t0 = datetime.combine(start, datetime.min.time())
        for name, lim in ISO_05UM.items():
            ax.axhline(lim, color=MUTED, lw=0.9, ls="--")
            ax.text(t0, lim * 1.15, f"  {name} limit (≥ 0.5 µm)", fontsize=_px(15), color=MUTED)
        ax.set_ylim(0.8, max(ISO_05UM.values()) * 4)
        ax.set_ylabel("Particles per m³")
        ax.legend(loc="upper right", ncol=3)
        _time_axis(ax, start, end)
    else:
        _empty(ax, "No particle-counter data in this period.")
    x, w = 1110, 426
    loc_note = plocs[0] if len(plocs) == 1 else "all counters"
    _pill(fig, x, 190, f"Hourly averages · {loc_note}")
    rows = []
    for loc, sizes in s["environment"]["particles_per_m3_hourly"].items():
        for name, st in sizes.items():
            if st:
                rows.append([name + (f" · {loc}" if len(plocs) > 1 else ""),
                             f"{st['mean']:,.0f}", f"{st['max']:,.0f}"])
    yb = _table(fig, x, 240, w, ["Size", "Mean", "Max"], rows, [0.4, 0.3, 0.3], size=18)
    _t(fig, x, yb + 30, _wrap("Per m³. Zero-count hours are drawn at 1 on the log scale.",
                              w, 16), "sans", 16, MUTED, linespacing=1.3)
    d.save(fig)


def s_section(d, title, sub):
    fig = d.slide(None, caption="")
    _t(fig, 800, 380, title, "serif", 84, INK, ha="center")
    _t(fig, 800, 500, sub, "sans", 30, MUTED, ha="center")
    d.save(fig)


def alignment_outliers(data):
    """Assemblies outside tolerance (offset > 100 um, |angle| > 0.04 deg) or
    graded C at inspection, with where they sat during assembly."""
    out = []
    for rows, kind in ((data["proto_inspect"], "Sensor"), (data["module_inspect"], "PCB")):
        for r in rows:
            x, y, a = _num(r["x_offset_mu"]), _num(r["y_offset_mu"]), _num(r["ang_offset_deg"])
            why = []
            if x is not None and y is not None and max(abs(x), abs(y)) > OFFSET_LIMIT:
                why.append("offset")
            if a is not None and abs(a) > ANGLE_LIMIT:
                why.append("angle")
            if (r["grade"] or "") == "C":
                why.append("grade C")
            if why:
                out.append({**dict(r), "kind": kind, "why": why})
    return sorted(out, key=lambda r: (r["kind"] != "Sensor", r["name"]))


BACKUP_ROWS = 13


def s_backup_alignment(d, outliers, page, pages):
    fig = d.slide("Backup: Alignment Outliers" + (f" ({page}/{pages})" if pages > 1 else ""),
                  "Backup", caption="Outlier = offset beyond 100 µm, rotation beyond 0.04°, or "
                  "inspection grade C. Tray / position: where the assembly sat on the "
                  "assembly tray (column, row); part tray and pickup tool (PUT) of the "
                  "sensor or hexaboard.")
    if not outliers:
        _t(fig, 64, 200, "No assemblies outside tolerance in this period.", "sans", 24, MUTED)
        d.save(fig)
        return

    def f(v, nd=0):
        return "–" if v is None else f"{_num(v):.{nd}f}"
    chunk = outliers[(page - 1) * BACKUP_ROWS: page * BACKUP_ROWS]
    rows = [[r["name"], r["kind"], f(r["x_offset_mu"]), f(r["y_offset_mu"]),
             f(r["ang_offset_deg"], 3), r["grade"] or "–",
             r["ass_run_date"].isoformat() if r["ass_run_date"] else "–",
             r["tray"] or "–",
             f"{r['position'] or '–'} ({r['pos_col'] or '–'}, {r['pos_row'] or '–'})",
             r["part_tray"] or "–", r["put_id"] or "–"] for r in chunk]
    yb = _table(fig, 64, 150, 1472,
                ["Assembly", "Kind", "Δx [µm]", "Δy [µm]", "Angle [°]", "Grade", "Assembled",
                 "Assy tray", "Position (col, row)", "Part tray", "PUT"],
                rows, [0.16, 0.07, 0.08, 0.08, 0.08, 0.07, 0.11, 0.08, 0.13, 0.07, 0.07],
                size=17)
    if page == pages:
        spots = Counter((r["kind"], r["tray"], r["position"]) for r in outliers if r["tray"])
        rep = [(k, n) for k, n in spots.most_common(3) if n > 1]
        if rep:
            _t(fig, 64, yb + 30, "Repeated spots: " + "; ".join(
                f"{kind} tray {tray}, position {pos}: {n}" for (kind, tray, pos), n in rep),
               "semi", 19, TITLE)
    d.save(fig)
# ----------------------------------------
# Entry points
# ----------------------------------------
async def build_report(start: date, end: date, out_dir: str = DEFAULT_OUT_DIR,
                       conn_kwargs: dict | None = None) -> tuple[str, dict]:
    """Build the PDF for [start, end] (inclusive). Returns (pdf_path, summary),
    where summary is a JSON-safe dict of the report's numbers."""
    check_range(start, end)
    if conn_kwargs is None:
        conn_kwargs = base.Database(base.resolve_db_password())._conn_kwargs
    data = await fetch_data(conn_kwargs, start, end)
    s = analyze(data, start, end)
    generated = datetime.now()
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"TTU_MAC_Report_{start.isoformat()}_to_{end.isoformat()}.pdf")
    tmp = f"{path}.{os.getpid()}.{id(s)}.tmp"
    try:
        n_pages = await asyncio.to_thread(_render, tmp, s, data, start, end, generated)
        os.replace(tmp, path)  # readers never see a half-written file
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    s.pop("_iv_curves")
    s.pop("_iv_pairs")
    s = _cap_lists(s)
    s["generated"] = generated.strftime("%Y-%m-%d %H:%M")
    s["slides"] = n_pages
    s["sections"] = ["at a glance", "production", "IV", "testing results", "alignment",
                     "environment", "backup: alignment outliers with assembly tray/position"]
    return path, s


def _cap_lists(obj, n=15):
    """Shorten long lists in the summary (it is handed to the model)."""
    if isinstance(obj, dict):
        return {k: _cap_lists(v, n) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_cap_lists(v, n) for v in obj[:n]] + ([f"... +{len(obj) - n} more"]
                                                       if len(obj) > n else [])
    return obj


# The slide theme is set through process-global rcParams. A host that draws
# other figures in the same process (the webapp's charts) points this at its
# own lock, so the two styles never mix in one figure.
RENDER_LOCK = threading.RLock()


def _render(path, s, data, start, end, generated):
    import matplotlib
    with RENDER_LOCK, matplotlib.rc_context():
        matplotlib.rcdefaults()
        return _render_slides(path, s, data, start, end, generated)


def _render_slides(path, s, data, start, end, generated):
    from matplotlib.backends.backend_pdf import PdfPages
    plt = _setup()
    label = f"{start.isoformat()} to {end.isoformat()}"
    outliers = alignment_outliers(data)
    pages = max(1, -(-len(outliers) // BACKUP_ROWS))
    d = Deck(plt, None, label, total=len(SLIDES) - 1 + pages)
    with PdfPages(path) as pdf:
        d.pdf = pdf
        s_title(d, s, generated)
        s_glance(d, s)
        s_production(d, s)
        s_daily(d, s, data, start, end)
        s_iv(d, s)
        s_iv_flags(d, s)
        s_grid(d, s, data)
        s_failures(d, s, data)
        s_accuracy(d, s, data)
        s_distributions(d, s, data)
        s_climate(d, s, data, start, end)
        s_particles(d, s, data, start, end)
        s_section(d, "Backup", "Details behind the summary slides")
        for page in range(1, pages + 1):
            s_backup_alignment(d, outliers, page, pages)
        meta = pdf.infodict()
        meta["Title"] = f"TTU MAC Report {label}"
        meta["Author"] = "Dobby"
    return d.page


def main():
    ap = argparse.ArgumentParser(description="Build the MAC production report (PDF).")
    ap.add_argument("--period", choices=["daily", "weekly", "monthly"], default="weekly",
                    help="default range ending today (weekly = last 7 days)")
    ap.add_argument("--start", type=date.fromisoformat, help="first day, YYYY-MM-DD")
    ap.add_argument("--end", type=date.fromisoformat, help="last day (inclusive), YYYY-MM-DD")
    ap.add_argument("--out", default=DEFAULT_OUT_DIR, help="output directory")
    args = ap.parse_args()
    start, end = period_range(args.period)
    start, end = args.start or start, args.end or end
    path, summary = asyncio.run(build_report(start, end, args.out))
    print(json.dumps(summary, indent=1, default=str))
    print(f"\nReport written to {path}")


if __name__ == "__main__":
    main()
