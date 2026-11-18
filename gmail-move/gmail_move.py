#!/usr/bin/env python3
"""Move mail matching Gmail searches from a SOURCE Gmail account to a DESTINATION account.

Copy (users.messages.import, keeps original sender/date/body) then trash the source copy.
Config (filters + limits) is a JSON file, see filters.example.json. Default is a dry run;
--execute moves for real; --auto is the unattended mode used by the scheduler.
"""
import argparse, base64, fcntl, io, json, os, signal, sqlite3, sys, traceback
from datetime import datetime
from email.parser import BytesHeaderParser
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload

HERE = Path(__file__).parent
# credentials.json, token_*.json and moved.json live here (keep OUT of git; mount as a volume on a NAS)
DATA = Path(os.environ.get("GMAIL_MOVE_DATA", HERE))
SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]
DB_FILE = DATA / "moved.db"       # SQLite: every message ever handled + one row per run (makes re-runs safe)
LEGACY_STATE_FILE = DATA / "moved.json"  # old format (source id -> dest id); imported into the db, never modified
DEFAULT_MAX_PER_RUN, DEFAULT_MAX_MB = 200, 500
NON_INTERACTIVE = False


class Tee:
    """Mirror everything printed to the screen into the log file too."""
    def __init__(self, stream, logfile):
        self.stream, self.logfile = stream, logfile
    def write(self, text):
        self.stream.write(text); self.logfile.write(text); self.logfile.flush()
    def flush(self):
        self.stream.flush(); self.logfile.flush()
    def isatty(self):
        return self.stream.isatty()


LOGFILE = None  # set by start_log(); full tracebacks go only here


def start_log():
    global LOGFILE
    logdir = DATA / "logs"
    logdir.mkdir(exist_ok=True)
    path = logdir / f"log.{datetime.now():%y%m%d-%H%M}.txt"
    f = LOGFILE = open(path, "a", encoding="utf-8")
    sys.stdout, sys.stderr = Tee(sys.stdout, f), Tee(sys.stderr, f)
    print(f"log: {path}  (argv: {' '.join(sys.argv[1:])})")


def service(role):
    token = DATA / f"token_{role}.json"
    creds = Credentials.from_authorized_user_file(str(token), SCOPES) if token.exists() else None
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if NON_INTERACTIVE:
                sys.exit(f"{role} token missing/expired: sign in again interactively and copy token_{role}.json here")
            print(f"\nSign in as the {role.upper()} account in the browser window...")
            flow = InstalledAppFlow.from_client_secrets_file(str(DATA / "credentials.json"), SCOPES)
            creds = flow.run_local_server(port=0)
        token.write_text(creds.to_json())
    svc = build("gmail", "v1", credentials=creds, cache_discovery=False)
    email = svc.users().getProfile(userId="me").execute(num_retries=5)["emailAddress"]
    print(f"{role}: {email}")
    return svc, email


SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    started  TEXT NOT NULL,
    finished TEXT,              -- NULL = still running, or the run was interrupted
    argv     TEXT,
    mode     TEXT,              -- execute | auto
    moved    INTEGER DEFAULT 0,
    failed   INTEGER DEFAULT 0,
    bytes    INTEGER DEFAULT 0,
    note     TEXT               -- why it ended early (interrupted: SIGTERM ...) or "closed manually"
);
CREATE TABLE IF NOT EXISTS messages (
    src_id   TEXT PRIMARY KEY,  -- Gmail id in the SOURCE account
    dst_id   TEXT,              -- Gmail id of the copy in the DESTINATION account (NULL until imported)
    filter   TEXT,
    status   TEXT NOT NULL,     -- copied (imported, source not trashed yet) | trashed (done) | failed (never imported)
                                -- | restored (put back by restore.py; a later run moves it again)
    size     INTEGER,
    msg_date TEXT,
    sender   TEXT,
    subject  TEXT,
    error    TEXT,              -- last error, cleared once the message completes
    run_id   INTEGER,
    updated  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_status ON messages(status);
CREATE INDEX IF NOT EXISTS messages_filter ON messages(filter);
"""


def now():
    return datetime.now().isoformat(timespec="seconds")


def open_db(migrate=True):
    """Open (creating if needed) the state db. Safe to share between processes: autocommit, WAL, 30s lock wait.

    GMAIL_MOVE_JOURNAL=DELETE switches off WAL, for a data dir on a network share where WAL does not work.
    """
    db = sqlite3.connect(DB_FILE, timeout=30, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=" + os.environ.get("GMAIL_MOVE_JOURNAL", "WAL"))
    db.execute("PRAGMA synchronous=FULL")  # every message is committed to disk, so a power loss keeps all progress
    db.executescript(SCHEMA)
    if "note" not in [c["name"] for c in db.execute("PRAGMA table_info(runs)")]:
        db.execute("ALTER TABLE runs ADD COLUMN note TEXT")  # db created by an earlier version
    if migrate:
        import_legacy_state(db)
    return db


def import_legacy_state(db):
    """Pull any moved.json entries into the db (idempotent, done on every start).

    Doing it every start, not once, keeps runs of an older version of this script (which still write moved.json)
    from being forgotten. moved.json itself is never modified.
    """
    if not LEGACY_STATE_FILE.exists():
        return
    old = json.loads(LEGACY_STATE_FILE.read_text())
    before = db.total_changes
    db.execute("BEGIN")
    db.executemany(
        "INSERT OR IGNORE INTO messages(src_id, dst_id, filter, status, updated) VALUES (?, ?, '(from moved.json)', 'trashed', ?)",
        [(k, v, now()) for k, v in old.items()])
    db.execute("COMMIT")
    added = db.total_changes - before
    if added:
        print(f"imported {added} message(s) from {LEGACY_STATE_FILE.name} (left in place as a backup)")


def record_copy(db, mid, dst_id, flt, size, hdr, run_id):
    db.execute("""
        INSERT INTO messages(src_id, dst_id, filter, status, size, msg_date, sender, subject, error, run_id, updated)
        VALUES (?, ?, ?, 'copied', ?, ?, ?, ?, NULL, ?, ?)
        ON CONFLICT(src_id) DO UPDATE SET dst_id=excluded.dst_id, filter=excluded.filter, status='copied',
            size=excluded.size, msg_date=excluded.msg_date, sender=excluded.sender, subject=excluded.subject,
            error=NULL, run_id=excluded.run_id, updated=excluded.updated""",
        (mid, dst_id, flt["name"], size, str(hdr.get("Date", ""))[:40], str(hdr.get("From", ""))[:200],
         str(hdr.get("Subject", ""))[:200], run_id, now()))


def record_trashed(db, mid):
    db.execute("UPDATE messages SET status='trashed', error=NULL, updated=? WHERE src_id=?", (now(), mid))


def record_failure(db, mid, flt, err, run_id):
    """A message that was already imported stays 'copied' (only the trash step failed); otherwise it is 'failed'."""
    db.execute("""
        INSERT INTO messages(src_id, filter, status, error, run_id, updated) VALUES (?, ?, 'failed', ?, ?, ?)
        ON CONFLICT(src_id) DO UPDATE SET error=excluded.error, run_id=excluded.run_id, updated=excluded.updated,
            status=CASE WHEN messages.dst_id IS NULL THEN 'failed' ELSE messages.status END""",
        (mid, flt["name"], str(err)[:500], run_id, now()))


def save_progress(db, run_id, moved, failed, nbytes):
    """Run totals are written after every message, so an interrupted run still reports what it did."""
    db.execute("UPDATE runs SET moved=?, failed=?, bytes=? WHERE id=?", (moved, failed, nbytes, run_id))


def close_runs(db, wanted):
    """Mark unfinished runs as complete after an interruption. Totals are rebuilt from the messages table
    and the end time is the last thing the run did. Refuses while a run is actually in progress."""
    acquire_run_lock()  # exits if a run holds the lock: it is not "interrupted", it is running
    open_runs = [r["id"] for r in db.execute("SELECT id FROM runs WHERE finished IS NULL ORDER BY id")]
    ids = open_runs if wanted == ["all"] else [int(w) for w in wanted]
    for rid in ids:
        r = db.execute("SELECT * FROM runs WHERE id=?", (rid,)).fetchone()
        if not r:
            print(f"run #{rid}: no such run"); continue
        if r["finished"]:
            print(f"run #{rid}: already finished at {r['finished']}"); continue
        t = db.execute("""SELECT SUM(status IN ('copied','trashed')) moved, SUM(error IS NOT NULL) failed,
                                 COALESCE(SUM(CASE WHEN status IN ('copied','trashed') THEN size END), 0) b,
                                 MAX(updated) last FROM messages WHERE run_id=?""", (rid,)).fetchone()
        db.execute("UPDATE runs SET finished=?, moved=?, failed=?, bytes=?, note=? WHERE id=?",
                   (t["last"] or r["started"], t["moved"] or 0, t["failed"] or 0, t["b"],
                    ((r["note"] + "; ") if r["note"] else "") + "closed manually", rid))
        print(f"run #{rid}: closed. moved {t['moved'] or 0}, failed {t['failed'] or 0}, {t['b']/1e6:.1f} MB, "
              f"ended {t['last'] or r['started']}")
    if not ids:
        print("no unfinished runs")


def print_stats(db):
    rows = db.execute("""SELECT COALESCE(filter, '?') f, status, COUNT(*) n, COALESCE(SUM(size), 0) b
                         FROM messages GROUP BY f, status ORDER BY f, status""").fetchall()
    print(f'{"filter":28} {"status":8} {"messages":>9} {"MB":>9}')
    for r in rows:
        print(f'{r["f"][:28]:28} {r["status"]:8} {r["n"]:9} {r["b"]/1e6:9.1f}')
    if not rows:
        print("(nothing recorded yet)")
    print("\nlast runs:")
    for r in db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 10"):
        end = (r["finished"] or "NOT FINISHED (running, or interrupted; close with --close-run %d)" % r["id"]) \
            + (f'  [{r["note"]}]' if r["note"] else "")
        print(f'  #{r["id"]:<4} {r["started"]}  {r["mode"]:8} moved {r["moved"]}, failed {r["failed"]}, '
              f'{r["bytes"]/1e6:.1f} MB  -> {end}')


def print_failures(db):
    rows = db.execute("""SELECT * FROM messages WHERE error IS NOT NULL ORDER BY updated""").fetchall()
    for r in rows:
        print(f'{r["src_id"]}  [{r["filter"]}] {r["status"]}  run #{r["run_id"]}  {r["updated"]}\n'
              f'    {r["msg_date"] or ""} | {r["sender"] or ""} | {r["subject"] or ""}\n    {r["error"]}')
    print(f"\n{len(rows)} message(s) with an error. They are still in the source account; the next run retries them.")


_LOCK = None


def acquire_run_lock():
    """Only one moving run at a time (a second run would overwrite the first one's moved.json)."""
    global _LOCK
    _LOCK = open(DATA / "gmail_move.lock", "w")
    try:
        fcntl.flock(_LOCK, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("another gmail_move run is already in progress; exiting")


def list_ids(svc, query, limit):
    ids, token = [], None
    while True:
        r = svc.users().messages().list(userId="me", q=query, pageToken=token, maxResults=500).execute(num_retries=5)
        ids += [m["id"] for m in r.get("messages", [])]
        token = r.get("nextPageToken")
        if not token or (limit and len(ids) >= limit):
            break
    return ids[:limit] if limit else ids


def get_label_id(dst, name, cache):
    if not cache:
        for l in dst.users().labels().list(userId="me").execute(num_retries=5)["labels"]:
            cache[l["name"]] = l["id"]
    if name not in cache:
        cache[name] = dst.users().labels().create(userId="me", body={"name": name}).execute(num_retries=5)["id"]
    return cache[name]


def dry_run(src, ids):
    total, sample = 0, []
    for i in range(0, len(ids), 100):
        batch = src.new_batch_http_request()
        def cb(_id, resp, exc):
            nonlocal total
            if exc: return
            total += resp.get("sizeEstimate", 0)
            if len(sample) < 8:
                h = {x["name"]: x["value"] for x in resp["payload"]["headers"]}
                sample.append(f'   {resp.get("sizeEstimate",0)/1e6:6.1f} MB  {h.get("From","")[:40]:40}  {h.get("Subject","")[:50]}')
        for mid in ids[i:i+100]:
            batch.add(src.users().messages().get(userId="me", id=mid, format="metadata",
                      metadataHeaders=["From", "Subject"]), callback=cb)
        batch.execute()
    print(f"  {len(ids)} messages, ~{total/1e6:.1f} MB")
    print("\n".join(sample))


def describe(src, mid):
    """Date / From / Subject of a source message, for error reports."""
    try:
        r = src.users().messages().get(userId="me", id=mid, format="metadata",
                                       metadataHeaders=["Date", "From", "Subject"]).execute(num_retries=2)
        h = {x["name"]: x["value"] for x in r["payload"]["headers"]}
        return f'{r.get("sizeEstimate",0)/1e6:.2f} MB | {h.get("Date","")} | {h.get("From","")} | {h.get("Subject","")}'
    except Exception:
        return "(could not read message details)"


def import_message(dst, data, labels):
    """Import raw RFC822 bytes into dst.

    Small messages go as a single multipart request, but the client library builds that body as text, which fails with
    "'ascii' codec can't encode character '\\udc92'" when the message has raw 8-bit bytes (e.g. an undeclared
    Windows-1252 apostrophe). A resumable upload sends the bytes untouched, so retry that way on that error.
    """
    for resumable in (len(data) > 4_000_000, True):
        try:
            media = MediaIoBaseUpload(io.BytesIO(data), mimetype="message/rfc822", resumable=resumable)
            return dst.users().messages().import_(
                userId="me", body={"labelIds": labels}, media_body=media,
                internalDateSource="dateHeader", neverMarkSpam=True).execute(num_retries=5)
        except UnicodeEncodeError:
            if resumable:
                raise


def move_one(src, dst, mid, flt, db, run_id, label_cache):
    """Returns bytes copied (0 if it had already been copied earlier)."""
    size = 0
    row = db.execute("SELECT dst_id FROM messages WHERE src_id=?", (mid,)).fetchone()
    dst_id = row["dst_id"] if row else None
    if dst_id:
        # Never trash the source unless the destination copy still exists (it may have been deleted by hand).
        try:
            m = dst.users().messages().get(userId="me", id=dst_id, format="minimal").execute(num_retries=5)
            if "TRASH" in m.get("labelIds", []): dst_id = None
        except Exception as e:
            if getattr(getattr(e, "resp", None), "status", None) == 404: dst_id = None
            else: raise
    if not dst_id:
        raw = src.users().messages().get(userId="me", id=mid, format="raw").execute(num_retries=5)
        labels = [get_label_id(dst, flt["label"], label_cache)]
        if "UNREAD" in raw.get("labelIds", []): labels.append("UNREAD")
        if "STARRED" in raw.get("labelIds", []): labels.append("STARRED")
        if "SENT" in raw.get("labelIds", []): labels.append("SENT")  # keeps mail you sent in the destination's Sent
        if flt.get("inbox"): labels.append("INBOX")
        data = base64.urlsafe_b64decode(raw["raw"])
        size = len(data)
        hdr = BytesHeaderParser().parsebytes(data[:20000])
        print(f'  + {size/1e6:6.2f} MB  {str(hdr.get("Date",""))[:25]:25}  {str(hdr.get("From",""))[:35]:35}  {str(hdr.get("Subject",""))[:60]}')
        res = import_message(dst, data, labels)
        record_copy(db, mid, res["id"], flt, size, hdr, run_id)  # before the trash, so a crash in between is visible
    src.users().messages().trash(userId="me", id=mid).execute(num_retries=5)
    record_trashed(db, mid)
    return size


def parse_text_config(text):
    """Plain-text format: `key = value` caps, and `label | gmail query | [limit] [inbox]` rule lines. # = comment."""
    cfg = {"filters": []}
    for n, line in enumerate(text.splitlines(), 1):
        line = line.split(" #")[0].strip() if not line.lstrip().startswith("#") else ""
        if not line: continue
        if "|" not in line:
            k, _, v = line.partition("=")
            if not v: sys.exit(f"config line {n}: expected `label | query` or `key = value`")
            cfg[k.strip()] = int(v)
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 2 or not parts[0] or not parts[1]:
            sys.exit(f"config line {n}: need `label | query`")
        f = {"name": parts[0], "label": parts[0], "query": parts[1]}
        for tok in (parts[2].split() if len(parts) > 2 else []):
            if tok.isdigit(): f["limit"] = int(tok)
            elif tok == "inbox": f["inbox"] = True
            else: sys.exit(f"config line {n}: unknown option {tok!r} (use a number and/or `inbox`)")
        cfg["filters"].append(f)
    return cfg


def load_config(path):
    path = Path(path)
    cfg = json.loads(path.read_text()) if path.suffix == ".json" else parse_text_config(path.read_text())
    names = [f["name"] for f in cfg["filters"]]
    # In .txt configs the name is the label, and several rules may share one label on purpose.
    # JSON configs name rules explicitly, so there a repeated name is a mistake.
    if path.suffix == ".json" and len(names) != len(set(names)): sys.exit("duplicate filter names in config")
    for f in cfg["filters"]:
        if not all(k in f for k in ("name", "query", "label")):
            sys.exit(f"filter needs name, query, label: {f}")
    return cfg


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=os.environ.get("GMAIL_MOVE_CONFIG", str(HERE / "filters.txt")),
                    help="filters file, .txt or .json (default: $GMAIL_MOVE_CONFIG or ./filters.txt)")
    ap.add_argument("--filter", action="append", help="run only this filter name (repeatable); default: all")
    ap.add_argument("--query", help="ad-hoc Gmail query instead of the config's filters (needs --label)")
    ap.add_argument("--label", help="destination label for --query")
    ap.add_argument("--max", type=int, help="override max_per_run (total messages this run)")
    ap.add_argument("--execute", action="store_true", help="actually move (default: dry run)")
    ap.add_argument("--auto", action="store_true", help="unattended: execute, never open a browser (scheduler)")
    ap.add_argument("--dry-run", action="store_true", help="with --auto: only report, don't move")
    ap.add_argument("--list", action="store_true", help="list configured filters and exit")
    ap.add_argument("--stats", action="store_true", help="show moved/failed totals per filter and recent runs, then exit")
    ap.add_argument("--close-run", nargs="+", metavar="ID|all",
                    help="mark interrupted run(s) as finished (ids from --stats, or `all` unfinished); read-only on Gmail")
    ap.add_argument("--failures", action="store_true", help="list messages that hit an error, then exit")
    if not ({"--list", "--stats", "--failures", "--close-run", "-h", "--help"} & set(sys.argv[1:])):
        start_log()  # before parsing, so usage/argument errors are logged too
    a = ap.parse_args()
    if a.stats or a.failures:  # read-only: no Gmail login, no run lock, no config needed
        if not DB_FILE.exists():
            sys.exit(f"no database yet ({DB_FILE}); nothing has been moved")
        db = open_db(migrate=False)
        print_stats(db) if a.stats else print_failures(db)
        return
    if a.close_run:
        if not DB_FILE.exists():
            sys.exit("no database yet; nothing to close")
        close_runs(open_db(migrate=False), a.close_run)
        return
    cfg = load_config(a.config)
    if a.list:
        print(f'max_per_run={cfg.get("max_per_run", DEFAULT_MAX_PER_RUN)} max_mb_per_run={cfg.get("max_mb_per_run", DEFAULT_MAX_MB)}')
        for f in cfg["filters"]: print(f'{f["name"]:20} {f["query"]}  ->  {f["label"]}  limit={f.get("limit")}')
        return

    global NON_INTERACTIVE
    execute = a.execute
    if a.auto:
        NON_INTERACTIVE, execute = True, not a.dry_run
    if a.query:
        if not a.label: ap.error("--query requires --label")
        todo = [{"name": "adhoc", "query": a.query, "label": a.label}]
    else:
        by = {f["name"] for f in cfg["filters"]}
        missing = [n for n in (a.filter or []) if n not in by]
        if missing: ap.error(f"unknown filter(s): {missing}")
        todo = [f for f in cfg["filters"] if f["name"] in a.filter] if a.filter else cfg["filters"]  # a name picks every rule sharing it

    max_msgs = a.max or cfg.get("max_per_run", DEFAULT_MAX_PER_RUN)
    max_bytes = cfg.get("max_mb_per_run", DEFAULT_MAX_MB) * 1_000_000

    if execute:
        acquire_run_lock()
    src, src_email = service("source")
    dst, dst_email = service("dest")
    if src_email == dst_email:
        sys.exit("source and destination are the same account")
    label_cache = {}
    done, done_bytes, failed_total = 0, 0, 0
    db = run_id = None
    if execute:
        db = open_db()
        run_id = db.execute("INSERT INTO runs(started, argv, mode) VALUES (?, ?, ?)",
                            (now(), " ".join(sys.argv[1:]), "auto" if a.auto else "execute")).lastrowid
    print(f'mode: {"EXECUTE" if execute else "dry run"}  caps: {max_msgs} msgs / {max_bytes/1e6:.0f} MB per run'
          + (f"  (run #{run_id})" if run_id else ""))

    if execute:  # shutdown / terminal close: unwind so the run records why it stopped (SIGKILL/power loss can't)
        def _stop(signum, _frame):
            raise SystemExit(f"interrupted by {signal.Signals(signum).name}")
        for sig in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, _stop)
    try:
        for flt in todo:
            room = max_msgs - done
            if execute and (room <= 0 or done_bytes >= max_bytes):
                print(f'\n[{flt["name"]}] skipped: run cap reached'); continue
            limit = min(flt.get("limit") or room, room)
            print(f'\n[{flt["name"]}] {flt["query"]}')
            ids = list_ids(src, flt["query"], limit)
            if not execute:
                dry_run(src, ids); continue
            ok = fail = 0
            for n, mid in enumerate(ids, 1):
                if done_bytes >= max_bytes:
                    print("  size cap reached, stopping"); break
                try:
                    done_bytes += move_one(src, dst, mid, flt, db, run_id, label_cache); ok += 1; done += 1
                except Exception as e:
                    fail += 1; failed_total += 1
                    print(f"  ! FAILED id={mid}: {e}\n    {describe(src, mid)}")
                    record_failure(db, mid, flt, e, run_id)
                    if LOGFILE: LOGFILE.write(traceback.format_exc() + "\n"); LOGFILE.flush()
                save_progress(db, run_id, done, failed_total, done_bytes)
                if n % 25 == 0: print(f"  {n}/{len(ids)}")
            print(f"  moved {ok}, failed {fail}")
        if execute:
            db.execute("UPDATE runs SET finished=? WHERE id=?", (now(), run_id))
            print(f"\nTotal moved this run: {done} messages, {done_bytes/1e6:.1f} MB")
        else:
            print("\nDry run only. Re-run with --execute to move.")
    finally:
        if execute:  # counts are kept even if the run is interrupted; `finished` stays empty in that case
            save_progress(db, run_id, done, failed_total, done_bytes)
            exc = sys.exc_info()[1]
            if exc is not None:
                msg = str(exc) if isinstance(exc, SystemExit) and exc.code else type(exc).__name__
                db.execute("UPDATE runs SET note=? WHERE id=?", (f"interrupted: {msg}"[:200], run_id))


if __name__ == "__main__":
    main()
