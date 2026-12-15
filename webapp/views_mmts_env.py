"""lab_view views: MMTS thermal cycling / cold testing, and lab or MMTS climate.

mmts         batch list, one batch (per module) or the batch history of up to
             five modules, with the IV tests linked to each batch.
env_summary  room temperature / humidity / particle counts, or the MMTS
             sensors, over a window, with provisional out-of-range flags.
"""

import asyncio
import os
import re
import secrets
import statistics
import time
from collections import Counter, defaultdict
from datetime import datetime, time as dtime, timedelta

import plotting
from skills import (view, Ctx, SkillError, selection, choice, like, period_text,
                    temp_class_sql, iv_metrics, emit_table, emit_chart, reply,
                    MAX_FLAGS)

# ----------------------------------------
# mmts
# ----------------------------------------
MAX_MODULES = 5                 # module-history mode
RECENT_BATCHES = 10             # batch list without a period
LISTED_BATCHES = 12             # batches spelled out in the numbers (newest first)
UNDATED = "undated"
PEDESTAL_NOTE = ("pedestal runs cannot be linked to a batch (module_pedestal_test."
                 "batch_name is always empty); use pedestal_check with history")
ALARMS = (("status_safety_alarm", "safety alarm"),
          ("status_dry_air_pressure", "dry air pressure"),
          ("status_alcohol_content", "alcohol content"),
          ("status_chiller_alarm", "chiller alarm"))
# A station is logged under two labels for the same slot (MMTS_1C, moduleID1C).
SLOT_SQL = "regexp_replace(s, '^(moduleID|MMTS_)', '')"

BATCH_LIST_SQL = f"""
WITH iv AS (
  SELECT t.batch_name, count(*) AS iv_tests,
         count(*) FILTER (WHERE {temp_class_sql('t')} = 'cold') AS iv_cold,
         count(*) FILTER (WHERE {temp_class_sql('t')} = 'room') AS iv_room,
         count(DISTINCT t.module_name) AS iv_modules
  FROM module_iv_test t
  WHERE t.batch_name IS NOT NULL
  GROUP BY 1
), b AS (
  SELECT b.batch_name, b.log_timestamp, b.cycle_count, b.description,
         b.status_safety_alarm, b.status_dry_air_pressure,
         b.status_alcohol_content, b.status_chiller_alarm,
         (SELECT count(DISTINCT m) FROM unnest(b.module_names) m) AS modules,
         (SELECT count(DISTINCT {SLOT_SQL}) FROM unnest(b.station_names) s) AS stations,
         row_number() OVER (ORDER BY b.log_timestamp DESC NULLS LAST) AS rn,
         count(*) FILTER (WHERE b.log_timestamp IS NOT NULL) OVER () AS dated_total
  FROM mmts_batch_logging b
  WHERE $1::date IS NULL
     OR (b.log_timestamp >= $1::date AND b.log_timestamp < $2::date + 1)
)
SELECT b.*, coalesce(iv.iv_tests, 0) AS iv_tests, coalesce(iv.iv_cold, 0) AS iv_cold,
       coalesce(iv.iv_room, 0) AS iv_room, coalesce(iv.iv_modules, 0) AS iv_modules
FROM b LEFT JOIN iv USING (batch_name)
WHERE $1::date IS NOT NULL OR b.rn <= {RECENT_BATCHES} OR b.log_timestamp IS NULL
ORDER BY b.log_timestamp DESC NULLS LAST"""

BATCH_FIND_SQL = """
SELECT batch_name, log_timestamp, cycle_count, description,
       status_safety_alarm, status_dry_air_pressure, status_alcohol_content,
       status_chiller_alarm
FROM mmts_batch_logging
WHERE batch_name ILIKE $1
ORDER BY log_timestamp DESC NULLS LAST"""

MODULE_FIND_SQL = """
SELECT name FROM (
  SELECT module_name AS name FROM module_info
  UNION
  SELECT m FROM mmts_batch_logging b, unnest(b.module_names) m
) x
WHERE name ILIKE ANY($1::text[])
ORDER BY 1 LIMIT 13"""

# One row per (batch, module). module_names and station_names are parallel
# arrays; the station is given only when their lengths agree.
MEMBERS_SQL = """
SELECT u.m AS module_name, b.batch_name, b.log_timestamp, b.cycle_count, min(u.ord) AS ord,
       array_remove(array_agg(DISTINCT CASE
           WHEN cardinality(b.station_names) = cardinality(b.module_names) THEN u.s END),
           NULL) AS stations
FROM mmts_batch_logging b,
     unnest(b.module_names, b.station_names) WITH ORDINALITY AS u(m, s, ord)
WHERE ($1::text IS NULL OR b.batch_name = $1)
  AND ($2::text[] IS NULL OR u.m = ANY($2::text[]))
  AND ($3::text[] IS NULL OR u.m ILIKE ANY($3::text[]))
GROUP BY 1, 2, 3, 4
ORDER BY b.log_timestamp NULLS FIRST, b.batch_name, min(u.ord)"""

BATCH_IV_SQL = f"""
SELECT t.module_name, t.batch_name, {temp_class_sql('t')} AS cls, t.date_test, t.time_test,
       t.meas_v, t.meas_i,
       (SELECT max(abs(v)) FROM unnest(t.program_v) v) AS program_v_max, i.sen_thickness
FROM module_iv_test t
LEFT JOIN module_info i ON i.module_name = t.module_name
WHERE t.batch_name IS NOT NULL
  AND ($1::text IS NULL OR t.batch_name = $1)
  AND ($2::text[] IS NULL OR t.module_name = ANY($2::text[]))
ORDER BY t.module_name, t.batch_name, t.date_test, t.time_test NULLS FIRST, t.mod_ivtest_no"""

MODULE_INFO_SQL = """
SELECT module_name, thermal_cycle_count, thermal_cycle_date
FROM module_info
WHERE module_name = ANY($1::text[])"""

POST_MMTS_SQL = """
SELECT module_name, count(*) AS n
FROM module_iv_test
WHERE module_name = ANY($1::text[]) AND batch_name IS NULL AND comment ~* 'post_?mmts'
GROUP BY 1"""


def _trim(text, n=80):
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def _n(n, one, many):
    return f"{n} {one if n == 1 else many}"


def _when(ts):
    return ts.strftime("%Y-%m-%d %H:%M") if ts else UNDATED


def _alarms(row):
    return "; ".join(f"{label}: {str(row[col]).strip()}" for col, label in ALARMS
                     if row[col] is not None and str(row[col]).strip())


def _iv_by_batch(iv_rows):
    """{(module, batch): {n, cold, room, other, grades {class: grade text}, flags}}
    from BATCH_IV_SQL rows (oldest first, so the last test of a class wins)."""
    out = {}
    latest = {}
    for r in iv_rows:
        key = (r["module_name"], r["batch_name"])
        d = out.setdefault(key, {"n": 0, "cold": 0, "room": 0, "other": 0})
        d["n"] += 1
        d[r["cls"]] += 1
        if r["cls"] in ("room", "cold"):
            latest[key + (r["cls"],)] = r
    for (module, batch, cls), r in latest.items():
        m = iv_metrics(dict(r))
        d = out[(module, batch)]
        d[cls + "_grade"] = m["grade"] or "no grade"
        flags = d.setdefault("flags", [])
        if m["grade"] in ("C", "F"):
            flags.append(f"{cls} IV grade {m['grade']}")
        flags.extend(f"{cls} IV: {f}" for f in m["flags"])
    return out


def _iv_cells(d):
    """Table cells shared by the batch and module-history tables."""
    d = d or {}
    return {"IV tests": d.get("n", 0), "cold": d.get("cold", 0), "room": d.get("room", 0),
            "latest room grade": d.get("room_grade"), "latest cold grade": d.get("cold_grade"),
            "flags": "; ".join(d.get("flags", [])) or None}


def _cap(flags):
    if len(flags) <= MAX_FLAGS:
        return flags
    return flags[: MAX_FLAGS - 1] + [f"… and {len(flags) - MAX_FLAGS + 1} more flagged items"]


@view("mmts",
      "MMTS thermal cycling / cold testing. No params: the 10 latest batches (start, end "
      "for a period) with cycle counts, modules and linked IV tests. batch: every module "
      "of that batch with station, cycle count and room/cold IV grades. modules (up to 5): "
      "each module's batches, cycle counts and IV grades per batch.")
async def mmts(spec: dict, ctx: Ctx) -> tuple[str, bool]:
    patterns, start, end = selection(spec, need=False)
    batch = like(spec.get("batch"))
    if spec.get("batch") and not batch:
        raise SkillError("batch must be a batch name or a fragment of one, e.g. 20261211.")
    if batch:
        return await _mmts_batch(ctx, spec, batch, patterns)
    if patterns:
        return await _mmts_modules(ctx, spec, patterns, start, end)
    return await _mmts_list(ctx, start, end)


async def _mmts_list(ctx, start, end):
    rows = await ctx.fetch(BATCH_LIST_SQL, start, end)
    if start is None:
        scope = f"the {RECENT_BATCHES} most recent batches and the undated batch"
    else:
        scope = f"batches started {period_text(start, end)}"
    if not rows:
        return f"No MMTS batch was started {period_text(start, end)}.", True
    columns = ["batch", "started", "cycles", "modules", "stations", "IV tests", "cold IV",
               "room IV", "modules IV-tested", "last status", "alarms"]
    table, flags, brief = [], [], []
    for r in rows:
        alarms = _alarms(r)
        table.append({
            "batch": r["batch_name"], "started": _when(r["log_timestamp"]),
            "cycles": r["cycle_count"], "modules": r["modules"],
            "stations": r["stations"] or None, "IV tests": r["iv_tests"],
            "cold IV": r["iv_cold"], "room IV": r["iv_room"],
            "modules IV-tested": r["iv_modules"], "last status": _trim(r["description"]) or None,
            "alarms": alarms or None})
        brief.append({"batch": r["batch_name"], "started": _when(r["log_timestamp"]),
                      "cycles": r["cycle_count"], "modules": r["modules"],
                      "iv_tests": r["iv_tests"]})
        desc = " ".join(str(r["description"] or "").split())
        if alarms:
            flags.append(f"batch {r['batch_name']} alarms: {alarms}")
        if re.search(r"\[(emergency|error|alarm|fault)", desc, re.I):
            flags.append(f"batch {r['batch_name']} ({r['cycle_count']} cycles) last status: "
                         f"\"{_trim(desc, 100)}\"")
        note = re.search(r"died after cycle.*", desc, re.I)
        if note:
            flags.append(f"batch {r['batch_name']} operator note: \"{_trim(note.group(0), 120)}\"")
    await emit_table(ctx, columns, table, sql=BATCH_LIST_SQL)
    numbers = {
        "scope": scope, "batches_shown": len(rows),
        "dated_batches_in_database": rows[0]["dated_total"] if start is None else None,
        "iv_tests_linked": sum(r["iv_tests"] for r in rows),
        "batches": brief[:LISTED_BATCHES],
        "flags": _cap(flags),
        "note": PEDESTAL_NOTE,
    }
    if start is not None:
        numbers.pop("dated_batches_in_database")
    if len(brief) > LISTED_BATCHES:
        numbers["batches_note"] = f"only the {LISTED_BATCHES} newest are listed here"
    return reply(f"Table of MMTS batches displayed to the user ({scope}; {len(rows)} rows, "
                 "newest first).", numbers), True


async def _one_batch(ctx, spec, batch):
    rows = await ctx.fetch(BATCH_FIND_SQL, batch)
    if not rows:
        raise SkillError("no MMTS batch name matches that. Call mmts without batch (or with "
                         "start and end) to list batches; names look like 20261211-141521.")
    if len(rows) > 1:
        typed = str(spec.get("batch")).strip().lower()
        exact = [r for r in rows if r["batch_name"].lower() == typed]
        if len(exact) == 1:
            return exact[0]
        names = [r["batch_name"] for r in rows]
        more = f" and {len(names) - 12} more" if len(names) > 12 else ""
        raise SkillError("that matches several batches: " + ", ".join(names[:12]) + more +
                         ". Call again with one full batch name (ask the user which, "
                         "if unclear).")
    return rows[0]


async def _mmts_batch(ctx, spec, batch, patterns):
    b = await _one_batch(ctx, spec, batch)
    name = b["batch_name"]
    members = await ctx.fetch(MEMBERS_SQL, name, None, patterns)
    if not members:
        return (f"Batch {name} ({b['cycle_count']} cycles) lists no module matching that "
                "selection."), True
    names = [m["module_name"] for m in members]
    info = {r["module_name"]: r for r in await ctx.fetch(MODULE_INFO_SQL, names)}
    iv = _iv_by_batch(await ctx.fetch(BATCH_IV_SQL, name, names))

    columns = ["module", "station", "batch", "batch cycles", "module cycles (total)",
               "IV tests", "cold", "room", "repeated", "latest room grade",
               "latest cold grade", "flags"]
    table, flags = [], []
    grades = {"room": Counter(), "cold": Counter()}
    untested, stations = [], set()
    for m in members:
        mod = m["module_name"]
        d = iv.get((mod, name))
        cells = _iv_cells(d)
        row_flags = list((d or {}).get("flags", []))
        if mod not in info:
            row_flags.append("no row in module_info")
        if d is None:
            untested.append(mod)
        else:
            for cls in ("room", "cold"):
                if cls + "_grade" in d:
                    grades[cls][d[cls + "_grade"]] += 1
        repeated = ", ".join(f"{cls} ×{d[cls]}" for cls in ("room", "cold", "other")
                             if d and d[cls] > 1)
        stations.update(re.sub(r"^(moduleID|MMTS_)", "", s) for s in m["stations"])
        cells["flags"] = "; ".join(row_flags) or None
        table.append({"module": mod, "station": " / ".join(m["stations"]) or None,
                      "batch": name, "batch cycles": b["cycle_count"],
                      "module cycles (total)": info[mod]["thermal_cycle_count"]
                      if mod in info else None,
                      "repeated": repeated or None, **cells})
        flags.extend(f"{mod}: {f}" for f in row_flags)
    await emit_table(ctx, columns, table, sql=MEMBERS_SQL.strip() + ";\n\n" + BATCH_IV_SQL.strip(),
                     label=f"MMTS batch {name} — {b['cycle_count']} cycles")
    alarms = _alarms(b)
    if alarms:
        flags.insert(0, f"batch {name} alarms: {alarms}")
    n_tests = sum(d["n"] for d in iv.values())
    numbers = {
        "batch": name, "started": _when(b["log_timestamp"]), "batch_cycles": b["cycle_count"],
        "last_status": _trim(b["description"], 160) or None, "alarms": alarms or None,
        "modules": len(members), "stations": len(stations) or None,
        "iv_tests_in_batch": {"total": n_tests,
                              "cold": sum(d["cold"] for d in iv.values()),
                              "room": sum(d["room"] for d in iv.values())},
        "modules_iv_tested": len(iv),
        "modules_without_linked_iv_test": len(untested),
        "latest_room_grades": dict(grades["room"]), "latest_cold_grades": dict(grades["cold"]),
        "flags": _cap(flags),
        "note": PEDESTAL_NOTE,
    }
    if 0 < len(untested) <= 8:
        numbers["modules_without_linked_iv_test"] = untested
    started = (f"started {_when(b['log_timestamp'])}" if b["log_timestamp"]
               else "start date not recorded")
    return reply(f"Table of the {_n(len(members), 'module', 'modules')} of MMTS batch {name} "
                 f"({b['cycle_count']} cycles, {started}) displayed to the user: station, "
                 "cycle counts, linked IV tests and latest room/cold IV grades.", numbers), True


async def _mmts_modules(ctx, spec, patterns, start, end):
    found = [r["name"] for r in await ctx.fetch(MODULE_FIND_SQL, patterns)]
    if not found:
        return "No module in module_info or in any MMTS batch matches that selection.", True
    if len(found) > MAX_MODULES:
        more = " …" if len(found) > 12 else ""
        raise SkillError(f"that matches more than {MAX_MODULES} modules ("
                         + ", ".join(found[:12]) + more + "). The MMTS history is shown for "
                         f"at most {MAX_MODULES} modules: give full names or serials, or use "
                         "batch for a whole batch.")
    members = await ctx.fetch(MEMBERS_SQL, None, found, None)
    info = {r["module_name"]: r for r in await ctx.fetch(MODULE_INFO_SQL, found)}
    iv = _iv_by_batch(await ctx.fetch(BATCH_IV_SQL, None, found))
    unlinked = {r["module_name"]: r["n"] for r in await ctx.fetch(POST_MMTS_SQL, found)}

    def in_period(m):
        if start is None:
            return True
        ts = m["log_timestamp"]
        return ts is not None and start <= ts.date() <= end

    columns = ["module", "batch", "started", "batch cycles", "station", "IV tests", "cold",
               "room", "latest room grade", "latest cold grade", "flags"]
    table, flags, per_module = [], [], []
    for mod in found:
        mine = [m for m in members if m["module_name"] == mod]      # oldest first
        for m in mine:
            if not in_period(m):
                continue
            d = iv.get((mod, m["batch_name"]))
            table.append({"module": mod, "batch": m["batch_name"],
                          "started": _when(m["log_timestamp"]),
                          "batch cycles": m["cycle_count"],
                          "station": " / ".join(m["stations"]) or None, **_iv_cells(d)})
            flags.extend(f"{mod} in batch {m['batch_name']}: {f}"
                         for f in (d or {}).get("flags", []))
        i = info.get(mod)
        total = sum(m["cycle_count"] or 0 for m in mine)
        entry = {
            "module": mod,
            "thermal_cycle_count": i["thermal_cycle_count"] if i else None,
            "module_info_thermal_cycle_date": i["thermal_cycle_date"] if i else None,
            "batches": len(mine), "batch_cycle_sum": total,
            "batch_list_oldest_first": [
                f"{m['batch_name']} ({_when(m['log_timestamp'])}): "
                + (f"{m['cycle_count']} cycles" if m["cycle_count"] is not None
                   else "cycle count not recorded") for m in mine[-12:]],
            "first_batch": mine[0]["batch_name"] if mine else None,
            "iv_tests_linked_to_batches": sum(d["n"] for (name, _), d in iv.items()
                                              if name == mod),
        }
        if not i:
            entry["statement"] = "no row in module_info for this name"
            flags.append(f"{mod}: no row in module_info")
        elif not mine:
            entry["statement"] = (
                "not listed in any MMTS batch"
                + (f", although module_info.thermal_cycle_count is {i['thermal_cycle_count']}"
                   if i["thermal_cycle_count"] else ""))
        elif (i["thermal_cycle_count"] or 0) != total:
            entry["statement"] = (
                f"module_info.thermal_cycle_count is {i['thermal_cycle_count']} but the cycle "
                f"count{'s' if len(mine) > 1 else ''} of its {_n(len(mine), 'batch', 'batches')} "
                f"sum{'' if len(mine) > 1 else 's'} to {total}")
        else:
            entry["statement"] = ("thermal_cycle_count equals the cycle count of its "
                                  f"{_n(len(mine), 'batch', 'batches')} ({total})")
        missing = sum(1 for m in mine if m["cycle_count"] is None)
        if missing:
            entry["batches_without_cycle_count"] = missing
        n = unlinked.get(mod, 0)
        entry["post_mmts_iv_unlinked"] = (
            f"{n} post-MMTS IV test{'' if n == 1 else 's'} "
            f"{'is' if n == 1 else 'are'} not linked to a batch")
        per_module.append(entry)

    numbers = {"modules": per_module, "flags": _cap(flags), "note": PEDESTAL_NOTE}
    if start is not None:
        numbers["table_period"] = (f"table rows limited to batches started "
                                   f"{period_text(start, end)}; the per-module numbers "
                                   "cover all batches")
    who = found[0] if len(found) == 1 else f"{len(found)} modules"
    if not table:
        where = "" if start is None else f" started {period_text(start, end)}"
        return reply(f"No MMTS batch{where} lists {who}; nothing was displayed.", numbers), True
    await emit_table(ctx, columns, table,
                     sql=MEMBERS_SQL.strip() + ";\n\n" + BATCH_IV_SQL.strip())
    return reply(f"Table of the MMTS batch history of {who} displayed to the user "
                 f"({_n(len(table), 'module-batch row', 'module-batch rows')}, oldest first): "
                 "batch, cycle count, station, linked IV tests and latest room/cold IV grades.",
                 numbers), True


# ----------------------------------------
# env_summary
# ----------------------------------------
MAX_HOURS = 744
MAX_DAYS = 366
CHART_BINS = 1500
BASELINE_DAYS = 60
MIN_BASELINE = 500              # climate readings needed for a usual range (~2 days)
MIN_PART_BASELINE = 48          # particle readings needed for a baseline (~2 days)
TEMP_MARGIN, RH_MARGIN = 1.0, 5.0
STALE_MIN = 60                  # climate sensors report every ~5 min
STALE_PART_MIN = 120            # the particle counter reports once an hour
SPIKE_FACTOR, SPIKE_FLOOR = 10, 5000
LISTED = 5                      # readings spelled out per kind of particle flag
ENV_NOTE = ("flags are provisional: the lab has not configured official environment "
            "limits. A room is flagged when its temperature or humidity leaves its own "
            f"1st–99th percentile range of the {BASELINE_DAYS} days before the window by "
            f"more than {TEMP_MARGIN:g} °C or {RH_MARGIN:g} % RH; particles ≥0.5 µm are "
            "compared with the ISO 6 (35,200 /m³) and ISO 7 (352,000 /m³) class limits")

# $1 window start, $2 window end, $3 location pattern or NULL. The baseline is
# the 60 days before $1.
LAB_SQL = f"""
WITH r AS (
  SELECT log_location AS loc, log_timestamp AS t, temp_c, rel_hum,
         log_timestamp >= $1::timestamp AS in_w
  FROM temp_humidity
  WHERE log_timestamp >= $1::timestamp - interval '{BASELINE_DAYS} days'
    AND log_timestamp < $2::timestamp
    AND ($3::text IS NULL OR log_location ILIKE $3)
)
SELECT loc,
  count(*) FILTER (WHERE in_w) AS n,
  min(temp_c) FILTER (WHERE in_w) AS t_min,
  percentile_cont(0.5) WITHIN GROUP (ORDER BY temp_c) FILTER (WHERE in_w) AS t_med,
  max(temp_c) FILTER (WHERE in_w) AS t_max,
  (array_agg(t ORDER BY temp_c, t) FILTER (WHERE in_w AND temp_c IS NOT NULL))[1] AS t_min_at,
  (array_agg(t ORDER BY temp_c DESC, t) FILTER (WHERE in_w AND temp_c IS NOT NULL))[1] AS t_max_at,
  min(rel_hum) FILTER (WHERE in_w) AS rh_min,
  percentile_cont(0.5) WITHIN GROUP (ORDER BY rel_hum) FILTER (WHERE in_w) AS rh_med,
  max(rel_hum) FILTER (WHERE in_w) AS rh_max,
  (array_agg(t ORDER BY rel_hum, t) FILTER (WHERE in_w AND rel_hum IS NOT NULL))[1] AS rh_min_at,
  (array_agg(t ORDER BY rel_hum DESC, t)
     FILTER (WHERE in_w AND rel_hum IS NOT NULL))[1] AS rh_max_at,
  max(t) AS last_t,
  count(*) FILTER (WHERE NOT in_w) AS base_n,
  percentile_cont(0.01) WITHIN GROUP (ORDER BY temp_c) FILTER (WHERE NOT in_w) AS t_p1,
  percentile_cont(0.99) WITHIN GROUP (ORDER BY temp_c) FILTER (WHERE NOT in_w) AS t_p99,
  percentile_cont(0.01) WITHIN GROUP (ORDER BY rel_hum) FILTER (WHERE NOT in_w) AS rh_p1,
  percentile_cont(0.99) WITHIN GROUP (ORDER BY rel_hum) FILTER (WHERE NOT in_w) AS rh_p99
FROM r
GROUP BY loc
ORDER BY loc"""

# $3 = bin width in seconds (at most ~1500 bins over the window)
LAB_CHART_SQL = """
SELECT timestamp 'epoch' + floor(extract(epoch FROM log_timestamp) / $3::float8)
                           * $3::float8 * interval '1 second' AS t,
       log_location AS loc, avg(temp_c) AS temp, avg(rel_hum) AS rh
FROM temp_humidity
WHERE log_timestamp >= $1::timestamp AND log_timestamp < $2::timestamp
  AND ($4::text IS NULL OR log_location ILIKE $4)
GROUP BY 1, 2
ORDER BY 1"""

PARTICLE_SQL = """
SELECT log_timestamp AS t, log_location AS loc, prtcls_per_cubic_m_500nm AS p500,
       prtcls_per_cubic_m_1um AS p1000, prtcls_per_cubic_m_5um AS p5000
FROM particulate_counts
WHERE log_timestamp >= $1::timestamp AND log_timestamp < $2::timestamp
  AND ($3::text IS NULL OR log_location ILIKE $3)
ORDER BY 1"""

PARTICLE_BASE_SQL = f"""
SELECT log_location AS loc, max(log_timestamp) AS last_t,
       count(*) FILTER (WHERE log_timestamp < $1::timestamp) AS base_n,
       percentile_cont(0.9) WITHIN GROUP (ORDER BY prtcls_per_cubic_m_500nm)
           FILTER (WHERE log_timestamp < $1::timestamp) AS p90
FROM particulate_counts
WHERE log_timestamp >= $1::timestamp - interval '{BASELINE_DAYS} days'
  AND log_timestamp < $2::timestamp
  AND ($3::text IS NULL OR log_location ILIKE $3)
GROUP BY 1
ORDER BY 1"""

LOCATIONS_SQL = "SELECT DISTINCT log_location AS loc FROM temp_humidity ORDER BY 1"

MMTS_STATS_SQL = """
SELECT device_name AS dev, metric, count(*) AS n, min(value) AS v_min,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY value) AS v_med, max(value) AS v_max,
       max(log_timestamp) AS last_t,
       (array_agg(value ORDER BY log_timestamp DESC))[1] AS last_v
FROM mmts_sensors_logging
WHERE metric IN ('temperature_C', 'dewpoint_C')
  AND log_timestamp >= $1::timestamp AND log_timestamp < $2::timestamp
GROUP BY 1, 2
ORDER BY 2 DESC, 1"""

MMTS_STATE_SQL = """
SELECT value AS state, count(*) AS n, max(log_timestamp) AS last_t
FROM mmts_sensors_logging
WHERE metric = 'system_C'
  AND log_timestamp >= $1::timestamp AND log_timestamp < $2::timestamp
GROUP BY 1
ORDER BY 1"""

# The state is a code, so a bin shows its most frequent value, not a mean.
MMTS_CHART_SQL = """
SELECT timestamp 'epoch' + floor(extract(epoch FROM log_timestamp) / $3::float8)
                           * $3::float8 * interval '1 second' AS t,
       device_name AS dev, metric,
       CASE WHEN metric = 'system_C' THEN mode() WITHIN GROUP (ORDER BY value)
            ELSE avg(value) END AS v
FROM mmts_sensors_logging
WHERE metric IN ('temperature_C', 'dewpoint_C', 'system_C')
  AND log_timestamp >= $1::timestamp AND log_timestamp < $2::timestamp
GROUP BY 1, 2, 3
ORDER BY 1"""

MMTS_LAST_SQL = """
SELECT max(log_timestamp) AS last_t FROM mmts_sensors_logging
WHERE log_timestamp < $1::timestamp"""


def _f(v, nd=2):
    return None if v is None else round(float(v), nd)


def _ts(t):
    return t.strftime("%Y-%m-%d %H:%M") if t else "—"


def _window(spec, now):
    """(start, end, hours, label, live) — live when the window ends now."""
    _, start, end = selection(spec, need=False)
    if start is not None:
        if (end - start).days >= MAX_DAYS:
            raise SkillError(f"the period may span at most {MAX_DAYS} days.")
        w0 = datetime.combine(start, dtime.min)
        w1 = datetime.combine(end + timedelta(days=1), dtime.min)
        return w0, w1, int((w1 - w0).total_seconds() // 3600), period_text(start, end), False
    raw = spec.get("hours")
    try:
        value = 24.0 if raw is None or raw == "" else float(str(raw).strip())
        hours = int(value)
        if hours != value:
            raise ValueError
    except (ValueError, OverflowError):
        raise SkillError(f"hours must be a whole number from 1 to {MAX_HOURS}.")
    if not 1 <= hours <= MAX_HOURS:
        raise SkillError(f"hours must be from 1 to {MAX_HOURS} (31 days). For a longer or "
                         "earlier period give start and end dates (YYYY-MM-DD) instead.")
    return now - timedelta(hours=hours), now, hours, f"past {hours} h", True


async def _save_chart(ctx, source, rows, hours, part_rows, title):
    png = await asyncio.to_thread(plotting.render_env, source, rows, hours, part_rows,
                                  title=title)
    os.makedirs(ctx.chart_dir, exist_ok=True)
    path = os.path.join(
        ctx.chart_dir, f"chart_{time.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(3)}.png")
    with open(path, "wb") as fh:
        fh.write(png)
    return path


@view("env_summary",
      "Lab environment (room temperature, humidity, particle counts; source=lab, default) "
      "or MMTS climate and system state (source=mmts) as a chart with a statistics table "
      "and ready-made flags. Window: hours (default 24, up to 744) or start and end dates. "
      "location: room name fragment (lab only).")
async def env_summary(spec: dict, ctx: Ctx) -> tuple[str, bool]:
    source = choice(spec, "source", ("lab", "mmts"), "lab")
    now = (await ctx.fetch("SELECT localtimestamp AS now"))[0]["now"]
    w0, w1, hours, label, live = _window(spec, now)
    bin_s = max(60.0, (w1 - w0).total_seconds() / CHART_BINS)
    if source == "mmts":
        return await _env_mmts(ctx, now, w0, w1, hours, label, live, bin_s)
    return await _env_lab(ctx, spec, now, w0, w1, hours, label, live, bin_s)


def _climate_flags(r, usual):
    """Out-of-usual-range statements for one location row of LAB_SQL."""
    out = []
    if not r["n"] or (r["base_n"] or 0) < MIN_BASELINE:
        return out
    for name, unit, key, margin in (("temperature", " °C", "t", TEMP_MARGIN),
                                    ("humidity", " %", "rh", RH_MARGIN)):
        if r[key + "_max"] is None or r[key + "_p1"] is None:
            continue
        p1, p99 = float(r[key + "_p1"]), float(r[key + "_p99"])
        rng = f"({usual}: {p1:.1f}–{p99:.1f}{unit})"
        hi, lo = float(r[key + "_max"]), float(r[key + "_min"])
        if hi > p99 + margin:
            out.append(f"{r['loc']} {name} peaked at {hi:.1f}{unit} on "
                       f"{_ts(r[key + '_max_at'])} {rng}")
        if lo < p1 - margin:
            out.append(f"{r['loc']} {name} dropped to {lo:.1f}{unit} on "
                       f"{_ts(r[key + '_min_at'])} {rng}")
    return out


def _particle_flags(loc, rows, base):
    """(ISO-limit flags, spike flags, counts) for one location's particle rows
    in the window."""
    flags, spike_flags = [], []
    vals = sorted(((int(r["p500"]), r["t"]) for r in rows if r["p500"] is not None),
                  reverse=True)
    iso6, iso7 = plotting.ISO_05UM["ISO 6"], plotting.ISO_05UM["ISO 7"]
    over = [(v, t) for v, t in vals if v > iso6]
    for v, t in over[:LISTED]:
        cls, limit = ("ISO 7", iso7) if v > iso7 else ("ISO 6", iso6)
        flags.append(f"{loc} particles ≥0.5 µm reached {v:,} /m³ on {_ts(t)}, above the "
                     f"{cls} limit ({limit:,} /m³)")
    if len(over) > LISTED:
        flags.append(f"{loc}: {len(over) - LISTED} more particle readings above the ISO 6 "
                     f"limit ({iso6:,} /m³)")
    spikes = []
    if base and (base["base_n"] or 0) >= MIN_PART_BASELINE:
        p90 = float(base["p90"])
        threshold = max(SPIKE_FACTOR * p90, SPIKE_FLOOR)
        spikes = [(v, t) for v, t in vals if threshold < v <= iso6]
        for v, t in spikes[:LISTED]:
            spike_flags.append(
                f"{loc} particle spike (≥0.5 µm): {v:,} /m³ on {_ts(t)} (90th percentile "
                f"of the {BASELINE_DAYS} days before: {p90:,.0f} /m³)")
        if len(spikes) > LISTED:
            spike_flags.append(f"{loc}: {len(spikes) - LISTED} more particle spikes above "
                               f"{threshold:,.0f} /m³ (≥0.5 µm)")
    return flags, spike_flags, {"readings_above_iso6": sum(1 for v, _ in over if v <= iso7),
                   "above_iso7": sum(1 for v, _ in over if v > iso7),
                   "spike_readings_below_iso6": len(spikes)}


async def _env_lab(ctx, spec, now, w0, w1, hours, label, live, bin_s):
    loc = like(spec.get("location"))
    stats = await ctx.fetch(LAB_SQL, w0, w1, loc)
    if loc and not stats:
        known = [r["loc"] for r in await ctx.fetch(LOCATIONS_SQL)]
        raise SkillError("no room matches that location. Rooms with climate sensors: "
                         + ", ".join(known) + ".")
    part_rows = await ctx.fetch(PARTICLE_SQL, w0, w1, loc)
    part_base = {r["loc"]: r for r in await ctx.fetch(PARTICLE_BASE_SQL, w0, w1, loc)}
    if not any(r["n"] for r in stats) and not part_rows:
        last = max((r["last_t"] for r in stats if r["last_t"]), default=None)
        return (f"No lab environment readings in the window ({_ts(w0)} to {_ts(w1)})"
                + (f"; the last reading before it was at {_ts(last)}." if last else ".")), True

    usual = (f"usual range past {BASELINE_DAYS} days" if live and hours <= 48
             else f"usual range in the {BASELINE_DAYS} days before the window")
    columns = ["location", "quantity", "readings", "min", "median", "max", "time of max",
               "last reading"]
    table, per_loc, stale, climate, no_base = [], [], [], [], []
    for r in stats:
        if live and r["last_t"] and now - r["last_t"] > timedelta(minutes=STALE_MIN):
            stale.append(f"no reading from {r['loc']} since {_ts(r['last_t'])}")
        if not r["n"]:
            per_loc.append({"location": r["loc"], "readings": 0,
                            "last_reading": _ts(r["last_t"])})
            continue
        for qty, key, nd in (("temperature (°C)", "t", 2), ("relative humidity (%)", "rh", 1)):
            table.append({"location": r["loc"], "quantity": qty, "readings": r["n"],
                          "min": _f(r[key + "_min"], nd), "median": _f(r[key + "_med"], nd),
                          "max": _f(r[key + "_max"], nd), "time of max": r[key + "_max_at"],
                          "last reading": r["last_t"]})
        entry = {"location": r["loc"], "readings": r["n"],
                 "temp_C_min_median_max": [_f(r["t_min"], 1), _f(r["t_med"], 1),
                                           _f(r["t_max"], 1)],
                 "rh_pct_min_median_max": [_f(r["rh_min"], 1), _f(r["rh_med"], 1),
                                           _f(r["rh_max"], 1)],
                 "last_reading": _ts(r["last_t"])}
        if (r["base_n"] or 0) >= MIN_BASELINE:
            entry["usual_temp_C"] = [_f(r["t_p1"], 1), _f(r["t_p99"], 1)]
            entry["usual_rh_pct"] = [_f(r["rh_p1"], 1), _f(r["rh_p99"], 1)]
        else:
            no_base.append(r["loc"])
        per_loc.append(entry)
        climate.extend(_climate_flags(r, usual))

    particles, iso_flags, spike_flags = [], [], []
    by_loc = defaultdict(list)
    for r in part_rows:
        by_loc[r["loc"]].append(r)
    for name in sorted(set(by_loc) | set(part_base)):
        rows = by_loc.get(name, [])
        base = part_base.get(name)
        last_t = base["last_t"] if base else None
        if live and last_t and now - last_t > timedelta(minutes=STALE_PART_MIN):
            stale.append(f"no particle reading from {name} since {_ts(last_t)}")
        if not rows:
            particles.append({"location": name, "readings": 0, "last_reading": _ts(last_t)})
            continue
        entry = {"location": name, "readings": len(rows)}
        for col, qty, short in (("p500", "particles ≥0.5 µm (/m³)", "p0.5um"),
                                ("p1000", "particles ≥1 µm (/m³)", "p1um"),
                                ("p5000", "particles ≥5 µm (/m³)", "p5um")):
            vals = [(int(r[col]), r["t"]) for r in rows if r[col] is not None]
            if not vals:
                continue
            top = max(vals, key=lambda p: (p[0], -p[1].timestamp()))
            med = statistics.median(v for v, _ in vals)
            table.append({"location": name, "quantity": qty, "readings": len(vals),
                          "min": min(v for v, _ in vals), "median": med, "max": top[0],
                          "time of max": top[1] if top[0] > 0 else None,
                          "last reading": rows[-1]["t"]})
            entry[short + "_max_median"] = [top[0], round(med)]
            if col == "p500":
                entry["p0.5um_max_at"] = _ts(top[1])
        iso, spikes, counts = _particle_flags(name, rows, base)
        entry.update(counts)
        if base and (base["base_n"] or 0) >= MIN_PART_BASELINE:
            entry["baseline_p90_0.5um"] = round(float(base["p90"]))
        else:
            entry["spike_readings_below_iso6"] = (
                f"not evaluated: fewer than {MIN_PART_BASELINE} particle readings in the "
                f"{BASELINE_DAYS} days before the window")
        particles.append(entry)
        iso_flags.extend(iso)
        spike_flags.extend(spikes)

    chart_rows = await ctx.fetch(LAB_CHART_SQL, w0, w1, bin_s, loc)
    title = f"Lab environment — {label}"
    # no particle panel for a room that has no particle counter
    path = await _save_chart(ctx, "lab", chart_rows, hours,
                             part_rows if part_rows or part_base else None, title)
    n_locs = sum(1 for r in stats if r["n"])
    caption = (f"{n_locs} location{'' if n_locs == 1 else 's'}, {_ts(w0)} to {_ts(w1)}; "
               f"temperature and humidity averaged in {_bin_text(bin_s)} bins"
               + (", every particle reading shown" if part_rows else ""))
    await emit_chart(ctx, path, title, caption, columns, table,
                     sql=LAB_SQL.strip() + ";\n\n" + PARTICLE_SQL.strip())
    flags = stale + iso_flags + climate + spike_flags
    numbers = {
        "window": {"from": _ts(w0), "to": _ts(w1), "hours": hours},
        "locations": per_loc, "particles": particles,
        "flags": _cap(flags),
        "note": ENV_NOTE,
    }
    if no_base:
        numbers["no_usual_range_for"] = no_base
    what = ("temperature, humidity and particle counts" if part_rows
            else "temperature and humidity")
    return reply(f"Chart of lab {what} ({label}) "
                 f"displayed to the user, with the per-location statistics table under it "
                 f"({len(flags)} flag{'' if len(flags) == 1 else 's'}).", numbers), True


def _bin_text(bin_s):
    if bin_s < 90:
        return "1-minute"
    if bin_s < 5400:
        return f"{bin_s / 60:.0f}-minute"
    return f"{bin_s / 3600:.1f}-hour"


def _state(v):
    f = float(v)
    return str(int(f)) if f == int(f) else f"{f:g}"


async def _env_mmts(ctx, now, w0, w1, hours, label, live, bin_s):
    stats = await ctx.fetch(MMTS_STATS_SQL, w0, w1)
    states = await ctx.fetch(MMTS_STATE_SQL, w0, w1)
    if not stats and not states:
        last = (await ctx.fetch(MMTS_LAST_SQL, w1))[0]["last_t"]
        return (f"No MMTS sensor readings in the window ({_ts(w0)} to {_ts(w1)})"
                + (f"; no MMTS reading since {_ts(last)}." if last else ".")), True

    columns = ["device", "metric", "readings", "min", "median", "max", "last value",
               "last reading", "share of readings (%)"]
    table, devices, flags = [], [], []
    newest = max([r["last_t"] for r in stats] + [r["last_t"] for r in states])
    limit = timedelta(minutes=STALE_MIN)
    if live and now - newest > limit:
        flags.append(f"no MMTS sensor reading since {_ts(newest)}")
    for r in stats:
        table.append({"device": r["dev"], "metric": r["metric"], "readings": r["n"],
                      "min": _f(r["v_min"]), "median": _f(r["v_med"]), "max": _f(r["v_max"]),
                      "last value": _f(r["last_v"]), "last reading": r["last_t"],
                      "share of readings (%)": None})
        devices.append({"device": r["dev"], "metric": r["metric"],
                        "min_median_max": [_f(r["v_min"], 1), _f(r["v_med"], 1),
                                           _f(r["v_max"], 1)],
                        "last": _f(r["last_v"], 1)})
        if live and newest - r["last_t"] > limit:
            flags.append(f"no reading from {r['dev']} ({r['metric']}) since {_ts(r['last_t'])}")
    state_numbers = None
    if states:
        total = sum(r["n"] for r in states)
        current = max(states, key=lambda r: r["last_t"])
        for r in states:
            is_last = r is current
            table.append({"device": "System Status",
                          "metric": f"system_C state {_state(r['state'])}"
                                    + (" (latest)" if is_last else ""),
                          "readings": r["n"], "min": None, "median": None, "max": None,
                          "last value": _state(r["state"]) if is_last else None,
                          "last reading": r["last_t"],
                          "share of readings (%)": round(100.0 * r["n"] / total, 1)})
        state_numbers = {
            "latest_state": _state(current["state"]), "latest_at": _ts(current["last_t"]),
            "share_of_readings_pct": {_state(r["state"]): round(100.0 * r["n"] / total, 1)
                                      for r in states}}
        if live and newest - current["last_t"] > limit:
            flags.append(f"no system state reading since {_ts(current['last_t'])}")

    chart_rows = await ctx.fetch(MMTS_CHART_SQL, w0, w1, bin_s)
    title = f"MMTS status — {label}"
    path = await _save_chart(ctx, "mmts", chart_rows, hours, None, title)
    caption = (f"{_ts(w0)} to {_ts(w1)}; temperatures and dew points averaged in "
               f"{_bin_text(bin_s)} bins, system state as the most frequent value per bin")
    await emit_chart(ctx, path, title, caption, columns, table,
                     sql=MMTS_STATS_SQL.strip() + ";\n\n" + MMTS_STATE_SQL.strip())
    numbers = {
        "window": {"from": _ts(w0), "to": _ts(w1), "hours": hours},
        "devices": devices, "system_state": state_numbers,
        "flags": _cap(flags),
        "note": ("system_C is a state code (0–5); its share is the share of logged readings "
                 "in the window. No limits are configured for the MMTS sensors, so only "
                 "missing data is flagged"),
    }
    return reply(f"Chart of MMTS temperatures, dew points and system state ({label}) "
                 "displayed to the user, with the per-device statistics table under it.",
                 numbers), True
