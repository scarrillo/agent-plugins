#!/usr/bin/env python3
"""pr_watch.py — manage a GitHub PR review-activity watch (Python 3.9+ stdlib only).

Usage:
  pr-watch.sh check <owner> <repo> <pr-number>
  pr-watch.sh start [--exit-on-change] <owner> <repo> <pr-number> [budget-seconds]
  pr-watch.sh stop  <owner> <repo> <pr-number>
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time

sys.dont_write_bytecode = True

OWNER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*$")
REPO_RE = re.compile(r"^[A-Za-z0-9._-]+$")
POS_INT_RE = re.compile(r"^[1-9][0-9]*$")


def emit(msg: str) -> None:
    print(msg, flush=True)


def die(msg: str, code: int = 2) -> "None":
    print(msg, file=sys.stderr, flush=True)
    sys.exit(code)


def safe_read_lockfile(lockfile: Path) -> tuple[bool, str]:
    try:
        if not lockfile.is_file():
            return False, ""
        return True, lockfile.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return False, ""


def safe_unlink(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def pid_alive(pid_str: str) -> bool:
    if not POS_INT_RE.fullmatch(pid_str):
        return False
    try:
        os.kill(int(pid_str), 0)
        return True
    except OSError:
        return False


def ps_command(pid_str: str) -> str:
    if not POS_INT_RE.fullmatch(pid_str):
        return ""
    try:
        res = subprocess.run(
            ["ps", "-ww", "-p", pid_str, "-o", "command="],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return ""
    if res.returncode != 0:
        return ""
    return res.stdout.strip()


def is_our_watcher(pid_str: str, owner: str, repo: str, pr: str) -> bool:
    cmd = ps_command(pid_str)
    if not cmd:
        return False
    pattern = (
        r"(?:pr-watch\.sh|pr_watch\.py) start (?:--exit-on-change )?"
        + re.escape(f"{owner} {repo} {pr}")
        + r"(?: |$)"
    )
    return re.search(pattern, cmd) is not None


def query_pr_state(owner: str, repo: str, pr: str) -> str:
    res = subprocess.run(
        ["gh", "pr", "view", pr, "--repo", f"{owner}/{repo}", "--json", "state", "--jq", ".state"],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return ""
    return res.stdout.strip()


def query_self_login() -> str:
    res = subprocess.run(
        ["gh", "api", "user", "--jq", ".login"],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return ""
    return res.stdout.strip()


def fetch_stream(endpoint: str, self_login: str) -> tuple[int, list[str]] | None:
    """Fetch a paginated GitHub JSON array stream and return (filtered_count, recent_unique_logins)."""
    res = subprocess.run(
        ["gh", "api", "--paginate", endpoint],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return None

    decoder = json.JSONDecoder()
    raw = res.stdout
    pos = 0
    n = len(raw)
    items: list[dict[str, object]] = []
    try:
        while pos < n:
            while pos < n and raw[pos].isspace():
                pos += 1
            if pos >= n:
                break
            page, pos = decoder.raw_decode(raw, pos)
            if not isinstance(page, list):
                return None
            for entry in page:
                if isinstance(entry, dict):
                    items.append(entry)
    except ValueError:
        return None

    kept_logins: list[str] = []
    count = 0
    for item in items:
        user = item.get("user")
        login = user.get("login") if isinstance(user, dict) else None
        if login == self_login:
            continue
        count += 1
        kept_logins.append(login if isinstance(login, str) else "")

    recent = sorted({lg for lg in kept_logins[-3:] if lg})
    return count, recent


def combine_recent(*groups: list[str]) -> str:
    merged: set[str] = set()
    for grp in groups:
        for actor in grp:
            if actor:
                merged.add(actor)
    return ",".join(sorted(merged))


def do_check(owner: str, repo: str, pr: str, lockfile: Path) -> int:
    state = query_pr_state(owner, repo, pr) or "UNKNOWN"
    if state == "OPEN":
        emit(f"PR#{pr} state=OPEN")
        return 0

    exists, pid = safe_read_lockfile(lockfile)
    if state == "UNKNOWN":
        if exists:
            if is_our_watcher(pid, owner, repo, pr) or (pid_alive(pid) and not ps_command(pid)):
                emit(f"PR#{pr} state=UNKNOWN, active watch preserved (pid={pid})")
            else:
                safe_unlink(lockfile)
                emit(f"PR#{pr} state=UNKNOWN, stale lockfile removed")
        else:
            emit(f"PR#{pr} state=UNKNOWN, no active watch")
        return 0

    if exists:
        if is_our_watcher(pid, owner, repo, pr):
            try:
                os.kill(int(pid), signal.SIGTERM)
            except OSError:
                pass
            emit(f"PR#{pr} state={state}, stopped active watch (pid={pid})")
        else:
            safe_unlink(lockfile)
            emit(f"PR#{pr} state={state}, stale lockfile removed")
    else:
        emit(f"PR#{pr} state={state}, no active watch")
    return 0


def do_stop(owner: str, repo: str, pr: str, lockfile: Path) -> int:
    exists, pid = safe_read_lockfile(lockfile)
    if not exists:
        emit(f"no active watch for {owner}/{repo}#{pr}")
        return 0
    if is_our_watcher(pid, owner, repo, pr):
        try:
            os.kill(int(pid), signal.SIGTERM)
        except OSError:
            pass
        emit(f"stopped watch for {owner}/{repo}#{pr} (pid={pid})")
    else:
        safe_unlink(lockfile)
        emit(f"stale lockfile for {owner}/{repo}#{pr} removed")
    return 0


def do_start(
    owner: str,
    repo: str,
    pr: str,
    lockfile: Path,
    exit_on_change: bool,
    extra_args: list[str],
) -> int:
    budget_str = "3600"
    budget_set = False
    for arg in extra_args:
        if arg == "--exit-on-change":
            exit_on_change = True
        elif arg.startswith("--"):
            die(f"pr-watch.sh: unknown option '{arg}'")
        else:
            if budget_set:
                die(f"pr-watch.sh: unexpected argument '{arg}'")
            budget_str = arg
            budget_set = True

    if not POS_INT_RE.fullmatch(budget_str):
        die(f"pr-watch.sh: invalid budget '{budget_str}' (expected positive integer seconds, no leading zeros)")
    budget = int(budget_str)

    raw_interval = os.environ.get("PR_WATCH_INTERVAL", "120")
    interval = int(raw_interval) if POS_INT_RE.fullmatch(raw_interval) else 120

    # Self-deduplicate: reap any existing watcher for this exact PR before claiming lockfile.
    exists, old_pid = safe_read_lockfile(lockfile)
    if exists and is_our_watcher(old_pid, owner, repo, pr):
        try:
            os.kill(int(old_pid), signal.SIGTERM)
        except OSError:
            pass
        for _ in range(10):
            if not pid_alive(old_pid):
                break
            time.sleep(0.2)
        if pid_alive(old_pid):
            try:
                os.kill(int(old_pid), signal.SIGKILL)
            except OSError:
                pass

    my_pid = str(os.getpid())
    lockfile.write_text(f"{my_pid}\n", encoding="utf-8")

    def _on_stop_signal(_signum: int, _frame: object) -> None:
        sys.exit(0)

    signal.signal(signal.SIGTERM, _on_stop_signal)
    signal.signal(signal.SIGINT, _on_stop_signal)

    try:
        deadline = int(time.time()) + budget
        self_login = query_self_login()

        rev_ep = f"repos/{owner}/{repo}/pulls/{pr}/comments"
        reviews_ep = f"repos/{owner}/{repo}/pulls/{pr}/reviews"
        iss_ep = f"repos/{owner}/{repo}/issues/{pr}/comments"

        prev_total = 0
        rev_data = fetch_stream(rev_ep, self_login)
        reviews_data = fetch_stream(reviews_ep, self_login)
        iss_data = fetch_stream(iss_ep, self_login)
        if rev_data is not None and reviews_data is not None and iss_data is not None:
            base_rev, rev_rec = rev_data
            base_reviews, reviews_rec = reviews_data
            base_iss, iss_rec = iss_data
            prev_total = base_rev + base_reviews + base_iss
            if prev_total > 0:
                base_recent = combine_recent(rev_rec, reviews_rec, iss_rec)
                emit(
                    f"PR#{pr} baseline: {prev_total} existing event(s) at arm time — "
                    f"reviews={base_reviews} rev_comments={base_rev} iss_comments={base_iss} — recent: {base_recent}"
                )

        while int(time.time()) < deadline:
            state = query_pr_state(owner, repo, pr)
            if state and state != "OPEN":
                emit(f"PR#{pr} {state} — watch stopping")
                return 0

            rev_data = fetch_stream(rev_ep, self_login)
            reviews_data = fetch_stream(reviews_ep, self_login)
            iss_data = fetch_stream(iss_ep, self_login)
            if rev_data is not None and reviews_data is not None and iss_data is not None:
                rev_comments, rev_rec = rev_data
                reviews, reviews_rec = reviews_data
                iss_comments, iss_rec = iss_data
                total = rev_comments + reviews + iss_comments
                if total > prev_total:
                    new_count = total - prev_total
                    latest = combine_recent(rev_rec, reviews_rec, iss_rec)
                    emit(
                        f"PR#{pr}: {new_count} new event(s) — "
                        f"reviews={reviews} rev_comments={rev_comments} iss_comments={iss_comments} — recent: {latest}"
                    )
                    prev_total = total
                    if exit_on_change:
                        return 0

            time.sleep(interval)

        emit(f"PR#{pr} {budget}s watch elapsed without merge — stopping (re-arm to continue)")
        return 0
    finally:
        _, cur_owner_pid = safe_read_lockfile(lockfile)
        if cur_owner_pid == my_pid:
            safe_unlink(lockfile)


def main(argv: list[str]) -> int:
    if shutil.which("gh") is None:
        die("pr-watch.sh: required dependency 'gh' not found on PATH")

    if not argv or not argv[0]:
        die("usage: pr-watch.sh <check|start|stop> <owner> <repo> <pr-number> [...]")

    action = argv[0]
    rest = argv[1:]
    exit_on_change = False
    if action == "start" and rest and rest[0] == "--exit-on-change":
        exit_on_change = True
        rest = rest[1:]

    if len(rest) < 3 or not rest[0] or not rest[1] or not rest[2]:
        die("usage: pr-watch.sh <check|start|stop> <owner> <repo> <pr-number> [...]")

    owner, repo, pr = rest[0], rest[1], rest[2]
    if not OWNER_RE.fullmatch(owner):
        die(f"pr-watch.sh: invalid owner '{owner}' (expected GitHub login: alphanumeric and hyphen, no leading hyphen)")
    if not REPO_RE.fullmatch(repo):
        die(f"pr-watch.sh: invalid repo '{repo}' (expected GitHub repo name: alphanumeric, period, underscore, hyphen)")
    if not POS_INT_RE.fullmatch(pr):
        die(f"pr-watch.sh: invalid pr-number '{pr}' (expected positive integer, no leading zeros)")

    lockfile = Path(f"/tmp/pr-watch-{owner}-{repo}-{pr}.pid")

    if action == "check":
        return do_check(owner, repo, pr, lockfile)
    if action == "start":
        return do_start(owner, repo, pr, lockfile, exit_on_change, rest[3:])
    if action == "stop":
        return do_stop(owner, repo, pr, lockfile)

    print(f"Unknown action: {action}", file=sys.stderr)
    print("Usage: pr-watch.sh <check|start|stop> <owner> <repo> <pr-number> [...]", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
