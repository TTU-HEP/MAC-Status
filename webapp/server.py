#!/usr/bin/env python3
"""
Web front end for the TTU MAC natural-language database agent.

Lab members sign in with their name and a shared lab password, ask questions
in plain English, and watch the answer stream in live: each SQL query, its
result table (plots shown inline), then the summary. All database access
reuses nl_query_agent.py unchanged: only validated SELECT statements, run as
`viewer` inside a READ ONLY transaction.

Runs on an Anthropic API key (pay per use). Token usage is logged per user
to webapp/data/usage.jsonl and capped per question, per user per day, and
for the whole site per day.

Environment (normally from ~/.config/macdb-web/env):
    ANTHROPIC_API_KEY             required
    MACDB_WEB_PASSWORD            shared lab password; leave empty for no sign-in
                                  (then usage is tracked and capped per IP)
    MACDB_WEB_SECRET              optional, cookie signing key (random if unset:
                                  everyone is signed out on restart)
    MACDB_WEB_HOST / _PORT        default 127.0.0.1 / 8510
    MACDB_WEB_USER_DAILY_TOKENS   default 1,000,000 per user per day
    MACDB_WEB_DAILY_TOKENS        default 5,000,000 for the site per day
    MAC_AGENT_MODEL               default claude-haiku-5-5 (from nl_query_agent)

Run:
    venv/bin/python webapp/server.py
"""

import asyncio
import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import sys
import time
from datetime import date, datetime, timedelta
from decimal import Decimal

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)

import anthropic  # noqa: E402
import asyncpg  # noqa: E402
import uvicorn  # noqa: E402
from fastapi import FastAPI, Form, Request  # noqa: E402
from fastapi.responses import (  # noqa: E402
    FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response,
    StreamingResponse,
)

import nl_query_agent as base  # noqa: E402
import plotting  # noqa: E402
import skills  # noqa: E402
from reports import make_report as report  # noqa: E402

# chart and report styles are both process-global: one lock for every render
report.RENDER_LOCK = plotting.STYLE_LOCK

# ----------------------------------------
# Configuration
# ----------------------------------------
PASSWORD = os.getenv("MACDB_WEB_PASSWORD", "")
SECRET = (os.getenv("MACDB_WEB_SECRET") or secrets.token_hex(32)).encode()
HOST = os.getenv("MACDB_WEB_HOST", "127.0.0.1")
PORT = int(os.getenv("MACDB_WEB_PORT", "8510"))
USER_DAILY_TOKENS = int(os.getenv("MACDB_WEB_USER_DAILY_TOKENS", "1000000"))
SITE_DAILY_TOKENS = int(os.getenv("MACDB_WEB_DAILY_TOKENS", "5000000"))
MAX_HISTORY_QUESTIONS = 8        # earlier questions are dropped from context
SESSION_IDLE_S = 3 * 3600        # conversations forgotten after 3 h idle
COMPACT_INTERVAL_S = int(os.getenv("MACDB_WEB_COMPACT_S", str(6 * 3600)))
COOKIE = "macdb_session"
COOKIE_MAX_AGE = 14 * 86400
MAX_QUESTION_CHARS = 2000

DATA_DIR = os.path.join(HERE, "data")
USAGE_LOG = os.path.join(DATA_DIR, "usage.jsonl")
INDEX_HTML = os.path.join(HERE, "static", "index.html")
CHART_DIR = os.path.join(DATA_DIR, "charts")
REPORT_DIR = os.path.join(DATA_DIR, "reports")
REPORT_MAX_AGE_DAYS = 90
PLOT_MAX_ROWS = 20000

AUTH = bool(PASSWORD)  # no password set: open site, users tracked by IP

CLIENT = anthropic.AsyncAnthropic() if os.getenv("ANTHROPIC_API_KEY") else None
DB = base.Database(base.resolve_db_password())

# The CLI tool description and prompt talk about a terminal; adapt for the web.
RUN_SQL_TOOL = dict(base.RUN_SQL_TOOL)
RUN_SQL_TOOL["description"] = RUN_SQL_TOOL["description"].replace(
    "printed directly to the user's terminal", "shown directly to the user on the web page"
)
REPORT_TOOL = {
    "name": "make_report",
    "description": (
        "Build the TTU MAC Report PDF (slides) for a date range: title (TTU MAC Report "
        "<start> to <end>, author Dobby), at a glance, production, IV curves, testing "
        "results, alignment (standard accuracy plot), environment (temperature, "
        "humidity, particle counts) and a backup slide of alignment outliers with their "
        "assembly tray and position. Uses fixed read-only queries; the PDF is delivered "
        "to the user automatically. Returns the report's key numbers as JSON."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "start": {"type": "string", "description": "first day, YYYY-MM-DD"},
            "end": {"type": "string", "description": "last day (inclusive), YYYY-MM-DD"},
        },
        "required": ["start", "end"],
    },
}


IV_TOOL = {
    "name": "make_iv_plot",
    "description": (
        "Draw ONE module's IV curves in the lab's standard per-module format and show it to "
        "the user: one panel per test date (an 'IV Curve Set'), every curve of that date "
        "labelled with its relative humidity and temperature, plus the IV grade and I(500V) "
        "of the last curve. Uses a fixed read-only query on module_iv_test. Returns each "
        "panel's numbers as JSON."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "module": {"type": "string",
                       "description": "Module name, or its bare serial number (e.g. 823)."},
            "dates": {"type": "array", "items": {"type": "string"},
                      "description": "Optional test dates to show, YYYY-MM-DD."},
            "stage": {"type": "string",
                      "description": "Optional: only tests whose assembly stage (status_desc) "
                                     "contains this, e.g. 'Completely Encapsulated', 'Bolted'."},
            "comment": {"type": "string",
                        "description": "Optional: only tests whose comment contains this, "
                                       "e.g. 'post_MMTS'."},
            "temperature": {"type": "string", "enum": ["room", "cold", "all"],
                            "description": "Optional climate filter: only curves taken at "
                                           "room temperature (> 10 C) or cold (< -30 C)."},
            "rh_max": {"type": "number",
                       "description": "Optional: only curves taken at or below this "
                                      "relative humidity in percent."},
            "max_sets": {"type": "integer",
                         "description": "Most recent test dates to show (default 6, max 9)."},
            "show_sql": {"type": "boolean",
                         "description": "Only when the user asks to see the SQL: also "
                                        "return the SELECT this tool runs."},
        },
        "required": ["module"],
    },
}

SQL_IV_SETS = """
SELECT t.mod_ivtest_no, t.module_name, t.date_test, t.time_test, t.rel_hum, t.temp_c, t.grade,
       t.status_desc, t.comment, t.meas_v, t.meas_i,
       (SELECT max(v) FROM unnest(t.program_v) v) AS program_v_max, mi.sen_thickness
FROM module_iv_test t
LEFT JOIN module_info mi ON mi.module_name = t.module_name
WHERE t.module_name ILIKE $1 AND t.meas_v IS NOT NULL AND t.meas_i IS NOT NULL
  AND ($2::date[] IS NULL OR t.date_test = ANY($2))
  AND ($3::text IS NULL OR t.status_desc ILIKE $3)
  AND ($4::text IS NULL OR t.comment ILIKE $4)
  AND ($5::text IS NULL
       OR ($5 = 'room' AND (CASE WHEN t.temp_c ~ '^\\s*-?[0-9.]+\\s*$' THEN t.temp_c::numeric END) > 10)
       OR ($5 = 'cold' AND (CASE WHEN t.temp_c ~ '^\\s*-?[0-9.]+\\s*$' THEN t.temp_c::numeric END) < -30))
  AND ($6::numeric IS NULL
       OR (CASE WHEN t.rel_hum ~ '^\\s*-?[0-9.]+\\s*$' THEN t.rel_hum::numeric END) <= $6)
ORDER BY t.date_test, t.time_test NULLS FIRST, t.mod_ivtest_no"""
IV_COLUMNS = ["date", "curves", "stage", "conditions", "last_curve_grade", "grade_source",
              "last_curve_I_500V_uA", "last_curve_max_voltage_V", "program_voltage_V"]

ALIGN_TOOL = {
    "name": "make_alignment_plot",
    "description": (
        "Draw the standard alignment accuracy plot and show it to the user: x/y offsets of "
        "the sensor (protomodule) and the PCB (module) w.r.t. the baseplate with the 50 and "
        "100 um tolerance boxes, plus the angle gauge. Uses the latest inspection of each "
        "assembly, from fixed read-only queries. Give modules for specific parts, and/or "
        "start and end for every assembly inspected in a period (a summary). Returns the "
        "tolerance counts and outliers as JSON."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "modules": {"type": "array", "items": {"type": "string"},
                        "description": "Module names, name fragments (e.g. a type prefix "
                                       "like MLF3TD) or bare serial numbers (e.g. 848)."},
            "start": {"type": "string", "description": "first inspection day, YYYY-MM-DD"},
            "end": {"type": "string", "description": "last inspection day (inclusive), YYYY-MM-DD"},
            "latest": {"type": "integer",
                       "description": "Only the N modules with the most recent inspection "
                                      "date and time (max 60), e.g. 10 for 'the last 10 "
                                      "modules inspected'. Alone, or within modules / "
                                      "start and end."},
            "title": {"type": "string", "description": "Optional plot title."},
            "show_sql": {"type": "boolean",
                         "description": "Only when the user asks to see the SQL: also "
                                        "return the SELECTs this tool runs."},
        },
    },
}


def report_dates(today: date) -> dict:
    """Concrete date ranges for the REPORTS instructions (models miscount days)."""
    week_start, _ = report.period_range("weekly", today)
    month_start = today.replace(day=1)
    last_month_end = month_start - timedelta(days=1)
    monday = today - timedelta(days=today.weekday())
    return {"today": today.isoformat(),
            "weekday": today.strftime("%A"),
            "yesterday": (today - timedelta(days=1)).isoformat(),
            "week_start": week_start.isoformat(),      # rolling 7 days (the weekly report)
            "monday": monday.isoformat(),              # calendar week, Monday first
            "last_week_start": (monday - timedelta(days=7)).isoformat(),
            "last_week_end": (monday - timedelta(days=1)).isoformat(),
            "month_start": month_start.isoformat(),
            "last_month_start": last_month_end.replace(day=1).isoformat(),
            "last_month_end": last_month_end.isoformat()}


# ----------------------------------------
# Signed session cookie (name + session id)
# ----------------------------------------
def _sign(payload: str) -> str:
    return hmac.new(SECRET, payload.encode(), hashlib.sha256).hexdigest()[:32]


def make_cookie(name: str) -> str:
    payload = base64.urlsafe_b64encode(
        json.dumps({"n": name, "s": secrets.token_hex(12), "t": int(time.time())}).encode()
    ).decode()
    return f"{payload}.{_sign(payload)}"


def read_cookie(request: Request):
    raw = request.cookies.get(COOKIE, "")
    payload, _, sig = raw.rpartition(".")
    if not payload or not hmac.compare_digest(sig, _sign(payload)):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(payload))
    except ValueError:
        return None
    if time.time() - data.get("t", 0) > COOKIE_MAX_AGE:
        return None
    return data


# Failed-login throttle per client address
FAILED_LOGINS: dict[str, list[float]] = {}


def client_ip(request: Request) -> str:
    # uvicorn (proxy_headers, forwarded_allow_ips=127.0.0.1) already resolves the
    # real client from X-Forwarded-For, skipping the trusted nginx hop. Reading the
    # header's first entry ourselves would trust whatever the client sent.
    return request.client.host if request.client else "?"


def user_name(who: dict, request: Request) -> str:
    """Name used for usage caps and the log."""
    return who["n"] if AUTH else f"guest@{client_ip(request)}"


def login_blocked(ip: str) -> bool:
    recent = [t for t in FAILED_LOGINS.get(ip, []) if time.time() - t < 600]
    FAILED_LOGINS[ip] = recent
    return len(recent) >= 10


# ----------------------------------------
# Conversations and token accounting
# ----------------------------------------
class Session:
    def __init__(self):
        self.messages: list = []
        self.lock = asyncio.Lock()
        self.last_seen = time.time()


SESSIONS: dict[str, Session] = {}
USAGE_TODAY = {"day": date.today().isoformat(), "site": 0, "users": {}}


def _roll_day():
    today = date.today().isoformat()
    if USAGE_TODAY["day"] != today:
        USAGE_TODAY.update(day=today, site=0, users={})


def load_usage_log():
    """Rebuild today's totals from the log so caps survive restarts."""
    if not os.path.exists(USAGE_LOG):
        return
    today = date.today().isoformat()
    with open(USAGE_LOG) as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("ts", "").startswith(today):
                add_usage(rec.get("user", "?"), int(rec.get("tokens", 0)))


def add_usage(user: str, tokens: int):
    _roll_day()
    USAGE_TODAY["site"] += tokens
    key = user.lower()
    USAGE_TODAY["users"][key] = USAGE_TODAY["users"].get(key, 0) + tokens


def cap_message(user: str):
    _roll_day()
    if USAGE_TODAY["site"] >= SITE_DAILY_TOKENS:
        return ("The site's daily usage limit has been reached. "
                "Please try again tomorrow.")
    if USAGE_TODAY["users"].get(user.lower(), 0) >= USER_DAILY_TOKENS:
        return ("You have reached your daily usage limit. "
                "Please try again tomorrow.")
    return None


def log_question(user, ip, question, tokens, n_queries, status):
    os.makedirs(DATA_DIR, exist_ok=True)
    rec = {"ts": datetime.now().isoformat(timespec="seconds"), "user": user, "ip": ip,
           "question": question, "tokens": tokens, "queries": n_queries,
           "status": status, "model": base.MODEL}
    with open(USAGE_LOG, "a") as fh:
        fh.write(json.dumps(rec) + "\n")


def trim_history(messages: list):
    """Compact the session history: drop thinking blocks from completed
    assistant turns (their signatures bind to the exact conversation prefix
    and 400 the next request once anything before them is trimmed) and keep
    only the last MAX_HISTORY_QUESTIONS exchanges, cutting at plain-text
    user questions so tool_use/tool_result pairs stay intact."""
    base.compact_history(messages, MAX_HISTORY_QUESTIONS)


# ----------------------------------------
# System prompt (schema refreshed daily)
# ----------------------------------------
PROMPT_CACHE = {"day": None, "system": None}


async def system_blocks():
    today = date.today().isoformat()
    if PROMPT_CACHE["day"] != today:
        prompt = base.build_system_prompt(await DB.schema_text(), interface="web",
                                          dates=report_dates(date.today()))
        PROMPT_CACHE.update(day=today, system=[
            {"type": "text", "text": prompt, "cache_control": {"type": "ephemeral"}}
        ])
    return PROMPT_CACHE["system"]


# ----------------------------------------
# Agent loop, emitting live events
# ----------------------------------------
PLACEHOLDER = re.compile(r"<(\w+) (image|file), (\d+) kB -> ([^>]+)>")


def webify(cell: str):
    """Turn saved-file placeholders from materialize() into plot links."""
    found = PLACEHOLDER.findall(cell)
    if not found:
        return cell
    return {"files": [
        {"url": "plots/" + os.path.basename(path), "ext": ext, "kb": int(kb),
         "image": kind == "image"}
        for ext, kind, kb, path in found
    ]}


async def fetch_rows(sql: str, limit: int):
    """Like base.Database.run (same read-only connection settings), with a
    custom row limit for plotting."""
    conn = await asyncpg.connect(**DB._conn_kwargs)
    try:
        async with conn.transaction(readonly=True):
            stmt = await conn.prepare(sql)
            columns = [a.name for a in stmt.get_attributes()]
            cursor = await stmt.cursor()
            rows = await cursor.fetch(limit + 1)
    finally:
        await conn.close()
    return columns, rows[:limit], len(rows) > limit


async def handle_plot(spec, emit) -> tuple[str, bool]:
    """Run one make_plot call. Returns (text for the model, whether it ran)."""
    sql = spec.get("sql", "")
    try:
        cleaned = base.validate_sql(sql)
    except ValueError as err:
        await emit({"type": "rejected", "reason": str(err)})
        return f"Query rejected by read-only validator: {err}", False
    try:
        columns, rows, truncated = await fetch_rows(cleaned, PLOT_MAX_ROWS)
    except (asyncpg.PostgresError, OSError, asyncio.TimeoutError) as err:
        await emit({"type": "db_error", "error": str(err)})
        return f"Database error: {err}", False
    try:
        path, summary = await asyncio.to_thread(
            plotting.render_chart, columns, rows, spec, CHART_DIR)
    except ValueError as err:
        await emit({"type": "notice", "text": f"Chart not drawn (the agent will retry): {err}"})
        return f"make_plot error: {err}", False
    display = base.materialize(columns, rows[: base.MAX_ROWS])
    await emit({
        "type": "chart", "url": "charts/" + os.path.basename(path),
        "title": spec.get("title", ""), "sql": cleaned, "columns": columns,
        "n_rows": len(rows), "truncated": truncated, "max_rows": base.MAX_ROWS,
        "rows": [[webify(r[c]) for c in columns] for r in display],
    })
    note = f" (truncated at {PLOT_MAX_ROWS} rows)" if truncated else ""
    return (f"Chart drawn and displayed to the user from {len(rows)} rows{note}.\n"
            f"Plotted series:\n{summary}"), True


async def handle_report(spec, emit) -> tuple[str, bool]:
    """Run one make_report call. Returns (text for the model, whether it ran)."""
    try:
        start = date.fromisoformat(str(spec.get("start", "")).strip())
        end = date.fromisoformat(str(spec.get("end", "")).strip())
        report.check_range(start, end)
    except ValueError as err:
        return f"make_report error: {err}. Give start and end as YYYY-MM-DD, start <= end.", False
    if start > date.today():
        return "make_report error: the period starts in the future.", False
    try:
        path, summary = await report.build_report(start, end, REPORT_DIR, DB._conn_kwargs)
    except (asyncpg.PostgresError, OSError, asyncio.TimeoutError) as err:
        await emit({"type": "db_error", "error": str(err)})
        return f"Database error while building the report: {err}", False
    await emit({"type": "report", "url": "reports/" + os.path.basename(path),
                "title": f"TTU MAC Report {start} to {end}", "pages": summary["slides"]})
    return ("Report built and delivered to the user as a PDF "
            f"({summary['slides']} slides: {', '.join(summary['sections'])}).\n"
            "Key numbers (JSON):\n" + json.dumps(summary, default=str, separators=(",", ":"))), True


ALIGN_COLUMNS = ["part", "name", "x_offset_mu", "y_offset_mu", "ang_offset_deg", "grade",
                 "date_inspect"]


async def handle_iv_plot(spec, emit) -> tuple[str, bool]:
    """Run one make_iv_plot call. Returns (text for the model, whether it ran)."""
    one = skills.clean_modules(spec.get("module"))
    if len(one) > 1:
        return "make_iv_plot error: one module per call.", False
    pattern = report.name_patterns(one)
    if not pattern:
        return "make_iv_plot error: give the module name or serial number.", False
    try:
        days = [date.fromisoformat(str(d).strip()) for d in (spec.get("dates") or [])] or None
    except ValueError as err:
        return f"make_iv_plot error: {err}. Give dates as YYYY-MM-DD.", False

    def like(key):
        term = re.sub(r"[^A-Za-z0-9 _-]", "", str(spec.get(key) or "")).strip()
        return f"%{term}%" if term else None
    try:
        climate = str(spec.get("temperature") or "all").strip().lower()
        if climate not in ("room", "cold", "all"):
            return "make_iv_plot error: temperature must be room, cold or all.", False
        try:
            rh_max = float(spec["rh_max"]) if spec.get("rh_max") is not None else None
        except (TypeError, ValueError):
            return "make_iv_plot error: rh_max must be a number (percent).", False
        tests = await fetch_all(SQL_IV_SETS, pattern[0], days, like("stage"), like("comment"),
                                None if climate == "all" else climate, rh_max)
    except (asyncpg.PostgresError, OSError, asyncio.TimeoutError) as err:
        await emit({"type": "db_error", "error": str(err)})
        return f"Database error: {err}", False
    names = sorted({t["module_name"] for t in tests})
    if not names:
        near = await skills.similar_names(
            skills.Ctx(fetch=fetch_all, emit=emit, chart_dir=CHART_DIR), "module_iv_test",
            pattern)
        near = [n for n in near if not pattern[0].strip("%").upper() in n.upper()]
        return ("No IV tests with measured points match that module and selection, so "
                "there is nothing to plot."
                + (" Names with the same serial number that do have IV tests: "
                   + ", ".join(near) + ". If one is clearly what the user meant (a typo), "
                   "call again with it and say which name you used; otherwise ask."
                   if near else "")), True
    if len(names) > 1:
        return ("make_iv_plot error: that matches several modules: " + ", ".join(names[:12]) +
                ". Call again with one full module name (ask the user which, if unclear)."), False
    all_days = list(dict.fromkeys(t["date_test"] for t in tests))
    try:
        keep = max(1, min(int(spec.get("max_sets") or 6), plotting.IV_MAX_SETS))
    except (TypeError, ValueError):
        keep = 6
    shown_days = set(all_days[-keep:])
    tests = [t for t in tests if t["date_test"] in shown_days]
    try:
        path, sets = await asyncio.to_thread(plotting.render_iv_sets, names[0], tests, CHART_DIR)
    except ValueError as err:
        return f"make_iv_plot error: {err}", False
    program = {}
    for t in tests:
        if t["program_v_max"] is not None:
            program[t["date_test"].isoformat()] = float(t["program_v_max"])   # last curve wins
    for s in sets:
        s["program_voltage_V"] = program.get(s["date"])
        vmax, prog = s.get("last_curve_max_voltage_V"), s["program_voltage_V"]
        if vmax is not None and prog and float(vmax) < 0.95 * prog:
            final = s.get("last_curve_final_current_uA")
            kind = ("compliance stop" if final is not None
                    and float(final) * 1e-6 >= report.COMPLIANCE_A else "incomplete scan")
            s["flag"] = (f"{kind}: reached {float(vmax):.0f} of {prog:.0f} V — likely dead or "
                         "damaged, to be confirmed by the operator")
    rows = [{**s, "conditions": "; ".join(s["conditions"])} for s in sets]
    await emit({
        "type": "chart", "url": "charts/" + os.path.basename(path),
        "title": f"{names[0]} IV curve sets",
        "caption": "Per-module IV curve sets, one panel per test date. Where no grade is "
                   "stored, the grade shown follows the official IV grading scheme.",
        "sql": SQL_IV_SETS.strip(), "columns": IV_COLUMNS, "n_rows": len(rows),
        "truncated": False, "max_rows": base.MAX_ROWS,
        "rows": [["NULL" if r[c] is None else str(r[c]) for c in IV_COLUMNS] for r in rows],
    })
    omitted = [d.isoformat() for d in all_days if d not in shown_days]
    result = {"module": names[0], "sets_shown": sets}
    if omitted:
        result["earlier_test_dates_not_shown"] = omitted[-40:]
    shown = {"room": "room-temperature curves only (> 10 C)",
             "cold": "cold curves only (< -30 C)"}.get(climate, "curves at every temperature")
    if rh_max is not None:
        shown += f", RH <= {rh_max:g} %"
    return ("IV curve sets drawn and displayed to the user "
            f"({len(sets)} of {len(all_days)} test dates).\n"
            f"Climate: {shown}."
            + ("" if climate != "all" or rh_max is not None else
               " (temperature=room or cold, or rh_max, would narrow it.)") + "\n"
            "Numbers (JSON):\n" + json.dumps(result, default=str, separators=(",", ":"))), True


def _align_cell(v) -> str:
    if v is None:
        return "NULL"
    return f"{float(v):.4g}" if isinstance(v, (float, Decimal)) else str(v)


async def handle_alignment(spec, emit) -> tuple[str, bool]:
    """Run one make_alignment_plot call. Returns (text for the model, whether it ran)."""
    names = skills.clean_modules(spec.get("modules"))
    patterns = report.name_patterns(names)
    start = end = None
    try:
        if spec.get("start") or spec.get("end"):
            start = date.fromisoformat(str(spec.get("start", "")).strip())
            end = date.fromisoformat(str(spec.get("end", "")).strip())
            report.check_range(start, end)
    except ValueError as err:
        return (f"make_alignment_plot error: {err}. Give both start and end as YYYY-MM-DD, "
                "start <= end."), False
    try:
        latest = int(spec["latest"]) if spec.get("latest") not in (None, "") else None
    except (TypeError, ValueError):
        return "make_alignment_plot error: latest must be a whole number.", False
    if latest is not None and latest < 1:
        return "make_alignment_plot error: latest must be at least 1.", False
    if not patterns and start is None and latest is None:
        return ("make_alignment_plot error: give modules, or start and end, or latest "
                "(the N most recently inspected)."), False
    try:
        protos, mods = await report.fetch_alignment(DB._conn_kwargs, patterns, start, end,
                                                    latest)
    except (asyncpg.PostgresError, OSError, asyncio.TimeoutError) as err:
        await emit({"type": "db_error", "error": str(err)})
        return f"Database error: {err}", False
    if not protos and not mods:
        return ("No protomodule or module inspection records match that selection, so "
                "there is nothing to plot."), True
    period = f"inspected {start} to {end}" if start else ""
    if latest is not None:
        days = sorted(r["date_inspect"] for r in mods if r["date_inspect"])
        period = (f"the {len({r['name'] for r in mods})} most recently inspected modules"
                  + (f" (inspected {days[0]} to {days[-1]})" if days else "")
                  + (f", within {start} to {end}" if start else ""))
    picked = ", ".join(str(n) for n in names[:4]) + (" …" if len(names) > 4 else "")
    found = sorted({r["name"] for r in mods} or {r["name"] for r in protos})
    title = str(spec.get("title") or "").strip()[:60] or (
        f"Alignment: {found[0]}" if len(found) == 1 else "Alignment: Assembly Accuracy")
    subtitle = " · ".join(x for x in ("Latest inspection of each assembly",
                                      picked if len(names) > 1 else "", period) if x)
    png = await asyncio.to_thread(report.render_accuracy_png, protos, mods, title, subtitle)
    os.makedirs(CHART_DIR, exist_ok=True)
    fname = f"chart_{time.strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(3)}.png"
    with open(os.path.join(CHART_DIR, fname), "wb") as fh:
        fh.write(png)
    rows = [{**dict(r), "part": part} for part, rs in (("sensor (protomodule)", protos),
                                                        ("PCB (module)", mods)) for r in rs]
    rows.sort(key=lambda r: (r["name"][-4:], r["part"]))
    shown = rows[: base.MAX_ROWS]
    await emit({
        "type": "chart", "url": "charts/" + fname, "title": title,
        "caption": "Standard alignment accuracy plot, from the latest inspection of each assembly",
        "sql": report.SQL_PROTO_ALIGNMENT.strip() + ";\n\n" + report.SQL_MODULE_ALIGNMENT.strip(),
        "columns": ALIGN_COLUMNS, "n_rows": len(rows), "truncated": False,
        "max_rows": base.MAX_ROWS,
        "rows": [[_align_cell(r[c]) for c in ALIGN_COLUMNS] for r in shown],
    })
    summary = {"sensor_wrt_baseplate": report.inspection_stats(protos),
               "pcb_wrt_baseplate": report.inspection_stats(mods),
               "tolerances": {"offset_good_um": report.OFFSET_GOOD,
                              "offset_limit_um": report.OFFSET_LIMIT,
                              "angle_good_deg": report.ANGLE_GOOD,
                              "angle_limit_deg": report.ANGLE_LIMIT}}
    for part, rs in (("sensor_wrt_baseplate", protos), ("pcb_wrt_baseplate", mods)):
        summary[part]["outside_0.04deg"] = [
            r["name"] for r in rs if r["ang_offset_deg"] is not None
            and abs(float(r["ang_offset_deg"])) > report.ANGLE_LIMIT]
        for key in ("outside_100um", "outside_0.04deg", "grade_c"):
            summary[part][key] = summary[part][key][:25]
        diag = report.alignment_diagnosis(rs)
        diag["suspect_measurements"] = diag["suspect_measurements"][:25]
        summary[part].update(diag)
    summary["diagnosis_note"] = (
        "suspect_measurements = values at least 10x the good tolerance "
        f"(>= {report.OFFSET_SUSPECT} um or >= {report.ANGLE_SUSPECT} deg) or NaN: report "
        "them as 'suspect measurement — check the inspection record', separately from "
        "ordinary out-of-tolerance assemblies. shifts / positions = mean offsets that are "
        "large against the tolerance (provisional thresholds). Data statements only; no "
        "causes.")
    if len(rows) <= 12:
        summary["values"] = [{c: _align_cell(r[c]) for c in ALIGN_COLUMNS} for r in rows]
    return ("Accuracy plot drawn and displayed to the user "
            f"({len(protos)} protomodule and {len(mods)} module inspections).\n"
            "Numbers (JSON):\n" + json.dumps(summary, default=str, separators=(",", ":"))), True


async def handle_tool(name, tool_input, emit) -> tuple[str, bool]:
    """Run one tool call. Returns (text for the model, whether it ran).
    Never raises: malformed input comes back to the model as a message it can
    act on instead of ending the user's question with a server error."""
    if not isinstance(tool_input, dict):
        return f"{name} error: the input must be an object.", False
    # trace for logs and smoke tests; the page ignores event types it does not know
    await emit({"type": "tool", "name": name,
                "input": {k: v for k, v in tool_input.items() if k != "sql"}})
    shown_sql = []

    async def emit_and_note(event):          # the fixed SELECTs behind a view or plot
        sql = event.get("sql") if event.get("type") in ("sql", "chart") else None
        if sql and sql not in shown_sql:
            shown_sql.append(sql)
        await emit(event)

    try:
        text, ran = await _dispatch_tool(name, tool_input, emit_and_note)
    except skills.SkillError as err:
        return f"{name} error: {err}", False
    except (asyncpg.PostgresError, OSError, asyncio.TimeoutError) as err:
        await emit({"type": "db_error", "error": str(err)})
        return f"Database error: {err}", False
    except Exception as err:       # noqa: BLE001 — wrong-typed or out-of-range input
        print(f"[tool] {name} failed on input: {type(err).__name__}: {err}", flush=True)
        return (f"{name} error: could not use that input ({type(err).__name__}). Check "
                "the parameter types and ranges in the tool description and try again."), False
    if ran and tool_input.get("show_sql") is True and name != "run_sql" and shown_sql:
        text += ("\nSQL behind this result (fixed read-only SELECT; the user asked to see "
                 "it — show it in a code block):\n" + "\n\n".join(shown_sql)[:6000])
    return text, ran


async def _dispatch_tool(name, tool_input, emit) -> tuple[str, bool]:
    if name == "lab_view":
        return await skills.run(tool_input, skills.Ctx(
            fetch=fetch_all, emit=emit, chart_dir=CHART_DIR, webify=webify))
    if name == "make_alignment_plot":
        return await handle_alignment(tool_input, emit)
    if name == "make_iv_plot":
        return await handle_iv_plot(tool_input, emit)
    if name == "make_plot":
        return await handle_plot(tool_input, emit)
    if name == "make_report":
        return await handle_report(tool_input, emit)
    sql = tool_input.get("sql", "")
    if not isinstance(sql, str):
        return "Query rejected by read-only validator: sql must be text.", False
    try:
        cleaned = base.validate_sql(sql)
    except ValueError as err:
        await emit({"type": "rejected", "reason": str(err)})
        return f"Query rejected by read-only validator: {err}", False
    await emit({"type": "sql", "sql": cleaned})
    try:
        columns, rows, truncated = await DB.run(cleaned)
    except (asyncpg.PostgresError, OSError, asyncio.TimeoutError) as err:
        await emit({"type": "db_error", "error": str(err)})
        return f"Database error: {err}", False
    display = base.materialize(columns, rows)
    await emit({
        "type": "table", "columns": columns, "truncated": truncated,
        "max_rows": base.MAX_ROWS,
        "rows": [[webify(r[c]) for c in columns] for r in display],
    })
    text = base.rows_for_model(columns, display, truncated, shown=True)
    return text.replace("in their terminal", "on the web page"), True


LAB_VIEW_TOOL = skills.tool()
TOOLS = [LAB_VIEW_TOOL, IV_TOOL, ALIGN_TOOL, REPORT_TOOL, plotting.PLOT_TOOL, RUN_SQL_TOOL]


# ----------------------------------------
# Local testing backend: MACDB_WEB_BACKEND=claude-login answers through the
# developer's own Claude login (Claude Agent SDK) instead of an API key —
# same prompt, same tools, same page. For a laptop, not for the deployment.
# ----------------------------------------
BACKEND = os.getenv("MACDB_WEB_BACKEND", "api").strip().lower()
LOCAL = None


async def _prompt_text() -> str:
    return (await system_blocks())[0]["text"]


if BACKEND == "claude-login":
    import local_backend  # noqa: E402
    _ok, _why = local_backend.LocalBackend.available()
    if _ok:
        LOCAL = local_backend.LocalBackend(TOOLS, handle_tool, _prompt_text, base.MODEL,
                                           base.MAX_TOOL_TURNS)
    else:
        print(f"[warn] claude-login backend unavailable: {_why}")


async def run_question_local(key: str, user: str, ip: str, question: str, emit):
    tokens, n_queries, status = 0, 0, "error"
    try:
        result = await LOCAL.ask(key, question, emit)
        tokens, n_queries = int(result.get("tokens") or 0), int(result.get("tool_runs") or 0)
        status = result.get("status") or "error"
        add_usage(user, tokens)
        if status == "too_many_queries":
            await emit({"type": "notice",
                        "text": "Stopped: too many query attempts for one question."})
        elif status != "ok":
            await emit({"type": "error",
                        "text": f"Local Claude session error: {result.get('error') or status}"})
    except asyncio.CancelledError:
        status = "cancelled"
        raise
    except Exception as err:  # never leave the browser hanging
        print(f"[error] {type(err).__name__}: {err}")
        await emit({"type": "error", "text": f"Unexpected server error: {type(err).__name__}"})
    finally:
        log_question(user, ip, question, tokens, n_queries, status)
        try:
            await emit({"type": "usage", "tokens": tokens,
                        "user_today": USAGE_TODAY["users"].get(user.lower(), 0),
                        "user_cap": USER_DAILY_TOKENS})
        except Exception:
            pass


async def run_question(sess: Session, user: str, ip: str, question: str, emit):
    messages = sess.messages
    start = len(messages)
    tokens, n_queries, status = 0, 0, "ok"
    try:
        system = await system_blocks()
        messages.append({"role": "user", "content": question})
        for _ in range(base.MAX_TOOL_TURNS):
            async with CLIENT.messages.stream(
                model=base.MODEL, max_tokens=base.MAX_OUTPUT_TOKENS, system=system,
                tools=TOOLS, messages=messages,
            ) as stream:
                guard = base.ReplyGuard()
                async for event in stream:
                    if event.type == "text":
                        piece = guard.feed(event.text)
                        if piece:
                            await emit({"type": "delta", "text": piece})
                final = await stream.get_final_message()
            step = base.count_usage_tokens(final.usage)
            tokens += step
            add_usage(user, step)
            messages.append({"role": "assistant", "content": final.content})
            text = "".join(b.text for b in final.content if b.type == "text")
            # replaces the streamed text with the checked, final version
            await emit({"type": "text_done", "text": base.scrub_reply(text)})
            if final.stop_reason == "max_tokens":
                # The output budget ran out. Mid tool call the tool_use input
                # is truncated garbage: strip it, nudge the model, retry —
                # otherwise this turn would silently end with no answer and a
                # dangling tool_use in the history.
                if base.handle_truncation(messages):
                    if tokens < base.QUERY_TOKEN_CAP and not cap_message(user):
                        await emit({"type": "notice",
                                    "text": "The reply ran over the output limit "
                                            "mid tool call — retrying with a "
                                            "tighter approach."})
                        continue
                    status = "capped"
                    await emit({"type": "notice",
                                "text": "Stopped: the reply was cut off by the "
                                        "output limit and the usage cap is "
                                        "reached. Try a narrower question."})
                    return
                await emit({"type": "notice",
                            "text": "The answer was cut off by the output limit. "
                                    "Ask a narrower question for the rest."})
                return
            if final.stop_reason != "tool_use":
                return
            results = []
            for block in final.content:
                if block.type == "tool_use":
                    result_text, ran = await handle_tool(block.name, block.input, emit)
                    n_queries += ran
                    results.append({"type": "tool_result", "tool_use_id": block.id,
                                    "content": result_text})
            messages.append({"role": "user", "content": results})
            stop = None
            if tokens >= base.QUERY_TOKEN_CAP:
                stop = ("Stopped: this question hit its usage limit. "
                        "Try asking something narrower.")
            stop = stop or cap_message(user)
            if stop:
                status = "capped"
                await emit({"type": "notice", "text": stop})
                return
        status = "too_many_queries"
        await emit({"type": "notice",
                    "text": "Stopped: too many query attempts for one question."})
    except asyncio.CancelledError:
        status = "cancelled"
        raise
    except anthropic.APIError as err:
        status = "api_error"
        await emit({"type": "error", "text": f"Claude API error: {err}"})
    except (asyncpg.PostgresError, OSError) as err:
        status = "db_error"
        await emit({"type": "error", "text": f"Database connection error: {err}"})
    except Exception as err:  # never leave the browser hanging
        status = "error"
        print(f"[error] {type(err).__name__}: {err}")
        await emit({"type": "error", "text": f"Unexpected server error: {type(err).__name__}"})
    finally:
        # Roll back any failed exchange HERE, not in the except branches: a
        # cancellation landing on an emit() await inside a handler would skip
        # a rollback placed after it and leave a dangling tool_use turn that
        # 400s every later request. finally always runs, before any emit.
        if status != "ok":
            del messages[start:]
        trim_history(messages)
        log_question(user, ip, question, tokens, n_queries, status)
        try:
            await emit({"type": "usage", "tokens": tokens,
                        "user_today": USAGE_TODAY["users"].get(user.lower(), 0),
                        "user_cap": USER_DAILY_TOKENS})
        except Exception:
            pass


# ----------------------------------------
# Periodic session sweep: every COMPACT_INTERVAL_S (default 6 h), drop idle
# conversations and compact every live user's history, so long-lived sessions
# shed thinking blocks and old exchanges even when nobody asks a question.
# ----------------------------------------
async def compact_all_sessions():
    now = time.time()
    dropped = compacted = 0
    for sid in [s for s, v in SESSIONS.items() if now - v.last_seen > SESSION_IDLE_S]:
        SESSIONS.pop(sid, None)
        if LOCAL is not None:
            await LOCAL.reset(sid)
        dropped += 1
    for sess in list(SESSIONS.values()):
        if sess.lock.locked():  # mid-question: run_question compacts when done
            continue
        async with sess.lock:
            trim_history(sess.messages)
            compacted += 1
    if dropped or compacted:
        print(f"[sweep] sessions: {compacted} compacted, {dropped} idle dropped, "
              f"{len(SESSIONS)} live")


async def session_sweeper():
    while True:
        await asyncio.sleep(COMPACT_INTERVAL_S)
        try:
            await compact_all_sessions()
        except Exception as err:
            print(f"[sweep] error: {err}")


# ----------------------------------------
# Web routes
# ----------------------------------------
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@app.on_event("startup")
async def start_session_sweeper():
    asyncio.create_task(session_sweeper())


@app.on_event("shutdown")
async def stop_local_backend():
    if LOCAL is not None:
        await LOCAL.close()


def login_page(error: str = "") -> HTMLResponse:
    err = f'<p class="err">{html.escape(error)}</p>' if error else ""
    return HTMLResponse(LOGIN_HTML.replace("{{ERROR}}", err))


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    page = FileResponse(INDEX_HTML, headers={"Cache-Control": "no-cache"})
    if not read_cookie(request):
        if AUTH:
            return login_page()
        # open site: hand out an anonymous session for conversation memory
        page.set_cookie(COOKIE, make_cookie("Guest"), max_age=COOKIE_MAX_AGE,
                        httponly=True, samesite="lax")
    return page


@app.post("/login")
async def login(request: Request, name: str = Form(""), password: str = Form("")):
    if not AUTH:
        return RedirectResponse("./", status_code=303)
    ip = client_ip(request)
    if login_blocked(ip):
        return login_page("Too many failed attempts. Try again in a few minutes.")
    name = re.sub(r"\s+", " ", name).strip()[:40]
    if not name:
        return login_page("Please enter your name.")
    if not hmac.compare_digest(password.encode(), PASSWORD.encode()):
        FAILED_LOGINS.setdefault(ip, []).append(time.time())
        return login_page("Wrong lab password.")
    resp = RedirectResponse("./", status_code=303)
    resp.set_cookie(COOKIE, make_cookie(name), max_age=COOKIE_MAX_AGE,
                    httponly=True, samesite="lax")
    return resp


@app.post("/logout")
async def logout():
    resp = RedirectResponse("./", status_code=303)
    resp.delete_cookie(COOKIE)
    return resp


@app.get("/api/me")
async def me(request: Request):
    who = read_cookie(request)
    if not who:
        return JSONResponse({"error": "signed out"}, status_code=401)
    _roll_day()
    return {"name": who["n"], "auth": AUTH, "model": base.MODEL,
            "db": base.CONFIG.get("dbname", ""),
            "ready": CLIENT is not None or LOCAL is not None,
            "backend": "claude-login" if LOCAL is not None else "api",
            "user_today": USAGE_TODAY["users"].get(user_name(who, request).lower(), 0),
            "user_cap": USER_DAILY_TOKENS}


@app.post("/api/reset")
async def reset(request: Request):
    who = read_cookie(request)
    if not who:
        return JSONResponse({"error": "signed out"}, status_code=401)
    SESSIONS.pop(who["s"], None)
    if LOCAL is not None:
        await LOCAL.reset(who["s"])
    return {"ok": True}


@app.post("/api/ask")
async def ask(request: Request):
    who = read_cookie(request)
    if not who:
        return JSONResponse({"error": "Signed out. Reload the page."}, status_code=401)
    if not request.headers.get("content-type", "").startswith("application/json"):
        return JSONResponse({"error": "Bad request."}, status_code=400)
    body = await request.json()
    question = str(body.get("question", "")).strip()[:MAX_QUESTION_CHARS]
    if not question:
        return JSONResponse({"error": "Empty question."}, status_code=400)
    if CLIENT is None and LOCAL is None:
        return JSONResponse({"error": "The server has no ANTHROPIC_API_KEY configured."},
                            status_code=503)
    user = user_name(who, request)
    capped = cap_message(user)
    if capped:
        return JSONResponse({"error": capped}, status_code=429)

    # forget idle conversations
    now = time.time()
    for sid in [s for s, v in SESSIONS.items() if now - v.last_seen > SESSION_IDLE_S]:
        SESSIONS.pop(sid, None)
        if LOCAL is not None:
            await LOCAL.reset(sid)
    sess = SESSIONS.setdefault(who["s"], Session())
    sess.last_seen = now
    if sess.lock.locked():
        return JSONResponse({"error": "Still answering your previous question."},
                            status_code=409)

    queue: asyncio.Queue = asyncio.Queue()

    async def emit(event):
        await queue.put(json.dumps(event, default=str) + "\n")

    async def worker():
        try:
            async with sess.lock:
                if LOCAL is not None:
                    await run_question_local(who["s"], user, client_ip(request), question, emit)
                else:
                    await run_question(sess, user, client_ip(request), question, emit)
        finally:
            await queue.put(None)

    task = asyncio.create_task(worker())

    async def stream():
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                yield item
        finally:
            if not task.done():  # browser went away: stop spending tokens
                task.cancel()

    return StreamingResponse(stream(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


# ----------------------------------------
# Quick links (fixed read-only SQL from upstream web_ui.py, no model tokens)
# ----------------------------------------
async def fetch_all(sql: str, *args):
    conn = await asyncpg.connect(**DB._conn_kwargs)
    try:
        async with conn.transaction(readonly=True):
            return await conn.fetch(sql, *args)
    finally:
        await conn.close()


@app.get("/api/env_plot")
async def env_plot(request: Request, source: str = "lab", hours: int = 6):
    if not read_cookie(request):
        return JSONResponse({"error": "signed out"}, status_code=401)
    hours = min(max(int(hours), 1), 48)
    part_rows = None
    if source == "lab":
        rows = await fetch_all("""
            SELECT date_trunc('minute', log_timestamp) AS t, log_location AS loc,
                   avg(temp_c) AS temp, avg(rel_hum) AS rh
            FROM temp_humidity
            WHERE log_timestamp > now() - make_interval(hours => $1)
            GROUP BY 1, 2 ORDER BY 1""", hours)
        part_rows = await fetch_all("""
            SELECT log_timestamp AS t, log_location AS loc,
                   prtcls_per_cubic_m_500nm AS p500,
                   prtcls_per_cubic_m_1um AS p1000,
                   prtcls_per_cubic_m_5um AS p5000
            FROM particulate_counts
            WHERE log_timestamp > now() - make_interval(hours => $1)
            ORDER BY 1""", hours)
    else:
        source = "mmts"
        rows = await fetch_all("""
            SELECT date_trunc('minute', log_timestamp) AS t, device_name AS dev,
                   metric, avg(value) AS v
            FROM mmts_sensors_logging
            WHERE metric IN ('temperature_C', 'dewpoint_C', 'system_C')
              AND log_timestamp > now() - make_interval(hours => $1)
            GROUP BY 1, 2, 3 ORDER BY 1""", hours)
    png = await asyncio.to_thread(plotting.render_env, source, rows, hours, part_rows)
    return Response(png, media_type="image/png", headers={"Cache-Control": "no-store"})


@app.get("/api/production")
async def production(request: Request):
    if not read_cookie(request):
        return JSONResponse({"error": "signed out"}, status_code=401)
    rows = await fetch_all("""
        WITH latest AS (
          -- any grade overrules no grade: the latest GRADED run per module
          SELECT DISTINCT ON (q.module_no) q.module_no, q.final_grade
          FROM module_qc_summary q
          WHERE q.final_grade IS NOT NULL
          ORDER BY q.module_no, q.grade_timestamp DESC NULLS LAST, q.mod_qc_no DESC
        )
        SELECT left(m.module_name, 9) AS type,
          count(*) AS total,
          count(*) FILTER (WHERE l.final_grade = 'A') AS "A",
          count(*) FILTER (WHERE l.final_grade = 'B') AS "B",
          count(*) FILTER (WHERE l.final_grade = 'C') AS "C",
          count(*) FILTER (WHERE l.final_grade = 'F') AS "F",
          count(*) FILTER (WHERE l.module_no IS NULL) AS ungraded
        FROM module_info m LEFT JOIN latest l USING (module_no)
        GROUP BY 1 ORDER BY total DESC""")
    columns = ["type", "total", "A", "B", "C", "F", "ungraded"] if rows else []
    return {"columns": columns, "rows": [[str(r[c]) for c in columns] for r in rows]}


@app.get("/charts/{name}")
async def chart(name: str, request: Request):
    if not read_cookie(request):
        return JSONResponse({"error": "signed out"}, status_code=401)
    path = os.path.join(CHART_DIR, os.path.basename(name))
    if not os.path.isfile(path):
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(path)


@app.get("/reports/{name}")
async def report_file(name: str, request: Request):
    if not read_cookie(request):
        return JSONResponse({"error": "signed out"}, status_code=401)
    name = os.path.basename(name)
    path = os.path.join(REPORT_DIR, name)
    if not name.endswith(".pdf") or not os.path.isfile(path):
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(path, media_type="application/pdf", filename=name,
                        content_disposition_type="inline")


def cleanup_reports():
    """Delete report PDFs older than REPORT_MAX_AGE_DAYS."""
    if not os.path.isdir(REPORT_DIR):
        return
    cutoff = time.time() - REPORT_MAX_AGE_DAYS * 86400
    for name in os.listdir(REPORT_DIR):
        p = os.path.join(REPORT_DIR, name)
        if name.endswith((".pdf", ".tmp")) and os.path.getmtime(p) < cutoff:
            os.remove(p)


@app.get("/plots/{name}")
async def plot(name: str, request: Request):
    if not read_cookie(request):
        return JSONResponse({"error": "signed out"}, status_code=401)
    path = os.path.join(base.PLOTS_DIR, os.path.basename(name))
    if not os.path.isfile(path):
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(path)


LOGIN_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MAC-BOT Dobby</title>
<style>
:root{color-scheme:light;--bg:#eef7f1;--panel:#fff;--accent:#5fae8d;--accent-soft:#c4e5d5;--text:#2f473c;--muted:#7fa191;--border:#ddeee4;--warn:#fdf0dc;--warn-text:#a8793a}
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;background:var(--bg);color:var(--text);font:15px/1.55 -apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;padding:16px}
form{background:var(--panel);border:1px solid var(--border);border-radius:24px;padding:28px;width:100%;max-width:360px;box-shadow:0 4px 16px rgba(60,50,90,.07)}
.brand{display:flex;align-items:center;gap:10px;margin-bottom:14px}
.logo{width:38px;height:38px;border-radius:14px;background:var(--accent-soft);color:var(--accent);display:flex;align-items:center;justify-content:center;font-size:20px}
h1{font-size:16px;margin:0;font-weight:650}p{margin:0;color:var(--muted);font-size:12px}
label{display:block;font-size:12.5px;font-weight:600;margin:12px 0 4px}
input{width:100%;padding:9px 14px;border:1px solid var(--border);border-radius:14px;background:var(--bg);color:var(--text);font:inherit;outline:none}
input:focus{border-color:var(--accent)}
button{margin-top:18px;width:100%;padding:10px;border:0;border-radius:16px;background:var(--accent);color:#fff;font:inherit;font-weight:600;cursor:pointer}
.err{color:var(--warn-text);background:var(--warn);border-radius:12px;padding:6px 12px;margin:12px 0 0;font-size:12.5px}
</style></head><body>
<form method="post" action="login">
<div class="brand"><div class="logo">⬡</div><div><h1>MAC-BOT Dobby</h1><p>TTU MAC database · read-only</p></div></div>
<label for="name">Your name</label><input id="name" name="name" autocomplete="name" required maxlength="40">
<label for="pw">Lab password</label><input id="pw" name="password" type="password" required>
<button>Sign in</button>{{ERROR}}
</form></body></html>"""


if __name__ == "__main__":
    load_usage_log()
    plotting.cleanup(CHART_DIR)
    cleanup_reports()
    if LOCAL is not None:
        print("[local] answering through the local Claude login (MACDB_WEB_BACKEND=claude-login)")
    elif CLIENT is None:
        print("[warn] ANTHROPIC_API_KEY not set: the site will load but cannot answer.")
    print(f"MAC database Q&A on http://{HOST}:{PORT}/ (model {base.MODEL})")
    uvicorn.run(app, host=HOST, port=PORT, proxy_headers=True,
                forwarded_allow_ips="127.0.0.1", log_level="info")
