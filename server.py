import os
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
import gspread

import hrdesk
from hrdesk import desk

load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("timesheet")

# BACKEND=hrdesk  -> HR Desk web app (from Dec 2026); BACKEND=sheet -> old per-month Google Sheet
BACKEND = os.environ.get("BACKEND", "sheet").strip().lower()
SHEET_ID = os.environ.get("SHEET_ID", "")
CREDS_PATH = os.environ.get("GOOGLE_CREDS_PATH", "")
CONTEXT_PATH = os.path.join(os.path.dirname(__file__), "context.json")

# Fallback defaults from .env (overridden by context.json when present)
_ENV_EMPLOYEE = os.environ.get("EMPLOYEE_NAME", "")
_ENV_CLIENT   = os.environ.get("DEFAULT_CLIENT", "")
_ENV_PROJECT  = os.environ.get("DEFAULT_PROJECT", "")
_ENV_LOCATION = os.environ.get("DEFAULT_LOCATION", "In Office")

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _gc():
    return gspread.service_account(filename=CREDS_PATH)


def _tab_name(dt: datetime) -> str:
    return f"{dt.strftime('%B')} {dt.strftime('%y')}"


def _open_ws(gc, dt: datetime):
    """
    Resolve the month tab for `dt`. HR names these inconsistently across months
    ("July 26", "Aug26"), so match on normalized month+year rather than one format.
    """
    sh = gc.open_by_key(SHEET_ID)
    year = dt.strftime("%y")
    wanted = {
        f"{dt.strftime('%B')}{year}".lower(),  # august26
        f"{dt.strftime('%b')}{year}".lower(),  # aug26
    }
    for ws in sh.worksheets():
        if ws.title.replace(" ", "").replace("'", "").lower() in wanted:
            return ws
    raise ValueError(
        f"No tab for {dt.strftime('%B %Y')} in this spreadsheet. "
        f"Tabs present: {[ws.title for ws in sh.worksheets()]}"
    )


def _fmt_date(dt: datetime) -> str:
    return f"{dt.day}-{dt.strftime('%b')}-{dt.strftime('%y')}"


def _parse_date(date_str: str | None) -> datetime:
    if not date_str:
        return datetime.today()
    s = date_str.strip().lower()
    if s == "yesterday":
        return datetime.today() - timedelta(days=1)
    for fmt in ["%d-%b-%y", "%d-%b-%Y", "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"]:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    raise ValueError(
        f"Cannot parse date '{date_str}'. Use formats like '20-Apr-26', '2026-04-20', or 'yesterday'."
    )


def _load_context() -> dict:
    if os.path.exists(CONTEXT_PATH):
        with open(CONTEXT_PATH) as f:
            return json.load(f)
    return {}


def _effective(ctx: dict, key: str, env_val: str) -> str:
    return ctx.get(key) or env_val or ""


def _normalize_date_str(s: str) -> str:
    """Normalize a date string to the same format as _fmt_date (no leading zero in day)."""
    for fmt in ["%d-%b-%y", "%d-%b-%Y", "%Y-%m-%d", "%d/%m/%Y"]:
        try:
            return _fmt_date(datetime.strptime(s.strip(), fmt))
        except ValueError:
            continue
    return s.strip()


_PLACEHOLDER_CLIENTS  = {"please fill account", "plese fill account"}
_PLACEHOLDER_PROJECTS = {"please fill project", "plese fill project"}


def _is_placeholder(row) -> bool:
    client  = row[5].strip().lower() if len(row) > 5 else ""
    project = row[6].strip().lower() if len(row) > 6 else ""
    return client in _PLACEHOLDER_CLIENTS or project in _PLACEHOLDER_PROJECTS


def _purge_placeholder_rows(ws, all_vals) -> list:
    """Clear all rows that contain placeholder client/project values."""
    row_numbers = [
        i + 5
        for i, row in enumerate(all_vals[4:])
        if row and _is_placeholder(row)
    ]
    if row_numbers:
        ranges = [f"A{r}:J{r}" for r in row_numbers]
        ws.batch_clear(ranges)
        for r in row_numbers:
            all_vals[4 + r - 5] = []
    return all_vals


def _find_next_available_row(ws, date_str: str, needed: int = 1) -> int:
    """1-based row number of the next available row for the given date.

    A row is available if its Type column (H, index 7) is empty. Type is always
    explicitly set when logging, so an empty Type means the row is unused.

    Placeholder rows (old buggy "Please Fill Account" junk) are purged first.

    Priority:
    1. Rows pre-populated with the target date that are not yet filled.
    2. Truly blank rows (no date at all).
    3. Append new rows if the sheet has no room.
    """
    all_vals = ws.get_all_values()
    all_vals = _purge_placeholder_rows(ws, all_vals)

    def _is_available(row):
        entry_type = row[7].strip() if len(row) > 7 else ""
        return not entry_type

    date_rows = [
        i + 5
        for i, row in enumerate(all_vals[4:])
        if row and _normalize_date_str(row[0]) == date_str and _is_available(row)
    ]
    if len(date_rows) >= needed:
        return date_rows[0]

    blank_rows = [
        i + 5
        for i, row in enumerate(all_vals[4:])
        if not row or not row[0].strip()
    ]
    combined = date_rows + blank_rows
    if len(combined) >= needed:
        return combined[0]

    shortfall = needed - len(combined)
    ws.add_rows(shortfall)
    return combined[0] if combined else len(all_vals) + 1


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

@mcp.tool()
async def get_user_context() -> str:
    """
    Return this user's configured context: name, role, clients, projects, and work description.

    Call this at the start of a conversation to understand who the user is and which
    client/project values to default to when logging entries.
    """
    ctx = _load_context()

    employee = _effective(ctx, "employee", _ENV_EMPLOYEE)
    role     = ctx.get("role", "")
    client   = _effective(ctx, "default_client", _ENV_CLIENT)
    project  = _effective(ctx, "default_project", _ENV_PROJECT)
    location = _effective(ctx, "default_location", _ENV_LOCATION)

    lines = [
        f"Employee : {employee or '(not set)'}",
        f"Role     : {role or '(not set)'}",
        f"Client   : {client or '(not set)'}",
        f"Project  : {project or '(not set)'}",
        f"Location : {location}",
    ]

    if ctx.get("projects"):
        lines.append("\nProjects:")
        for p in ctx["projects"]:
            lines.append(f"  [{p.get('client')} / {p.get('project')}] {p.get('description', '')}")

    if ctx.get("notes"):
        lines.append(f"\nNotes: {ctx['notes']}")

    if not ctx:
        lines.append("\nNo context.json found — call set_user_context to configure this user.")

    if BACKEND == "hrdesk":
        st = await desk.state(datetime.today().strftime("%Y-%m-%d"))
        cat = st["catalog"]
        pid = hrdesk.resolve_project(cat, client, project)
        lines.append(f"\nBackend: HR Desk (build {desk.build}), signed in as {desk.email}, "
                     f"manager {st.get('manager_name', '')}")
        lines.append(f"Default project resolves to: {pid or '(NOT FOUND - pass project_id)'}")
        lines.append(f"Types    : {', '.join(cat['types'])}  (no Holiday type: holidays are non-working days)")
        lines.append(f"Locations: {', '.join(cat['work_locations'])}")
        lines.append(f"Rules    : note required={st.get('note_required')}, hours step {st.get('hours_step')}, "
                     "<=24h/day, no future dates, Leave uses location NA")
        lines.append("Projects : " + ", ".join(p["key"] for p in cat["projects"]))

    return "\n".join(lines)


@mcp.tool()
def set_user_context(
    employee: str = None,
    role: str = None,
    default_client: str = None,
    default_project: str = None,
    default_location: str = None,
    notes: str = None,
    projects: list[dict] = None,
) -> str:
    """
    Save context about who this user is and what they work on.
    Only the fields you provide are updated; others are left unchanged.

    Call this once to set up a new user, or again to update any details.

    `employee`        : name as it should appear in the timesheet (e.g. "Vaibhav")
    `role`            : job title / role (e.g. "Engineer", "Designer", "PM")
    `default_client`  : client they log most time to — must be one of the valid client values
    `default_project` : their primary project — must be a valid project for that client
    `default_location`: usual work location — "In Office" | "WFH" | "Client Site" | "NA"
    `notes`           : free-text description of their work, team, responsibilities,
                        typical activities — the richer this is, the better the AI can
                        map natural language updates to the right entries
    `projects`        : list of all projects they work on, each as
                        {"client": "...", "project": "...", "description": "..."}

    Valid dropdown values (from sheet):
      Location : "In Office" | "WFH" | "Client Site" | "NA"
      Client   : "BB" | "IPRD" | "ECS" | "Satch" | "Seastar" | "ApraLabs" |
                 "HealthFactor" | "Jaystar" | "GoS"
      Project per client:
        BB          → BluSKY-Web, AIC, PR, Sensor Farm, FirmWare, BBNVR, UDC, LVSM, QA, Automation
        IPRD        → CTBW, CCBW, RegenMed
        ECS         → Axis_Dashboard, RQM, RDC, Edge Vision
        Satch       → Timphany, MFI
        Seastar     → Panomor
        ApraLabs    → Edge Vision, Aprapipes
        GoS         → Retainer
        HealthFactor→ Support
        Jaystar     → Jaystar Dev
    """
    ctx = _load_context()

    if employee is not None:
        ctx["employee"] = employee
    if role is not None:
        ctx["role"] = role
    if default_client is not None:
        ctx["default_client"] = default_client
    if default_project is not None:
        ctx["default_project"] = default_project
    if default_location is not None:
        ctx["default_location"] = default_location
    if notes is not None:
        ctx["notes"] = notes
    if projects is not None:
        ctx["projects"] = projects

    with open(CONTEXT_PATH, "w") as f:
        json.dump(ctx, f, indent=2)

    return f"Context saved for {ctx.get('employee', '(unknown)')}."


@mcp.tool()
async def get_today_entries(date: str = None) -> str:
    """
    Read existing timesheet entries for a given date (default: today).
    Always call this before append_timesheet_rows to avoid logging duplicates.
    Row numbers shown as [row N] are used by update_timesheet_row and delete_timesheet_row.

    `date`: optional date string like "20-Apr-26" or "yesterday". Defaults to today.
    """
    dt = _parse_date(date)
    if BACKEND == "hrdesk":
        iso = dt.strftime("%Y-%m-%d")
        return hrdesk.fmt_entries(await desk.state(iso), iso)
    target = _fmt_date(dt)
    gc = _gc()
    ws = _open_ws(gc, dt)

    all_vals = ws.get_all_values()
    headers = all_vals[3]
    matching = [
        (i + 5, dict(zip(headers, row)))
        for i, row in enumerate(all_vals[4:])
        if row and row[0].strip() == target
    ]

    if not matching:
        return f"No entries yet for {target}."

    lines = [f"Existing entries for {target}:"]
    for row_num, r in matching:
        lines.append(
            f"  [row {row_num}] {r.get('Type', '')}: {r.get('Time Spent Hrs', '')}h"
            f"  {r.get('Description of Work', '')}"
        )
    return "\n".join(lines)


@mcp.tool()
async def append_timesheet_rows(rows: list[dict], date: str = None) -> str:
    """
    Append one or more rows to the timesheet Google Sheet.

    Always call get_today_entries first to check for duplicates.
    Call get_user_context at the start of a session to know the right defaults.

    Each row must have:
      - type (str)         : entry type — see valid values below
      - hours (float)      : time spent
      - description (str)  : what was done — empty string fine for Break/StandUp
      - client (str, opt)  : defaults to user's default_client from context
      - project (str, opt) : defaults to user's default_project from context
      - location (str, opt): defaults to user's default_location from context

    Valid field values (from sheet dropdowns):
      Location : "In Office" | "WFH" | "Client Site" | "NA"
      Type     : "Work Time" | "Break from Work" | "StandUp" | "Internal Call" |
                 "Client Call" | "Team Event" | "Interview" | "Holiday" | "Leave"
      Client   : "BB" | "IPRD" | "ECS" | "Satch" | "Seastar" | "ApraLabs" |
                 "HealthFactor" | "Jaystar" | "GoS"
      Project  : depends on client — call get_user_context to see the user's projects

    DEFAULT breakdown for a normal office workday (use unless user says otherwise):
      1. Work Time        — 7.5h — description = summary of what they worked on
      2. Break from Work  — 1.0h — description = ""
      3. StandUp          — 0.5h — description = "" (or brief summary if topics mentioned)

    Add "Internal Call" rows for internal meetings (e.g. "1h weekly with Akhil").
    Add "Client Call" rows for external client meetings.
    For a half-day : Work Time = 3.5h, Break = 0.5h.
    For Leave      : single row, type="Leave", hours=9, location="NA".
    For Holiday    : single row, type="Holiday", hours=9.

    `date`: date string like "20-Apr-26", "2026-04-20", or "yesterday". Defaults to today.
    """
    ctx = _load_context()
    def_client   = _effective(ctx, "default_client", _ENV_CLIENT)
    def_project  = _effective(ctx, "default_project", _ENV_PROJECT)
    def_location = _effective(ctx, "default_location", _ENV_LOCATION) or "In Office"

    dt = _parse_date(date)
    if BACKEND == "hrdesk":
        return await _hd_append(rows, dt, ctx)
    gc = _gc()
    ws = _open_ws(gc, dt)

    date_str = _fmt_date(dt)
    next_row = _find_next_available_row(ws, date_str, needed=len(rows))

    day_name   = dt.strftime("%A")   # e.g. "Tuesday"
    # Abbreviated: the Aug'26 sheet totals with =SUMIF(C5:C200,C3,...) where C3 is
    # =TEXT(C2,"mmm") -> "Aug". Full month names silently produce a 0 total.
    month_name = dt.strftime("%b")   # e.g. "May", "Aug"
    employee   = _effective(ctx, "employee", _ENV_EMPLOYEE)

    for i, row in enumerate(rows):
        r = next_row + i
        ws.update(
            values=[[
                date_str,
                day_name,
                month_name,
                row.get("location", def_location),
                row["hours"],
                row.get("client", def_client),
                row.get("project", def_project),
                row["type"],
                row.get("description", ""),
                row.get("employee", employee),
            ]],
            range_name=f"A{r}:J{r}",
            value_input_option="USER_ENTERED",
        )

    return f"Added {len(rows)} rows to '{_tab_name(dt)}' tab for {date_str}."


@mcp.tool()
async def update_timesheet_row(
    row_number: int = None,
    date: str = None,
    type: str = None,
    hours: float = None,
    description: str = None,
    location: str = None,
    client: str = None,
    project: str = None,
    employee: str = None,
    posting_id: str = None,
) -> str:
    """
    Update an existing timesheet entry by its row number.

    Always call get_today_entries first — row numbers appear as [row N] in the output.
    Only supply the fields you want to change; unspecified fields keep their current values.

    `row_number`: sheet row number from get_today_entries output.
    `date`      : date string like "20-Apr-26" or "yesterday". Defaults to today (selects tab).
    `type`      : "Work Time" | "Break from Work" | "StandUp" | "Internal Call" |
                  "Client Call" | "Team Event" | "Interview" | "Holiday" | "Leave"
    `hours`     : time spent (float)
    `description`: what was done
    `location`  : "In Office" | "WFH" | "Client Site" | "NA"
    `client`    : "BB" | "IPRD" | "ECS" | "Satch" | "Seastar" | "ApraLabs" |
                  "HealthFactor" | "Jaystar" | "GoS"
    `project`   : must be valid for the given client
    `employee`  : employee name as it should appear in the timesheet
    `posting_id`: HR Desk backend only — the [id] shown by get_today_entries (use instead of row_number)
    """
    dt = _parse_date(date)
    if BACKEND == "hrdesk":
        return await _hd_update(dt, posting_id or str(row_number or ""), type, hours, description,
                                location, client, project)
    gc = _gc()
    ws = _open_ws(gc, dt)

    row_data = ws.row_values(row_number)
    while len(row_data) < 10:
        row_data.append("")

    # 0-based column indices: A=0, B=1, C=2, D=3, E=4, F=5, G=6, H=7, I=8, J=9
    if location is not None:
        row_data[3] = location
    if hours is not None:
        row_data[4] = hours
    if client is not None:
        row_data[5] = client
    if project is not None:
        row_data[6] = project
    if type is not None:
        row_data[7] = type
    if description is not None:
        row_data[8] = description
    if employee is not None:
        row_data[9] = employee
    ws.update(
        values=[[row_data[0], row_data[1], row_data[2], row_data[3], row_data[4],
                 row_data[5], row_data[6], row_data[7], row_data[8], row_data[9]]],
        range_name=f"A{row_number}:J{row_number}",
        value_input_option="USER_ENTERED",
    )
    return f"Updated row {row_number}."


@mcp.tool()
async def delete_timesheet_row(row_number: int = None, date: str = None, posting_id: str = None) -> str:
    """
    Delete an existing timesheet entry by its row number.

    Always call get_today_entries first — row numbers appear as [row N] in the output.
    The row is cleared and restored to placeholder state so it can be reused.

    `row_number`: sheet row number from get_today_entries output.
    `date`      : date string like "20-Apr-26" or "yesterday". Defaults to today (selects tab).
    `posting_id`: HR Desk backend only — the [id] shown by get_today_entries.
    """
    dt = _parse_date(date)
    if BACKEND == "hrdesk":
        pid = posting_id or str(row_number or "")
        if not pid:
            return "Give the posting_id from get_today_entries."
        iso = dt.strftime("%Y-%m-%d")
        data = await desk.log(iso[:7], [{"op": "delete", "posting_id": pid,
                                         "op_id": hrdesk.op_id("del", pid)}])
        return _hd_outcomes(data, [f"delete {pid}"], iso)
    gc = _gc()
    ws = _open_ws(gc, dt)

    ws.batch_clear([f"A{row_number}:J{row_number}"])
    return f"Deleted row {row_number}."


@mcp.tool()
def get_calendar_events(date: str = None) -> str:
    """
    List the user's Google Calendar events for a given date (default: today).

    Use alongside chat history when filling a timesheet: meetings map to
    "Internal Call" / "Client Call" rows, all-day "Holiday"/"Leave"/"OOO" events
    map to Holiday/Leave rows. Declined events are skipped.

    Requires a one-time user sign-in: run `python calendar_auth.py` (writes calendar-token.json).

    `date`: date string like "20-Apr-26", "2026-04-20", or "yesterday". Defaults to today.
    """
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import AuthorizedSession, Request

    token_path = os.path.join(os.path.dirname(__file__), "calendar-token.json")
    if not os.path.exists(token_path):
        return "Calendar not connected — run `python calendar_auth.py` once to sign in."
    cal_id = os.environ.get("CALENDAR_ID", "primary")

    dt = _parse_date(date)
    tz = os.environ.get("CALENDAR_TZ", "Asia/Kolkata")
    creds = Credentials.from_authorized_user_file(token_path)
    if not creds.valid:
        creds.refresh(Request())
        with open(token_path, "w") as f:
            f.write(creds.to_json())
    start_of_day = datetime(dt.year, dt.month, dt.day, tzinfo=ZoneInfo(tz))
    resp = AuthorizedSession(creds).get(
        f"https://www.googleapis.com/calendar/v3/calendars/{cal_id}/events",
        params={
            "timeMin": start_of_day.isoformat(),
            "timeMax": (start_of_day + timedelta(days=1)).isoformat(),
            "singleEvents": "true",
            "orderBy": "startTime",
            "timeZone": tz,
        },
    )
    if resp.status_code != 200:
        return f"Calendar API error {resp.status_code}: {resp.text[:300]}"

    lines = []
    for ev in resp.json().get("items", []):
        me = next((a for a in ev.get("attendees", []) if a.get("self")), None)
        if me and me.get("responseStatus") == "declined":
            continue
        start, end = ev["start"], ev["end"]
        if "date" in start:
            when = "all-day"
        else:
            s = datetime.fromisoformat(start["dateTime"])
            e = datetime.fromisoformat(end["dateTime"])
            when = f"{s:%H:%M}-{e:%H:%M} ({(e - s).seconds / 3600:g}h)"
        others = [a.get("email", "") for a in ev.get("attendees", []) if not a.get("self")]
        lines.append(f"  {when}  {ev.get('summary', '(no title)')}"
                     + (f"  [with: {', '.join(others[:6])}]" if others else ""))

    if not lines:
        return f"No calendar events on {_fmt_date(dt)}."
    return f"Calendar events on {_fmt_date(dt)}:\n" + "\n".join(lines)


# ---------------------------------------------------------------------------
# HR Desk backend
# ---------------------------------------------------------------------------

def _hd_outcomes(data: dict, labels: list, iso: str) -> str:
    outs = data.get("outcomes") or []
    lines, bad = [], 0
    for i, label in enumerate(labels):
        o = outs[i] if i < len(outs) else {"status": "no reply", "messages": []}
        msgs = "; ".join(o.get("messages") or [])
        if o.get("status") == "rejected" or o.get("status") == "no reply":
            bad += 1
        lines.append(f"  {o.get('status')}: {label}" + (f"  ({msgs})" if msgs else ""))
    head = "Saved to HR Desk." if not bad else f"{bad} of {len(labels)} NOT saved:"
    st = data.get("state")
    tail = ("\n\n" + hrdesk.fmt_entries(st, iso)) if st and st.get("period") == iso[:7] else ""
    return head + "\n" + "\n".join(lines) + tail


def _hd_row(cat: dict, st: dict, row: dict, defaults: dict) -> tuple[dict, str]:
    """Validate one row and turn it into HR Desk fields. Returns (fields, error)."""
    typ = hrdesk.match(cat["types"], row.get("type", ""))
    if not typ:
        return {}, f"type '{row.get('type')}' is not an HR Desk type ({', '.join(cat['types'])})"
    pid = row.get("project_id") or hrdesk.resolve_project(
        cat, row.get("client", defaults["client"]), row.get("project", defaults["project"]))
    if not pid or not any(p["key"] == pid for p in cat["projects"]):
        return {}, f"project '{row.get('client', defaults['client'])} / {row.get('project', defaults['project'])}' not found in HR Desk"
    if typ.lower() in hrdesk.NA_TYPES:
        loc = "NA"
    else:
        loc = hrdesk.match(cat["work_locations"], row.get("location", defaults["location"]))
        if not loc or loc == "NA":
            return {}, f"location '{row.get('location')}' must be one of {', '.join(l for l in cat['work_locations'] if l != 'NA')}"
    try:
        hours = float(row["hours"])
    except (KeyError, TypeError, ValueError):
        return {}, "hours missing or not a number"
    step = float(st.get("hours_step") or 0.25)
    if hours <= 0 or hours > 24 or abs(hours / step - round(hours / step)) > 1e-9:
        return {}, f"hours {hours} must be >0, <=24 and a multiple of {step}"
    note = (row.get("description") or row.get("note") or "").strip()
    if not note:
        note = typ  # HR Desk requires a note; StandUp/Leave rows get their type as the note
    return {"project_id": pid, "type": typ, "work_location": loc, "hours": hours, "note": note}, ""


def _hd_defaults(ctx: dict) -> dict:
    return {
        "client": _effective(ctx, "default_client", _ENV_CLIENT),
        "project": _effective(ctx, "default_project", _ENV_PROJECT),
        "location": _effective(ctx, "default_location", _ENV_LOCATION) or "In Office",
    }


async def _hd_append(rows: list, dt: datetime, ctx: dict) -> str:
    iso = dt.strftime("%Y-%m-%d")
    st = await desk.state(iso)
    if iso > st["today"]:
        return f"Nothing saved: HR Desk only accepts hours up to today ({st['today']})."
    if st["approval"].get("locked"):
        return f"Nothing saved: {st['period']} is approved/locked in HR Desk."
    cat, defaults = st["catalog"], _hd_defaults(ctx)
    ops, labels, errors = [], [], []
    for i, row in enumerate(rows):
        f, err = _hd_row(cat, st, row, defaults)
        if err:
            errors.append(f"  row {i + 1}: {err}")
            continue
        ops.append({"op": "add", "date": iso, **f,
                    "op_id": hrdesk.op_id(iso, i, f["type"], f["hours"], f["project_id"], f["work_location"], f["note"])})
        labels.append(f"{f['type']} {f['hours']}h @{f['work_location']} {f['note']}")
    if errors:
        return "Nothing saved — fix these rows:\n" + "\n".join(errors)
    day = sum(float(e["hours"]) for e in st["entries"] if e["date"] == iso) + sum(o["hours"] for o in ops)
    if day > 24:
        return f"Nothing saved: {iso} would have {day}h (>24h)."
    data = await desk.log(iso[:7], ops)
    return _hd_outcomes(data, labels, iso)


async def _hd_update(dt, posting_id, type, hours, description, location, client, project) -> str:
    if not posting_id:
        return "Give the posting_id from get_today_entries."
    iso = dt.strftime("%Y-%m-%d")
    st = await desk.state(iso)
    e = next((x for x in st["entries"] if x["posting_id"] == posting_id), None)
    if not e:
        return f"No entry {posting_id} in {st['period']} — check the date and id via get_today_entries."
    cur = {"type": e["type"], "hours": e["hours"], "description": e.get("note", ""),
           "location": e["work_location"], "project_id": e["project_id"]}
    if type is not None: cur["type"] = type
    if hours is not None: cur["hours"] = hours
    if description is not None: cur["description"] = description
    if location is not None: cur["location"] = location
    if client is not None or project is not None:
        cur.pop("project_id")
        cur["client"], cur["project"] = client or "", project or ""
    f, err = _hd_row(st["catalog"], st, cur, _hd_defaults(_load_context()))
    if err:
        return f"Nothing changed: {err}"
    op = {"op": "update", "posting_id": posting_id, "date": e["date"], **f}
    op["op_id"] = hrdesk.op_id("upd", *sorted(op.items()))
    data = await desk.log(e["date"][:7], [op])
    return _hd_outcomes(data, [f"update {posting_id}"], e["date"])


@mcp.tool()
async def hrdesk_month_status(month: str = None) -> str:
    """
    HR Desk only: show which working days of a month are short of hours, plus the
    month total, approval state and billable utilisation.

    `month`: "YYYY-MM" (default: current month).
    """
    if BACKEND != "hrdesk":
        return "BACKEND is not hrdesk."
    today = datetime.today().strftime("%Y-%m-%d")
    st = await desk.state(f"{month}-01" if month and month != today[:7] else today)
    ms, util = st.get("month_summary", {}), st.get("utilisation", {}).get("month", {})
    lines = [f"{st['period']}: {ms.get('posted', 0)}h logged + {ms.get('leave', 0)}h leave of "
             f"{ms.get('nominal', 0)}h; gap to date {ms.get('gap', 0)}h; approval {st['approval']['state']}; "
             f"billable {util.get('billable', 0)}/{util.get('billable_target', 0)}h"]
    short = [g for g in st.get("grid", []) if g["date"] <= st["today"] and g.get("nominal", 0) > 0
             and g.get("posted", 0) + g.get("leave_credit", 0) < g["nominal"] - 1e-9]
    lines += [f"  {g['date']}: {g.get('posted', 0)}h of {g['nominal'] - g.get('leave_credit', 0)}h" for g in short]
    if not short:
        lines.append("  No days short so far.")
    return "\n".join(lines)


if __name__ == "__main__":
    mcp.run()
