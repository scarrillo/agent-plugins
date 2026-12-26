#!/usr/bin/env python3
"""review_fanout.py — run every review-council member in parallel against a prepared review packet.

Python 3.9+ stdlib only (zero pip dependencies).
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import threading
import time

sys.dont_write_bytecode = True
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import settings  # noqa: E402

USAGE = "usage: review_fanout.py [--adversarial] <session-dir> <member>..."
SUSPICIOUS_BASE_RE = re.compile(r"[\$`;|&<>()]")
MEMBER_NAME_RE = re.compile(r"^[a-z0-9_-]+$")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
DELETED_COUNT_RE = re.compile(r"\bDeleted\s+[1-9][0-9]*\b")
# Deny beats allow in every member CLI, so there is no template exception:
# `.env.*` also blocks `.env.example` (and SKILL.md redacts `.env*` diff hunks, so template changes are excluded from review).
SECRET_FILE_PATTERNS = (
    ".env",
    ".env.*",
    ".envrc",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "id_rsa",
    "id_ed25519",
)
AGY_DEFAULT_DENY = (
    "command(*)",
    "unsandboxed(*)",
    "write_file(*)",
    "edit_file(*)",
    "execute_url(*)",
    "read_url(*)",
    "mcp(*)",
    *tuple(rule for pat in SECRET_FILE_PATTERNS for rule in (f"read_file({pat})", f"read_file(**/{pat})")),
)
CLAUDE_SETTINGS_JSON = json.dumps(
    {
        "verbose": False,
        "permissions": {
            "deny": [
                rule
                for pat in SECRET_FILE_PATTERNS
                for rule in (f"Read(./{pat})", f"Read(/**/{pat})", f"Grep(./{pat})", f"Grep(/**/{pat})")
            ],
        },
    },
    separators=(",", ":"),
)
COPILOT_SECRET_DENY_ARGS = tuple(
    rule for pat in SECRET_FILE_PATTERNS for rule in (f"--deny-tool=read({pat})", f"--deny-tool=read(**/{pat})")
)


def die(msg: str, code: int = 2) -> "None":
    print(msg, file=sys.stderr)
    sys.exit(code)


def safe_is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def ensure_not_symlink(path: Path) -> None:
    try:
        st = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return
    except OSError as exc:
        die(f"review_fanout.py: cannot stat session path {path}: {exc}")
    if stat.S_ISLNK(st.st_mode):
        die(f"review_fanout.py: refusing symlinked session path: {path}")


def read_target_env(path: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8", errors="replace").split("\n"):
        line = raw_line.rstrip("\r")
        if "=" in line:
            k, _, v = line.partition("=")
            if k and k not in found:
                found[k] = v
    return found


def parse_claude_reply(json_path: Path, reply_path: Path, problem_path: Path, log_path: Path) -> str:
    def record_problem(msg: str) -> None:
        problem_path.write_text(msg + "\n", encoding="utf-8")

    reply_path.write_text("", encoding="utf-8")
    try:
        data = json.loads(json_path.read_text(encoding="utf-8", errors="replace"))
    except ValueError:
        record_problem("claude unparsed-json (see log)")
        return "unknown"

    if isinstance(data, list):
        results = [item for item in data if isinstance(item, dict) and (item.get("type") or "") == "result"]
        data = results[-1] if results else None

    if not isinstance(data, dict) or (data.get("type") or "result") != "result":
        record_problem("claude unparsed-json (see log)")
        return "unknown"

    usage = data.get("modelUsage")
    models = sorted(str(k) for k in usage.keys()) if isinstance(usage, dict) else []
    subtype = str(data.get("subtype") or "success")
    is_error = bool(data.get("is_error"))
    result_val = data.get("result")

    if is_error or subtype != "success":
        raw_why = subtype if subtype != "success" else f"api {data.get('api_error_status') or 'error'}"
        why = re.sub(r"[^\w. -]", "_", raw_why)
        record_problem(f"claude error: {why}")
        snippet = result_val[:300] if isinstance(result_val, str) else ""
        with log_path.open("a", encoding="utf-8") as lf:
            lf.write(f"claude result: {why}: {snippet}\n")
    elif not isinstance(result_val, str):
        record_problem("claude unparsed-json (see log)")
    else:
        reply_path.write_text(result_val, encoding="utf-8")

    return ", ".join(models) if models else "unknown"


def parse_copilot_reply(jsonl_path: Path, reply_path: Path, problem_path: Path, log_path: Path) -> str:
    def record_problem(msg: str) -> None:
        problem_path.write_text(msg + "\n", encoding="utf-8")

    msgs: list[dict[str, object]] = []
    picked: str | None = None
    tier: str | None = None
    err: dict[str, object] | None = None
    untrusted = False
    events = 0

    with jsonl_path.open("r", encoding="utf-8", errors="replace", newline="\n") as jfh:
        for line in jfh:
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            events += 1
            raw_d = ev.get("data")
            d = raw_d if isinstance(raw_d, dict) else {}
            ev_type = str(ev.get("type") or "")
            if ev_type == "assistant.message":
                msgs.append(d)
            elif ev_type == "session.auto_mode_resolved":
                picked = str(d["chosenModel"]) if d.get("chosenModel") is not None else None
                tier = str(d["autoTier"]) if d.get("autoTier") is not None else None
            elif ev_type == "session.error":
                err = d
            elif ev_type == "session.warning" and str(d.get("warningType") or "") == "folder_not_trusted":
                untrusted = True

    finals = [m for m in msgs if str(m.get("phase") or "") == "final_answer"]
    chosen_msgs = finals if finals else msgs
    reply_text = ""
    if chosen_msgs and isinstance(chosen_msgs[-1].get("content"), str):
        reply_text = str(chosen_msgs[-1]["content"])
    reply_path.write_text(reply_text, encoding="utf-8")

    if events == 0:
        record_problem("copilot unparsed-json (see log)")
    elif err is not None:
        raw_why = str(err.get("errorType") or "unknown")
        why = re.sub(r"[^\w. -]", "_", raw_why)
        record_problem("copilot quota exceeded" if why == "quota" else f"copilot error: {why}")
        with log_path.open("a", encoding="utf-8") as lf:
            lf.write(f"copilot session error: {err.get('message') or ''}\n")
    elif untrusted:
        record_problem("copilot folder not trusted (add it to trustedFolders in ~/.copilot/config.json)")

    model = str(chosen_msgs[-1].get("model") or "unknown") if chosen_msgs else "unknown"
    if picked:
        tier_part = f"/{tier}" if tier else ""
        model += f" (Fusion{tier_part} picked {picked})"
    return model


def _valid_uuid(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    val = raw.strip()
    return val if UUID_RE.fullmatch(val) else ""


def parse_agy_reply(json_path: Path, reply_path: Path) -> tuple[str, str, bool]:
    """Parse agy --output-format stream-json (NDJSON) or legacy single-object json.

    Returns (status_string, validated_conversation_uuid_or_empty, had_conflicting_uuids).
    Cleanup UUIDs are extracted strictly from stream-json `init`/`result` events.
    """
    raw_text = json_path.read_text(encoding="utf-8", errors="replace")
    result_obj: dict[str, object] | None = None
    seen_cids: list[str] = []
    seen_lower: set[str] = set()

    def _record_cid(raw: object) -> None:
        cand = _valid_uuid(raw)
        if cand and cand.lower() not in seen_lower:
            seen_lower.add(cand.lower())
            seen_cids.append(cand)

    def _consume_event(ev: dict[str, object]) -> None:
        nonlocal result_obj
        ev_name = ev.get("event")
        if ev_name == "init":
            _record_cid(ev.get("conversation_id"))
        elif ev_name == "result" and isinstance(ev.get("result"), dict):
            result_obj = ev["result"]
            _record_cid(result_obj.get("conversation_id"))

    whole_parsed = False
    try:
        whole = json.loads(raw_text)
        whole_parsed = True
    except ValueError:
        whole = None

    if whole_parsed:
        if not isinstance(whole, dict):
            reply_path.write_text("", encoding="utf-8")
            return "unparsed-json (see log)", "", False
        if "event" in whole:
            _consume_event(whole)
        else:
            result_obj = whole
    else:
        for line in raw_text.split("\n"):
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if isinstance(ev, dict):
                _consume_event(ev)

    conflict = len(seen_cids) > 1
    conv_id = seen_cids[0] if len(seen_cids) == 1 else ""

    if result_obj is None:
        reply_path.write_text("", encoding="utf-8")
        return "unparsed-json (see log)", conv_id, conflict

    resp = result_obj.get("response")
    reply_path.write_text(resp if isinstance(resp, str) else "", encoding="utf-8")
    raw_denied = result_obj.get("denied_actions")
    denied: list[str] = []
    if isinstance(raw_denied, list):
        for item in raw_denied:
            if isinstance(item, dict):
                denied.append(str(item.get("action") or "?"))
            else:
                denied.append("?")
    status = str(result_obj.get("status") or "?")
    if denied:
        status += " denied:" + ",".join(denied)
    return status, conv_id, conflict


def cleanup_agy_conversation(conv_id: str, log_path: Path, retry_active: bool = False) -> None:
    """Best-effort delete of the exact throwaway agy conversation spawned for this review."""
    cid = _valid_uuid(conv_id)
    if not cid:
        return
    lead_id = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    if lead_id and cid.lower() == lead_id.lower():
        with log_path.open("a", encoding="utf-8") as lfh:
            lfh.write(f"review_fanout.py: refusing to clean conversation matching ANTIGRAVITY_CONVERSATION_ID ({cid})\n")
        return

    deadline = time.monotonic() + 10.0
    attempts = 2 if retry_active else 1
    for attempt in range(attempts):
        if attempt > 0:
            rem_before = deadline - time.monotonic()
            if rem_before <= 0.1:
                with log_path.open("a", encoding="utf-8") as lfh:
                    lfh.write(f"review_fanout.py: agy conversation cleanup timed out before retry for {cid}\n")
                return
            time.sleep(min(0.5, rem_before / 2.0))
        rem = deadline - time.monotonic()
        if rem <= 0:
            with log_path.open("a", encoding="utf-8") as lfh:
                lfh.write(f"review_fanout.py: agy conversation cleanup timed out for {cid}\n")
            return
        proc: subprocess.Popen[bytes] | None = None
        try:
            proc = subprocess.Popen(
                ["agy", "conversations", "clean", "--yes", cid],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
            out_b, err_b = proc.communicate(timeout=rem)
        except subprocess.TimeoutExpired:
            if proc is not None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    try:
                        proc.kill()
                    except OSError:
                        pass
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
            with log_path.open("a", encoding="utf-8") as lfh:
                lfh.write(f"review_fanout.py: agy conversation cleanup timed out for {cid}\n")
            return
        except OSError as exc:
            with log_path.open("a", encoding="utf-8") as lfh:
                lfh.write(f"review_fanout.py: agy conversation cleanup failed to start for {cid}: {exc}\n")
            return

        out_txt = out_b.decode("utf-8", errors="replace").strip()
        err_txt = err_b.decode("utf-8", errors="replace").strip()
        combined = " | ".join(part for part in (out_txt, err_txt) if part)
        if proc.returncode == 0 and DELETED_COUNT_RE.search(out_txt):
            with log_path.open("a", encoding="utf-8") as lfh:
                lfh.write(f"review_fanout.py: cleaned agy conversation {cid}: {combined}\n")
            return
        if attempt + 1 >= attempts:
            with log_path.open("a", encoding="utf-8") as lfh:
                if proc.returncode == 0:
                    lfh.write(
                        f"review_fanout.py: agy conversation cleanup unconfirmed (0 deleted) for {cid}: "
                        f"{combined or 'no output'}\n"
                    )
                else:
                    lfh.write(
                        f"review_fanout.py: agy conversation cleanup exited {proc.returncode} for {cid}: {combined}\n"
                    )


def agy_pick(avail_text: str, effort: str, families: list[str]) -> str | None:
    offered = {line.split("\t", 1)[0] for line in avail_text.splitlines() if line}
    for fam in families:
        if f"{fam}-{effort}" in offered:
            return fam
    return None


def agy_deny_settings() -> str:
    theirs: list[str] = []
    settings_path = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
    has_settings = False
    try:
        st = os.lstat(settings_path)
    except (FileNotFoundError, NotADirectoryError, PermissionError):
        has_settings = False
    else:
        if stat.S_ISLNK(st.st_mode):
            target_st = os.stat(settings_path)
            if not stat.S_ISREG(target_st.st_mode):
                raise ValueError("settings.json symlink does not point to a regular file")
            has_settings = True
        elif stat.S_ISREG(st.st_mode):
            has_settings = True
        else:
            raise ValueError("settings.json is not a regular file")
    if has_settings:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("settings.json root must be a JSON object")
        perms = data.get("permissions")
        if perms is not None:
            if not isinstance(perms, dict):
                raise ValueError("settings.json permissions must be an object")
            deny_raw = perms.get("deny")
            if deny_raw is not None:
                if not isinstance(deny_raw, list) or not all(isinstance(x, str) for x in deny_raw):
                    raise ValueError("settings.json permissions.deny must be a list of strings")
                theirs = list(deny_raw)
    seen: set[str] = set()
    merged: list[str] = []
    for item in (*AGY_DEFAULT_DENY, *theirs):
        if item not in seen:
            seen.add(item)
            merged.append(item)
    return json.dumps({"permissions": {"deny": merged}}, separators=(",", ":"), sort_keys=True)


def read_agy_default_model() -> str:
    settings_path = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
    try:
        if settings_path.is_file():
            data = json.loads(settings_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(data, dict) and isinstance(data.get("model"), str) and data["model"]:
                return data["model"]
    except (OSError, ValueError):
        pass
    return "unknown"


def tree_sig() -> str:
    h = hashlib.sha256()
    for cmd in (
        ["git", "rev-parse", "HEAD"],
        ["git", "status", "--porcelain", "--untracked-files=all"],
        ["git", "diff", "HEAD"],
    ):
        try:
            with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
                if proc.stdout is not None:
                    while True:
                        chunk = proc.stdout.read(65536)
                        if not chunk:
                            break
                        h.update(chunk)
        except OSError:
            pass
    try:
        untracked = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard", "-z"],
            capture_output=True,
            check=False,
        )
        untracked_paths = untracked.stdout.split(b"\0")
    except OSError:
        untracked_paths = []
    for raw_rel in untracked_paths:
        if not raw_rel:
            continue
        h.update(raw_rel)
        h.update(b"\0")
        try:
            rel_path = Path(os.fsdecode(raw_rel))
            st = os.lstat(rel_path)
            if stat.S_ISREG(st.st_mode):
                with rel_path.open("rb") as ufh:
                    while True:
                        chunk = ufh.read(65536)
                        if not chunk:
                            break
                        h.update(chunk)
            elif stat.S_ISLNK(st.st_mode):
                h.update(os.fsencode(os.readlink(rel_path)))
        except OSError:
            pass
        h.update(b"\0")
    return h.hexdigest()


def _pgid_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class ProcessRunner:
    """Manages child member process groups so timeout and cancellation kill entire trees."""

    def __init__(self) -> None:
        self.cancel_event = threading.Event()
        self._lock = threading.Lock()
        self._active_pgids: set[int] = set()

    def cancel_all(self) -> None:
        self.cancel_event.set()
        with self._lock:
            pgids = list(self._active_pgids)
        for pgid in pgids:
            try:
                os.killpg(pgid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass

    def _terminate_pgid(self, proc: subprocess.Popen[bytes], grace_sec: float) -> None:
        pgid = proc.pid
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            proc.poll()
            return
        except PermissionError:
            try:
                proc.terminate()
            except OSError:
                pass
        deadline = time.monotonic() + grace_sec
        while time.monotonic() < deadline:
            proc.poll()
            if not _pgid_alive(pgid):
                return
            time.sleep(0.05)
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            try:
                proc.kill()
            except OSError:
                pass
        proc.wait()

    def run(
        self,
        cmd: list[str | bytes],
        timeout_sec: int,
        stdout_path: Path | None = None,
        stderr_path: Path | None = None,
        append_stderr: bool = False,
        stdin_path: Path | None = None,
        capture_stdout: bool = False,
        merge_stdout_to_stderr: bool = False,
    ) -> tuple[int, str]:
        if self.cancel_event.is_set():
            return 143, ""

        in_fh = None
        out_fh = None
        err_fh = None
        proc: subprocess.Popen[bytes] | None = None
        reader_thread: threading.Thread | None = None
        try:
            in_fh = stdin_path.open("rb") if stdin_path is not None else open(os.devnull, "rb")
            if stdout_path is not None:
                out_fh = stdout_path.open("wb")
            err_mode = "ab" if append_stderr else "wb"
            if stderr_path is not None:
                err_fh = stderr_path.open(err_mode)

            stdout_target: object
            if capture_stdout:
                stdout_target = subprocess.PIPE
            elif merge_stdout_to_stderr and err_fh is not None:
                stdout_target = err_fh
            else:
                stdout_target = out_fh or subprocess.DEVNULL

            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=in_fh,
                    stdout=stdout_target,
                    stderr=err_fh or subprocess.DEVNULL,
                    start_new_session=True,
                )
            except (OSError, ValueError) as exc:
                if err_fh is not None:
                    err_fh.write(f"cannot exec {cmd[0]}: {exc}\n".encode("utf-8", errors="replace"))
                    err_fh.flush()
                return 127, ""

            with self._lock:
                self._active_pgids.add(proc.pid)

            if self.cancel_event.is_set():
                self._terminate_pgid(proc, 1.0)
                with self._lock:
                    self._active_pgids.discard(proc.pid)
                return 143, ""

            captured_chunks: list[bytes] = []
            if capture_stdout and proc.stdout is not None:
                pipe = proc.stdout

                def _drain() -> None:
                    while True:
                        chunk = pipe.read(65536)
                        if not chunk:
                            break
                        captured_chunks.append(chunk)

                reader_thread = threading.Thread(target=_drain, daemon=True)
                reader_thread.start()

            deadline = time.monotonic() + max(timeout_sec, 0)
            timed_out = False
            cancelled = False
            while True:
                if self.cancel_event.is_set():
                    cancelled = True
                    self._terminate_pgid(proc, 1.0)
                    break
                proc_done = proc.poll() is not None
                pipe_done = reader_thread is None or not reader_thread.is_alive()
                if proc_done and pipe_done:
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    self._terminate_pgid(proc, 2.0)
                    break
                time.sleep(0.05)

            if not cancelled and self.cancel_event.is_set():
                cancelled = True
                self._terminate_pgid(proc, 1.0)

            proc.wait()
            if reader_thread is not None:
                reader_thread.join(timeout=1.0)
                if reader_thread.is_alive():
                    self._terminate_pgid(proc, 0.5)
                    reader_thread.join(timeout=1.0)

            if not cancelled and not timed_out and _pgid_alive(proc.pid):
                # The CLI exited but left helpers in its process group; reap them
                # so they cannot outlive COUNCIL_REVIEW_TIMEOUT or escape cancellation.
                self._terminate_pgid(proc, 1.0)

            out_str = b"".join(captured_chunks).decode("utf-8", errors="replace")
            if cancelled:
                return 143, out_str
            if timed_out:
                return 142, out_str
            rc = proc.returncode
            if rc < 0:
                rc = 128 + (-rc)
            return rc, out_str
        finally:
            if proc is not None:
                with self._lock:
                    self._active_pgids.discard(proc.pid)
                if proc.stdout is not None and (reader_thread is None or not reader_thread.is_alive()):
                    try:
                        proc.stdout.close()
                    except OSError:
                        pass
            for fh in (in_fh, out_fh, err_fh):
                if fh is not None:
                    try:
                        fh.close()
                    except OSError:
                        pass


def main(argv: list[str]) -> int:
    if argv and argv[0] in ("--help", "-h"):
        print(USAGE)
        return 0

    cli_adversarial = ""
    idx = 0
    if idx < len(argv) and argv[idx] == "--adversarial":
        cli_adversarial = "1"
        idx += 1

    if idx >= len(argv) or not argv[idx] or not safe_is_dir(Path(argv[idx])):
        die(USAGE)
    session = Path(argv[idx])
    ensure_not_symlink(session)
    members = argv[idx + 1 :]
    if not members:
        die("review_fanout.py: no members given")

    bad_members = [m for m in members if not MEMBER_NAME_RE.fullmatch(m)]
    if bad_members:
        die(f"review_fanout.py: invalid member name(s): {' '.join(bad_members)}")

    dups = sorted({m for m in members if members.count(m) > 1})
    if dups:
        die(f"review_fanout.py: duplicate member(s): {' '.join(dups)} ")

    for sub in ("target.env", "focus.md", "criteria.md", "prompts", "replies", "logs", "status.md"):
        ensure_not_symlink(session / sub)
    for m in members:
        for rel in (
            f"prompts/{m}.md",
            f"replies/{m}.md",
            f"logs/{m}.log",
            f"logs/{m}.log.json",
            f"logs/{m}.problem",
            f"logs/{m}.model",
        ):
            ensure_not_symlink(session / rel)

    target_env_path = session / "target.env"
    if not target_env_path.is_file():
        die(f"review_fanout.py: missing {target_env_path}")

    tenv = read_target_env(target_env_path)
    mode = tenv.get("MODE") or "uncommitted"
    base_ref = tenv.get("BASE_REF", "")
    codex_native = (tenv.get("CODEX_NATIVE") or "0") == "1"
    adversarial = cli_adversarial or tenv.get("ADVERSARIAL") or "0"
    if adversarial not in ("0", "1"):
        die(f"review_fanout.py: ADVERSARIAL must be 0 or 1 (got '{adversarial}')")
    is_adversarial = adversarial == "1"

    if base_ref.startswith("-") or SUSPICIOUS_BASE_RE.search(base_ref):
        die(f"review_fanout.py: refusing suspicious BASE_REF: {base_ref}")

    reasons: list[str] = []
    focus_path = session / "focus.md"
    criteria_path = session / "criteria.md"
    codex_prompt_path = session / "prompts" / "codex.md"
    if focus_path.is_file() and focus_path.stat().st_size > 0:
        reasons.append("focus.md is non-empty")
    if criteria_path.is_file() and criteria_path.stat().st_size > 0:
        reasons.append("criteria.md is non-empty")
    if is_adversarial:
        reasons.append("ADVERSARIAL=1")
    elif "codex" in members and codex_prompt_path.is_file() and re.search(
        r"^## Adversarial review mode[ \t]*$",
        codex_prompt_path.read_text(encoding="utf-8", errors="replace"),
        re.MULTILINE,
    ):
        reasons.append("prompts/codex.md has adversarial section")

    codex_override_reasons = ""
    if codex_native and reasons:
        codex_native = False
        codex_override_reasons = ", ".join(reasons)

    # Resolve all settings and sources in-process (1 pass, zero settings.sh subprocess spawns).
    resolved = settings.resolve_all()
    timeout_str = resolved["COUNCIL_REVIEW_TIMEOUT"][0]
    if not timeout_str.isdigit() or int(timeout_str) <= 0:
        die(f"review_fanout.py: COUNCIL_REVIEW_TIMEOUT must be a positive integer (got '{timeout_str}')")
    timeout_sec = int(timeout_str)

    claude_model, _ = resolved["COUNCIL_CLAUDE_MODEL"]
    claude_effort, claude_effort_src = resolved["COUNCIL_CLAUDE_EFFORT"]
    codex_model, _ = resolved["COUNCIL_CODEX_MODEL"]
    codex_effort, codex_effort_src = resolved["COUNCIL_CODEX_EFFORT"]
    copilot_model, _ = resolved["COUNCIL_COPILOT_MODEL"]
    copilot_effort, copilot_effort_src = resolved["COUNCIL_COPILOT_EFFORT"]
    copilot_auto_tier, copilot_auto_tier_src = resolved["COUNCIL_COPILOT_AUTO_TIER"]
    agy_model_cfg, _ = resolved["COUNCIL_AGY_MODEL"]
    agy_model_order, _ = resolved["COUNCIL_AGY_MODEL_ORDER"]
    agy_effort_cfg, agy_effort_src = resolved["COUNCIL_AGY_EFFORT"]

    prompts_dir = session / "prompts"
    missing = [
        m for m in members if not (prompts_dir / f"{m}.md").is_file() or (prompts_dir / f"{m}.md").stat().st_size == 0
    ]
    if missing:
        present = " ".join(sorted(p.name for p in prompts_dir.iterdir())) if prompts_dir.is_dir() else ""
        print(f"review_fanout.py: missing or empty prompt file for: {' '.join(missing)}", file=sys.stderr)
        print(f"review_fanout.py: prompts present: {present}", file=sys.stderr)
        return 2

    os.umask(0o077)
    try:
        (session / "replies").mkdir(parents=True, exist_ok=True, mode=0o700)
        (session / "logs").mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(session, 0o700)
    except OSError:
        die(f"review_fanout.py: cannot create an owner-only session directory at {session}")

    status_path = session / "status.md"
    status_path.write_text("", encoding="utf-8")
    status_lock = threading.Lock()
    runner = ProcessRunner()

    def append_status(line: str) -> None:
        with status_lock:
            with status_path.open("a", encoding="utf-8") as sf:
                sf.write(line)

    def _run_member_inner(m: str, start_ts: int) -> None:
        pf = session / "prompts" / f"{m}.md"
        rf = session / "replies" / f"{m}.md"
        lf = session / "logs" / f"{m}.log"
        lf_json = session / "logs" / f"{m}.log.json"
        problem_path = session / "logs" / f"{m}.problem"

        rf.write_text("", encoding="utf-8")
        if problem_path.exists():
            problem_path.unlink()

        if runner.cancel_event.is_set():
            append_status(f"{m}\tcancelled\t0s\tunknown\t{rf}\n")
            return
        if not pf.is_file():
            lf.write_text(f"review_fanout.py: no prompt for {m} at {pf}\n", encoding="utf-8")
            append_status(f"{m}\tno prompt\t0s\tunknown\t{rf}\n")
            return

        rc = 1
        tree_changed = False
        agy_model = ""
        agy_eff = agy_effort_cfg
        agy_how = "pinned"
        agy_go = 0
        agy_launched = False

        if m == "codex":
            if codex_native:
                cmd = ["codex", "review"]
                if codex_model:
                    cmd.extend(["-c", f'model="{codex_model}"'])
                if codex_effort:
                    cmd.extend(["-c", f'model_reasoning_effort="{codex_effort}"'])
                sig_before = tree_sig()
                if mode == "uncommitted":
                    cmd.append("--uncommitted")
                    rc, _ = runner.run(cmd, timeout_sec, stdout_path=rf, stderr_path=lf)
                elif not base_ref:
                    lf.write_text(f"review_fanout.py: CODEX_NATIVE=1 with MODE={mode} needs BASE_REF in target.env\n", encoding="utf-8")
                    rc = 1
                else:
                    cmd.extend(["--base", base_ref])
                    rc, _ = runner.run(cmd, timeout_sec, stdout_path=rf, stderr_path=lf)
                if tree_sig() != sig_before:
                    tree_changed = True
            else:
                lf.write_text("", encoding="utf-8")
                if codex_override_reasons:
                    lf.write_text(
                        f"review_fanout.py: CODEX_NATIVE=1 overridden to 0 ({codex_override_reasons})\n",
                        encoding="utf-8",
                    )
                eff = "high" if (is_adversarial and codex_effort_src == "default") else codex_effort
                cmd = ["codex", "exec"]
                if codex_model:
                    cmd.extend(["-m", codex_model])
                if eff:
                    cmd.extend(["-c", f'model_reasoning_effort="{eff}"'])
                cmd.extend(["--ephemeral", "--skip-git-repo-check", "-s", "read-only", "--color", "never", "-o", str(rf), "-"])
                # Stream stdout+stderr directly into lf (packet codex writes reply directly via `-o rf`).
                rc, _ = runner.run(
                    cmd,
                    timeout_sec,
                    stderr_path=lf,
                    append_stderr=True,
                    stdin_path=pf,
                    merge_stdout_to_stderr=True,
                )

        elif m == "claude":
            eff = "high" if (is_adversarial and claude_effort_src == "default") else claude_effort
            cmd = ["claude", "-p"]
            if claude_model:
                cmd.extend(["--model", claude_model])
            if eff:
                cmd.extend(["--effort", eff])
            cmd.extend(
                [
                    "--restricted",
                    "--tools",
                    "Read,Grep,Glob",
                    "--strict-mcp-config",
                    "--settings",
                    CLAUDE_SETTINGS_JSON,
                    "--no-session-persistence",
                    "--add-dir",
                    str(session),
                    "--output-format",
                    "json",
                ]
            )
            rc, _ = runner.run(cmd, timeout_sec, stdout_path=lf_json, stderr_path=lf, stdin_path=pf)

        elif m == "copilot":
            cop_tier = "intelligence" if (is_adversarial and copilot_auto_tier_src == "default") else copilot_auto_tier
            cop_eff = "high" if (is_adversarial and copilot_effort_src == "default") else copilot_effort
            tuning: list[str] = []
            if copilot_model in ("fusion", "auto"):
                tuning = ["--model", copilot_model, "--auto-tier", cop_tier]
            elif copilot_model:
                tuning = ["--model", copilot_model, "--reasoning-effort", cop_eff]
            prompt_text = pf.read_text(encoding="utf-8", errors="replace")
            cmd = [
                "copilot",
                "-s",
                "--sync-session=off",
                "--no-ask-user",
                "--no-custom-instructions",
                "--available-tools=view,grep,glob",
                *COPILOT_SECRET_DENY_ARGS,
                *tuning,
                "--output-format",
                "json",
                "--add-dir",
                str(session),
                "-p",
                prompt_text.encode("utf-8"),  # bytes: immune to a non-UTF-8 filesystem encoding
            ]
            rc, _ = runner.run(cmd, timeout_sec, stdout_path=lf_json, stderr_path=lf)

        elif m == "antigravity":
            lf.write_text("", encoding="utf-8")
            lf_json.write_text("", encoding="utf-8")
            rem = timeout_sec
            agy_model = agy_model_cfg
            agy_how = "pinned"
            if agy_model_cfg == "auto":
                agy_model = ""
                agy_how = "agy default"
                order = [tok for tok in agy_model_order.replace(",", " ").split() if tok]
                if order:
                    disc_to = min(timeout_sec, 60)
                    mrc, avail = runner.run(
                        ["agy", "models"],
                        disc_to,
                        stderr_path=lf,
                        append_stderr=True,
                        capture_stdout=True,
                    )
                    rem = timeout_sec - (int(time.time()) - start_ts)
                    if mrc == 143:
                        agy_go = 143
                    elif rem <= 0 or (mrc == 142 and disc_to == timeout_sec):
                        agy_go = 142
                        with lf.open("a", encoding="utf-8") as lfh:
                            lfh.write(f"review_fanout.py: agy models timed out; member timeout ({timeout_sec}s) exhausted\n")
                    elif mrc == 0 and avail.strip():
                        picked_fam = agy_pick(avail, agy_effort_cfg, order)
                        if picked_fam:
                            agy_model = picked_fam
                            if (
                                is_adversarial
                                and agy_effort_src == "default"
                                and agy_pick(avail, "xhigh", [picked_fam]) is not None
                            ):
                                agy_eff = "xhigh"
                                agy_how = "first available of COUNCIL_AGY_MODEL_ORDER, adversarial"
                            else:
                                agy_how = "first available of COUNCIL_AGY_MODEL_ORDER"
                        else:
                            agy_go = 1
                            agy_model = ""
                            offered_ids = "\n".join(ln.split("\t", 1)[0] for ln in avail.splitlines() if ln)
                            with lf.open("a", encoding="utf-8") as lfh:
                                lfh.write(
                                    f"review_fanout.py: no COUNCIL_AGY_MODEL_ORDER family ({agy_model_order}) "
                                    f"is offered at effort {agy_effort_cfg}. agy offers:\n{offered_ids}\n"
                                )
                            problem_path.write_text(
                                f"antigravity: no COUNCIL_AGY_MODEL_ORDER model available at {agy_effort_cfg} (see log)\n",
                                encoding="utf-8",
                            )
                    else:
                        agy_model = order[0]
                        agy_how = "first of COUNCIL_AGY_MODEL_ORDER; agy models failed"
                        with lf.open("a", encoding="utf-8") as lfh:
                            lfh.write(f"review_fanout.py: agy models failed (exit {mrc}); trying {agy_model}\n")

            if agy_go == 0:
                with lf.open("a", encoding="utf-8") as lfh:
                    lfh.write(f"review_fanout.py: antigravity model: {agy_model or 'agy default'}/{agy_eff} ({agy_how})\n")

            if agy_go != 0:
                rc = agy_go
            else:
                try:
                    deny_json = agy_deny_settings()
                except Exception as exc:  # pragma: no cover
                    with lf.open("a", encoding="utf-8") as lfh:
                        lfh.write(f"review_fanout.py: could not build the antigravity deny settings ({exc}); not launching\n")
                    rc = 1
                    agy_go = 1
                    agy_model = ""
                else:
                    prompt_text = pf.read_text(encoding="utf-8", errors="replace")
                    agm = ["--model", agy_model, "--effort", agy_eff] if agy_model else []
                    cmd = [
                        "agy",
                        b"-p=" + prompt_text.encode("utf-8"),
                        "--mode",
                        "plan",
                        "--output-format",
                        "stream-json",
                        *agm,
                        "--settings",
                        deny_json,
                        "--add-dir",
                        str(session),
                    ]
                    agy_launched = True
                    rc, _ = runner.run(cmd, max(rem, 1), stdout_path=lf_json, stderr_path=lf, append_stderr=True)
        else:
            lf.write_text(f"review_fanout.py: unknown member '{m}'\n", encoding="utf-8")
            rc = 1

        model = "unknown"
        agy_status = ""
        if m == "codex":
            if lf.is_file():
                for line in lf.read_text(encoding="utf-8", errors="replace").splitlines():
                    mm = re.match(r"^model: *(.*)$", line)
                    if mm and mm.group(1):
                        model = mm.group(1)
                        break
        elif m == "claude":
            if lf_json.is_file() and lf_json.stat().st_size > 0:
                model = parse_claude_reply(lf_json, rf, problem_path, lf)
        elif m == "copilot":
            if lf_json.is_file() and lf_json.stat().st_size > 0:
                model = parse_copilot_reply(lf_json, rf, problem_path, lf)
        elif m == "antigravity":
            agy_conv_id = ""
            agy_conv_conflict = False
            if agy_launched and lf_json.is_file() and lf_json.stat().st_size > 0:
                agy_status, agy_conv_id, agy_conv_conflict = parse_agy_reply(lf_json, rf)
            if agy_conv_conflict:
                with lf.open("a", encoding="utf-8") as lfh:
                    lfh.write("review_fanout.py: refusing agy conversation cleanup due to conflicting conversation_id values\n")
            elif agy_conv_id:
                cleanup_agy_conversation(agy_conv_id, lf, retry_active=(rc in (142, 143)))
            if agy_model:
                model = f"{agy_model}/{agy_eff} ({agy_how})"
            elif agy_go != 0:
                model = "not launched"
            else:
                model = f"{read_agy_default_model()} (agy default)"
            if "denied:" in agy_status and rf.is_file() and rf.stat().st_size > 0:
                _, _, tail = agy_status.partition(" ")
                if tail:
                    model = f"{model}; {tail}"

        (session / "logs" / f"{m}.model").write_text(model + "\n", encoding="utf-8")
        problem = problem_path.read_text(encoding="utf-8").strip() if (problem_path.is_file() and problem_path.stat().st_size > 0) else ""
        has_reply = rf.is_file() and rf.stat().st_size > 0

        if rc == 142:
            status = f"timeout after {timeout_sec}s"
        elif rc == 143:
            status = "cancelled"
        elif rc == 127:
            status = "could not start (see log)"
        elif rc != 0:
            status = problem or f"exit {rc}"
        elif not has_reply:
            if m == "antigravity" and agy_status:
                status = f"agy {agy_status}"
            else:
                status = problem or "empty reply"
        else:
            status = "ok"

        if tree_changed:
            status = f"{status} (working tree changed during review)"

        elapsed = int(time.time()) - start_ts
        append_status(f"{m}\t{status}\t{elapsed}s\t{model}\t{rf}\n")

    def run_member(m: str) -> None:
        start_ts = int(time.time())
        rf = session / "replies" / f"{m}.md"
        lf = session / "logs" / f"{m}.log"
        try:
            _run_member_inner(m, start_ts)
        except Exception as exc:
            try:
                with lf.open("a", encoding="utf-8") as lfh:
                    lfh.write(f"review_fanout.py: unexpected worker error for {m}: {exc}\n")
            except OSError:
                pass
            elapsed = int(time.time()) - start_ts
            append_status(f"{m}\tinternal error (see log)\t{elapsed}s\tunknown\t{rf}\n")

    threads = [threading.Thread(target=run_member, args=(m,)) for m in members]

    cancelled_by_signal = False
    cancel_dispatched = False

    def _on_signal(_signum: int, _frame: object) -> None:
        nonlocal cancelled_by_signal
        cancelled_by_signal = True

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _on_signal)

    for t in threads:
        t.start()
    while any(t.is_alive() for t in threads):
        if cancelled_by_signal and not cancel_dispatched:
            cancel_dispatched = True
            runner.cancel_all()
        for t in threads:
            t.join(timeout=0.05)
            if cancelled_by_signal and not cancel_dispatched:
                break
    if cancelled_by_signal and not cancel_dispatched:
        runner.cancel_all()

    if cancelled_by_signal:
        print(f"review-council: cancelled — {status_path}")
        return 143

    status_content = status_path.read_text(encoding="utf-8", errors="replace")
    print(f"review-council: all members finished — {status_path}")
    sys.stdout.write(status_content)
    return 0 if re.search(r"\tok(\t| )", status_content) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
