import os
import sys
import uuid
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _store as S  # noqa: E402

OPS = ("plan", "request", "mark", "settings")

PROMPT = """You are the background sync agent for the "Meeting Notebook" app in {app_dir}.

Job: bring the notebook up to date. For each date below, collect the meetings the user had that day and pull out
the to-dos THEY personally own. Earlier dates are days the app has not finished yet: never synced, or last synced
before the day was over.
Dates (local time, {tz}, UTC{offset}): {dates}
Now: {now}

Work through all the dates together, not one by one:
1. Wispr Flow (meeting notes, transcripts): load its tools with ToolSearch("wispr"). Call search_meetings ONCE for
   the whole range: since = {first}T00:00:00{offset}, until = {until}T00:00:00{offset}, sort "start", limit 50, and
   fetch the next page while has_more is true. Group the recordings by their local start date.
2. Google Calendar (the schedule): load it with ToolSearch("select:mcp__claude_ai_Google_Calendar__list_events") and
   call list_events ONCE for the same range on the primary calendar, fetching further pages if there are any.
   Skip events the user declined and non-meeting blocks (out of office, focus time, working location).
   This connector is often unavailable in background runs. If ToolSearch doesn't find it, or the call says it
   "needs to be connected", carry on without it: don't look for the schedule in Notion Calendar, Circleback or
   Wispr Flow's search_calendar_events (none of them has a calendar connected), leave "google-calendar" out of
   "sources" and add the warning "Google Calendar wasn't available, so meetings without a recording may be
   missing." The app keeps the calendar meetings earlier syncs found.
3. Call get_meeting only for recordings the notebook doesn't have yet or that are not marked "to-dos taken" below.
   If a Wispr Flow call fails with a connection error, retry it once.
If the Wispr Flow tools are missing altogether, try Circleback, then Notion meeting notes, and say so in
"warnings". List a source in "sources" only if you read it successfully: the app syncs a day again until it has
read that day's notes. Never invent discussion points or tasks.

Who the user is: Google Calendar marks the user's own attendee entry with self: true, and Wispr Flow's
get_meeting_participants_enriched gives the account's email (user.email). Wispr Flow has no account or identity tool.

Match each recording to the calendar event it overlaps in time (or whose title it clearly matches). A matched pair
is ONE meeting: id = the calendar event id, title = the calendar title, attendees from the calendar,
recording_id = the Wispr Flow meeting id, url = the Wispr Flow share link, source "wispr-flow", and the
summary/discussed/decisions/details/to-dos from Wispr Flow. Recordings with no calendar event go in with id and
recording_id = their Wispr Flow id. Calendar events with no recording go in with source "google-calendar",
recording_id null, url = the event's htmlLink, empty lists and a "notes" line: "Scheduled — hasn't happened yet."
if it starts after now, else "No Wispr Flow recording for this meeting."

What the notebook already has for these dates. When you list one of these meetings again, keep its id:
{known}
A meeting marked "to-dos taken" is finished: don't call get_meeting for it and write no to-dos for it; list it with
only id, title, start, end, source, url and recording_id, and the app keeps its notes and details.

Output: for EACH date write exactly one file with the Write tool (it creates folders; you need no shell), also for
a date with no meetings (empty lists), because that file is how the app knows the day is done:
  {inbox}/<YYYY-MM-DD>.json
Write each file once, complete, as soon as its date is finished. The app picks it up and moves it within a minute,
so never read, edit or rewrite it afterwards, and don't open the app's other files.

File shape (JSON, no comments):
{{
  "date": "YYYY-MM-DD",
  "synced_at": "{now}",
  "sources": ["google-calendar", "wispr-flow"],
  "summary": "<one sentence about the day>",
  "warnings": [],
  "meetings": [{{
    "id": "<calendar event id, else Wispr Flow id, else date + slug of the title>",
    "recording_id": "<Wispr Flow meeting id, or null>",
    "title": "...",
    "start": "HH:MM", "end": "HH:MM",
    "attendees": ["First Last"],
    "source": "wispr-flow | google-calendar",
    "url": "<link to the meeting in its source, or null>",
    "summary": "<2-3 sentences>",
    "discussed": ["<topic — what was said>"],
    "decisions": ["<decision>"],
    "notes": "<caveats, or empty string>",
    "details": "<the source's full meeting notes / summary as markdown (Wispr Flow's summary incl. next steps and decisions), at most ~6000 characters>"
  }}],
  "todos": [{{
    "text": "<imperative, at most 120 characters, e.g. 'Send Vasu the revised pricing deck'>",
    "meeting_id": "<id of one meeting above>",
    "priority": "high | medium | low",
    "due": "YYYY-MM-DD or null",
    "context": "<one sentence: who asked for it and why>"
  }}]
}}

To-do rules: take to-dos only from meetings that have ended and have notes — none for scheduled, in-progress or
unrecorded meetings, and none for meetings marked "to-dos taken" (the app ignores any you send). Only items the
user committed to, was assigned, or clearly has to follow up on — not other people's tasks. Wispr Flow often
labels people "Speaker 1/2/…" and the numbering can change within one transcript; when a next step is assigned
to a speaker number, read the transcript (get_meeting with view_transcript) to work out which speaker is the user
before keeping or dropping it. Do not copy transcripts into the file. Merge duplicates. Always list every meeting
of a date: meetings you leave out are removed from the page.

Touch nothing else: no other files, no git, no messages or emails to anyone. Finish with one line per date:
meetings found, to-dos written, sources used.
"""


def _due_dates(settings, log, now):
    """Unfinished earlier days not asked for within the retry window; today every interval from 08:00."""
    today = now.date()
    interval = timedelta(minutes=max(15, int(settings.get("interval_min") or 90)))
    retry = max(interval, timedelta(hours=3))
    out = []
    for d in S.unsynced_days(today):
        req = S.parse_dt(log["last_request"].get(d))
        if not req or now - req >= retry:
            out.append(d)

    t = today.isoformat()
    if now.hour >= 8:
        seen = [x for x in (S.parse_dt(S.load_day(t).get("synced_at")), S.parse_dt(log["last_request"].get(t))) if x]
        if not seen or now - max(seen) >= interval:
            out.append(t)
    return out


def _record(log, dates, trigger, now):
    rid = uuid.uuid4().hex[:10]
    for d in dates:
        log["last_request"][d] = now.isoformat(timespec="seconds")
    log["requests"] = (log["requests"] + [{"id": rid, "at": now.isoformat(timespec="seconds"),
                                           "dates": dates, "trigger": trigger, "entry_id": None}])[-50:]
    S.write_json(S.SYNC_LOG, log)
    return rid


def _state(d, m):
    if S.todos_taken(m, d):
        return "to-dos taken"
    if m.get("source") == "google-calendar":
        return "calendar only, no recording yet"
    return "to-dos not taken yet"


def _known(dates):
    rows = []
    for d in dates:
        day = S.load_day(d)
        if not day["meetings"]:
            continue
        rows.append("  %s (last synced %s):" % (d, day.get("synced_at") or "never"))
        for m in day["meetings"]:
            rec = m.get("recording_id")
            rows.append('    %s-%s "%s" id %s%s · %s' % (
                m.get("start") or "?", m.get("end") or "?", m.get("title") or "", m["id"],
                " recording_id %s" % rec if rec else "", _state(d, m)))
    return "\n".join(rows) or "  (nothing yet)"


def _prompt(dates, now):
    off = now.strftime("%z")
    until = (date.fromisoformat(dates[-1]) + timedelta(days=1)).isoformat()
    return PROMPT.format(app_dir=S.APP_DIR, inbox=S.INBOX, dates=", ".join(dates), known=_known(dates),
                         first=dates[0], until=until, offset=off[:3] + ":" + off[3:],
                         tz=now.tzname() or "local", now=now.isoformat(timespec="seconds"))


def main(op: str = "plan", dates: str = "", request_id: str = "", entry_id: str = "",
         auto_sync: str = "", interval_min: int = 0):
    """Decide what to sync and hand back the Claude task prompt; also stores sync settings."""
    if op not in OPS:
        raise ValueError("op must be one of %s" % ", ".join(OPS))
    now = datetime.now().astimezone()
    with S.locked():
        settings = S.load_settings()
        log = S.load_sync_log()

        if op == "settings":
            if auto_sync:
                settings["auto_sync"] = auto_sync.strip().lower() in ("1", "true", "yes", "on")
            if interval_min:
                settings["interval_min"] = max(15, int(interval_min))
            S.write_json(S.SETTINGS, settings)
            return {"settings": settings}

        if op == "mark":
            for r in log["requests"]:
                if r["id"] == request_id:
                    r["entry_id"] = entry_id or None
            S.write_json(S.SYNC_LOG, log)
            return {"ok": True}

        if op == "plan":
            if not settings.get("auto_sync"):
                return {"dates": [], "prompt": "", "request_id": None}
            todo = _due_dates(settings, log, now)
            trigger = "auto"
        else:
            asked = {S.check_date(d) for d in dates.split(",") if d.strip()}
            todo = sorted(asked | set(S.unsynced_days(now.date())) | {now.date().isoformat()})
            trigger = "manual"
        if not todo:
            return {"dates": [], "prompt": "", "request_id": None}
        rid = _record(log, todo, trigger, now)
    return {"dates": todo, "prompt": _prompt(todo, now), "request_id": rid}
