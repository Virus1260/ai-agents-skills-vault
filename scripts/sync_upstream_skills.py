#!/usr/bin/env python3
"""Fast, live-progress upstream skill updater and non-destructive vault syncer.

Replaces slow/hanging `npx skills update -g -y` sweeps when 1,000+ skills are
installed locally. Streams per-repository progress with package sizes, live
network speed, elapsed time, and ETA; uses sparse Git checkouts or GitHub
archive downloads with retries; handles relocated or removed upstream paths
without deleting local skills; strips `.git` and cache artifacts when copying
into the Git vault; and mirrors updates cleanly across detected coding agent
directories.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SKIP_DIR_NAMES = {".git", "__pycache__", "node_modules", ".pytest_cache"}
SKIP_FILE_PATTERNS = ("*.pyc", "*.pyo", "*.rea.backup", ".DS_Store", "Thumbs.db")
EXCLUDED_REPO_PREFIXES = (
    "evals/",
    "plugins/",
    "vendor/",
    "benchmarks/",
    "config/",
    ".openclaw/",
    ".automations/",
    ".vc/",
    ".claude/",
    ".agents/",
    ".github/",
    "test/",
    "tests/",
)

GIT_PCT_RE = re.compile(
    r"([A-Za-z ]+):\s+(\d+)%\s+\((\d+/\d+)\)(?:,\s*([0-9.]+\s*[KMGT]?i?B))?(?:\s*\|\s*([0-9.]+\s*[KMGT]?i?B/s))?"
)


def log(msg: str) -> None:
    """Print an immediately flushed status line."""
    print(msg, flush=True)


def fmt_bytes(num_bytes: int | float) -> str:
    """Format byte counts into human-readable units."""
    val = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0 or unit == "GB":
            return f"{val:.0f} {unit}" if unit == "B" else f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{val:.2f} GB"


def fmt_duration(seconds: float) -> str:
    """Format seconds as `MM:SS` or `HH:MM:SS`."""
    total = max(0, int(round(seconds)))
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


class ProgressLine:
    """Render live single-line TTY updates or rate-limited log lines."""

    def __init__(self, min_interval_tty: float = 0.3, min_interval_log: float = 2.0) -> None:
        self.is_tty = sys.stdout.isatty()
        self.min_interval = min_interval_tty if self.is_tty else min_interval_log
        self._last_emit = 0.0
        self._last_len = 0
        self._emitted_inline = False

    def update(self, text: str, force: bool = False) -> None:
        now = time.monotonic()
        if not force and (now - self._last_emit) < self.min_interval:
            return
        self._last_emit = now
        if self.is_tty:
            pad = max(0, self._last_len - len(text))
            sys.stdout.write(f"\r{text}{' ' * pad}")
            sys.stdout.flush()
            self._last_len = len(text)
            self._emitted_inline = True
        else:
            print(text, flush=True)

    def finish(self, final_text: str | None = None) -> None:
        if self.is_tty and self._emitted_inline:
            if final_text is not None:
                pad = max(0, self._last_len - len(final_text))
                sys.stdout.write(f"\r{final_text}{' ' * pad}\n")
            else:
                sys.stdout.write("\n")
            sys.stdout.flush()
        elif final_text is not None:
            print(final_text, flush=True)
        self._emitted_inline = False
        self._last_len = 0


def should_skip_file(filename: str) -> bool:
    """Return True if a file should not be copied between local and vault."""
    return any(fnmatch.fnmatch(filename, pat) for pat in SKIP_FILE_PATTERNS)


def _filter_dirs(dst_name: str, root: Path, base: Path, dirs: list[str]) -> list[str]:
    """Exclude `.git`, cache dirs, and stale nested REA backup directories."""
    return [
        d
        for d in dirs
        if d not in SKIP_DIR_NAMES
        and not (dst_name == "reverse-engineer-anything" and root == base and d == "reverse-engineer-anything")
    ]


def _handle_remove_readonly(func: Any, path: str, exc: Any) -> None:
    """Clear read-only attributes on Windows (e.g. `.git/objects/pack/*`) before deleting."""
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        pass


def rmtree_force(path: Path) -> None:
    """Remove directory tree on Windows even when read-only Git files exist."""
    if not path.exists():
        return
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_handle_remove_readonly)
    else:
        shutil.rmtree(path, onerror=_handle_remove_readonly)


def copy_tree_clean(src: Path, dst: Path, preserve_files: set[str] | None = None) -> None:
    """Replace `dst` cleanly with `src`, excluding `.git` and build/backup junk."""
    preserved: dict[str, bytes] = {}
    if preserve_files and dst.exists():
        for rel in preserve_files:
            candidate = dst / rel
            if candidate.is_file() and not (src / rel).exists():
                preserved[rel] = candidate.read_bytes()

    if dst.exists():
        rmtree_force(dst)
    dst.mkdir(parents=True, exist_ok=True)

    for root, dirs, files in os.walk(src):
        root_p = Path(root)
        dirs[:] = _filter_dirs(dst.name, root_p, src, dirs)
        target_root = dst / root_p.relative_to(src)
        target_root.mkdir(parents=True, exist_ok=True)
        for fname in files:
            if should_skip_file(fname):
                continue
            shutil.copy2(root_p / fname, target_root / fname)

    for rel, content in preserved.items():
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)


def dir_stat_summary(path: Path) -> tuple[int, float]:
    """Return `(file_count, newest_mtime)` without reading file contents."""
    count = 0
    newest = 0.0
    if not path.exists():
        return 0, 0.0
    for root, dirs, files in os.walk(path):
        root_p = Path(root)
        dirs[:] = _filter_dirs(path.name, root_p, path, dirs)
        for fname in files:
            if should_skip_file(fname):
                continue
            count += 1
            try:
                mtime = (root_p / fname).stat().st_mtime
                if mtime > newest:
                    newest = mtime
            except OSError:
                pass
    return count, newest


def dir_digest_and_mtime(path: Path) -> tuple[str, float]:
    """Return a deterministic content SHA-256 and newest mtime excluding junk."""
    hasher = hashlib.sha256()
    newest = 0.0
    if not path.exists():
        return "", 0.0
    for root, dirs, files in sorted(os.walk(path)):
        root_p = Path(root)
        dirs[:] = sorted(_filter_dirs(path.name, root_p, path, dirs))
        for fname in sorted(files):
            if should_skip_file(fname):
                continue
            fpath = root_p / fname
            hasher.update(fpath.relative_to(path).as_posix().encode("utf-8"))
            try:
                hasher.update(fpath.read_bytes())
                mtime = fpath.stat().st_mtime
                if mtime > newest:
                    newest = mtime
            except OSError:
                pass
    return hasher.hexdigest(), newest


def is_source_newer_and_different(src: Path, dst: Path) -> bool:
    """Fast check returning True only when `src` is strictly newer and differs from `dst`."""
    _, s_mtime = dir_stat_summary(src)
    _, d_mtime = dir_stat_summary(dst)
    if s_mtime <= d_mtime + 2.0:
        return False
    s_hash, _ = dir_digest_and_mtime(src)
    d_hash, _ = dir_digest_and_mtime(dst)
    return s_hash != d_hash


def run_gh_api(endpoint: str, timeout: int = 25, binary: bool = False) -> bytes | Any | None:
    """Call `gh api` if `gh` CLI is available and authenticated."""
    try:
        proc = subprocess.run(
            ["gh", "api", endpoint],
            capture_output=True,
            timeout=timeout,
            env={**os.environ, "GH_PROMPT_DISABLED": "1"},
        )
        if proc.returncode != 0:
            return None
        return proc.stdout if binary else json.loads(proc.stdout.decode("utf-8"))
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def fetch_github_json(url: str, timeout: int = 20) -> Any | None:
    """Fetch JSON from GitHub REST API using token env vars if set."""
    headers = {
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "ai-agents-skills-vault-updater",
    }
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ValueError):
        return None


def fetch_repo_tree(
    repo: str, ref: str | None = None, attempts: int = 3
) -> tuple[dict[str, Any] | None, str | None]:
    """Fetch recursive git tree for `owner/repo` with transient retries."""
    refs = [ref] if ref else ["HEAD", "main", "master"]
    use_gh = shutil.which("gh") is not None
    for attempt in range(attempts):
        for candidate in refs:
            endpoint = f"repos/{repo}/git/trees/{candidate}?recursive=1"
            if use_gh:
                data = run_gh_api(endpoint, timeout=25)
                if isinstance(data, dict) and "tree" in data:
                    return data, candidate
            data = fetch_github_json(f"https://api.github.com/{endpoint}", timeout=20)
            if isinstance(data, dict) and "tree" in data:
                return data, candidate
        if attempt < attempts - 1:
            time.sleep(2)
    return None, None


def run_git_with_progress(
    cmd: list[str],
    label: str,
    timeout: int = 90,
    env: dict[str, str] | None = None,
    expected_bytes: int = 0,
) -> tuple[int, str]:
    """Run a Git command streaming progress lines with speed, size, elapsed & ETA."""
    progress = ProgressLine()
    t0 = time.monotonic()
    last_err_lines: list[str] = []
    pkg_label = f" | pkg {fmt_bytes(expected_bytes)}" if expected_bytes > 0 else ""

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        env=env,
    )
    buf = bytearray()
    try:
        assert proc.stderr is not None
        while True:
            if (time.monotonic() - t0) > timeout:
                proc.kill()
                progress.finish()
                return 124, f"timeout after {timeout}s"
            ch = proc.stderr.read(1)
            if not ch:
                break
            if ch in (b"\r", b"\n"):
                line = buf.decode("utf-8", errors="replace").strip()
                buf.clear()
                if not line:
                    continue
                last_err_lines.append(line)
                if len(last_err_lines) > 8:
                    last_err_lines.pop(0)
                m = GIT_PCT_RE.search(line)
                if m:
                    phase, pct_s, objs, xfer, speed = m.groups()
                    pct = int(pct_s)
                    elapsed = time.monotonic() - t0
                    eta_s = (
                        f" | ETA {fmt_duration(elapsed * (100 - pct) / pct)}"
                        if 0 < pct < 100 and elapsed >= 0.5
                        else ""
                    )
                    parts = [f"    [{label}] {phase.strip()} {pct}% ({objs})"]
                    if xfer:
                        parts.append(xfer)
                    if speed:
                        parts.append(speed)
                    parts.append(f"elapsed {fmt_duration(elapsed)}{eta_s}{pkg_label}")
                    progress.update(" | ".join(parts), force=(pct == 100))
            else:
                buf.extend(ch)
        ret = proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
        progress.finish()

    return ret, " | ".join(last_err_lines[-3:])


def clone_repo_sparse(
    repo: str,
    branch: str | None,
    folders: list[str],
    dest_dir: Path,
    expected_bytes: int = 0,
) -> Path | None:
    """Clone only requested `folders` via Git partial sparse-checkout with live speed/ETA."""
    if not shutil.which("git") or not folders or any(f == "" for f in folders):
        return None
    url = f"https://github.com/{repo}.git"
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_PROGRESS_DELAY": "0"}

    cmd = ["git", "clone", "--depth", "1", "--filter=blob:none", "--sparse", "--progress"]
    if branch and branch != "HEAD":
        cmd.extend(["--branch", branch])
    cmd.extend([url, str(dest_dir)])

    code, _ = run_git_with_progress(cmd, f"{repo} metadata", timeout=90, env=env)
    if code != 0:
        return None

    sparse_cmd = ["git", "-C", str(dest_dir), "sparse-checkout", "set", "--no-cone", *folders]
    t0 = time.monotonic()
    size_tag = f" ({fmt_bytes(expected_bytes)})" if expected_bytes > 0 else ""
    log(f"    [{repo}] Checking out {len(folders)} folder(s){size_tag}...")
    try:
        proc2 = subprocess.run(sparse_cmd, capture_output=True, text=True, timeout=75, env=env)
        if proc2.returncode != 0:
            return None
        dt = max(0.05, time.monotonic() - t0)
        if expected_bytes > 0:
            rate = expected_bytes / dt
            log(f"    [{repo}] Fetched {fmt_bytes(expected_bytes)} in {fmt_duration(dt)} ({fmt_bytes(rate)}/s)")
        return dest_dir
    except (OSError, subprocess.SubprocessError):
        return None


def download_repo_zip(
    repo: str, ref: str | None = None, attempts: int = 2, expected_bytes: int = 0
) -> bytes | None:
    """Download a GitHub repository zipball streaming live speed, size, elapsed & ETA."""
    branch = ref if ref and ref != "HEAD" else None
    urls = (
        [f"https://codeload.github.com/{repo}/zip/{branch}"]
        if branch
        else [
            f"https://codeload.github.com/{repo}/zip/refs/heads/main",
            f"https://codeload.github.com/{repo}/zip/refs/heads/master",
            f"https://api.github.com/repos/{repo}/zipball",
        ]
    )
    headers = {"User-Agent": "ai-agents-skills-vault-updater"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"

    for _ in range(attempts):
        for url in urls:
            req = urllib.request.Request(url, headers=headers)
            progress = ProgressLine()
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    cl_header = resp.headers.get("Content-Length")
                    total_bytes = int(cl_header) if cl_header and cl_header.isdigit() else 0
                    chunks: list[bytes] = []
                    downloaded = 0
                    t0 = time.monotonic()
                    win_t = t0
                    win_bytes = 0
                    rate = 0.0

                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        chunks.append(chunk)
                        n = len(chunk)
                        downloaded += n
                        win_bytes += n
                        now = time.monotonic()
                        win_dt = now - win_t
                        if win_dt >= 0.4:
                            rate = win_bytes / win_dt
                            win_t = now
                            win_bytes = 0
                        elapsed = now - t0
                        eff_rate = rate if rate > 0 else (downloaded / max(0.05, elapsed))

                        if total_bytes > 0:
                            pct = min(100, int(downloaded * 100 / total_bytes))
                            rem = max(0, total_bytes - downloaded)
                            eta = rem / max(1.0, eff_rate)
                            msg = (
                                f"    [{repo}] Downloading: {fmt_bytes(downloaded)} / {fmt_bytes(total_bytes)} "
                                f"({pct}%) | {fmt_bytes(eff_rate)}/s | elapsed {fmt_duration(elapsed)} | ETA {fmt_duration(eta)}"
                            )
                        else:
                            hint = f" (pkg ~{fmt_bytes(expected_bytes)})" if expected_bytes > 0 else ""
                            msg = (
                                f"    [{repo}] Downloading: {fmt_bytes(downloaded)}{hint} | "
                                f"{fmt_bytes(eff_rate)}/s | elapsed {fmt_duration(elapsed)}"
                            )
                        progress.update(msg)

                    elapsed = max(0.05, time.monotonic() - t0)
                    avg_rate = downloaded / elapsed
                    progress.finish(
                        f"    [{repo}] Downloaded {fmt_bytes(downloaded)} in {fmt_duration(elapsed)} ({fmt_bytes(avg_rate)}/s)"
                    )
                    return b"".join(chunks)
            except (urllib.error.URLError, TimeoutError, ValueError):
                progress.finish()
                continue
        if shutil.which("gh"):
            endpoint = f"repos/{repo}/zipball/{branch}" if branch else f"repos/{repo}/zipball"
            raw = run_gh_api(endpoint, timeout=60, binary=True)
            if isinstance(raw, bytes) and raw:
                log(f"    [{repo}] Downloaded {fmt_bytes(len(raw))} via gh api")
                return raw
        time.sleep(2)
    return None


def fetch_repo_content(
    repo: str, branch: str | None, folders: list[str], tmp_dir: Path, expected_bytes: int = 0
) -> Path | None:
    """Fetch either sparse folders via Git or full zipball into `tmp_dir`."""
    sparse_dir = tmp_dir / "sparse"
    cloned = clone_repo_sparse(repo, branch, folders, sparse_dir, expected_bytes=expected_bytes)
    if cloned is not None:
        return cloned

    zip_bytes = download_repo_zip(
        repo, branch if branch != "HEAD" else None, expected_bytes=expected_bytes
    )
    if not zip_bytes:
        return None
    zip_dir = tmp_dir / "zip"
    zip_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        zf.extractall(zip_dir)
    roots = [p for p in zip_dir.iterdir() if p.is_dir()]
    return roots[0] if len(roots) == 1 else zip_dir


def resolve_skill_folder(skill_path: str) -> str:
    """Return folder path inside repo from a `SKILL.md` relative path."""
    norm = skill_path.replace("\\", "/")
    if norm.lower().endswith("/skill.md"):
        return norm[:-9].rstrip("/")
    if norm.lower() == "skill.md":
        return ""
    return norm.rstrip("/")


def compute_folders_bytes(tree_items: list[dict[str, Any]], folders: list[str]) -> int:
    """Estimate exact payload size in bytes from Git tree blob sizes."""
    if any(f == "" for f in folders):
        return sum(int(item.get("size", 0)) for item in tree_items if item.get("type") == "blob")
    prefixes = tuple(f"{f.rstrip('/')}/" for f in folders)
    return sum(
        int(item.get("size", 0))
        for item in tree_items
        if item.get("type") == "blob" and item.get("path", "").startswith(prefixes)
    )


def find_relocated_skill_path(
    name: str,
    old_skill_path: str,
    skill_md_paths: list[str],
) -> str | None:
    """Locate a moved skill inside a repository by folder basename."""
    old_folder = os.path.basename(resolve_skill_folder(old_skill_path))
    targets = {old_folder, name}
    candidates = [p for p in skill_md_paths if os.path.basename(os.path.dirname(p)) in targets]
    if not candidates:
        return None
    preferred = [p for p in candidates if not p.startswith(EXCLUDED_REPO_PREFIXES)]
    pool = preferred or candidates
    pool.sort(key=lambda p: (0 if p.startswith(("skills/", "src/skills/")) else 1, len(p)))
    return pool[0]


def discover_collection_skills(
    repo: str,
    tracked_count: int,
    skill_md_paths: list[str],
    existing_names: set[str],
    tracked_paths: set[str],
    all_lock_skills: dict[str, Any],
) -> list[tuple[str, str]]:
    """Return `(skill_name, skill_md_path)` for new skills in collection repos."""
    candidates = [p for p in skill_md_paths if "/" in p and not p.startswith(EXCLUDED_REPO_PREFIXES)]
    if tracked_count <= 2 and len(candidates) > 15:
        return []

    discovered: list[tuple[str, str]] = []
    seen: set[str] = set()
    for p in sorted(candidates):
        if p in tracked_paths or resolve_skill_folder(p) in tracked_paths:
            continue
        sname = os.path.basename(os.path.dirname(p))
        if not sname or sname in seen or sname in existing_names:
            continue
        owner_entry = all_lock_skills.get(sname)
        if owner_entry and owner_entry.get("source") != repo:
            continue
        seen.add(sname)
        discovered.append((sname, p))
    return discovered


def get_agent_mirror_dirs(target_home: Path) -> list[Path]:
    """Return existing global coding-agent skill directories for mirroring."""
    candidates = [
        target_home / ".gemini" / "config" / "skills",
        target_home / ".claude" / "skills",
        target_home / ".cursor" / "skills",
        target_home / ".codex" / "skills",
    ]
    return [d for d in candidates if d.exists()]


def sync_github_lock_repos(
    lock_path: Path,
    vault_skills: Path,
    agents_skills: Path,
    target_home: Path,
    discover_new: bool = True,
) -> dict[str, int]:
    """Check and update all GitHub sources recorded in `.skill-lock.json`."""
    stats = {"updated": 0, "added": 0, "uptodate": 0, "kept_legacy": 0, "errors": 0}
    if not lock_path.exists():
        log(f"  [WARN] Lockfile not found: {lock_path}")
        return stats

    lock_data = json.loads(lock_path.read_text(encoding="utf-8"))
    lock_skills: dict[str, Any] = lock_data.get("skills", {})
    if not lock_skills:
        log("  [INFO] No locked skills found.")
        return stats

    groups: dict[tuple[str, str | None], list[tuple[str, dict[str, Any]]]] = {}
    for name, entry in lock_skills.items():
        if entry.get("sourceType") != "github" or not entry.get("source"):
            continue
        key = (entry["source"], entry.get("ref"))
        groups.setdefault(key, []).append((name, entry))

    agent_mirrors = get_agent_mirror_dirs(target_home)
    total = len(groups)
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    lock_changed = False
    t_start = time.monotonic()

    for idx, ((repo, ref), items) in enumerate(sorted(groups.items()), start=1):
        elapsed = time.monotonic() - t_start
        eta_str = ""
        if idx > 1:
            avg_per_repo = elapsed / (idx - 1)
            eta_str = f" | ETA ~{fmt_duration(avg_per_repo * (total - idx + 1))}"
        log(f"  [{idx}/{total}] Checking {repo} ({len(items)} tracked) | elapsed {fmt_duration(elapsed)}{eta_str}")

        tree_data, branch = fetch_repo_tree(repo, ref)
        if not tree_data:
            log(f"    [ERR] Failed to fetch repository tree for {repo}")
            stats["errors"] += 1
            continue

        tree_items = tree_data.get("tree", [])
        tree_map = {item["path"]: item["sha"] for item in tree_items}
        skill_md_paths = [
            item["path"]
            for item in tree_items
            if item["path"].endswith("/SKILL.md") or item["path"] == "SKILL.md"
        ]

        to_sync: list[tuple[str, str, str, bool]] = []
        tracked_names = {n for n, _ in items}
        tracked_paths: set[str] = set()
        repo_uptodate = 0
        repo_kept = 0

        if repo == "datadog-labs/agent-skills" and len(items) == 1 and items[0][0] == "agent-skills":
            root_sha = tree_data.get("sha", "")
            entry = items[0][1]
            if root_sha and root_sha != entry.get("skillFolderHash"):
                to_sync.append(("agent-skills", "SKILL.md", root_sha, False))
            else:
                repo_uptodate += 1
        else:
            for name, entry in items:
                sp = entry.get("skillPath", "")
                if sp in tree_map:
                    resolved_sp = sp
                else:
                    relocated = find_relocated_skill_path(name, sp, skill_md_paths)
                    if not relocated:
                        repo_kept += 1
                        continue
                    resolved_sp = relocated

                folder = resolve_skill_folder(resolved_sp)
                tracked_paths.add(resolved_sp)
                if folder:
                    tracked_paths.add(folder)
                remote_sha = tree_map.get(folder) if folder else tree_data.get("sha", "")
                if not remote_sha:
                    repo_kept += 1
                    continue

                missing_on_disk = not (agents_skills / name).exists() or not (vault_skills / name).exists()
                if remote_sha != entry.get("skillFolderHash") or resolved_sp != sp or missing_on_disk:
                    to_sync.append((name, resolved_sp, remote_sha, False))
                else:
                    repo_uptodate += 1

            if discover_new:
                for new_name, new_sp in discover_collection_skills(
                    repo, len(items), skill_md_paths, tracked_names, tracked_paths, lock_skills
                ):
                    folder = resolve_skill_folder(new_sp)
                    remote_sha = tree_map.get(folder, "")
                    if remote_sha:
                        to_sync.append((new_name, new_sp, remote_sha, True))

        stats["uptodate"] += repo_uptodate
        stats["kept_legacy"] += repo_kept

        if not to_sync:
            extra = f", {repo_kept} preserved local" if repo_kept else ""
            log(f"    -> Up to date ({repo_uptodate} current{extra})")
            continue

        upd_count = sum(1 for x in to_sync if not x[3])
        new_count = sum(1 for x in to_sync if x[3])
        folders = sorted({resolve_skill_folder(sp) for _, sp, _, _ in to_sync})
        pkg_bytes = compute_folders_bytes(tree_items, folders)
        size_hint = f", pkg ~{fmt_bytes(pkg_bytes)}" if pkg_bytes > 0 else ""
        log(f"    -> Fetching {repo} ({upd_count} update(s), {new_count} new{size_hint})...")

        tmp_path = Path(tempfile.mkdtemp(prefix="skills-sync-"))
        try:
            repo_root = fetch_repo_content(repo, branch, folders, tmp_path, expected_bytes=pkg_bytes)
            if not repo_root:
                log(f"    [ERR] Failed to download content for {repo}")
                stats["errors"] += 1
                continue

            for name, sp, remote_sha, is_new in to_sync:
                folder = resolve_skill_folder(sp)
                src_dir = repo_root / folder if folder else repo_root
                if not src_dir.exists():
                    log(f"    [WARN] Source folder missing in checkout for {name}: {folder}")
                    continue

                preserve = {"SKILL.md"} if (repo == "datadog-labs/agent-skills" and name == "agent-skills") else None
                copy_tree_clean(src_dir, agents_skills / name, preserve_files=preserve)
                copy_tree_clean(src_dir, vault_skills / name, preserve_files=preserve)
                for mdir in agent_mirrors:
                    target_m = mdir / name
                    if target_m.exists() or (is_new and mdir.name == "skills" and ".gemini" in str(mdir)):
                        copy_tree_clean(src_dir, target_m, preserve_files=preserve)

                prev_entry = lock_skills.get(name, {})
                lock_skills[name] = {
                    "source": repo,
                    "sourceType": "github",
                    "sourceUrl": prev_entry.get("sourceUrl", f"https://github.com/{repo}.git"),
                    **({"ref": ref} if ref else {}),
                    "skillPath": sp,
                    "skillFolderHash": remote_sha,
                    "installedAt": prev_entry.get("installedAt", now_iso),
                    "updatedAt": now_iso,
                }
                lock_changed = True
                if is_new:
                    stats["added"] += 1
                    log(f"    + Installed new skill: {name}")
                else:
                    stats["updated"] += 1
                    log(f"    * Updated skill: {name}")
        except Exception as exc:
            log(f"    [ERR] Unexpected error updating {repo}: {exc}")
            stats["errors"] += 1
        finally:
            rmtree_force(tmp_path)

        if repo_kept:
            log(f"    [kept] Preserved {repo_kept} legacy skill(s) removed upstream")

    if lock_changed:
        lock_data["skills"] = dict(sorted(lock_skills.items()))
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.write_text(json.dumps(lock_data, indent=2) + "\n", encoding="utf-8")

    return stats


def sync_rea_skills(vault_skills: Path, target_home: Path) -> int:
    """Fetch latest REA skills (`reverse-engineer-anything`, `rea-tool-design`) from `morluto/rea`."""
    folders = [".agents/skills/reverse-engineer-anything", ".agents/skills/rea-tool-design"]
    updated = 0
    log("  [REA] Checking morluto/rea skills...")
    tree_data, _ = fetch_repo_tree("morluto/rea", "main")
    pkg_bytes = compute_folders_bytes(tree_data.get("tree", []), folders) if tree_data else 0
    tmp_path = Path(tempfile.mkdtemp(prefix="rea-sync-"))
    try:
        repo_root = fetch_repo_content("morluto/rea", "main", folders, tmp_path, expected_bytes=pkg_bytes)
        if not repo_root:
            log("    [WARN] Could not fetch morluto/rea skills.")
            return 0
        mirrors = [
            target_home / ".agents" / "skills",
            target_home / ".gemini" / "config" / "skills",
            target_home / ".claude" / "skills",
        ]
        for folder in folders:
            name = os.path.basename(folder)
            src = repo_root / folder
            if not src.exists():
                continue
            v_dest = vault_skills / name
            src_hash, _ = dir_digest_and_mtime(src)
            dst_hash, _ = dir_digest_and_mtime(v_dest)
            if src_hash != dst_hash:
                copy_tree_clean(src, v_dest)
                updated += 1
                log(f"    * Updated REA skill in vault: {name}")
            else:
                log(f"    -> {name} up to date")
            for mroot in mirrors:
                if (mroot / name).exists():
                    m_hash, _ = dir_digest_and_mtime(mroot / name)
                    if src_hash != m_hash:
                        copy_tree_clean(src, mroot / name)
    except Exception as exc:
        log(f"    [WARN] REA sync failed: {exc}")
    finally:
        rmtree_force(tmp_path)
    return updated


def sync_git_cloned_skills(vault_skills: Path, search_roots: list[Path]) -> dict[str, int]:
    """Pull updates for git-cloned skill directories with retries and live progress."""
    stats = {"updated": 0, "uptodate": 0, "errors": 0}
    seen_names: set[str] = set()
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_PROGRESS_DELAY": "0"}
    for root in search_roots:
        if not root.exists():
            continue
        for entry in sorted(root.iterdir()):
            if not entry.is_dir() or entry.name in seen_names or not (entry / ".git").exists():
                continue
            seen_names.add(entry.name)
            log(f"  [git] Pulling {entry.name}...")
            ok = False
            last_err = ""
            for attempt in range(3):
                code, err_msg = run_git_with_progress(
                    ["git", "-C", str(entry), "pull", "--ff-only", "--progress"],
                    entry.name,
                    timeout=45,
                    env=env,
                )
                if code == 0:
                    ok = True
                    break
                last_err = err_msg
                if attempt < 2:
                    time.sleep(2)
            if not ok:
                log(f"    [WARN] git pull failed for {entry.name}: {last_err}")
                stats["errors"] += 1
                continue

            v_dest = vault_skills / entry.name
            src_digest, _ = dir_digest_and_mtime(entry)
            dst_digest, _ = dir_digest_and_mtime(v_dest)
            if src_digest != dst_digest:
                copy_tree_clean(entry, v_dest)
                stats["updated"] += 1
                log(f"    * Synced {entry.name} into vault")
            else:
                stats["uptodate"] += 1
                log("    -> Up to date")
    return stats


def sync_local_and_vault(vault_skills: Path, target_home: Path) -> dict[str, int]:
    """Symmetrically sync local agent skill directories and the Git vault with live ETA."""
    stats = {"added_to_vault": 0, "updated_in_vault": 0, "mirrored_to_gemini": 0}
    gemini_skills = target_home / ".gemini" / "config" / "skills"
    agents_skills = target_home / ".agents" / "skills"
    claude_skills = target_home / ".claude" / "skills"
    cursor_skills = target_home / ".cursor" / "skills"
    cursor_sys = target_home / ".cursor" / "skills-cursor"
    codex_skills = target_home / ".codex" / "skills"

    local_sources = [
        ("agents", agents_skills),
        ("gemini", gemini_skills),
        ("claude", claude_skills),
        ("cursor", cursor_skills),
        ("cursor-sys", cursor_sys),
        ("codex", codex_skills),
    ]

    for label, src_root in local_sources:
        if not src_root.exists():
            continue
        for item in sorted(src_root.iterdir()):
            if not item.is_dir():
                continue
            name = item.name
            v_dest = vault_skills / name
            if label == "codex" and name == "graphify" and v_dest.exists():
                continue

            if not v_dest.exists():
                copy_tree_clean(item, v_dest)
                stats["added_to_vault"] += 1
                log(f"  + Added new skill from {label} to vault: {name}")
                continue

            if label == "codex" and name == ".system":
                if is_source_newer_and_different(item, v_dest):
                    for sub in item.iterdir():
                        if sub.is_dir():
                            copy_tree_clean(sub, v_dest / sub.name)
                        elif sub.is_file() and not should_skip_file(sub.name):
                            shutil.copy2(sub, v_dest / sub.name)
                    stats["updated_in_vault"] += 1
                    log("  * Merged updated Codex .system skills into vault")
                continue

            if label in {"agents", "gemini", "claude", "cursor-sys"}:
                if is_source_newer_and_different(item, v_dest):
                    copy_tree_clean(item, v_dest)
                    stats["updated_in_vault"] += 1
                    log(f"  * Updated vault skill from newer {label} copy: {name}")

    if gemini_skills.parent.exists():
        gemini_skills.mkdir(parents=True, exist_ok=True)
        vault_items = [p for p in sorted(vault_skills.iterdir()) if p.is_dir()]
        total_v = len(vault_items)
        t0 = time.monotonic()
        progress = ProgressLine(min_interval_tty=0.25, min_interval_log=1.5)
        for idx, v_item in enumerate(vault_items, start=1):
            g_dest = gemini_skills / v_item.name
            if not g_dest.exists():
                copy_tree_clean(v_item, g_dest)
                stats["mirrored_to_gemini"] += 1
            elif not (g_dest / ".git").exists() and is_source_newer_and_different(v_item, g_dest):
                copy_tree_clean(v_item, g_dest)
                stats["mirrored_to_gemini"] += 1
            if idx % 100 == 0 or idx == total_v:
                elapsed = time.monotonic() - t0
                pct = int(idx * 100 / max(1, total_v))
                eta = (elapsed / idx) * (total_v - idx) if idx > 0 else 0.0
                progress.update(
                    f"  [Mirror -> Antigravity] {idx}/{total_v} ({pct}%) | synced {stats['mirrored_to_gemini']} | "
                    f"elapsed {fmt_duration(elapsed)} | ETA {fmt_duration(eta)}",
                    force=(idx == total_v),
                )
        progress.finish()

    return stats


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync upstream and local skills into the vault.")
    parser.add_argument("--vault-root", default=str(Path(__file__).resolve().parent.parent))
    parser.add_argument("--target-home", default=str(Path.home()))
    parser.add_argument("--no-discover", action="store_true", help="Skip adding new skills from tracked collections.")
    parser.add_argument("--skip-upstream", action="store_true", help="Only run git-skill pull and local/vault sync.")
    args = parser.parse_args()

    overall_t0 = time.monotonic()
    vault_root = Path(args.vault_root).resolve()
    target_home = Path(args.target_home).resolve()
    vault_skills = vault_root / "skills"
    agents_skills = target_home / ".agents" / "skills"
    gemini_skills = target_home / ".gemini" / "config" / "skills"
    lock_path = target_home / ".agents" / ".skill-lock.json"

    vault_skills.mkdir(parents=True, exist_ok=True)

    if not args.skip_upstream:
        log("[Upstream GitHub Sync] Checking lockfile sources...")
        up_stats = sync_github_lock_repos(
            lock_path=lock_path,
            vault_skills=vault_skills,
            agents_skills=agents_skills,
            target_home=target_home,
            discover_new=not args.no_discover,
        )
        log(
            f"[Upstream Summary] updated={up_stats['updated']}, new={up_stats['added']}, "
            f"current={up_stats['uptodate']}, legacy_kept={up_stats['kept_legacy']}, errors={up_stats['errors']}"
        )
        sync_rea_skills(vault_skills, target_home)

    log("\n[Git-Cloned Skills Sync] Checking local git skill repos...")
    git_stats = sync_git_cloned_skills(vault_skills, [gemini_skills, agents_skills])
    log(
        f"[Git Skills Summary] updated={git_stats['updated']}, "
        f"current={git_stats['uptodate']}, errors={git_stats['errors']}"
    )

    log("\n[Local <-> Vault Sync] Reconciling local agent directories with vault...")
    loc_stats = sync_local_and_vault(vault_skills, target_home)
    log(
        f"[Local Sync Summary] added_to_vault={loc_stats['added_to_vault']}, "
        f"updated_in_vault={loc_stats['updated_in_vault']}, "
        f"mirrored_to_antigravity={loc_stats['mirrored_to_gemini']} | total elapsed {fmt_duration(time.monotonic() - overall_t0)}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
