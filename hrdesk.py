"""HR Desk backend: drives the "HR Desk - Hours" Apps Script web app through a
headless Chrome that reuses a signed-in profile, calling the same
google.script.run functions (apiState / apiLog) the page's own Save button uses.

CLI:
  python hrdesk.py login   # visible Chrome on the laptop screen to sign in once
  python hrdesk.py check   # headless: confirm the saved sign-in still works (daily keep-alive)
"""
import asyncio
import hashlib
import json
import os
import sys
import time

from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

URL = os.environ.get("HRDESK_URL", "")  # the web app's /exec URL, kept in .env
PROFILE = os.path.expanduser(os.environ.get("HRDESK_PROFILE", "~/.local/share/hrdesk-chrome"))
CHROME = os.environ.get("HRDESK_CHROME", "/usr/bin/google-chrome")
KNOWN_BUILD = "705de6a"   # build this module was written against
IDLE_CLOSE_S = 300        # close the hidden browser after 5 min without calls
CALL_TIMEOUT_S = 90

NA_TYPES = {"leave", "holiday"}


class HRDeskError(Exception):
    pass


class LoginNeeded(HRDeskError):
    pass


class _Desk:
    def __init__(self):
        self._pw = None
        self._ctx = None
        self._frame = None
        self._lock = asyncio.Lock()
        self._last = 0.0
        self._reaper = None
        self.build = ""
        self.email = ""

    async def _open(self):
        from playwright.async_api import async_playwright

        if not URL:
            raise HRDeskError("HRDESK_URL is not set in .env.")

        self._pw = await async_playwright().start()
        try:
            self._ctx = await self._pw.chromium.launch_persistent_context(
                PROFILE, executable_path=CHROME, headless=True
            )
        except Exception as e:
            await self._pw.stop()
            self._pw = None
            msg = str(e)
            if "ProcessSingleton" in msg or "profile" in msg.lower() and "in use" in msg.lower():
                raise HRDeskError(
                    "The HR Desk Chrome profile is open in another Chrome window "
                    "(probably the sign-in window). Close it and retry."
                ) from e
            raise
        page = self._ctx.pages[0] if self._ctx.pages else await self._ctx.new_page()
        await page.goto(URL, wait_until="domcontentloaded", timeout=60000)
        frame = None
        for _ in range(120):
            if "accounts.google.com" in page.url:
                await self.close()
                raise LoginNeeded(
                    "HR Desk sign-in has expired. Run `python hrdesk.py login` in "
                    "~/mcp-servers/timesheet (opens Chrome on the laptop screen) and sign in."
                )
            frame = next((f for f in page.frames if f.name == "userHtmlFrame"), None)
            if frame:
                break
            await asyncio.sleep(0.5)
        if not frame:
            await self.close()
            raise HRDeskError("HR Desk page did not load (app frame not found).")
        await frame.wait_for_function(
            "typeof S!=='undefined' && S && (S.ok || S.refusal)", timeout=60000
        )
        info = await frame.evaluate(
            "({build: typeof BUILD!=='undefined'?BUILD:'', ok: S.ok, refusal: S.refusal||'',"
            " email: S.ok ? S.data.me.email : ''})"
        )
        if not info["ok"]:
            await self.close()
            raise HRDeskError(f"HR Desk refused to load: {info['refusal']}")
        self._frame, self.build, self.email = frame, info["build"], info["email"]

    async def close(self):
        try:
            if self._ctx:
                await self._ctx.close()
        finally:
            self._ctx = self._frame = None
            if self._pw:
                await self._pw.stop()
            self._pw = None

    async def _reap(self):
        while self._ctx:
            await asyncio.sleep(30)
            if time.time() - self._last > IDLE_CLOSE_S and not self._lock.locked():
                await self.close()
        self._reaper = None

    async def call(self, fn: str, args: list):
        async with self._lock:
            self._last = time.time()
            for attempt in (1, 2):
                if not self._frame:
                    await self._open()
                try:
                    res = await asyncio.wait_for(
                        self._frame.evaluate(
                            """([fn, args]) => new Promise(res => {
                                 google.script.run
                                   .withSuccessHandler(r => res({ok: true, r}))
                                   .withFailureHandler(e => res({ok: false, e: String(e && e.message || e)}))
                                   [fn](...args);
                               })""",
                            [fn, args],
                        ),
                        CALL_TIMEOUT_S,
                    )
                    break
                except (LoginNeeded, HRDeskError):
                    raise
                except Exception:
                    # page/browser died (navigation, crash, idle reload): reopen once
                    await self.close()
                    if attempt == 2:
                        raise
            self._last = time.time()
            if self._reaper is None:
                self._reaper = asyncio.get_running_loop().create_task(self._reap())
        if not res["ok"]:
            raise HRDeskError(f"{fn} failed: {res['e']}")
        r = res["r"]
        if isinstance(r, dict) and r.get("ok") is False:
            raise HRDeskError(f"{fn} refused: {(r.get('heading') or '') + ' ' + (r.get('refusal') or '')}".strip())
        return r

    # -- API wrappers -------------------------------------------------------

    async def state(self, date: str):
        """date = YYYY-MM-DD. Returns the month's state (entries, grid, catalog)."""
        if not self._frame:
            async with self._lock:
                if not self._frame:
                    await self._open()
        r = await self.call("apiState", [self.email, date[:7], True, date])
        return r["data"]

    async def log(self, period: str, ops: list):
        r = await self.call("apiLog", [self.email, period, ops, False])
        return r["data"]


desk = _Desk()


# ---------------------------------------------------------------------------
# Helpers used by server.py
# ---------------------------------------------------------------------------

def op_id(*parts) -> str:
    """Deterministic id: re-sending the same op is recognised by HR Desk as already saved."""
    return "mcp-" + hashlib.sha1("|".join(map(str, parts)).encode()).hexdigest()[:16]


def resolve_project(catalog: dict, client: str = "", project: str = "") -> str:
    """Map client/project names (or a project key like 'ECS/EDGE VISION') to HR Desk's key."""
    p_l, c_l = (project or "").strip().lower(), (client or "").strip().lower()
    for p in catalog["projects"]:
        if p_l in (p["key"].lower(),):
            return p["key"]
    for p in catalog["projects"]:
        if p_l == p["name"].lower() and (
            not c_l or c_l in (p["client_name"].lower(), p["client_id"].lower())
        ):
            return p["key"]
    return ""


def match(options: list, value: str) -> str:
    v = (value or "").strip().lower()
    return next((o for o in options if o.lower() == v), "")


def fmt_entries(st: dict, date: str) -> str:
    rows = [e for e in st["entries"] if e["date"] == date]
    g = next((x for x in st.get("grid", []) if x["date"] == date), {})
    nominal, leave = g.get("nominal", 0), g.get("leave_credit", 0)
    total = round(sum(float(e["hours"]) for e in rows), 2)
    head = f"HR Desk entries for {date} ({total}h logged"
    if nominal:
        head += f" of {round(nominal - leave, 2)}h expected"
    head += f"; month {st['period']} {st.get('total', 0)}h, approval {st['approval']['state']})"
    if not rows:
        return head.replace("entries for", "— no entries yet for", 1)
    lines = [head + ":"]
    for e in rows:
        lines.append(
            f"  [{e['posting_id']}] {e['type']}: {e['hours']}h  {e['project_id']}  "
            f"@{e['work_location']}  {e.get('note', '')}"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

async def _check():
    st = await desk.state(time.strftime("%Y-%m-%d"))
    print(f"OK signed in as {desk.email}, build {desk.build}"
          + ("" if desk.build == KNOWN_BUILD else f" (CHANGED from {KNOWN_BUILD})")
          + f"; {st['period']}: {st.get('total', 0)}h logged")
    await desk.close()


def _login():
    import subprocess
    env = dict(os.environ, DISPLAY=os.environ.get("DISPLAY") or ":1")
    print(f"Opening Chrome on {env['DISPLAY']} with profile {PROFILE}. Sign in, wait for "
          "HR Desk to load, then close the window.")
    subprocess.run([CHROME, f"--user-data-dir={PROFILE}", "--password-store=basic", "--no-first-run", "--new-window", URL], env=env)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "check"
    if cmd == "login":
        _login()
    else:
        try:
            asyncio.run(_check())
        except HRDeskError as e:
            print(f"FAIL {e}")
            sys.exit(1)
