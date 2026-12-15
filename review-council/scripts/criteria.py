#!/usr/bin/env python3
"""criteria.py — resolve the active review criteria ruleset for `review-council --criteria`.

Python 3.9+ stdlib only (zero pip dependencies).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys

sys.dont_write_bytecode = True

HERE = Path(__file__).resolve().parent
DEFAULTS = HERE.parent / "rules" / "default-review-rules.md"
CANDIDATES = ("review-rules.md", "review-cycle-rules.md")
USAGE = "usage: criteria.sh [--base <ref> | --pr <N|url> [--repo <owner/repo>]] [path]"
SUSPICIOUS_REF_RE = re.compile(r"[\$`;|&<>()]")


def die(msg: str, code: int = 2) -> "None":
    print(msg, file=sys.stderr)
    sys.exit(code)


def parse_criteria_stream(raw_text: str, label: str) -> tuple[str, str]:
    """Parse optional YAML frontmatter `mode` and return (mode, stripped_body)."""
    lines = [ln.rstrip("\r") for ln in raw_text.split("\n")]
    # split("\n") on trailing-\n file creates an empty final element; drop only that synthetic trailing "".
    if lines and lines[-1] == "" and raw_text.endswith("\n"):
        lines.pop()

    fm = False
    closed = False
    skip_blank = False
    got_mode = False
    mode = ""
    body_lines: list[str] = []

    for idx, line in enumerate(lines):
        if idx == 0 and re.match(r"^---[ \t]*$", line):
            fm = True
            closed = False
            continue
        if fm and re.match(r"^---[ \t]*$", line):
            fm = False
            closed = True
            skip_blank = True
            continue
        if fm:
            if not got_mode:
                m = re.match(r"^mode:[ \t]*(.*)$", line)
                if m:
                    val = m.group(1)
                    dq = re.match(r'^"([^"\\]*)"[ \t]*(?:#.*)?$', val)
                    sq = re.match(r"^'([^']*)'[ \t]*(?:#.*)?$", val)
                    if dq:
                        val = dq.group(1)
                    elif sq:
                        val = sq.group(1)
                    else:
                        val = re.sub(r"^#.*$", "", val)
                        val = re.sub(r"[ \t]+#.*$", "", val)
                        val = val.rstrip(" \t")
                    mode = val
                    got_mode = True
            continue
        if skip_blank and re.match(r"^[ \t]*$", line):
            continue
        skip_blank = False
        body_lines.append(line)

    if fm and not closed:
        die(f"criteria.sh: unclosed YAML frontmatter in {label}")

    body = "\n".join(body_lines) + ("\n" if body_lines else "")
    return mode, body


def emit_merged_bytes(raw_bytes: bytes, label: str, def_mode: str, defaults_text: str) -> None:
    if not raw_bytes:
        die(f"criteria.sh: criteria file is empty: {label}")
    raw_text = raw_bytes.decode("utf-8", errors="replace")
    mode, body = parse_criteria_stream(raw_text, label)
    if not body.strip():
        die(f"criteria.sh: criteria body is empty in {label}")
    effective_mode = mode or def_mode
    if effective_mode == "append":
        sys.stdout.write(defaults_text)
        if not defaults_text.endswith("\n"):
            sys.stdout.write("\n")
        sys.stdout.write("\n" + body.rstrip("\n") + "\n")
    elif effective_mode == "replace":
        sys.stdout.write(body.rstrip("\n") + "\n")
    else:
        die(f"criteria.sh: invalid frontmatter mode '{effective_mode}' in {label} (expected append or replace)")


def safe_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def emit_merged_file(path: Path, label: str, def_mode: str, defaults_text: str) -> None:
    if not safe_is_file(path) or not os.access(path, os.R_OK):
        die(f"criteria.sh: cannot read criteria file: {label}")
    try:
        raw_bytes = path.read_bytes()
    except OSError:
        die(f"criteria.sh: cannot read criteria file: {label}")
    emit_merged_bytes(raw_bytes, label, def_mode, defaults_text)


def resolve_rel_target(cur_path: str, target_rel: str) -> str | None:
    if not target_rel or target_rel.startswith("/") or any(c in target_rel for c in ("\r", "\n", "\0")):
        return None
    base = [seg for seg in cur_path.split("/") if seg]
    if base:
        base.pop()
    for seg in target_rel.split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            if not base:
                return None
            base.pop()
        else:
            base.append(seg)
    return "/".join(base) if base else None


def resolve_from_git_commit(commit: str, prefix: str, defaults_text: str) -> None:
    for cand in CANDIDATES:
        cur = cand
        hop = 0
        while True:
            ls_res = subprocess.run(
                ["git", "ls-tree", "--full-tree", commit, "--", cur],
                capture_output=True,
                text=True,
                check=False,
            )
            first_line = ls_res.stdout.splitlines()[0] if (ls_res.returncode == 0 and ls_res.stdout) else ""
            if not first_line:
                if hop > 0:
                    die(f"criteria.sh: broken symlink {prefix}:{cand} -> {cur}")
                break
            meta_part, _, _ = first_line.partition("\t")
            parts = meta_part.split()
            if len(parts) < 3:
                die(f"criteria.sh: malformed git ls-tree output for {prefix}:{cur}")
            emode, etype, esha = parts[0], parts[1], parts[2]
            if etype == "blob" and emode in ("100644", "100755"):
                sz_res = subprocess.run(
                    ["git", "cat-file", "-s", esha],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                size = int(sz_res.stdout.strip()) if (sz_res.returncode == 0 and sz_res.stdout.strip().isdigit()) else 0
                if size > 0:
                    blob_res = subprocess.run(
                        ["git", "cat-file", "blob", esha],
                        capture_output=True,
                        check=False,
                    )
                    if blob_res.returncode != 0:
                        die(f"criteria.sh: could not read {prefix}:{cur}")
                    emit_merged_bytes(blob_res.stdout, f"{prefix}:{cand}", "append", defaults_text)
                    return
                break
            if etype == "blob" and emode == "120000":
                hop += 1
                if hop > 4:
                    die(f"criteria.sh: symlink loop resolving {prefix}:{cand}")
                tgt_res = subprocess.run(
                    ["git", "cat-file", "blob", esha],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if tgt_res.returncode != 0:
                    die(f"criteria.sh: could not read symlink {prefix}:{cur}")
                resolved = resolve_rel_target(cur, tgt_res.stdout)
                if not resolved:
                    die(f"criteria.sh: unsafe symlink target '{tgt_res.stdout}' in {prefix}:{cand}")
                cur = resolved
                continue
            die(f"criteria.sh: unsupported git entry mode {emode} for {prefix}:{cur}")
    sys.stdout.write(defaults_text)


def tree_entry_from_json(tree_json: str, want: str) -> tuple[str, str, int, str] | None:
    try:
        data = json.loads(tree_json)
    except ValueError:
        die("criteria.sh: invalid tree JSON from gh api")
    if not isinstance(data, dict) or not isinstance(data.get("tree"), list):
        die("criteria.sh: unexpected tree payload from gh api")
    for entry in data["tree"]:
        if isinstance(entry, dict) and entry.get("path") == want:
            sz = entry.get("size")
            return (
                str(entry.get("mode") or ""),
                str(entry.get("type") or ""),
                int(sz) if isinstance(sz, int) else 0,
                str(entry.get("sha") or ""),
            )
    return None


def lookup_github_path(host: str, owner_repo: str, root_tree_json: str, rel_path: str) -> tuple[str, str, int, str] | None:
    # Always pass `--hostname` so `gh api` never defers to an ambient GH_HOST.
    cur_tree = root_tree_json
    segments = [seg for seg in rel_path.split("/") if seg]
    for idx, seg in enumerate(segments):
        found = tree_entry_from_json(cur_tree, seg)
        if found is None:
            return None
        if idx == len(segments) - 1:
            return found
        emode, etype, _, esha = found
        if emode != "040000" or etype != "tree":
            return None
        res = subprocess.run(
            ["gh", "api", "--hostname", host, f"repos/{owner_repo}/git/trees/{esha}"],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            die(f"criteria.sh: failed fetching tree {owner_repo}@{esha}")
        cur_tree = res.stdout
    return None


def resolve_from_github_pr(pr_ref: str, pr_repo: str, defaults_text: str) -> None:
    cmd = ["gh", "pr", "view", pr_ref]
    if pr_repo:
        cmd.extend(["--repo", pr_repo])
    cmd.extend(["--json", "baseRefOid,url"])
    pr_res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if pr_res.returncode != 0:
        die(f"criteria.sh: failed to query PR '{pr_ref}' via gh")

    try:
        pr_data = json.loads(pr_res.stdout)
    except ValueError:
        die(f"criteria.sh: could not parse baseRefOid/url for PR '{pr_ref}'")
    if not isinstance(pr_data, dict):
        die(f"criteria.sh: could not parse baseRefOid/url for PR '{pr_ref}'")

    base_sha = str(pr_data.get("baseRefOid") or "")
    url = str(pr_data.get("url") or "")
    url_m = re.match(r"^https?://([^/]+)/([^/]+/[^/]+)/pull/[0-9]+", url)
    if not re.fullmatch(r"[0-9a-fA-F]{40,64}", base_sha) or not url_m:
        die(f"criteria.sh: could not parse baseRefOid/url for PR '{pr_ref}'")
    gh_host, owner_repo = url_m.group(1), url_m.group(2)

    local_chk = subprocess.run(
        ["git", "rev-parse", "--verify", f"{base_sha}^{{commit}}"],
        capture_output=True,
        check=False,
    )
    if local_chk.returncode == 0:
        resolve_from_git_commit(base_sha, f"{owner_repo}@{base_sha}", defaults_text)
        return

    tree_res = subprocess.run(
        ["gh", "api", "--hostname", gh_host, f"repos/{owner_repo}/git/trees/{base_sha}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if tree_res.returncode != 0:
        die(f"criteria.sh: failed fetching base tree {owner_repo}@{base_sha}")
    root_tree = tree_res.stdout

    for cand in CANDIDATES:
        cur = cand
        hop = 0
        while True:
            entry = lookup_github_path(gh_host, owner_repo, root_tree, cur)
            if entry is None:
                if hop > 0:
                    die(f"criteria.sh: broken symlink {owner_repo}@{base_sha}:{cand} -> {cur}")
                break
            emode, etype, esize, esha = entry
            if etype == "blob" and emode in ("100644", "100755"):
                if esize > 0:
                    blob_res = subprocess.run(
                        [
                            "gh",
                            "api",
                            "--hostname",
                            gh_host,
                            "-H",
                            "Accept: application/vnd.github.raw",
                            f"repos/{owner_repo}/git/blobs/{esha}",
                        ],
                        capture_output=True,
                        check=False,
                    )
                    if blob_res.returncode != 0:
                        die(f"criteria.sh: failed fetching blob {owner_repo}@{esha}")
                    emit_merged_bytes(blob_res.stdout, f"{owner_repo}@{base_sha}:{cand}", "append", defaults_text)
                    return
                break
            if etype == "blob" and emode == "120000":
                hop += 1
                if hop > 4:
                    die(f"criteria.sh: symlink loop resolving {owner_repo}@{base_sha}:{cand}")
                tgt_res = subprocess.run(
                    [
                        "gh",
                        "api",
                        "--hostname",
                        gh_host,
                        "-H",
                        "Accept: application/vnd.github.raw",
                        f"repos/{owner_repo}/git/blobs/{esha}",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if tgt_res.returncode != 0:
                    die(f"criteria.sh: failed fetching symlink blob {owner_repo}@{esha}")
                resolved = resolve_rel_target(cur, tgt_res.stdout)
                if not resolved:
                    die(f"criteria.sh: unsafe symlink target '{tgt_res.stdout}' in {owner_repo}@{base_sha}:{cand}")
                cur = resolved
                continue
            die(f"criteria.sh: unsupported git entry mode {emode} for {owner_repo}@{base_sha}:{cur}")
    sys.stdout.write(defaults_text)


def main(argv: list[str]) -> int:
    if not safe_is_file(DEFAULTS) or not os.access(DEFAULTS, os.R_OK):
        die(f"criteria.sh: missing bundled defaults at {DEFAULTS}")
    defaults_text = DEFAULTS.read_text(encoding="utf-8")

    base_ref = ""
    pr_ref = ""
    pr_repo = ""
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--base":
            if i + 1 >= len(argv):
                die(USAGE)
            base_ref = argv[i + 1]
            if not base_ref or base_ref.startswith("-") or SUSPICIOUS_REF_RE.search(base_ref):
                die(f"criteria.sh: invalid --base ref '{base_ref}'")
            i += 2
        elif arg == "--pr":
            if i + 1 >= len(argv):
                die(USAGE)
            pr_ref = argv[i + 1].lstrip("#") if argv[i + 1].startswith("#") else argv[i + 1]
            if not pr_ref or (
                not pr_ref.isdigit()
                and not re.match(r"^https?://[^/\s]+/.+/pull/[0-9]+", pr_ref)
            ):
                die(f"criteria.sh: invalid --pr identifier '{pr_ref}' (expected PR number or URL)")
            i += 2
        elif arg == "--repo":
            if i + 1 >= len(argv):
                die(USAGE)
            pr_repo = argv[i + 1]
            if not re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", pr_repo):
                die(f"criteria.sh: invalid --repo '{pr_repo}' (expected owner/repo)")
            i += 2
        elif arg in ("--help", "-h"):
            print(USAGE)
            return 0
        elif arg.startswith("--"):
            die(USAGE)
        else:
            break

    rest = argv[i:]
    if base_ref and pr_ref:
        die("criteria.sh: --base and --pr are mutually exclusive")
    if pr_repo and not pr_ref:
        die("criteria.sh: --repo requires --pr")
    if len(rest) > 1:
        die(USAGE)

    if len(rest) == 1:
        explicit = rest[0]
        if not explicit or explicit.startswith("-"):
            die(USAGE)
        p = Path(explicit)
        if not safe_is_file(p):
            die(f"criteria.sh: criteria file not found: {explicit}")
        emit_merged_file(p, explicit, "replace", defaults_text)
        return 0

    if pr_ref:
        resolve_from_github_pr(pr_ref, pr_repo, defaults_text)
        return 0

    if base_ref:
        chk = subprocess.run(
            ["git", "rev-parse", "--verify", f"{base_ref}^{{commit}}"],
            capture_output=True,
            check=False,
        )
        if chk.returncode != 0:
            die(f"criteria.sh: unknown --base commit '{base_ref}'")
        resolve_from_git_commit(base_ref, base_ref, defaults_text)
        return 0

    repo_root = os.getcwd()
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False)
    if top.returncode == 0 and top.stdout.strip():
        repo_root = top.stdout.strip()
    root_path = Path(repo_root)
    for cand in CANDIDATES:
        cand_path = root_path / cand
        if safe_is_file(cand_path) and cand_path.stat().st_size > 0:
            emit_merged_file(cand_path, str(cand_path), "append", defaults_text)
            return 0
    sys.stdout.write(defaults_text)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
