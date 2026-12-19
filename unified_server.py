import os
import json
import asyncio
import requests
import subprocess
from datetime import datetime, timezone
from fastmcp import FastMCP
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
import spotipy
from spotipy.oauth2 import SpotifyOAuth
from google import genai

mcp = FastMCP("XiaoZhiUnifiedServer")

# --- Device IDs (pre-filled from your Sinric Pro dashboard) ---
SINRIC_DEVICES = {
    "smart_ac": os.getenv("SINRIC_AC_DEVICE_ID", "6a450eb529c6be33426ca791"),
    "ac_sleep": os.getenv("SINRIC_AC_SLEEP_ID", "6a5707c809efd1746c244af1"),
    "room_light": os.getenv("SINRIC_ROOM_LIGHT_ID", "6b1393ea9ea140585cd62f6f"),
}


# --- Helpers ---
def get_google_creds():
    creds = Credentials(
        token=None,
        refresh_token=os.getenv("GOOGLE_REFRESH_TOKEN"),
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.getenv("GOOGLE_CLIENT_ID"),
        client_secret=os.getenv("GOOGLE_CLIENT_SECRET"),
    )
    creds.refresh(Request())
    return creds


def get_spotify_client():
    auth_manager = SpotifyOAuth(
        client_id=os.getenv("SPOTIFY_CLIENT_ID"),
        client_secret=os.getenv("SPOTIFY_CLIENT_SECRET"),
        redirect_uri="http://127.0.0.1:8080/callback",
        scope="user-read-playback-state user-modify-playback-state user-read-currently-playing",
        cache_path="/tmp/.spotify_cache",
    )
    token_info = auth_manager.refresh_access_token(os.getenv("SPOTIFY_REFRESH_TOKEN"))
    return spotipy.Spotify(auth=token_info["access_token"])


def sinric_action(device_id: str, action: str, value: dict) -> str:
    api_key = os.getenv("SINRIC_API_KEY", "").strip()
    if not api_key:
        return "Error: SINRIC_API_KEY is not configured."
    url = f"https://api.sinric.pro/api/v1/devices/{device_id}/action"
    headers = {"x-sinric-api-key": api_key, "Content-Type": "application/json"}
    payload = {"type": "request", "action": action, "value": json.dumps(value)}
    resp = requests.post(url, headers=headers, json=payload, timeout=10)
    if resp.status_code in (200, 201):
        return f"Success: {action} -> {value}"
    return f"Sinric API error ({resp.status_code}): {resp.text}"


# --- Smart Home Tools (Sinric Pro + Google Home Room Light Bridge) ---
@mcp.tool()
def control_smart_ac(power: str, temperature_c: int | None = None, mode: str | None = None) -> str:
    """Turn the living room Smart AC 'on' or 'off', and optionally set temperature (16-30) or mode ('COOL', 'HEAT', 'AUTO', 'FAN', 'DRY')."""
    dev_id = SINRIC_DEVICES["smart_ac"]
    results = []
    p = power.strip().lower()
    if p in ("on", "off"):
        results.append(sinric_action(dev_id, "setPowerState", {"state": "On" if p == "on" else "Off"}))
    if temperature_c is not None:
        results.append(sinric_action(dev_id, "targetTemperature", {"temperature": int(temperature_c)}))
    if mode:
        results.append(sinric_action(dev_id, "setThermostatMode", {"thermostatMode": mode.upper()}))
    return " | ".join(results) if results else "No valid AC command provided."


@mcp.tool()
def set_ac_sleep_mode(state: str) -> str:
    """Turn AC sleep mode 'on' or 'off'."""
    dev_id = SINRIC_DEVICES["ac_sleep"]
    val = "On" if state.strip().lower() == "on" else "Off"
    return sinric_action(dev_id, "setPowerState", {"state": val})


@mcp.tool()
def control_room_light(state: str) -> str:
    """Turn the room light (Philips WiZ via Google Home automation) 'on' or 'off'."""
    dev_id = SINRIC_DEVICES["room_light"]
    val = "On" if state.strip().lower() == "on" else "Off"
    return sinric_action(dev_id, "setPowerState", {"state": val})

RAINMAKER_NODE_ID = os.getenv("RAINMAKER_NODE_ID", "YMwNnTuwdLGQJCsnW8MnBT")

def _get_rainmaker_token() -> str:
    cfg = json.loads(os.getenv("RAINMAKER_GLOBAL_CONFIG", "{}"))
    refresh_token = cfg.get("refreshtoken")
    if not refresh_token:
        raise RuntimeError("Missing refreshtoken in RAINMAKER_GLOBAL_CONFIG")
    resp = requests.post(
        "https://3pauth.rainmaker.espressif.com/oauth2/token",
        data={
            "grant_type": "refresh_token",
            "client_id": "1h7ujqjs8140n17v0ahb4n51m2",
            "refresh_token": refresh_token,
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=10,
    )
    resp.raise_for_status()
    return resp.json()["access_token"]

@mcp.tool()
def control_extension_switch(switch_number: int, state: str) -> str:
    """Turn a switch (1, 2, 3, or 4) on the ESP32 Smart Extension Board 'on' or 'off'."""
    if switch_number not in (1, 2, 3, 4):
        return "Error: switch_number must be 1, 2, 3, or 4."
    s = state.strip().lower()
    if s not in ("on", "off"):
        return "Error: state must be 'on' or 'off'."
    device_name = f"Switch {switch_number}"
    payload = {device_name: {"Power": (s == "on")}}
    try:
        token = _get_rainmaker_token()
        url = f"https://api.rainmaker.espressif.com/v1/user/nodes/params?node_id={RAINMAKER_NODE_ID}"
        resp = requests.put(
            url,
            headers={"Authorization": token, "Content-Type": "application/json"},
            json=payload,
            timeout=10,
        )
        print(f"[RainMaker] status={resp.status_code} body={resp.text}", flush=True)
        if resp.status_code == 200:
            return f"{device_name} turned {s.upper()}."
        return f"RainMaker API error ({resp.status_code}): {resp.text}"
    except Exception as e:
        print(f"[RainMaker] exception={e}", flush=True)
        return f"Failed to control {device_name}: {e}"
# --- Spotify Tools ---
@mcp.tool()
def spotify_playback(command: str, search_query: str | None = None) -> str:
    """Control Spotify playback. command can be 'play', 'pause', 'next', 'previous', 'current', or 'search_play' (with search_query)."""
    try:
        sp = get_spotify_client()
        cmd = command.strip().lower()
        if cmd == "pause":
            sp.pause_playback()
            return "Spotify paused."
        if cmd == "next":
            sp.next_track()
            return "Skipped to next track."
        if cmd == "previous":
            sp.previous_track()
            return "Returned to previous track."
        if cmd == "current":
            curr = sp.current_playback()
            if not curr or not curr.get("item"):
                return "Nothing is currently playing on Spotify."
            item = curr["item"]
            artists = ", ".join(a["name"] for a in item["artists"])
            return f"Playing: {item['name']} by {artists}"
        if cmd == "search_play" and search_query:
            res = sp.search(q=search_query, type="track", limit=1)
            tracks = res.get("tracks", {}).get("items", [])
            if not tracks:
                return f"No track found for '{search_query}'."
            track = tracks[0]
            sp.start_playback(uris=[track["uri"]])
            return f"Playing '{track['name']}' by {track['artists'][0]['name']}."
        sp.start_playback()
        return "Spotify playback resumed."
    except Exception as e:
        return f"Spotify error: {e}"


# --- Google Calendar, Tasks & Gmail Tools ---
@mcp.tool()
def list_upcoming_events(max_results: int = 5) -> str:
    """List upcoming events from Google Calendar."""
    try:
        service = build("calendar", "v3", credentials=get_google_creds())
        now = datetime.now(timezone.utc).isoformat()
        events_result = (
            service.events()
            .list(calendarId="primary", timeMin=now, maxResults=max_results, singleEvents=True, orderBy="startTime")
            .execute()
        )
        events = events_result.get("items", [])
        if not events:
            return "No upcoming calendar events found."
        lines = []
        for ev in events:
            start = ev["start"].get("dateTime", ev["start"].get("date"))
            lines.append(f"- {ev.get('summary', '(No title)')} at {start}")
        return "\n".join(lines)
    except Exception as e:
        return f"Calendar error: {e}"


@mcp.tool()
def add_calendar_event(summary: str, start_iso: str, end_iso: str, description: str = "") -> str:
    """Create a Google Calendar event using ISO timestamps (e.g. '2026-12-06T18:00:00+05:30')."""
    try:
        service = build("calendar", "v3", credentials=get_google_creds())
        event = {
            "summary": summary,
            "description": description,
            "start": {"dateTime": start_iso},
            "end": {"dateTime": end_iso},
        }
        created = service.events().insert(calendarId="primary", body=event).execute()
        return f"Event created: {created.get('summary')} ({created.get('htmlLink')})"
    except Exception as e:
        return f"Calendar create error: {e}"


@mcp.tool()
def manage_tasks(action: str = "list", title: str = "") -> str:
    """List tasks ('list') or add a new task ('add' with title) in Google Tasks."""
    try:
        service = build("tasks", "v1", credentials=get_google_creds())
        if action.strip().lower() == "add" and title:
            task = service.tasks().insert(tasklist="@default", body={"title": title}).execute()
            return f"Added task: {task.get('title')}"
        results = service.tasks().list(tasklist="@default", showCompleted=False, maxResults=10).execute()
        items = results.get("items", [])
        if not items:
            return "No pending tasks."
        return "\n".join(f"- {t.get('title')}" for t in items)
    except Exception as e:
        return f"Tasks error: {e}"


@mcp.tool()
def check_recent_emails(max_results: int = 5) -> str:
    """Read subjects and senders of recent unread emails in Gmail."""
    try:
        service = build("gmail", "v1", credentials=get_google_creds())
        res = service.users().messages().list(userId="me", q="is:unread", maxResults=max_results).execute()
        msgs = res.get("messages", [])
        if not msgs:
            return "No unread emails."
        summaries = []
        for m in msgs:
            detail = service.users().messages().get(userId="me", id=m["id"], format="metadata", metadataHeaders=["From", "Subject"]).execute()
            headers = {h["name"]: h["value"] for h in detail.get("payload", {}).get("headers", [])}
            summaries.append(f"- From: {headers.get('From', 'Unknown')} | Subject: {headers.get('Subject', '(No subject)')}")
        return "\n".join(summaries)
    except Exception as e:
        return f"Gmail error: {e}"


# --- Gemini Deep Reasoning / Web Search Tool ---
@mcp.tool()
def ask_gemini(prompt: str) -> str:
    """Ask Gemini for detailed answers, coding help, or complex reasoning."""
    try:
        client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))
        response = client.models.generate_content(model="gemini-2.5-flash", contents=prompt)
        return response.text or "No response returned."
    except Exception as e:
        return f"Gemini error: {e}"
