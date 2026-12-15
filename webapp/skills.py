"""Fixed read-only lab views for the web agent (the `lab_view` tool).

The model names a view and gives a few parameters; the server runs fixed,
parameterized SELECTs in a read-only transaction, draws any chart, shows the
table to the user, and hands the model compact numbers plus ready-made flags.
That keeps the deployment's small model on a short path — one tool call and
no SQL to write — for the lab's common requests.

Views live in the views_*.py modules next to this file, one module per skill
group. Each registers itself with @view; load_views() imports them all.
"""

import asyncio
import importlib
import json
import os
import re
import statistics
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime
from decimal import Decimal

import asyncpg

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
for _p in (HERE, REPO):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import nl_query_agent as base  # noqa: E402
from reports import make_report as report  # noqa: E402
import plotting                # noqa: E402

VIEW_MODULES = ["views_iv", "views_pedestal", "views_process", "views_mmts_env",
                "views_grades"]
MAX_ROWS = base.MAX_ROWS            # rows shown per table
MAX_FLAGS = 25                      # flagged items listed back to the model


class SkillError(ValueError):
    """Bad or unusable parameters: the message goes back to the model."""


@dataclass
class Ctx:
    fetch: callable          # async fetch(sql, *args) -> list[asyncpg.Record], read-only
    emit: callable           # async emit(event dict) -> shown on the web page
    chart_dir: str           # where chart_*.png files are written
    webify: callable = None  # turns materialize() file placeholders into image links


@dataclass
class View:
    name: str
    summary: str             # one line for the tool description
    func: callable = field(repr=False, default=None)


VIEWS: dict[str, View] = {}


def view(name: str, summary: str):
    """Register `async def f(spec: dict, ctx: Ctx) -> tuple[str, bool]` as a view.
    It returns (text for the model, whether it ran)."""
    def deco(func):
        VIEWS[name] = View(name, summary, func)
        return func
    return deco


def load_views():
    for mod in VIEW_MODULES:
        importlib.import_module(mod)
    return VIEWS


# ----------------------------------------
# Parameters
# ----------------------------------------
TEMPERATURES = ("room", "cold", "all")


MAX_NAMES = report.MAX_ALIGNMENT_NAMES      # module names accepted in one call
NAME_CHARS = 40


def clean_modules(value) -> list[str]:
    """The `modules` input as a clean list of name fragments: a single name or
    number is accepted, each name is reduced to letters, digits and '-' (so it
    is safe to echo in a title), and input that would silently select
    something else than asked is refused."""
    if value is None or value == "" or value == []:
        return []
    if isinstance(value, bool) or isinstance(value, dict):
        raise SkillError("modules must be a list of module names or serial numbers.")
    if isinstance(value, (str, int)):
        value = [value]
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")) or value != int(value):
            raise SkillError("modules must be a list of module names or serial numbers.")
        value = [int(value)]
    try:
        raw = list(value)
    except TypeError:
        raise SkillError("modules must be a list of module names or serial numbers.")
    if len(raw) > MAX_NAMES:
        raise SkillError(f"at most {MAX_NAMES} module names per call ({len(raw)} given); "
                         "use a type prefix (e.g. MLF3TD) or a period instead.")
    out = []
    for x in raw:
        if isinstance(x, (dict, list, bool)) or x is None:
            raise SkillError("modules must be a list of module names or serial numbers.")
        if isinstance(x, float) and x == x and abs(x) < 1e9 and x == int(x):
            x = int(x)
        term = re.sub(r"[^A-Za-z0-9-]", "", str(x))[:NAME_CHARS]
        if not term:
            raise SkillError(f"'{str(x)[:20]}' is not a module name or serial number "
                             "(letters, digits and '-' only; wildcards are not needed).")
        out.append(term)
    return out


def selection(spec, need=True):
    """(name patterns or None, start date or None, end date or None).
    Patterns are for `col ILIKE ANY($n::text[])`; a bare serial becomes
    '%0119'. With need=True, at least one of modules / period is required."""
    names = clean_modules(spec.get("modules"))
    patterns = report.name_patterns(names) or None
    start = end = None
    if spec.get("start") or spec.get("end"):
        try:
            start = date.fromisoformat(str(spec.get("start") or spec.get("end")).strip())
            end = date.fromisoformat(str(spec.get("end") or spec.get("start")).strip())
        except ValueError:
            raise SkillError("start and end must be dates as YYYY-MM-DD.")
        if start > end:
            raise SkillError("start must not be after end.")
        if not (date(2000, 1, 1) <= start and end <= date(2100, 1, 1)):
            raise SkillError("dates must be between 2000 and 2100.")
    if need and not patterns and start is None:
        raise SkillError("give modules, or start and end, or both.")
    return patterns, start, end


def temperature(spec, default="all"):
    t = str(spec.get("temperature") or default).strip().lower()
    if t not in TEMPERATURES:
        raise SkillError("temperature must be one of: room, cold, all.")
    return t


def choice(spec, key, options, default):
    v = str(spec.get(key) or default).strip().lower()
    if v not in options:
        raise SkillError(f"{key} must be one of: {', '.join(options)}.")
    return v


def like(value):
    """A user-supplied text fragment as an ILIKE pattern, or None."""
    term = re.sub(r"[^A-Za-z0-9 _.:-]", "", str(value or "")).strip()
    return f"%{term}%" if term else None


def period_text(start, end):
    if start is None:
        return "all time"
    return str(start) if start == end else f"{start} to {end}"


# ----------------------------------------
# SQL fragments
# ----------------------------------------
def temp_num(alias):
    """temp_c is free text; this is its numeric value or NULL."""
    return (f"(CASE WHEN {alias}.temp_c ~ '^\\s*-?[0-9.]+\\s*$' "
            f"THEN {alias}.temp_c::numeric END)")


def temp_class_sql(alias):
    n = temp_num(alias)
    return f"(CASE WHEN {n} < -30 THEN 'cold' WHEN {n} > 10 THEN 'room' ELSE 'other' END)"


def temp_cond(alias, temp):
    """' AND ...' restricting to room (> 10 C) or cold (< -30 C) tests; '' for all."""
    if temp == "room":
        return f" AND {temp_num(alias)} > 10"
    if temp == "cold":
        return f" AND {temp_num(alias)} < -30"
    return ""


def temp_class(value):
    """Python twin of temp_class_sql for a temp_c text/number."""
    try:
        t = float(str(value).strip())
    except (TypeError, ValueError):
        return "other"
    return "cold" if t < -30 else "room" if t > 10 else "other"


# Grading rule: ANY GRADE OVERRULES NO GRADE — the latest graded run per module.
LATEST_GRADED = """
SELECT DISTINCT ON (module_no) module_no, final_grade, proto_grade, module_grade,
       iv_grade, readout_grade, grade_timestamp
FROM module_qc_summary
WHERE final_grade IS NOT NULL
ORDER BY module_no, grade_timestamp DESC NULLS LAST, mod_qc_no DESC"""


# ----------------------------------------
# IV numbers shared by several views (official IV grading scheme)
# ----------------------------------------
def iv_metrics(row):
    """Numbers for one module_iv_test row holding meas_v, meas_i and, when
    selected, program_v_max (max |programmed voltage|) and sen_thickness.
    Returns grade (A/B/C/F or None when the scan cannot be graded),
    i500_uA, vmax_V, program_V, final_uA and flags (list of str)."""
    pts = plotting._iv_points(row) if row["meas_v"] and row["meas_i"] else []
    out = {"grade": None, "i500_uA": None, "vmax_V": None, "program_V": None,
           "final_uA": None, "flags": []}
    if not pts:
        out["flags"].append("no measured points")
        return out
    grade, i500 = plotting.iv_grade(pts, row.get("sen_thickness"))
    prog = row.get("program_v_max")
    prog = float(prog) if prog is not None else None
    vmax, final = pts[-1]
    out.update(grade=grade, i500_uA=None if i500 is None else round(i500 * 1e6, 2),
               vmax_V=round(vmax, 1), program_V=prog, final_uA=round(final * 1e6, 2))
    if prog and vmax < 0.95 * prog:
        if final >= report.COMPLIANCE_A:
            out["flags"].append(f"compliance stop at {vmax:.0f} V of {prog:.0f} V "
                                "(likely dead or damaged; to be confirmed by the operator)")
        else:
            out["flags"].append(f"incomplete scan: {vmax:.0f} of {prog:.0f} V "
                                "(likely dead or damaged; to be confirmed by the operator)")
    return out


# ----------------------------------------
# Output
# ----------------------------------------
def cell(v) -> str:
    if v is None:
        return "—"
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, (float, Decimal)):
        f = float(v)
        return "NaN" if f != f else f"{f:.4g}"
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M")
    if isinstance(v, dtime):
        return v.strftime("%H:%M")
    if isinstance(v, (list, tuple)):
        return ", ".join(cell(x) for x in v)
    return str(v)


def _rows(columns, rows):
    return [[cell(r[c]) if not isinstance(r[c], dict) else r[c] for c in columns]
            for r in rows]


async def emit_table(ctx, columns, rows, sql=None, label=None):
    """Show a table (rows: dicts keyed by column). Cells may already be
    webified image dicts. Emits the fixed SQL first so the page can show it."""
    if sql:
        await ctx.emit({"type": "sql", "sql": sql.strip()})
    event = {"type": "table", "columns": list(columns), "truncated": len(rows) > MAX_ROWS,
             "max_rows": MAX_ROWS, "rows": _rows(columns, rows[:MAX_ROWS])}
    if label:
        event["label"] = label
    await ctx.emit(event)


async def draw(ctx, columns, rows, spec):
    """Draw a chart in the lab style (plotting.render_chart: kinds line,
    scatter, bar, hist, box; same spec keys as the make_plot tool, minus sql).
    rows: dicts keyed by column, one per point. Returns (path, series summary).
    Raises SkillError when there is nothing drawable."""
    try:
        return await asyncio.to_thread(plotting.render_chart, columns, rows, spec,
                                       ctx.chart_dir)
    except ValueError as err:
        raise SkillError(f"chart not drawn: {err}")


async def emit_chart(ctx, path, title, caption, columns, rows, sql=""):
    """Show a chart with its data table (rows: dicts keyed by column) folded
    underneath."""
    await ctx.emit({
        "type": "chart", "url": "charts/" + os.path.basename(path), "title": title,
        "caption": caption, "sql": sql.strip(), "columns": list(columns),
        "n_rows": len(rows), "truncated": len(rows) > MAX_ROWS, "max_rows": MAX_ROWS,
        "rows": _rows(columns, rows[:MAX_ROWS]),
    })


def reply(headline, numbers) -> str:
    """Text for the model: one line on what the user now sees, then numbers.
    Put ready-to-quote findings under numbers['flags'] (list of str)."""
    return (headline.rstrip() + "\nNumbers (JSON):\n"
            + json.dumps(numbers, default=str, separators=(",", ":")))


def median(values):
    vals = [float(v) for v in values if v is not None]
    return round(statistics.median(vals), 4) if vals else None


async def similar_names(ctx, table, patterns, column="module_name"):
    """Names in `table` ending in the same 4-digit serial as a pattern that
    matched nothing — what a mistyped name most likely meant."""
    serials = []
    for p in patterns or []:
        m = re.search(r"(\d{4})$", p.rstrip("%"))
        if m and "%" + m.group(1) not in serials:
            serials.append("%" + m.group(1))
    if not serials:
        return []
    rows = await ctx.fetch(
        f"SELECT DISTINCT {column} AS name FROM {table} WHERE {column} ILIKE ANY($1::text[]) "
        f"ORDER BY 1 LIMIT 8", serials)
    return [r["name"] for r in rows]


async def one_module(ctx, table, patterns, column="module_name"):
    """Resolve patterns to exactly one name in `table`, or raise SkillError
    listing the candidates."""
    if not patterns:
        raise SkillError("this view needs one module (name or bare serial number).")
    rows = await ctx.fetch(
        f"SELECT DISTINCT {column} AS name FROM {table} WHERE {column} ILIKE ANY($1::text[]) "
        f"ORDER BY 1 LIMIT 13", patterns)
    names = [r["name"] for r in rows]
    if not names:
        near = await similar_names(ctx, table, patterns, column)
        raise SkillError(f"no records in {table} match that module."
                         + (" Names with the same serial number: " + ", ".join(near)
                            + ". If one of them is clearly what the user meant (a typo), "
                            "call again with it and say which name you used; otherwise ask."
                            if near else " Check the name or serial number with the user."))
    if len(names) > 1:
        raise SkillError("that matches several modules: " + ", ".join(names[:12]) +
                         ". Call again with one full module name (ask the user which, "
                         "if unclear).")
    return names[0]


# ----------------------------------------
# The tool
# ----------------------------------------
def tool() -> dict:
    load_views()
    lines = "\n".join(f"- {v.name}: {v.summary}" for v in VIEWS.values())
    return {
        "name": "lab_view",
        "description": (
            "Show one of the lab's standard read-only views (fixed queries; the table "
            "and any chart are displayed to the user automatically) and get its numbers "
            "and flags back as JSON. Prefer this to writing SQL whenever a view fits.\n"
            "Views:\n" + lines
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "view": {"type": "string", "enum": list(VIEWS)},
                "modules": {"type": "array", "items": {"type": "string"},
                            "description": "Module names, name fragments (e.g. a type "
                                           "prefix like MLF3TD) or bare serials (e.g. 848)."},
                "start": {"type": "string", "description": "first day, YYYY-MM-DD"},
                "end": {"type": "string", "description": "last day (inclusive), YYYY-MM-DD"},
                "temperature": {"type": "string", "enum": list(TEMPERATURES),
                                "description": "Only tests taken at room temperature "
                                               "(> 10 C) or cold (< -30 C)."},
                "group_by": {"type": "string",
                             "description": "Grouping for summary views, e.g. temperature, "
                                            "stage, month, week, type (see the view)."},
                "history": {"type": "boolean",
                            "description": "Every test instead of only the latest one."},
                "bias": {"type": "number", "description": "Pedestal bias voltage in V."},
                "quantity": {"type": "string", "description": "What to plot (see the view)."},
                "batch": {"type": "string", "description": "MMTS batch name."},
                "hours": {"type": "integer", "description": "Look-back window in hours."},
                "source": {"type": "string", "enum": ["lab", "mmts"]},
                "location": {"type": "string", "description": "Room name fragment."},
                "show_sql": {"type": "boolean",
                             "description": "Only when the user asks to see the SQL: "
                                            "also return the SELECT this view runs."},
                "grade": {"type": "string",
                          "description": "grade_check only: A, B, C, D, F, bad (C/D/F), "
                                         "graded, ungraded or all."},
            },
            "required": ["view"],
        },
    }


# Views that take the temperature option, with their default. The line this
# adds to the result is what the model's climate clause is written from, so it
# cannot name a filter that was not applied.
CLIMATE_DEFAULT = {"iv_check": "all", "iv_overlay": "room", "iv_summary": "all",
                   "pedestal_check": "all", "pedestal_summary": "all"}
CLIMATE_TEXT = {"room": "room-temperature tests only (> 10 C)",
                "cold": "cold tests only (< -30 C)",
                "all": "tests at every temperature (no climate filter)"}


def climate_line(name, spec) -> str:
    default = CLIMATE_DEFAULT.get(name)
    if default is None:
        return ""
    used = str(spec.get("temperature") or default).strip().lower()
    if used not in CLIMATE_TEXT:
        return ""
    others = " or ".join(t for t in TEMPERATURES if t != used)
    chosen = "as requested" if spec.get("temperature") else f"the default; {others} on request"
    return f"\nClimate: {CLIMATE_TEXT[used]} — {chosen}."


async def run(spec, ctx) -> tuple[str, bool]:
    """Run one lab_view call. Returns (text for the model, whether it ran)."""
    load_views()
    if not isinstance(spec, dict):
        return "lab_view error: the input must be an object with a view name.", False
    name = str(spec.get("view") or "").strip()
    if name not in VIEWS:
        return ("lab_view error: unknown view. Available: " + ", ".join(VIEWS)), False
    try:
        spec = dict(spec)
        spec["modules"] = clean_modules(spec.get("modules"))    # also what views echo
        text, ran = await VIEWS[name].func(spec, ctx)
        return (text + climate_line(name, spec) if ran else text), ran
    except SkillError as err:
        return f"lab_view error: {err}", False
    except (asyncpg.PostgresError, OSError, asyncio.TimeoutError) as err:
        await ctx.emit({"type": "db_error", "error": str(err)})
        return f"Database error: {err}", False


# ----------------------------------------
# Development harness: run a view outside the web server
#   ctx, events = skills.dev_ctx("/some/out/dir")
#   text, ran = await skills.run({"view": "...", ...}, ctx)
# ----------------------------------------
def dev_ctx(chart_dir):
    db = base.Database(base.resolve_db_password())
    events = []

    async def fetch(sql, *args):
        conn = await asyncpg.connect(**db._conn_kwargs)
        try:
            async with conn.transaction(readonly=True):
                return await conn.fetch(sql, *args)
        finally:
            await conn.close()

    async def emit(event):
        events.append(event)

    def webify(text):
        return text

    os.makedirs(chart_dir, exist_ok=True)
    return Ctx(fetch=fetch, emit=emit, chart_dir=chart_dir, webify=webify), events
