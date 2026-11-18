# gmail-move

Move mail from a **source** Gmail account to a **destination** one, selected by Gmail search filters
(sender, size, age, ...). Copies each message with `messages.import` (original sender/date preserved,
no forwarding), then moves the source copy to Trash (recoverable for 30 days).

## Config: one text file, one command
Copy `filters.example.txt` to `filters.txt` (git-ignored here) or keep it in a **private repo**. One rule per line:

```
max_per_run = 200        # total messages per run, all rules combined (default 200)
max_mb_per_run = 500     # total size per run (default 500)

# label (applied at destination) | gmail query | optional: limit and/or `inbox`
moved/big         | larger:10M older_than:30d              | 100
moved/newsletters | from:(a@x.com OR b@y.org)
```
Several rules may share one label (their mail all lands under it; `--filter LABEL` runs them all, and `--stats` totals them together). Anything you can type in the Gmail search box works as the query. A number caps that one rule; `inbox` lands
moved mail in the destination Inbox instead of archiving it under the label. `#` starts a comment. Rules run in
order, so put the most valuable first; once a run cap is hit the rest wait for the next run. (`.json` configs
also still work.)

```bash
.venv/bin/python gmail_move.py                # dry run of ALL filters (counts, size, sample)
.venv/bin/python gmail_move.py --execute      # move for real, all filters
.venv/bin/python gmail_move.py --filter moved/big   # just one rule (rules are named by their label)
.venv/bin/python gmail_move.py --query "from:foo@bar.com" --label moved/foo
```
Re-running is safe: every message is recorded in `moved.db` (SQLite), so nothing is duplicated; unread/starred are kept.

## State: `moved.db`
One SQLite file in the data dir (`GMAIL_MOVE_DATA`, default: this folder). It replaces `moved.json`.

- **messages**: one row per message handled: source id, destination id, filter, size, date, sender, subject, last
  error, run id. Status is `copied` (imported, source not trashed yet, e.g. a crash or a failed trash), `trashed`
  (done), `failed` (never imported) or `restored` (put back by `restore.py`). Only headers are stored, never bodies. It is a metadata index of your mailbox, so
  keep it out of git (the repo's `.gitignore` does).
- **runs**: one row per `--execute` / `--auto` run with args, start/end, moved/failed counts and bytes. A run with
  no end time is still going or was interrupted.
- Safe for parallel runs: each message is its own write (WAL mode, 30s lock wait), and there is no whole-file rewrite.
- An existing `moved.json` is imported on every start (never modified), so older copies of the script still running
  against the same data dir are not forgotten. Delete it once nothing old is running.
- **Network share caveat:** SQLite locking is unreliable over NFS/SMB. Keep the data dir on a local disk, or set
  `GMAIL_MOVE_JOURNAL=DELETE` if it has to be on a share.

```bash
.venv/bin/python gmail_move.py --stats      # moved/failed MB per filter + the last 10 runs (read-only, no login)
.venv/bin/python gmail_move.py --failures   # messages that hit an error, with the reason (still in source; next run retries)
```
**Undo specific moves** (the rule moved mail you did not want moved): `restore.py` needs you to say which
messages, so it can never restore everything by accident. Selectors combine (all must match):
```bash
.venv/bin/python restore.py --show --sender landlord@x.com          # list matches from moved.db, no login
.venv/bin/python restore.py --sender landlord@x.com                 # dry run: checks Gmail, shows what it would restore
.venv/bin/python restore.py --sender landlord@x.com --execute --remove-dest-copies
```
Other selectors: `--subject TEXT`, `--filter NAME`, `--run N`, `--id MSGID` (repeatable), `--all`. Restore takes the
source copy out of Trash (it lands back in its original labels/Inbox); `--remove-dest-copies` also trashes the
copy in the destination and marks the row `restored`. Then **exclude those messages in `filters.txt`**
(e.g. `-from:landlord@x.com`) or the next run moves them again. Messages moved before `moved.db` existed have no
sender/subject recorded, so select those with `--id` or `--filter "(from moved.json)"`.

**Interrupted runs** (laptop shut down, power loss, killed): nothing is lost. Each message is committed to
`moved.db` as it is handled (`synchronous=FULL`), and the run's totals are updated after every message, so
`--stats` shows what the run did before it stopped. A `copied` message (imported, source not trashed) is finished
by the next run. On a clean shutdown (SIGTERM/SIGHUP) the run records `interrupted: ...` in its note. An
interrupted run stays "NOT FINISHED" in `--stats` until you close it:
```bash
.venv/bin/python gmail_move.py --close-run 7        # mark run #7 finished (totals rebuilt from its messages)
.venv/bin/python gmail_move.py --close-run all      # every unfinished run
```
It ends the run at the time of its last message and tags it `closed manually`. It refuses while a run is really
in progress. Only `run_auto.sh`'s old lock file was removed: the in-script flock is released by the OS if the run dies,
so a crash can't leave a stale lock that blocks every later scheduled run.

For anything else, `sqlite3 moved.db` works, e.g. `SELECT sender, COUNT(*) FROM messages GROUP BY 1 ORDER BY 2 DESC LIMIT 20;`

## One-time setup (do this on a machine with a browser)
1. https://console.cloud.google.com: create a project, enable the **Gmail API**.
2. OAuth consent screen: External; add both Gmail addresses as test users, then publish to
   **In production** (stays unverified, fine for personal use) so refresh tokens don't expire after 7 days.
3. Credentials -> **OAuth client ID** -> *Desktop app*; save the JSON as `credentials.json`.
4. `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`
5. `.venv/bin/python gmail_move.py` - browser opens twice (source, then destination) and writes
   `token_source.json` / `token_dest.json`.

## Unattended (cron / launchd / NAS)
`run_auto.sh` = `git pull` (optional) -> run all filters with `--auto` (executes, never prompts, lock
prevents overlapping runs) -> log to `auto.log`. Environment variables:

| var | meaning |
|---|---|
| `CONFIG_REPO` | path to a checkout of your private repo containing `filters.txt`; pulled before every run |
| `SELF_UPDATE=1` | `git pull` the repo this script lives in first (use if the whole script is in your private repo) |
| `GMAIL_MOVE_DATA` | dir holding `credentials.json`, tokens, `moved.db`, `auto.log` (default: script dir). Keep out of git |

**NAS / headless:** do the setup above on your Mac, then copy `credentials.json`, `token_source.json`,
`token_dest.json` into the NAS data dir. Cron example (daily 03:00):
```
0 3 * * * CONFIG_REPO=/volume1/gmail-move-config GMAIL_MOVE_DATA=/volume1/gmail-move-data /volume1/gmail-move/run_auto.sh
```
(Use a deploy key or token so `git pull` works non-interactively.)

**macOS:** `CONFIG_REPO=~/gmail-move-config ./schedule.sh [HOUR]` installs a daily launchd job;
`./schedule.sh --remove` removes it.

Preview what the scheduler would do without moving anything: `.venv/bin/python gmail_move.py --auto --dry-run`.
If a token ever expires, `auto.log` says so; re-run step 5 and copy the new token over.
