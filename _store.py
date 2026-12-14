"""Shared storage for the notebook's .py files (no main — not bot-callable).

Layout under .fused/data/:
  days/<YYYY-MM-DD>.json      one notebook page: meetings + to-dos (the source of truth)
  inbox/<YYYY-MM-DD>.json     written by the sync task; merged into days/ on next read
  inbox/processed/            last merged inbox file per date (audit trail)
  transcripts/<meeting>.txt   transcript text pulled out of inbox files
  chats/<meeting>.json        conversation with one meeting
  attachments/a-<hex>.<ext>   images attached to to-do notes (uploaded by the page, referenced by id)
  notion/<request>.json       written by the Notion ticket task; stamped onto to-dos on next read
  notion/processed/           merged Notion results (audit trail)
  settings.json, sync.json    auto-sync switch + Notion target, sync request log
"""
import hashlib
import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta

try:
    import fcntl  # POSIX
except ImportError:  # Windows
    fcntl = None
    import msvcrt

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(APP_DIR, ".fused", "data")
DAYS = os.path.join(DATA, "days")
INBOX = os.path.join(DATA, "inbox")
PROCESSED = os.path.join(INBOX, "processed")
TRANSCRIPTS = os.path.join(DATA, "transcripts")
CHATS = os.path.join(DATA, "chats")
ATTACH = os.path.join(DATA, "attachments")
SETTINGS = os.path.join(DATA, "settings.json")
SYNC_LOG = os.path.join(DATA, "sync.json")
NOTION_OUT = os.path.join(DATA, "notion")
NOTION_DONE = os.path.join(NOTION_OUT, "processed")

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
PRIORITIES = ("high", "medium", "low")
NOTION_DEFAULTS = {"database_name": "", "database_url": "", "data_source": ""}
NOTION_STALE_S = 30 * 60
DEFAULT_SETTINGS = {"auto_sync": True, "interval_min": 90, "notion": NOTION_DEFAULTS}
LOOKBACK_DAYS = 14
EMPTY_RECORDING_S = 6 * 3600


def ensure_dirs():
    for d in (DAYS, INBOX, PROCESSED, TRANSCRIPTS, CHATS, NOTION_DONE, ATTACH):
        os.makedirs(d, exist_ok=True)


def now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def parse_dt(s):
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.astimezone()


def check_date(s):
    s = (s or "").strip()
    if not DATE_RE.match(s):
        raise ValueError("expected a date like 2026-10-07, got %r" % s)
    return s


def safe_id(s):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(s or ""))[:96].strip("._") or "meeting"


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def write_text(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-", suffix=".txt")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


@contextmanager
def locked():
    """One writer at a time across overlapping runPython calls."""
    ensure_dirs()
    with open(os.path.join(DATA, ".lock"), "a+") as fh:
        _lock(fh)
        try:
            yield
        finally:
            _unlock(fh)


def _lock(fh):
    if fcntl:
        fcntl.flock(fh, fcntl.LOCK_EX)
        return
    # msvcrt locks a byte range from the current position; lock byte 0, retrying.
    deadline = time.time() + 55
    while True:
        fh.seek(0)
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError:
            if time.time() > deadline:
                raise
            time.sleep(0.05)


def _unlock(fh):
    if fcntl:
        fcntl.flock(fh, fcntl.LOCK_UN)
        return
    fh.seek(0)
    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)


# ---------- days ----------

def day_path(d):
    return os.path.join(DAYS, check_date(d) + ".json")


def empty_day(d):
    return {"date": d, "summary": "", "meetings": [], "todos": [], "dismissed": [],
            "synced_at": None, "sources": [], "warnings": []}


def load_day(d):
    day = read_json(day_path(d), None) or empty_day(d)
    for k, v in empty_day(d).items():
        day.setdefault(k, v)
    return day


def save_day(day):
    write_json(day_path(day["date"]), day)


def norm_text(s):
    return re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()


def todo_key(text):
    # Text only: the same meeting can come back under another id (calendar first, Wispr Flow later).
    return hashlib.sha1(norm_text(text).encode()).hexdigest()[:12]


def clean_priority(p):
    p = (p or "").strip().lower()
    if p in ("med", "normal"):
        p = "medium"
    return p if p in PRIORITIES else "medium"


def clean_due(s):
    s = (s or "").strip() if isinstance(s, str) else ""
    return s if DATE_RE.match(s) else None


def str_list(v):
    if not isinstance(v, list):
        return []
    return [str(x).strip() for x in v if str(x).strip()]


def transcript_path(meeting_id):
    return os.path.join(TRANSCRIPTS, safe_id(meeting_id) + ".txt")


def note_summary(t):
    notes = t.get("notes") or []
    return {"note_count": len(notes), "note_at": notes[-1].get("at") if notes else None}


IMAGE_RE = re.compile(r"^a-[0-9a-f]{16}\.(png|jpg|gif|webp)$")
IMAGE_TYPES = {"png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}
MAX_IMAGE_BYTES = 20 * 1024 * 1024
UNSENT_IMAGE_TTL_S = 24 * 3600


def image_path(image_id):
    if not IMAGE_RE.match(image_id or ""):
        raise ValueError("bad image id %r" % image_id)
    return os.path.join(ATTACH, image_id)


def sniff_image(path):
    with open(path, "rb") as f:
        head = f.read(16)
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    return None


def note_images(notes):
    return {i.get("id") for n in notes or [] for i in n.get("images") or [] if i.get("id")}


def referenced_images():
    refs = set()
    for d in all_dates():
        for t in load_day(d)["todos"]:
            refs |= note_images(t.get("notes"))
    return refs


def drop_images(ids, keep=()):
    for i in set(ids) - set(keep):
        try:
            os.unlink(image_path(i))
        except (ValueError, FileNotFoundError):
            pass


def sweep_images():
    """Remove uploads no note points at once they are old enough to be abandoned drafts."""
    if not os.path.isdir(ATTACH):
        return
    refs, cutoff = referenced_images(), time.time() - UNSENT_IMAGE_TTL_S
    for name in os.listdir(ATTACH):
        path = os.path.join(ATTACH, name)
        if name in refs or not os.path.isfile(path):
            continue
        if os.path.getmtime(path) < cutoff:
            os.unlink(path)


def all_dates():
    if not os.path.isdir(DAYS):
        return []
    return sorted(n[:-5] for n in os.listdir(DAYS) if n.endswith(".json") and DATE_RE.match(n[:-5]))


def days_index():
    """One compact row per notebook page, newest first — feeds sidebar, calendar, open list."""
    rows = []
    for d in all_dates():
        try:
            day = load_day(d)
        except ValueError:
            continue
        titles = {m.get("id"): m.get("title") or "" for m in day["meetings"]}
        rows.append({
            "date": day["date"],
            "summary": day.get("summary") or "",
            "synced_at": day.get("synced_at"),
            "n_meetings": len(day["meetings"]),
            "meetings": [{"id": m.get("id"), "title": m.get("title") or "", "start": m.get("start") or ""}
                         for m in day["meetings"]],
            "todos": [{"id": t["id"], "text": t.get("text") or "", "done": bool(t.get("done")),
                       "priority": t.get("priority") or "medium", "due": t.get("due"),
                       "meeting_id": t.get("meeting_id") or "",
                       "meeting_title": titles.get(t.get("meeting_id")) or t.get("meeting_title") or "",
                       "notion": t.get("notion"), **note_summary(t)}
                      for t in day["todos"]],
        })
    rows.sort(key=lambda r: r["date"], reverse=True)
    return rows


# ---------- inbox merge ----------

MEETING_FIELDS = ("title", "start", "end", "source", "url", "recording_id", "summary", "notes", "details")
MEETING_LISTS = ("attendees", "discussed", "decisions")


def chat_path(meeting_id):
    return os.path.join(CHATS, safe_id(meeting_id) + ".json")


def _meeting_sig(m):
    return (norm_text(m.get("title")), (m.get("start") or "").strip())


def has_notes(m):
    """The meeting happened and came back with notes — the only kind to-dos are taken from."""
    return m.get("source") != "google-calendar" and bool(m.get("summary") or m.get("details") or m.get("discussed"))


def todos_taken(m, d=None):
    # todos_at: when its to-dos were taken; None = notes came in before it ended, still to take.
    # Pages synced before this rule have no todos_at at all: their to-dos were taken back then.
    if not has_notes(m):
        return False
    at = m.get("todos_at", True)
    if at is None:
        return False
    if at is True or not d:
        return True
    try:
        return _ended(d, m, datetime.fromisoformat(str(at)).astimezone())
    except ValueError:
        return True


def _clock(d, hhmm):
    try:
        return datetime.fromisoformat("%sT%s" % (d, (hhmm or "").strip())).astimezone()
    except ValueError:
        return None


def meeting_end(d, m):
    start, end = _clock(d, m.get("start")), _clock(d, m.get("end"))
    if start and end and end < start:
        end += timedelta(days=1)
    return end


def _ended(d, m, at):
    end = meeting_end(d, m)
    return end is None or end <= at


def day_over(d):
    return datetime.fromisoformat(check_date(d)).astimezone() + timedelta(days=1)


def source_name(s):
    return re.sub(r"[\s_]+", "-", str(s or "").strip().lower())


def closes_day(d, meetings, sources, at):
    if at is None or at < day_over(d):
        return False
    if "wispr-flow" not in sources and not any(has_notes(m) for m in meetings):
        return False
    for m in meetings:
        if m.get("source") == "google-calendar" or has_notes(m):
            continue
        end = meeting_end(d, m) or day_over(d)
        if (at - end).total_seconds() < EMPTY_RECORDING_S:
            return False
    return True


def day_closed(day):
    if "closed_at" in day:
        return bool(day["closed_at"])
    sources = {source_name(x) for x in day.get("sources") or []}
    return closes_day(day["date"], day["meetings"], sources, parse_dt(day.get("synced_at")))


def unsynced_days(today, lookback=LOOKBACK_DAYS):
    days = [(today - timedelta(days=i)).isoformat() for i in range(lookback, 0, -1)]
    return [d for d in days if not day_closed(load_day(d))]


def _overlaps(d, a, b):
    a0, a1, b0, b1 = _clock(d, a.get("start")), meeting_end(d, a), _clock(d, b.get("start")), meeting_end(d, b)
    return bool(a0 and a1 and b0 and b1) and a0 < b1 and b0 < a1


def _match_keys(m):
    keys = []
    rec = str(m.get("recording_id") or "").strip()
    if rec:
        keys.append(("recording", rec))
    url = str(m.get("url") or "").strip()
    if url:
        keys.append(("url", url))
    sig = _meeting_sig(m)
    if sig[0]:
        keys.append(("sig",) + sig)
    return keys


def merge_payload(payload):
    """Fold one sync result into its day page. A sync is the full picture of its day: meetings it no
    longer lists are dropped unless a to-do or chat hangs off them. To-dos are taken from each meeting
    once — on the first sync after it ended with notes; later syncs refresh the meeting but never re-add
    its to-dos, so rewordings don't pile up and ticked or deleted ones stay put."""
    d = check_date(payload.get("date"))
    day = load_day(d)
    prev_closed = day.get("closed_at") or (day.get("synced_at") if day_closed(day) else None)
    now = datetime.now().astimezone()
    at = min(parse_dt(payload.get("synced_at")) or now, now)
    old = {m["id"]: m for m in day["meetings"] if m.get("id")}
    read = {source_name(x) for x in str_list(payload.get("sources")) + str_list([payload.get("source")])}
    items = [m for m in payload.get("meetings") or [] if isinstance(m, dict)]
    raw_ids = [m.get("id") or "%s-%s" % (d, m.get("title") or "meeting") for m in items]
    listed = {safe_id(r) for r in raw_ids}
    by_key = {}
    for oid, om in old.items():
        for k in _match_keys(om):
            by_key.setdefault(k, oid)
    new, id_map, remap = {}, {}, {}
    for m, raw_id in zip(items, raw_ids):
        mid = safe_id(raw_id)
        id_map[str(raw_id)] = mid
        oid = mid if mid in old else None
        if oid is None:
            # The same meeting may come back under a new id (e.g. calendar first, Wispr Flow later).
            oid = next((by_key[k] for k in _match_keys(m)
                        if k in by_key and by_key[k] not in listed and by_key[k] not in remap), None)
            if oid:
                remap[oid] = mid
                for src, dst in ((chat_path(oid), chat_path(mid)), (transcript_path(oid), transcript_path(mid))):
                    if os.path.exists(src) and not os.path.exists(dst):
                        os.replace(src, dst)
        rec = dict(old.get(oid, {}))
        rec["id"] = mid
        keep = bool(oid) and todos_taken(old[oid], d)
        for k in MEETING_FIELDS + MEETING_LISTS:
            if k not in m:
                continue
            v = str_list(m[k]) if k in MEETING_LISTS else (str(m[k]).strip() if m[k] is not None else None)
            if v or not (keep and rec.get(k)):
                rec[k] = v
        transcript = m.get("transcript")
        if isinstance(transcript, str) and transcript.strip():
            write_text(transcript_path(mid), transcript.strip())
        new[mid] = rec

    recorded = [m for m in new.values() if m.get("source") != "google-calendar"]
    for oid, om in old.items():
        if oid in new or oid in remap:
            continue
        src = source_name(om.get("source"))
        if any(t.get("meeting_id") == oid for t in day["todos"]) or os.path.exists(chat_path(oid)):
            new[oid] = om
        elif src and src not in read:
            if src != "google-calendar":
                new[oid] = om
            elif not any(_overlaps(d, om, m) for m in recorded):
                if "wispr-flow" in read and _ended(d, om, at):
                    om = dict(om, notes="No Wispr Flow recording for this meeting.")
                new[oid] = om
    for t in day["todos"]:
        if t.get("meeting_id") in remap:
            t["meeting_id"] = remap[t["meeting_id"]]
    for m in new.values():
        m["has_transcript"] = os.path.exists(transcript_path(m["id"]))
    day["meetings"] = sorted(new.values(), key=lambda m: (m.get("start") or "99:99", m.get("title") or ""))

    taken = set()
    for oid, om in old.items():
        nid = remap.get(oid, oid)
        cur = dict(om, end=(new.get(nid) or om).get("end"))
        if todos_taken(cur, d):
            taken.add(nid)
    harvest = set()
    for mid in set(id_map.values()):
        m = new[mid]
        if mid in taken or not has_notes(m):
            continue
        if _ended(d, m, at):
            harvest.add(mid)
            m["todos_at"] = at.isoformat(timespec="seconds")
        else:
            m["todos_at"] = None

    existing = {t["key"]: t for t in day["todos"] if t.get("key")}
    dismissed = set(day.get("dismissed") or [])
    for t in payload.get("todos") or []:
        if not isinstance(t, dict):
            continue
        text = " ".join(str(t.get("text") or "").split())
        if not text:
            continue
        raw_mid = str(t.get("meeting_id") or "")
        mid = id_map.get(raw_mid) or (safe_id(raw_mid) if raw_mid else "")
        key = todo_key(text)
        if mid not in harvest or key in dismissed:
            continue
        fields = {"meeting_id": mid, "priority": clean_priority(t.get("priority")),
                  "due": clean_due(t.get("due")), "context": str(t.get("context") or "").strip()}
        cur = existing.get(key)
        if cur:
            cur.update(fields)
            if not cur.get("edited"):
                cur["text"] = text
        else:
            new = {"id": "s-" + key, "key": key, "text": text, "done": False, "done_at": None,
                   "origin": "sync", "created_at": now_iso()}
            new.update(fields)
            day["todos"].append(new)
            existing[key] = new

    if payload.get("summary"):
        day["summary"] = str(payload["summary"]).strip()
    day["synced_at"] = payload.get("synced_at") or now_iso()
    sources = set(day.get("sources") or [])
    sources.update(str_list(payload.get("sources")))
    if payload.get("source"):
        sources.add(str(payload["source"]))
    day["sources"] = sorted(sources)
    day["warnings"] = str_list(payload.get("warnings"))
    if prev_closed:
        day["closed_at"] = prev_closed
    elif closes_day(d, day["meetings"], read, at):
        day["closed_at"] = at.isoformat(timespec="seconds")
    else:
        day["closed_at"] = None
    save_day(day)
    return d


def ingest_inbox():
    """Merge every finished inbox file. Caller holds the lock."""
    merged, problems = [], []
    if not os.path.isdir(INBOX):
        return merged, problems
    for name in sorted(os.listdir(INBOX)):
        if not (name.endswith(".json") and DATE_RE.match(name[:-5])):
            continue
        path = os.path.join(INBOX, name)
        try:
            payload = read_json(path, None)
            if not isinstance(payload, dict):
                raise ValueError("not a JSON object")
            payload.setdefault("date", name[:-5])
            merged.append(merge_payload(payload))
            os.replace(path, os.path.join(PROCESSED, name))
        except (ValueError, KeyError, TypeError) as e:
            # The sync task may still be writing; give it a minute before calling it broken.
            if time.time() - os.path.getmtime(path) < 60:
                continue
            os.replace(path, os.path.join(PROCESSED, name[:-5] + ".bad.json"))
            problems.append("%s: %s" % (name, e))
    return merged, problems


# ---------- Notion tickets ----------

def find_todo(pages, date, todo_id):
    """(day, to-do) for todo_id: on `date` first, then on any page (it may have moved since).
    `pages` caches loaded days by date so the caller can save the ones it changed."""
    dates = ([date] if isinstance(date, str) and DATE_RE.match(date) else []) + all_dates()
    for d in dates:
        if d not in pages:
            pages[d] = load_day(d)
        for t in pages[d]["todos"]:
            if t.get("id") == todo_id:
                return pages[d], t
    return None, None


def ingest_notion():
    """Stamp ticket links from finished Notion tasks onto their to-dos, and give up on requests that
    never reported back so they can be sent again. Caller holds the lock."""
    problems, pages, changed = [], {}, set()
    for name in sorted(os.listdir(NOTION_OUT)) if os.path.isdir(NOTION_OUT) else []:
        if not name.endswith(".json"):
            continue
        path = os.path.join(NOTION_OUT, name)
        try:
            payload = read_json(path, None)
            if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
                raise ValueError("no results list")
        except ValueError as e:
            if time.time() - os.path.getmtime(path) < 60:
                continue
            os.replace(path, os.path.join(NOTION_DONE, name[:-5] + ".bad.json"))
            problems.append("Notion result %s: %s" % (name, e))
            continue
        for r in payload["results"]:
            if not isinstance(r, dict):
                continue
            day, t = find_todo(pages, r.get("date"), str(r.get("todo_id") or ""))
            if not t:
                continue
            url = str(r.get("url") or "").strip()
            if url.startswith(("https://", "http://")):
                t["notion"] = {"status": "created", "url": url, "at": now_iso()}
                for k in ("title", "owner"):
                    v = " ".join(str(r.get(k) or "").split())[:200]
                    if v:
                        t["notion"][k] = v
            else:
                t["notion"] = {"status": "failed", "at": now_iso(),
                               "error": str(r.get("error") or "No ticket link came back")}
            changed.add(day["date"])
        _remember_database(payload.get("database"))
        os.replace(path, os.path.join(NOTION_DONE, name))

    cutoff = time.time() - NOTION_STALE_S
    for d in all_dates():
        day = pages.get(d) or load_day(d)
        for t in day["todos"]:
            n = t.get("notion") or {}
            at = _parse_ts(n.get("at"))
            if n.get("status") == "queued" and (at is None or at < cutoff):
                t["notion"] = {"status": "failed", "at": now_iso(),
                               "error": "The Notion task never reported back — send it again"}
                pages[d] = day
                changed.add(d)
    for d in changed:
        save_day(pages[d])
    return problems


def _parse_ts(s):
    try:
        return datetime.fromisoformat(str(s)).timestamp()
    except ValueError:
        return None


# ---------- settings / sync log ----------

def load_settings():
    saved = read_json(SETTINGS, {}) or {}
    s = dict(DEFAULT_SETTINGS)
    s.update(saved)
    n = saved.get("notion") if isinstance(saved.get("notion"), dict) else {}
    s["notion"] = {k: str(n.get(k) or v) for k, v in NOTION_DEFAULTS.items()}
    return s


def _remember_database(db):
    """Keep the ticket database the Notion task picked, when none was set yet."""
    if not isinstance(db, dict):
        return
    url, ds = str(db.get("url") or "").strip(), str(db.get("data_source") or "").strip()
    if not url.startswith("https://") or not ds.startswith("collection://"):
        return
    s = load_settings()
    if s["notion"]["data_source"]:
        return
    s["notion"] = {"database_name": " ".join(str(db.get("name") or "").split())[:120] or "Notion",
                   "database_url": url, "data_source": ds}
    write_json(SETTINGS, s)


def load_sync_log():
    log = read_json(SYNC_LOG, None) or {}
    log.setdefault("requests", [])
    log.setdefault("last_request", {})
    return log
