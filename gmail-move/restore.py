#!/usr/bin/env python3
"""Undo gmail_move.py: bring moved messages back out of the SOURCE account's Trash.

Reads moved.db (source id -> destination id). Dry run by default.
  --execute               untrash the source messages (original labels/Inbox placement come back)
  --remove-dest-copies    also move the copies in the DESTINATION account to its Trash (recoverable 30 days)
                          and mark them 'restored' in moved.db so a later run can move them again
Without --remove-dest-copies the destination keeps its copies (you'd just have the mail in both accounts).
Note: restored mail still matches your filters; edit filters.txt first or the next run moves it again.
"""
import argparse, sqlite3, sys
from datetime import datetime

import gmail_move as gm


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--execute", action="store_true", help="actually restore (default: dry run)")
    ap.add_argument("--remove-dest-copies", action="store_true", help="also trash the copies in the destination")
    a = ap.parse_args()

    gm.start_log()
    db = gm.open_db()
    state = {r["src_id"]: r["dst_id"] for r in
             db.execute("SELECT src_id, dst_id FROM messages WHERE dst_id IS NOT NULL ORDER BY updated")}
    if not state:
        sys.exit("moved.db has no copied messages: nothing to restore")
    print(f"{len(state)} messages recorded in moved.db  mode: {'EXECUTE' if a.execute else 'dry run'}")
    src, _ = gm.service("source")
    dst, _ = gm.service("dest") if a.remove_dest_copies else (None, None)

    if a.execute:
        backup = gm.DATA / f"moved.backup.{datetime.now():%y%m%d-%H%M%S}.db"
        out = sqlite3.connect(backup)
        db.backup(out)  # consistent snapshot even if another run is writing
        out.close()
        print(f"backup of moved.db: {backup}")

    in_trash = missing = restored = failed = 0
    for n, (sid, did) in enumerate(list(state.items()), 1):
        try:
            try:
                m = src.users().messages().get(userId="me", id=sid, format="metadata",
                                               metadataHeaders=["Date", "From", "Subject"]).execute(num_retries=5)
            except Exception as e:
                if getattr(getattr(e, "resp", None), "status", None) == 404:
                    missing += 1; print(f"  ? gone from source (permanently deleted?): {sid}"); continue
                raise
            h = {x["name"]: x["value"] for x in m["payload"]["headers"]}
            desc = f'{h.get("Date","")[:25]} | {h.get("From","")[:35]} | {h.get("Subject","")[:60]}'
            if "TRASH" in m.get("labelIds", []):
                in_trash += 1
                if a.execute:
                    src.users().messages().untrash(userId="me", id=sid).execute(num_retries=5)
                    restored += 1; print(f"  restored: {desc}")
                else:
                    print(f"  would restore: {desc}")
            if a.execute and dst is not None:
                dst.users().messages().trash(userId="me", id=did).execute(num_retries=5)
                # keep the history; with no dst_id a later run treats it as not copied and moves it again
                db.execute("UPDATE messages SET status='restored', dst_id=NULL, error=NULL, updated=? WHERE src_id=?",
                           (gm.now(), sid))
        except Exception as e:
            failed += 1
            print(f"  ! FAILED source id={sid}: {e}")
            if gm.LOGFILE:
                import traceback; gm.LOGFILE.write(traceback.format_exc() + "\n"); gm.LOGFILE.flush()
        if n % 25 == 0: print(f"  {n}/{len(state) if not a.execute else n}")
    print(f"\nin source Trash: {in_trash}, missing: {missing}, restored: {restored}, failed: {failed}")
    if not a.execute:
        print("Dry run only. Re-run with --execute (and optionally --remove-dest-copies).")


if __name__ == "__main__":
    main()
