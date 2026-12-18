#!/usr/bin/env python3
"""settings.py — persistent defaults for review-council (Python 3.9+ stdlib only).

Precedence (highest first): COUNCIL_* environment variable → repo file → home file → built-in.
  repo file: <git toplevel or cwd>/.council/review-council.env
  home file: ~/.council/review-council.env
Files are plain KEY=value lines (# comments allowed) and are read as data, never sourced.
Legacy unprefixed keys (e.g. CLAUDE_EFFORT) are still accepted in .env files and CLI subcommands,
but never read from os.environ so host CLIs exporting unprefixed vars cannot override council settings.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time

sys.dont_write_bytecode = True
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

# (key, default, allowed_regex, description)
SPEC: tuple[tuple[str, str, str, str], ...] = (
    ("COUNCIL_MEMBERS", "", r"^[a-z, ]*$", "default members (comma list); empty = every detected CLI"),
    ("COUNCIL_RUN_MODE", "ask", r"^(ask|wait|background)$", "what to do when neither --wait nor --background is given"),
    ("COUNCIL_REVIEW_TIMEOUT", "900", r"^[1-9][0-9]*$", "seconds per member (positive)"),
    ("COUNCIL_CLAUDE_MODEL", "", r"^[A-Za-z0-9._:-]*$", "claude -p --model (empty = CLI default)"),
    ("COUNCIL_CLAUDE_EFFORT", "", r"^(low|medium|high|xhigh|max)?$", "claude -p --effort (empty = CLI default; --adversarial uses high when default)"),
    ("COUNCIL_CODEX_MODEL", "", r"^[A-Za-z0-9._:-]*$", "codex model (empty = CLI default)"),
    ("COUNCIL_CODEX_EFFORT", "", r"^(none|minimal|low|medium|high|xhigh)?$", "codex model_reasoning_effort (empty = CLI default; --adversarial uses high when default)"),
    ("COUNCIL_COPILOT_MODEL", "fusion", r"^[A-Za-z0-9._:-]*$", "copilot --model; fusion = GitHub router; empty = CLI default"),
    ("COUNCIL_COPILOT_AUTO_TIER", "balance", r"^(balance|intelligence)$", "Fusion profile; balance = app Standard"),
    ("COUNCIL_COPILOT_EFFORT", "medium", r"^(none|minimal|low|medium|high|xhigh|max)$", "--reasoning-effort for a pinned copilot model"),
    ("COUNCIL_AGY_MODEL", "auto", r"^[A-Za-z0-9._:-]*$", "antigravity --model family; auto = first of COUNCIL_AGY_MODEL_ORDER agy offers; empty = configured default"),
    ("COUNCIL_AGY_MODEL_ORDER", "gemini-4-neon, gemini-4-carbon, gemini-3.8-flash", r"^[A-Za-z0-9._:, -]*$", "families COUNCIL_AGY_MODEL=auto tries, in order (comma list)"),
    ("COUNCIL_AGY_EFFORT", "high", r"^(low|medium|high|xhigh|max)$", "antigravity --effort (high = agy default)"),
)

SPEC_MAP: dict[str, tuple[str, str, str]] = {k: (d, r, desc) for k, d, r, desc in SPEC}
CANONICAL_TO_LEGACY: dict[str, str] = {k: k[len("COUNCIL_") :] for k, _, _, _ in SPEC}
LEGACY_TO_CANONICAL: dict[str, str] = {v: k for k, v in CANONICAL_TO_LEGACY.items()}
EFFORT_SUFFIXES = ("-low", "-medium", "-high", "-xhigh", "-max")
USAGE = "usage: settings.py show | get KEY | source KEY | set KEY VALUE [--repo] | unset KEY [--repo] | path [--repo]"


def normalize_key(raw_key: str) -> str | None:
    if raw_key in SPEC_MAP:
        return raw_key
    return LEGACY_TO_CANONICAL.get(raw_key)


def resolve_paths() -> tuple[Path, Path]:
    home_env = os.environ.get("REVIEW_COUNCIL_HOME_FILE")
    home_file = Path(home_env) if home_env else (Path.home() / ".council" / "review-council.env")
    repo_root = os.getcwd()
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            repo_root = res.stdout.strip()
    except OSError:
        pass
    repo_file = Path(repo_root) / ".council" / "review-council.env"
    return home_file, repo_file


def safe_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def parse_env_file(path: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    try:
        if not path.is_file():
            return {}
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    for raw_line in text.split("\n"):
        line = raw_line.rstrip("\r")
        m = re.match(r"^[ \t]*([A-Z_][A-Z0-9_]*)=(.*)$", line)
        if m:
            found[m.group(1)] = m.group(2).rstrip(" \t")
    return found


def validate(key: str, value: str) -> bool:
    _, pattern, _ = SPEC_MAP[key]
    if "\n" in value or "\r" in value:
        print(f"settings.py: invalid {key}: value must be a single line", file=sys.stderr)
        return False
    if not re.fullmatch(pattern, value):
        print(f"settings.py: invalid {key}='{value}' (expected {pattern})", file=sys.stderr)
        return False
    if key in ("COUNCIL_AGY_MODEL", "COUNCIL_AGY_MODEL_ORDER"):
        for fam in value.replace(",", " ").split():
            if fam.endswith(EFFORT_SUFFIXES):
                print(
                    f"settings.py: invalid {key}='{value}': list model families "
                    "(e.g. gemini-3.8-flash) and set the effort with COUNCIL_AGY_EFFORT",
                    file=sys.stderr,
                )
                return False
    return True


def effective_from_maps(
    key: str,
    repo_vals: dict[str, str],
    home_vals: dict[str, str],
) -> tuple[str, str]:
    legacy_key = CANONICAL_TO_LEGACY[key]
    if key in os.environ:
        val = os.environ[key]
        if validate(key, val):
            return val, "env"
        print(f"settings.py: ignoring invalid environment override for {key}", file=sys.stderr)
    for layer_name, vals in (("repo", repo_vals), ("home", home_vals)):
        if key in vals:
            val = vals[key]
            if validate(key, val):
                return val, layer_name
        elif legacy_key in vals:
            val = vals[legacy_key]
            if validate(key, val):
                return val, layer_name
    return SPEC_MAP[key][0], "default"


def resolve_all() -> dict[str, tuple[str, str]]:
    """Resolve all settings and their sources in one pass (used in-process by review_fanout)."""
    home_file, repo_file = resolve_paths()
    repo_vals = parse_env_file(repo_file)
    home_vals = parse_env_file(home_file)
    return {k: effective_from_maps(k, repo_vals, home_vals) for k, _, _, _ in SPEC}


def write_key(mode: str, key: str, value: str, target: Path) -> bool:
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.touch(exist_ok=True)
    except OSError:
        return False

    lock_dir = Path(f"{target}.lock")
    got_lock = False
    for _ in range(50):
        try:
            lock_dir.mkdir()
            got_lock = True
            break
        except FileExistsError:
            time.sleep(0.1)
        except OSError:
            return False

    if not got_lock:
        print(f"settings.py: could not lock {target} (held by another writer)", file=sys.stderr)
        return False

    tmp_path: Path | None = None

    def _cleanup_on_signal(_signum: int, _frame: object) -> None:
        sys.exit(130)

    prev_handlers = {}
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        prev_handlers[sig] = signal.signal(sig, _cleanup_on_signal)

    try:
        try:
            raw_lines = target.read_bytes().splitlines(keepends=True)
        except OSError:
            print(f"settings.py: could not read {target}", file=sys.stderr)
            return False

        legacy_key = CANONICAL_TO_LEGACY[key]
        key_re = re.compile(
            rb"^[ \t]*(?:"
            + re.escape(key.encode("utf-8"))
            + rb"|"
            + re.escape(legacy_key.encode("utf-8"))
            + rb")="
        )
        kept = [ln for ln in raw_lines if not key_re.match(ln)]
        if kept and not kept[-1].endswith(b"\n"):
            kept[-1] += b"\n"
        if mode == "set":
            kept.append(f"{key}={value}\n".encode("utf-8"))

        fd, raw_tmp = tempfile.mkstemp(dir=str(target.parent), prefix=".settings-")
        tmp_path = Path(raw_tmp)
        with os.fdopen(fd, "wb") as fh:
            fh.writelines(kept)
        os.replace(str(tmp_path), str(target))
        tmp_path = None
        return True
    except OSError:
        return False
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass
        try:
            lock_dir.rmdir()
        except OSError:
            pass
        for sig, handler in prev_handlers.items():
            signal.signal(sig, handler)


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "show"
    args = argv[1:] if argv else []
    home_file, repo_file = resolve_paths()

    if cmd == "show":
        repo_vals = parse_env_file(repo_file)
        home_vals = parse_env_file(home_file)
        print(f"{'KEY':<26} {'VALUE':<14} {'SOURCE':<8} DESCRIPTION")
        for key, _, _, desc in SPEC:
            val, src = effective_from_maps(key, repo_vals, home_vals)
            disp = val if val else "(empty)"
            print(f"{key:<26} {disp:<14} {src:<8} {desc}")
        print()
        print(f"home file: {home_file}{'' if safe_is_file(home_file) else ' (absent)'}")
        print(f"repo file: {repo_file}{'' if safe_is_file(repo_file) else ' (absent)'}")
        return 0

    if cmd in ("get", "source"):
        raw_key = args[0] if args else ""
        key = normalize_key(raw_key)
        if key is None:
            print(f"settings.py: unknown key '{raw_key}'", file=sys.stderr)
            return 2
        val, src = effective_from_maps(key, parse_env_file(repo_file), parse_env_file(home_file))
        print(val if cmd == "get" else src)
        return 0

    if cmd in ("set", "unset"):
        raw_key = args[0] if args else ""
        key = normalize_key(raw_key)
        if key is None:
            print(f"settings.py: unknown key '{raw_key}'", file=sys.stderr)
            return 2
        if cmd == "set":
            if len(args) < 2:
                print("usage: settings.py set KEY VALUE [--repo]", file=sys.stderr)
                return 2
            val = args[1]
            rest = args[2:]
            if not validate(key, val):
                return 2
        else:
            val = ""
            rest = args[1:]
        target = repo_file if (rest and rest[0] == "--repo") else home_file
        if not write_key(cmd, key, val, target):
            print(f"settings.py: could not write {target}", file=sys.stderr)
            return 1
        if cmd == "set":
            print(f"set {key}={val} in {target}")
        else:
            print(f"unset {key} in {target}")
        return 0

    if cmd == "path":
        target = repo_file if (args and args[0] == "--repo") else home_file
        print(target)
        return 0

    if cmd in ("--help", "-h", "help"):
        print(USAGE)
        return 0

    print(USAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
