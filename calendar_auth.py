"""One-time Google sign-in for get_calendar_events (read-only calendar access).

Needs calendar-oauth-client.json (OAuth client ID of type "Desktop app") next to this file.
Writes calendar-token.json, which server.py refreshes automatically.
"""
import os
from dotenv import load_dotenv
from google_auth_oauthlib.flow import InstalledAppFlow

HERE = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(HERE, ".env"))
flow = InstalledAppFlow.from_client_secrets_file(
    os.path.join(HERE, "calendar-oauth-client.json"),
    scopes=["https://www.googleapis.com/auth/calendar.readonly"],
)
creds = flow.run_local_server(port=8765, open_browser=False, login_hint=os.environ.get("CALENDAR_LOGIN_HINT"))
with open(os.path.join(HERE, "calendar-token.json"), "w") as f:
    f.write(creds.to_json())
print("Saved calendar-token.json")
