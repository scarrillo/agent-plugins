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
import subprocess
import sys
import threading
import time

sys.dont_write_bytecode = True

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import settings  # noqa: E402

USAGE = "usage: review-fanout.sh [--adversarial] <session-dir> <member>..."
SUSPICIOUS_BASE_RE = re.compile(r"[\$`;|&<>()]")
AGY_DEFAULT_DENY = (
    "command(*)",
    "unsandboxed(*)",
    "write_file(*)",
    "edit_file(*)",
    "execute_url(*)",
    "read_url(*)",
    "mcp(*)",
)


def die(msg: str, code: int = 2) -> "None":
    print(msg, file=sys.stderr)
    sys.exit(code)


def read_target_env(path: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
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

    for line in jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines():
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


def parse_agy_reply(json_path: Path, reply_path: Path) -> str:
    try:
        data = json.loads(json_path.read_text(encoding="utf-8", errors="replace"))
    except ValueError:
        reply_path.write_text("", encoding="utf-8")
        return "unparsed-json (see log)"
    if not isinstance(data, dict):
        reply_path.write_text("", encoding="utf-8")
        return "unparsed-json (see log)"
    resp = data.get("response")
    reply_path.write_text(resp if isinstance(resp, str) else "", encoding="utf-8")
    raw_denied = data.get("denied_actions")
    denied: list[str] = []
    if isinstance(raw_denied, list):
        for item in raw_denied:
            if isinstance(item, dict):
                denied.append(str(item.get("action") or "?"))
            else:
                denied.append("?")
    status = str(data.get("status") or "?")
    if denied:
        status += " denied:" + ",".join(denied)
    return status


def agy_pick(avail_text: str, effort: str, families: list[str]) -> str | None:
    offered = {line.split("\t", 1)[0] for line in avail_text.splitlines() if line}
    for fam in families:
        if f"{fam}-{effort}" in offered:
            return fam
    return None


def agy_deny_settings() -> str:
    theirs: list[str] = []
    settings_path = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
    try:
        if settings_path.is_file():
            data = json.loads(settings_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(data, dict):
                perms = data.get("permissions")
                if isinstance(perms, dict) and isinstance(perms.get("deny"), list):
                    theirs = [str(x) for x in perms["deny"] if isinstance(x, str)]
    except (OSError, ValueError):
        pass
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
        res = subprocess.run(cmd, capture_output=True, check=False)
        h.update(res.stdout)
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard", "-z"],
        capture_output=True,
        check=False,
    )
    for raw_rel in untracked.stdout.split(b"\0"):
        if not raw_rel:
            continue
        h.update(raw_rel)
        try:
            h.update(Path(os.fsdecode(raw_rel)).read_bytes())
        except OSError:
            pass
    return h.hexdigest()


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
            except ProcessLookupError:
                pass

    def _terminate_pgid(self, proc: subprocess.Popen[bytes], grace_sec: float) -> None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        deadline = time.monotonic() + grace_sec
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return
            time.sleep(0.05)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()

    def run(
        self,
        cmd: list[str],
        timeout_sec: int,
        stdout_path: Path | None = None,
        stderr_path: Path | None = None,
        append_stderr: bool = False,
        stdin_path: Path | None = None,
        capture_stdout: bool = False,
    ) -> tuple[int, str]:
        if self.cancel_event.is_set():
            return 143, ""

        in_fh = None
        out_fh = None
        err_fh = None
        try:
            in_fh = stdin_path.open("rb") if stdin_path is not None else open(os.devnull, "rb")
            if stdout_path is not None:
                out_fh = stdout_path.open("wb")
            err_mode = "ab" if append_stderr else "wb"
            if stderr_path is not None:
                err_fh = stderr_path.open(err_mode)

            try:
                proc = subprocess.Popen(
                    cmd,
                    stdin=in_fh,
                    stdout=subprocess.PIPE if capture_stdout else (out_fh or subprocess.DEVNULL),
                    stderr=err_fh or subprocess.DEVNULL,
                    start_new_session=True,
                )
            except OSError as exc:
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
            reader_thread: threading.Thread | None = None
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
                if proc.poll() is not None:
                    break
                if self.cancel_event.is_set():
                    cancelled = True
                    self._terminate_pgid(proc, 1.0)
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    self._terminate_pgid(proc, 2.0)
                    break
                time.sleep(0.05)

            proc.wait()
            if reader_thread is not None:
                reader_thread.join(timeout=1.0)
            with self._lock:
                self._active_pgids.discard(proc.pid)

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

    if idx >= len(argv) or not argv[idx] or not Path(argv[idx]).is_dir():
        die(USAGE)
    session = Path(argv[idx])
    members = argv[idx + 1 :]
    if not members:
        die("review-fanout.sh: no members given")
    target_env_path = session / "target.env"
    if not target_env_path.is_file():
        die(f"review-fanout.sh: missing {target_env_path}")

    tenv = read_target_env(target_env_path)
    mode = tenv.get("MODE") or "uncommitted"
    base_ref = tenv.get("BASE_REF", "")
    codex_native = (tenv.get("CODEX_NATIVE") or "0") == "1"
    adversarial = cli_adversarial or tenv.get("ADVERSARIAL") or "0"
    if adversarial not in ("0", "1"):
        die(f"review-fanout.sh: ADVERSARIAL must be 0 or 1 (got '{adversarial}')")
    is_adversarial = adversarial == "1"

    if base_ref.startswith("-") or SUSPICIOUS_BASE_RE.search(base_ref):
        die(f"review-fanout.sh: refusing suspicious BASE_REF: {base_ref}")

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
    elif codex_prompt_path.is_file() and re.search(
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
    timeout_str = resolved["REVIEW_TIMEOUT"][0]
    if not timeout_str.isdigit() or int(timeout_str) <= 0:
        die(f"review-fanout.sh: REVIEW_TIMEOUT must be a positive integer (got '{timeout_str}')")
    timeout_sec = int(timeout_str)

    claude_model, _ = resolved["CLAUDE_MODEL"]
    claude_effort, claude_effort_src = resolved["CLAUDE_EFFORT"]
    codex_model, _ = resolved["CODEX_MODEL"]
    codex_effort, codex_effort_src = resolved["CODEX_EFFORT"]
    copilot_model, _ = resolved["COPILOT_MODEL"]
    copilot_effort, copilot_effort_src = resolved["COPILOT_EFFORT"]
    copilot_auto_tier, copilot_auto_tier_src = resolved["COPILOT_AUTO_TIER"]
    agy_model_cfg, _ = resolved["AGY_MODEL"]
    agy_model_order, _ = resolved["AGY_MODEL_ORDER"]
    agy_effort_cfg, agy_effort_src = resolved["AGY_EFFORT"]

    dups = sorted({m for m in members if members.count(m) > 1})
    if dups:
        die(f"review-fanout.sh: duplicate member(s): {' '.join(dups)} ")

    prompts_dir = session / "prompts"
    missing = [
        m for m in members if not (prompts_dir / f"{m}.md").is_file() or (prompts_dir / f"{m}.md").stat().st_size == 0
    ]
    if missing:
        present = " ".join(sorted(p.name for p in prompts_dir.iterdir())) if prompts_dir.is_dir() else ""
        print(f"review-fanout.sh: missing or empty prompt file for: {' '.join(missing)}", file=sys.stderr)
        print(f"review-fanout.sh: prompts present: {present}", file=sys.stderr)
        return 2

    os.umask(0o077)
    try:
        (session / "replies").mkdir(parents=True, exist_ok=True, mode=0o700)
        (session / "logs").mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(session, 0o700)
    except OSError:
        die(f"review-fanout.sh: cannot create an owner-only session directory at {session}")

    status_path = session / "status.md"
    status_path.write_text("", encoding="utf-8")
    status_lock = threading.Lock()
    runner = ProcessRunner()

    def append_status(line: str) -> None:
        with status_lock:
            with status_path.open("a", encoding="utf-8") as sf:
                sf.write(line)

    def run_member(m: str) -> None:
        pf = session / "prompts" / f"{m}.md"
        rf = session / "replies" / f"{m}.md"
        lf = session / "logs" / f"{m}.log"
        lf_json = session / "logs" / f"{m}.log.json"
        problem_path = session / "logs" / f"{m}.problem"
        start_ts = int(time.time())

        rf.write_text("", encoding="utf-8")
        if problem_path.exists():
            problem_path.unlink()

        if runner.cancel_event.is_set():
            append_status(f"{m}\tcancelled\t0s\tunknown\t{rf}\n")
            return
        if not pf.is_file():
            lf.write_text(f"review-fanout.sh: no prompt for {m} at {pf}\n", encoding="utf-8")
            append_status(f"{m}\tno prompt\t0s\tunknown\t{rf}\n")
            return

        rc = 1
        tree_changed = False
        agy_model = ""
        agy_eff = agy_effort_cfg
        agy_how = "pinned"
        agy_go = 0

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
                    lf.write_text(f"review-fanout.sh: CODEX_NATIVE=1 with MODE={mode} needs BASE_REF in target.env\n", encoding="utf-8")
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
                        f"review-fanout.sh: CODEX_NATIVE=1 overridden to 0 ({codex_override_reasons})\n",
                        encoding="utf-8",
                    )
                eff = "high" if (is_adversarial and codex_effort_src == "default") else codex_effort
                cmd = ["codex", "exec"]
                if codex_model:
                    cmd.extend(["-m", codex_model])
                if eff:
                    cmd.extend(["-c", f'model_reasoning_effort="{eff}"'])
                cmd.extend(["--skip-git-repo-check", "-s", "read-only", "--color", "never", "-o", str(rf), "-"])
                # Merge stdout+stderr into lf (packet codex writes reply directly via `-o rf`).
                rc, out_txt = runner.run(
                    cmd,
                    timeout_sec,
                    stderr_path=lf,
                    append_stderr=True,
                    stdin_path=pf,
                    capture_stdout=True,
                )
                if out_txt:
                    with lf.open("a", encoding="utf-8") as lfh:
                        lfh.write(out_txt)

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
                    '{"verbose":false}',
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
                "--no-ask-user",
                "--no-custom-instructions",
                "--available-tools=view,grep,glob",
                *tuning,
                "--output-format",
                "json",
                "--add-dir",
                str(session),
                "-p",
                prompt_text,
            ]
            rc, _ = runner.run(cmd, timeout_sec, stdout_path=lf_json, stderr_path=lf)

        elif m == "antigravity":
            lf.write_text("", encoding="utf-8")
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
                            lfh.write(f"review-fanout.sh: agy models timed out; member timeout ({timeout_sec}s) exhausted\n")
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
                                agy_how = "first available of AGY_MODEL_ORDER, adversarial"
                            else:
                                agy_how = "first available of AGY_MODEL_ORDER"
                        else:
                            agy_go = 1
                            agy_model = ""
                            offered_ids = "\n".join(ln.split("\t", 1)[0] for ln in avail.splitlines() if ln)
                            with lf.open("a", encoding="utf-8") as lfh:
                                lfh.write(
                                    f"review-fanout.sh: no AGY_MODEL_ORDER family ({agy_model_order}) "
                                    f"is offered at effort {agy_effort_cfg}. agy offers:\n{offered_ids}\n"
                                )
                            problem_path.write_text(
                                f"antigravity: no AGY_MODEL_ORDER model available at {agy_effort_cfg} (see log)\n",
                                encoding="utf-8",
                            )
                    else:
                        agy_model = order[0]
                        agy_how = "first of AGY_MODEL_ORDER; agy models failed"
                        with lf.open("a", encoding="utf-8") as lfh:
                            lfh.write(f"review-fanout.sh: agy models failed (exit {mrc}); trying {agy_model}\n")

            if agy_go == 0:
                with lf.open("a", encoding="utf-8") as lfh:
                    lfh.write(f"review-fanout.sh: antigravity model: {agy_model or 'agy default'}/{agy_eff} ({agy_how})\n")

            if agy_go != 0:
                rc = agy_go
            else:
                try:
                    deny_json = agy_deny_settings()
                except Exception as exc:  # pragma: no cover
                    with lf.open("a", encoding="utf-8") as lfh:
                        lfh.write(f"review-fanout.sh: could not build the antigravity deny settings ({exc}); not launching\n")
                    rc = 1
                else:
                    prompt_text = pf.read_text(encoding="utf-8", errors="replace")
                    agm = ["--model", agy_model, "--effort", agy_eff] if agy_model else []
                    cmd = [
                        "agy",
                        f"-p={prompt_text}",
                        "--mode",
                        "plan",
                        "--output-format",
                        "json",
                        *agm,
                        "--settings",
                        deny_json,
                        "--add-dir",
                        str(session),
                    ]
                    rc, _ = runner.run(cmd, max(rem, 1), stdout_path=lf_json, stderr_path=lf, append_stderr=True)
        else:
            lf.write_text(f"review-fanout.sh: unknown member '{m}'\n", encoding="utf-8")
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
            if lf_json.is_file() and lf_json.stat().st_size > 0:
                agy_status = parse_agy_reply(lf_json, rf)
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

    threads = [threading.Thread(target=run_member, args=(m,)) for m in members]

    cancelled_by_signal = False

    def _on_signal(_signum: int, _frame: object) -> None:
        nonlocal cancelled_by_signal
        cancelled_by_signal = True
        runner.cancel_all()

    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, _on_signal)

    for t in threads:
        t.start()
    for t in threads:
        t.join()

    if cancelled_by_signal:
        print(f"review-council: cancelled — {status_path}")
        return 143

    status_content = status_path.read_text(encoding="utf-8", errors="replace")
    print(f"review-council: all members finished — {status_path}")
    sys.stdout.write(status_content)
    return 0 if re.search(r"\tok(\t| )", status_content) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
