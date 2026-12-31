#!/usr/bin/env python3
"""ws — Terminal UI & CLI manager for ~/workspace feature workspaces."""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import curses
import datetime
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

STATES = ("active", "review", "paused", "merged", "archived", "archive", "untracked")
EDITABLE_STATES = ("active", "review", "paused", "merged", "archived", "archive")
PHASES = ("spec", "plan", "build", "verify", "review", "merged")
FACTORY_STAGES = (
    ("spec", "Draft/refine SPEC.md (Jira, measurable criteria, out-of-scope)"),
    ("plan", "Inspect repos & write/update PLAN.md (steps, risks, verification)"),
    ("build", "Execute next unchecked task in PLAN.md & log any detours"),
    ("verify", "Run tests/perf into logs/ & record measurements in PLAN.md"),
    ("review", "Review all repo diffs against SPEC.md before/during PR"),
)
FACTORY_PROMPTS = {
    "spec": (
        "Read workspace.json and SPEC.md (if present). Inspect any Jira keys and repos in this workspace, "
        "then draft or refine SPEC.md with a clear problem statement, measurable acceptance criteria, and out-of-scope items. "
        "Present the proposed spec and reasoning before making code changes."
    ),
    "plan": (
        "Read SPEC.md, PLAN.md, and inspect all repos in this workspace. "
        "Write or update PLAN.md with a concrete, ordered repo-by-repo task checklist (- [ ]), risks, and verification commands. "
        "Present the plan first before starting implementation."
    ),
    "build": (
        "Read SPEC.md and PLAN.md in this workspace. "
        "Focus on the next unchecked task (- [ ]) in PLAN.md. Present your approach briefly, implement it, "
        "check off completed tasks in PLAN.md, and log any unexpected side-investigations under ## Detours."
    ),
    "verify": (
        "Read SPEC.md and PLAN.md. Run the relevant unit/integration/perf verification commands, "
        "store all run logs under logs/, and record actual measurements and pass/fail evidence in PLAN.md under ## Verification."
    ),
    "review": (
        "Read SPEC.md, PLAN.md, and inspect git diffs across all repos in this workspace. "
        "Verify every acceptance criterion in SPEC.md is met with evidence, flag any bugs or gaps, and summarize PR readiness."
    ),
}
OWNERS = ("human", "ai", "unknown")
EDITABLE_OWNERS = ("human", "ai")

STATE_BADGE = {
    "active": "active",
    "review": "review",
    "paused": "paused",
    "merged": "merged",
    "archived": "archived",
    "archive": "archive",
    "untracked": "untracked",
}
STATE_COL_W = 9
STATE_ORDER = {
    "active": 0,
    "review": 1,
    "paused": 2,
    "untracked": 3,
    "merged": 4,
    "archive": 5,
    "archived": 6,
}
OWNER_BADGE = {
    "human": "me",
    "ai": "ai",
    "unknown": "--",
}


def workspace_root() -> Path:
    return Path(os.environ.get("WS_ROOT", Path.home() / "workspace")).expanduser().resolve()


def utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_feature_name(name: str, root: Path | None = None) -> Path:
    if not name or name in (".", ".."):
        raise ValueError("Feature name must be non-empty and not '.' or '..'")
    if "/" in name or "\\" in name or "\x00" in name:
        raise ValueError("Feature name must be a single path component")
    if name.startswith(".") or name.startswith("_"):
        raise ValueError("Feature name cannot start with '.' or '_'")
    base = (root or workspace_root()).resolve()
    target = (base / name).resolve()
    if target.parent != base:
        raise ValueError("Feature path escapes workspace root")
    return target


def normalize_repo_name(url_or_name: str) -> str:
    raw = url_or_name.rstrip("/")
    raw = re.split(r"[/:]", raw)[-1]
    if raw.endswith(".git"):
        raw = raw[:-4]
    for prefix in os.environ.get("WS_REPO_PREFIXES", "").split(","):
        prefix = prefix.strip()
        if prefix:
            raw = re.sub(rf"^{re.escape(prefix)}[-_]", "", raw, flags=re.IGNORECASE)
    # Split CamelCase boundaries (e.g. TaskService -> Task-Service)
    raw = re.sub(r"([a-z0-9])([A-Z])", r"\1-\2", raw)
    raw = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1-\2", raw)
    raw = re.sub(r"[_\s]+", "-", raw)
    raw = re.sub(r"-+", "-", raw).strip("-").lower()
    return raw or "repo"


@dataclass
class RepoInfo:
    name: str
    path: Path
    branch: str = ""
    dirty: int = 0
    stashes: int = 0
    ahead: str = ""
    remote_slug: str = ""
    remote_host: str = ""
    extra_branches: list[str] = field(default_factory=list)
    has_graphify: bool = False


@dataclass
class PlanProgress:
    exists: bool = False
    done: int = 0
    total: int = 0
    detours: int = 0
    next_task: str = ""


@dataclass
class WorkspaceItem:
    name: str
    path: Path
    kind: str  # "feature", "repo", "dir"
    description: str = ""
    created_by: str = "unknown"
    state: str = "untracked"
    phase: str = ""
    parent: str = ""
    fork_workspaces: list[str] = field(default_factory=list)
    prs: list[str] = field(default_factory=list)
    pr_states: dict[str, str] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""
    mtime: float = 0.0
    has_manifest: bool = False
    has_spec: bool = False
    plan: PlanProgress = field(default_factory=PlanProgress)
    repos: list[RepoInfo] = field(default_factory=list)
    log_count: int = 0
    latest_log_mtime: float = 0.0
    item_count: int = 0

    @property
    def is_dirty(self) -> bool:
        return any(r.dirty > 0 for r in self.repos)

    @property
    def has_graphify(self) -> bool:
        return any(r.has_graphify for r in self.repos)

    @property
    def total_dirty(self) -> int:
        return sum(r.dirty for r in self.repos)

    @property
    def display_date(self) -> str:
        if self.updated_at:
            return self.updated_at[:10]
        if self.mtime:
            return datetime.datetime.fromtimestamp(self.mtime).strftime("%Y-%m-%d")
        return ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "path": str(self.path),
            "kind": self.kind,
            "description": self.description,
            "created_by": self.created_by,
            "state": self.state,
            "prs": self.prs,
            "updated_at": self.display_date,
            "dirty": self.total_dirty,
            "repos": [
                {"name": r.name, "branch": r.branch, "dirty": r.dirty, "stashes": r.stashes}
                for r in self.repos
            ],
            "log_count": self.log_count,
        }


def _run_git(repo_path: Path, args: list[str], timeout: float = 3.0) -> str:
    try:
        res = subprocess.run(
            ["git", "-C", str(repo_path), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if res.returncode == 0:
            return res.stdout.strip()
    except (subprocess.SubprocessError, OSError):
        pass
    return ""


def inspect_git_repo(repo_path: Path) -> RepoInfo:
    branch = _run_git(repo_path, ["rev-parse", "--abbrev-ref", "HEAD"]) or "?"
    status_out = _run_git(repo_path, ["status", "--porcelain"])
    dirty = len([line for line in status_out.splitlines() if line.strip()]) if status_out else 0
    stash_out = _run_git(repo_path, ["stash", "list"])
    stashes = len(stash_out.splitlines()) if stash_out else 0
    ahead = _run_git(repo_path, ["rev-list", "--count", "@{u}..HEAD"])
    url = _run_git(repo_path, ["remote", "get-url", "origin"])
    heads_out = _run_git(repo_path, ["for-each-ref", "--format=%(refname:short)", "refs/heads"])
    extra_branches = [
        b for b in (heads_out.splitlines() if heads_out else [])
        if b and b != branch and b not in ("main", "master", "develop") and not b.startswith("release/")
    ]
    slug = ""
    host = ""
    if url:
        m = re.match(r"^(?:https?://|ssh://[^@]+@|[^@]+@)([^/:]+)[:/]([^/]+/[^/.]+?)(?:\.git)?$", url)
        if m:
            host = m.group(1)
            slug = m.group(2)
    return RepoInfo(
        name=repo_path.name,
        path=repo_path,
        branch=branch,
        dirty=dirty,
        stashes=stashes,
        ahead=ahead,
        remote_slug=slug,
        remote_host=host,
        extra_branches=extra_branches,
        has_graphify=(repo_path / "graphify-out" / "graph.json").is_file(),
    )


def resolve_pr_link(pr: str, repos: list[RepoInfo]) -> tuple[str, str]:
    """Return (short_display_label, full_url) for a PR reference."""
    raw = pr.strip()
    if raw.startswith(("http://", "https://")):
        m = re.search(r"/([^/]+)/pull/(\d+)", raw)
        label = f"{m.group(1)}#{m.group(2)}" if m else raw
        return label, raw

    default_host = next((r.remote_host for r in repos if r.remote_host), "github.com")
    m_slug = re.match(r"^([^/\s]+/[^#\s]+)#(\d+)$", raw)
    if m_slug:
        slug, num = m_slug.group(1), m_slug.group(2)
        host = next((r.remote_host for r in repos if r.remote_slug.lower() == slug.lower() and r.remote_host), default_host)
        short_repo = slug.split("/")[-1]
        return f"{short_repo}#{num}", f"https://{host}/{slug}/pull/{num}"

    m_num = re.match(r"^#?(\d+)$", raw)
    if m_num:
        num = m_num.group(1)
        repo_with_slug = next((r for r in repos if r.remote_slug), None)
        if repo_with_slug:
            host = repo_with_slug.remote_host or default_host
            return f"#{num}", f"https://{host}/{repo_with_slug.remote_slug}/pull/{num}"
        return f"#{num}", ""

    return raw, ""


def emit_osc8_links(
    links: list[tuple[int, int, str, str]],
    prev_spans: list[tuple[int, int, int]] | None = None,
) -> list[tuple[int, int, int]]:
    """Overlay clickable OSC 8 hyperlinks directly onto /dev/tty after curses refresh."""
    if not links and not prev_spans:
        return []
    parts = ["\x1b7"]
    for y, x, length in prev_spans or []:
        parts.append(f"\x1b[{y + 1};{x + 1}H\x1b[0m{' ' * length}")
    new_spans: list[tuple[int, int, int]] = []
    for y, x, label, url in links:
        parts.append(f"\x1b[{y + 1};{x + 1}H\x1b[36;4m\x1b]8;;{url}\x1b\\{label}\x1b]8;;\x1b\\\x1b[0m")
        new_spans.append((y, x, len(label)))
    parts.append("\x1b8")
    try:
        with open("/dev/tty", "w", encoding="utf-8") as tty:
            tty.write("".join(parts))
            tty.flush()
    except OSError:
        pass
    return new_spans


def copy_to_clipboard_osc52(text: str) -> bool:
    """Copy text to local clipboard over SSH via OSC 52."""
    if not text:
        return False
    encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
    seq = f"\x1b]52;c;{encoded}\x07"
    try:
        with open("/dev/tty", "w", encoding="utf-8") as tty:
            tty.write(seq)
            tty.flush()
        return True
    except OSError:
        return False


def open_url(url: str) -> tuple[bool, str]:
    """Open URL in local browser if available; otherwise copy via OSC 52 over SSH."""
    if not url:
        return False, "No URL"
    in_ssh = bool(os.environ.get("SSH_TTY") or os.environ.get("SSH_CONNECTION"))
    has_browser = any(
        shutil.which(b) for b in ("google-chrome", "chromium", "chromium-browser", "firefox", "brave-browser")
    )
    opener = shutil.which("open") or (shutil.which("xdg-open") if (has_browser and not in_ssh) else None)
    if opener:
        try:
            subprocess.Popen(
                [opener, url],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return True, f"Opened {url}"
        except OSError:
            pass
    if copy_to_clipboard_osc52(url):
        return True, f"Copied URL to clipboard: {url}"
    return False, f"URL: {url}"


def load_manifest(ws_path: Path) -> dict[str, Any] | None:
    mf = ws_path / "workspace.json"
    if not mf.is_file():
        return None
    try:
        data = json.loads(mf.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return None


def parse_plan_progress(ws_path: Path) -> PlanProgress:
    """Parse task checkboxes and open detours from PLAN.md."""
    plan_file = ws_path / "PLAN.md"
    if not plan_file.is_file():
        return PlanProgress()
    try:
        lines = plan_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return PlanProgress()

    done = 0
    total = 0
    detours = 0
    next_task = ""
    in_detours = False

    for raw in lines:
        stripped = raw.strip()
        if stripped.startswith("## "):
            in_detours = stripped.lower().startswith("## detour")
            continue
        m_box = re.match(r"^[-*]\s+\[([ xX])\]\s+(.+)$", stripped)
        if m_box:
            is_done = m_box.group(1).lower() == "x"
            text = m_box.group(2).strip()
            if in_detours:
                if not is_done:
                    detours += 1
            else:
                total += 1
                if is_done:
                    done += 1
                elif not next_task:
                    next_task = text
    return PlanProgress(exists=True, done=done, total=total, detours=detours, next_task=next_task)


def render_progress_bar(done: int, total: int, width: int = 8) -> str:
    if total <= 0:
        return "[" + "░" * width + "]"
    filled = round((done / total) * width)
    filled = max(0, min(width, filled))
    return "[" + "█" * filled + "░" * (width - filled) + "]"


def scaffold_factory_docs(
    ws_path: Path,
    *,
    name: str,
    description: str = "",
    jira_keys: list[str] | None = None,
) -> tuple[bool, bool]:
    """Create SPEC.md and PLAN.md templates if missing. Returns (created_spec, created_plan)."""
    created_spec = False
    created_plan = False
    spec_file = ws_path / "SPEC.md"
    plan_file = ws_path / "PLAN.md"
    jira_line = ", ".join(jira_keys) if jira_keys else "TBD"

    if not spec_file.exists():
        spec_file.write_text(
            f"# Spec: {name}\n\n"
            f"- **Jira:** {jira_line}\n"
            f"- **Summary:** {description or 'TBD'}\n\n"
            f"## Problem Statement\n\nTBD\n\n"
            f"## Acceptance Criteria (Measurable)\n\n"
            f"- [ ] TBD\n\n"
            f"## Out of Scope\n\n"
            f"- TBD\n",
            encoding="utf-8",
        )
        created_spec = True

    if not plan_file.exists():
        plan_file.write_text(
            f"# Plan: {name}\n\n"
            f"## Tasks\n\n"
            f"- [ ] Inspect repositories & confirm approach\n"
            f"- [ ] Implement changes\n"
            f"- [ ] Verify with tests/benchmarks (store logs in `logs/`)\n"
            f"- [ ] Open/update PRs & review against `SPEC.md`\n\n"
            f"## Detours & Side Investigations\n\n"
            f"<!-- Log unexpected bugs, perf regressions, or dependency fixes here -->\n\n"
            f"## Verification & Evidence\n\n"
            f"<!-- Record actual commands, log paths under logs/, and measured numbers -->\n",
            encoding="utf-8",
        )
        created_plan = True

    return created_spec, created_plan


def save_manifest(
    ws_path: Path,
    *,
    description: str,
    created_by: str = "human",
    state: str = "active",
    phase: str | None = None,
    prs: list[str] | None = None,
    pr_states: dict[str, str] | None = None,
) -> dict[str, Any]:
    existing = load_manifest(ws_path) or {}
    now = utc_now_iso()
    eff_phase = phase if (phase is not None and (phase == "" or phase in PHASES)) else existing.get("phase", "")
    data = {
        "description": description.strip(),
        "created_by": created_by if created_by in EDITABLE_OWNERS else existing.get("created_by", "human"),
        "state": state if state in EDITABLE_STATES else existing.get("state", "active"),
        "phase": eff_phase,
        "prs": prs if prs is not None else existing.get("prs", []),
        "pr_states": pr_states if pr_states is not None else existing.get("pr_states", {}),
        "created_at": existing.get("created_at") or now,
        "updated_at": now,
    }
    mf = ws_path / "workspace.json"
    mf.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    exclude = ws_path / ".git" / "info" / "exclude"
    if exclude.parent.is_dir():
        existing_excl = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        if "workspace.json" not in existing_excl.splitlines():
            sep = "" if not existing_excl or existing_excl.endswith("\n") else "\n"
            exclude.write_text(f"{existing_excl}{sep}workspace.json\n", encoding="utf-8")
    return data


def _inspect_entry(entry: Path) -> WorkspaceItem | None:
    if not entry.is_dir() or entry.is_symlink():
        return None
    name = entry.name
    if name.startswith(".") or name.startswith("_"):
        return None

    try:
        mtime = entry.stat().st_mtime
    except OSError:
        mtime = 0.0

    manifest = load_manifest(entry)
    repos: list[RepoInfo] = []
    kind = "dir"
    item_count = 0

    if (entry / ".git").exists():
        kind = "repo"
        repos.append(inspect_git_repo(entry))
    else:
        try:
            children = sorted(entry.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            children = []
        item_count = len(children)
        for child in children:
            if child.is_dir() and not child.is_symlink() and (child / ".git").exists():
                repos.append(inspect_git_repo(child))
        if repos or manifest is not None:
            kind = "feature"

    log_count = 0
    latest_log_mtime = 0.0
    logs_dir = entry / "logs"
    if logs_dir.is_dir():
        try:
            for lf in logs_dir.iterdir():
                log_count += 1
                try:
                    lm = lf.stat().st_mtime
                    if lm > latest_log_mtime:
                        latest_log_mtime = lm
                except OSError:
                    pass
        except OSError:
            pass

    ws = WorkspaceItem(
        name=name,
        path=entry,
        kind=kind,
        mtime=mtime,
        has_manifest=manifest is not None,
        has_spec=(entry / "SPEC.md").is_file(),
        plan=parse_plan_progress(entry),
        repos=repos,
        log_count=log_count,
        latest_log_mtime=latest_log_mtime,
        item_count=item_count,
    )
    if manifest:
        ws.description = str(manifest.get("description", ""))
        cb = str(manifest.get("created_by", "unknown"))
        ws.created_by = cb if cb in OWNERS else "unknown"
        st = str(manifest.get("state", "active"))
        ws.state = st if st in STATES else "untracked"
        ph = str(manifest.get("phase", ""))
        ws.phase = ph if ph in PHASES else ""
        ws.parent = str(manifest.get("parent", "")).strip()
        raw_prs = manifest.get("prs", [])
        if isinstance(raw_prs, list):
            ws.prs = [str(x) for x in raw_prs if str(x).strip()]
        raw_pr_states = manifest.get("pr_states", {})
        if isinstance(raw_pr_states, dict):
            ws.pr_states = {str(k): str(v) for k, v in raw_pr_states.items()}
        ws.created_at = str(manifest.get("created_at", ""))
        ws.updated_at = str(manifest.get("updated_at", ""))
    return ws


def scan_workspaces(root: Path | None = None) -> list[WorkspaceItem]:
    base = (root or workspace_root()).resolve()
    if not base.is_dir():
        return []
    entries = [p for p in base.iterdir() if p.is_dir() and not p.name.startswith((".", "_"))]
    items: list[WorkspaceItem] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        for ws in pool.map(_inspect_entry, entries):
            if ws is not None:
                items.append(ws)
    by_name = {w.name: w for w in items}
    for w in items:
        if w.parent and w.parent in by_name and w.state not in ("merged", "archive", "archived"):
            by_name[w.parent].fork_workspaces.append(w.name)

    arch_root = base / "_shared" / "archive" / "workspaces"
    if arch_root.is_dir():
        for p in sorted(arch_root.iterdir(), key=lambda x: x.name.lower()):
            if not p.is_dir() or p.name.startswith(".") or p.name in by_name:
                continue
            aw = _inspect_entry(p)
            if aw is not None:
                aw.kind = "archived"
                aw.state = "archived"
                items.append(aw)

    items.sort(key=lambda w: (STATE_ORDER.get(w.state, 99), -w.mtime, w.name.lower()))
    return items


ARCHIVE_TEXT_EXTS = {".md", ".txt", ".rst", ".json", ".yaml", ".yml", ".csv", ".sql"}
ARCHIVE_MAX_FILE_BYTES = 2 * 1024 * 1024


def archive_and_delete_workspace(
    ws_name: str,
    root: Path | None = None,
    *,
    archive: bool = True,
) -> tuple[Path | None, int]:
    """Archive uncommitted top-level docs/manifests to _shared/archive/workspaces/<name>/, then delete workspace."""
    base = (root or workspace_root()).resolve()
    target = validate_feature_name(ws_name, root=base)
    archive_dir: Path | None = None
    copied = 0

    if archive:
        dest = base / "_shared" / "archive" / "workspaces" / ws_name
        files_to_copy: list[tuple[Path, Path]] = []
        archived_repos: list[dict[str, str]] = []
        for entry in sorted(target.iterdir(), key=lambda p: p.name.lower()):
            if entry.is_symlink():
                continue
            if entry.is_file():
                if entry.suffix.lower() in ARCHIVE_TEXT_EXTS or entry.name in ("SPEC.md", "PLAN.md", "HANDOFF.md", "workspace.json"):
                    try:
                        if entry.stat().st_size <= ARCHIVE_MAX_FILE_BYTES:
                            files_to_copy.append((entry, dest / entry.name))
                    except OSError:
                        pass
            elif entry.is_dir():
                if (entry / ".git").exists():
                    rinfo = inspect_git_repo(entry)
                    remote_url = _run_git(entry, ["remote", "get-url", "origin"])
                    if remote_url:
                        archived_repos.append({
                            "name": rinfo.name,
                            "remote_url": remote_url,
                            "branch": rinfo.branch,
                        })
                    continue
                # Skip logs, hidden dirs, and build/dependency trees
                if entry.name == "logs" or entry.name.startswith("."):
                    continue
                if entry.name.lower() == "docs" or entry.name.lower().startswith("notes"):
                    for sub in entry.rglob("*"):
                        if sub.is_file() and not sub.is_symlink() and sub.suffix.lower() in ARCHIVE_TEXT_EXTS:
                            try:
                                if sub.stat().st_size <= ARCHIVE_MAX_FILE_BYTES:
                                    files_to_copy.append((sub, dest / sub.relative_to(target)))
                            except OSError:
                                pass

        if files_to_copy or archived_repos:
            dest.mkdir(parents=True, exist_ok=True)
            for src_f, dst_f in files_to_copy:
                dst_f.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_f, dst_f)
                copied += 1
            mf_path = dest / "workspace.json"
            data: dict[str, Any] = {}
            if mf_path.is_file():
                try:
                    loaded = json.loads(mf_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        data = loaded
                except (OSError, json.JSONDecodeError):
                    data = {}
            data.setdefault("final_state", data.get("state", ""))
            data["state"] = "archived"
            data["archived_at"] = utc_now_iso()
            if archived_repos:
                data["archived_repos"] = archived_repos
            try:
                mf_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
            except OSError:
                pass
            archive_dir = dest

    def _on_rm_error(func: Any, path: str, _exc: Any) -> None:
        try:
            os.chmod(path, 0o700)
            func(path)
        except OSError:
            raise

    shutil.rmtree(target, onerror=_on_rm_error)
    return archive_dir, copied


def reopen_archived_workspace(
    ws_name: str,
    root: Path | None = None,
    *,
    clone_repos: bool = True,
    seed_graphify: bool = True,
) -> tuple[Path, list[str], list[str], list[str]]:
    """Restore an archived workspace from _shared/archive/workspaces/<name>/ back to ~/workspace/<name>/."""
    base = (root or workspace_root()).resolve()
    target = validate_feature_name(ws_name, root=base)
    arch_dir = base / "_shared" / "archive" / "workspaces" / ws_name
    if not arch_dir.is_dir():
        raise ValueError(f"Archived workspace not found: {arch_dir}")
    if target.exists():
        raise ValueError(f"Live workspace already exists: {target}")

    shutil.copytree(arch_dir, target)
    (target / "logs").mkdir(exist_ok=True)

    mf_path = target / "workspace.json"
    data: dict[str, Any] = {}
    if mf_path.is_file():
        try:
            loaded = json.loads(mf_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, json.JSONDecodeError):
            data = {}
    data["state"] = "active"
    now = utc_now_iso()
    data["reopened_at"] = now
    data["updated_at"] = now
    mf_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    cloned: list[str] = []
    seeded: list[str] = []
    warnings: list[str] = []

    raw_repos = data.get("archived_repos") or []
    if clone_repos and isinstance(raw_repos, list):
        for entry in raw_repos:
            if not isinstance(entry, dict):
                continue
            url = str(entry.get("remote_url") or "").strip()
            if not url:
                continue
            rname = str(entry.get("name") or "").strip() or normalize_repo_name(url)
            if "/" in rname or "\\" in rname or rname in ("", ".", ".."):
                rname = normalize_repo_name(url)
            dest_repo = target / rname
            res = subprocess.run(
                ["git", "clone", url, str(dest_repo)],
                capture_output=True,
                text=True,
            )
            if res.returncode != 0:
                warnings.append(f"clone failed for {rname}: {(res.stderr or res.stdout).strip()[:80]}")
                continue
            cloned.append(rname)
            branch = str(entry.get("branch") or "").strip()
            if branch and branch not in ("main", "master", "HEAD", "(detached)"):
                chk = subprocess.run(
                    ["git", "-C", str(dest_repo), "checkout", branch],
                    capture_output=True,
                    text=True,
                )
                if chk.returncode != 0:
                    warnings.append(f"{rname}: branch '{branch}' unavailable, kept default branch")
            if seed_graphify:
                ok, _ = seed_graphify_repo(dest_repo, root=base)
                if ok:
                    seeded.append(rname)

    shutil.rmtree(arch_dir)
    return target, cloned, seeded, warnings


def check_cleanup_safety(ws: WorkspaceItem) -> tuple[bool, list[str]]:
    """Inspect workspace repos, stashes, and GitHub PRs before deletion."""
    lines: list[str] = []
    safe = True
    root = workspace_root()
    if ws.path.is_symlink() or ws.path.resolve().parent != root:
        return False, ["BLOCKED: path is a symlink or outside workspace root."]

    if not ws.repos:
        lines.append(f"Non-git directory ({ws.item_count} top-level items). Verify nothing valuable is inside.")
        return True, lines

    for repo in ws.repos:
        flags: list[str] = []
        if repo.dirty > 0:
            flags.append(f"DIRTY({repo.dirty})")
            safe = False
        if repo.stashes > 0:
            flags.append(f"STASH({repo.stashes})")
            safe = False

        pr_status = "n/a"
        if repo.remote_slug and repo.branch not in ("HEAD", "main", "master", ""):
            try:
                res = subprocess.run(
                    [
                        "gh", "pr", "list",
                        "--repo", repo.remote_slug,
                        "--head", repo.branch,
                        "--state", "all",
                        "--json", "number,state",
                        "--jq", 'map("#\\(.number) \\(.state)") | join(", ")',
                    ],
                    capture_output=True,
                    text=True,
                    timeout=8,
                )
                if res.returncode == 0:
                    pr_status = res.stdout.strip() or "no PR"
                    if "OPEN" in pr_status:
                        safe = False
                else:
                    pr_status = "gh-check-failed"
            except (subprocess.SubprocessError, OSError):
                pr_status = "gh-unavailable"

        flag_str = f" [{' '.join(flags)}]" if flags else " [clean]"
        lines.append(f"• {repo.name} ({repo.branch}){flag_str} PR: {pr_status}")

    return safe, lines


def _ensure_git_exclude(repo_path: Path, pattern: str) -> None:
    exclude = repo_path / ".git" / "info" / "exclude"
    if exclude.parent.is_dir():
        existing_excl = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        if pattern not in existing_excl.splitlines():
            sep = "" if (not existing_excl or existing_excl.endswith("\n")) else "\n"
            exclude.write_text(f"{existing_excl}{sep}{pattern}\n", encoding="utf-8")


def graphify_store_dir(root: Path | None = None) -> Path:
    return (root or workspace_root()).resolve() / "_shared" / "graphify"


def canonical_repo_key(repo_path: Path, remote_slug: str = "") -> str:
    return normalize_repo_name(remote_slug) if remote_slug else normalize_repo_name(repo_path.name)


def _copy_dir_cow(src: Path, dst: Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    cp_bin = shutil.which("cp")
    if cp_bin:
        res = subprocess.run([cp_bin, "-a", "--reflink=auto", str(src), str(dst)], capture_output=True)
        if res.returncode == 0:
            return
    shutil.copytree(src, dst)


def save_graphify_base(repo_path: Path, root: Path | None = None) -> tuple[str, Path]:
    src = repo_path.resolve() / "graphify-out"
    if not (src / "graph.json").is_file():
        raise ValueError(f"no graphify-out/graph.json found in {repo_path}")
    info = inspect_git_repo(repo_path) if (repo_path / ".git").exists() else None
    key = canonical_repo_key(repo_path, info.remote_slug if info else "")
    base_dir = graphify_store_dir(root) / key
    base_dir.mkdir(parents=True, exist_ok=True)
    tmp_dst = base_dir / ".graphify-out.tmp"
    final_dst = base_dir / "graphify-out"
    _copy_dir_cow(src, tmp_dst)
    (tmp_dst / ".graphify_root").unlink(missing_ok=True)
    if final_dst.exists():
        shutil.rmtree(final_dst)
    tmp_dst.rename(final_dst)
    _ensure_git_exclude(repo_path, "graphify-out/")
    return key, final_dst


def seed_graphify_repo(
    repo_path: Path,
    root: Path | None = None,
    *,
    remote_slug: str = "",
    force: bool = False,
) -> tuple[bool, str]:
    key = canonical_repo_key(repo_path, remote_slug)
    src = graphify_store_dir(root) / key / "graphify-out"
    if not (src / "graph.json").is_file():
        return False, f"{repo_path.name}: no shared base for '{key}'"
    dst = repo_path / "graphify-out"
    if (dst / "graph.json").is_file() and not force:
        _ensure_git_exclude(repo_path, "graphify-out/")
        return False, f"{repo_path.name}: already has graphify-out"
    _copy_dir_cow(src, dst)
    (dst / ".graphify_root").write_text(str(repo_path.resolve()), encoding="utf-8")
    _ensure_git_exclude(repo_path, "graphify-out/")
    return True, f"{repo_path.name} <- {key}"


def seed_graphify_workspace(
    ws: WorkspaceItem,
    root: Path | None = None,
    *,
    force: bool = False,
) -> tuple[list[str], list[str]]:
    seeded: list[str] = []
    skipped: list[str] = []
    for repo in ws.repos:
        if repo.branch == "gh-pages" or repo.name == "gh-pages":
            skipped.append(f"{repo.name}: skipped gh-pages")
            continue
        ok, msg = seed_graphify_repo(repo.path, root=root, remote_slug=repo.remote_slug, force=force)
        (seeded if ok else skipped).append(msg)
    return seeded, skipped


def list_graphify_bases(root: Path | None = None) -> list[tuple[str, int, str]]:
    store = graphify_store_dir(root)
    if not store.is_dir():
        return []
    out: list[tuple[str, int, str]] = []
    for child in sorted(store.iterdir(), key=lambda p: p.name.lower()):
        gjson = child / "graphify-out" / "graph.json"
        if gjson.is_file():
            sz = dir_size_bytes(child / "graphify-out")
            dt = datetime.datetime.fromtimestamp(gjson.stat().st_mtime).strftime("%Y-%m-%d")
            out.append((child.name, sz, dt))
    return out


def create_workspace(
    name: str,
    *,
    description: str = "",
    owner: str = "human",
    state: str = "active",
    clone_urls: list[str] | None = None,
    root: Path | None = None,
) -> Path:
    target = validate_feature_name(name, root=root)
    target.mkdir(parents=True, exist_ok=True)
    (target / "logs").mkdir(exist_ok=True)
    save_manifest(target, description=description, created_by=owner, state=state)
    for url in clone_urls or []:
        url = url.strip()
        if not url:
            continue
        dest_name = normalize_repo_name(url)
        dest_path = target / dest_name
        if not dest_path.exists():
            res = subprocess.run(["git", "clone", url, str(dest_path)], check=False)
            if res.returncode == 0 and dest_path.is_dir():
                seed_graphify_repo(dest_path, root=root, remote_slug=url)
    return target


def jira_base_url() -> str:
    return os.environ.get("WS_JIRA_URL", "").strip().rstrip("/")


def extract_jira_keys(ws: WorkspaceItem) -> list[str]:
    """Detect Jira issue keys from workspace metadata and branches."""
    sources = [ws.name, ws.description, *(r.branch for r in ws.repos)]
    found: list[str] = []
    seen: set[str] = set()
    for text in sources:
        for m in re.finditer(r"(?<![A-Za-z0-9])([A-Z][A-Z0-9]*-\d+)(?![A-Za-z0-9])", text, re.IGNORECASE):
            key = m.group(1).upper()
            if key not in seen:
                seen.add(key)
                found.append(key)
    return found


def sync_workspace_prs(ws: WorkspaceItem) -> tuple[list[str], dict[str, str], str]:
    """Query gh for PRs across all repos in ws, persist to workspace.json, and auto-update state."""
    prs: list[str] = []
    pr_states: dict[str, str] = {}
    seen_urls: set[str] = set()

    for repo in ws.repos:
        if not repo.remote_slug or repo.branch in ("HEAD", "main", "master", "develop", "release/13.0", "release/12.0", "gh-pages", ""):
            continue
        try:
            res = subprocess.run(
                [
                    "gh", "pr", "list",
                    "--repo", repo.remote_slug,
                    "--head", repo.branch,
                    "--state", "all",
                    "--json", "url,state,isDraft",
                ],
                capture_output=True,
                text=True,
                timeout=8,
            )
            if res.returncode == 0 and res.stdout.strip():
                for pr in json.loads(res.stdout):
                    url = pr.get("url", "")
                    if not url or url in seen_urls:
                        continue
                    seen_urls.add(url)
                    st = "DRAFT" if pr.get("isDraft") and pr.get("state") == "OPEN" else str(pr.get("state", ""))
                    prs.append(url)
                    pr_states[url] = st
        except (subprocess.SubprocessError, OSError, json.JSONDecodeError):
            pass

    # Keep any manually added PR URLs not discovered by branch query
    for existing_pr in ws.prs:
        _, url = resolve_pr_link(existing_pr, ws.repos)
        key = url or existing_pr
        if key not in seen_urls:
            seen_urls.add(key)
            prs.append(key)
            if key in ws.pr_states:
                pr_states[key] = ws.pr_states[key]

    new_state = ws.state if ws.state in EDITABLE_STATES else "active"
    discovered_states = [pr_states[u] for u in prs if u in pr_states]
    if discovered_states and new_state != "archive":
        if all(s == "MERGED" for s in discovered_states):
            new_state = "merged"
        elif any(s in ("OPEN", "DRAFT") for s in discovered_states) and not ws.is_dirty and new_state in ("untracked", "active"):
            new_state = "review"

    save_manifest(
        ws.path,
        description=ws.description,
        created_by=ws.created_by if ws.created_by in EDITABLE_OWNERS else "human",
        state=new_state,
        prs=prs,
        pr_states=pr_states,
    )
    return prs, pr_states, new_state


def load_recent_sessions(root: Path, db_path: Path | None = None) -> dict[str, list[tuple[str, str, str]]]:
    """Map workspace name -> recent Copilot CLI sessions [(id, date, summary)]."""
    db = db_path or (Path.home() / ".copilot" / "session-store.db")
    if not db.is_file():
        return {}
    prefix = str(root.resolve()).rstrip("/") + "/"
    by_ws: dict[str, list[tuple[str, str, str]]] = {}
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1.0)
        try:
            cur = conn.execute(
                "SELECT id, cwd, COALESCE(summary, ''), COALESCE(updated_at, created_at, '') "
                "FROM sessions WHERE cwd LIKE ? ORDER BY updated_at DESC LIMIT 500",
                (prefix + "%",),
            )
            for sid, cwd, summary, ts in cur.fetchall():
                if not cwd or not cwd.startswith(prefix):
                    continue
                ws_name = cwd[len(prefix):].split("/", 1)[0]
                if not ws_name:
                    continue
                bucket = by_ws.setdefault(ws_name, [])
                if len(bucket) < 5:
                    clean_sum = " ".join(str(summary).split())[:64] or "(no summary)"
                    bucket.append((str(sid), str(ts)[:10], clean_sum))
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    return by_ws


def load_session_forks(
    sessions_by_ws: dict[str, list[tuple[str, str, str]]],
    state_dir: Path | None = None,
) -> dict[str, int]:
    """Read fork_count from ~/.copilot/session-state/<sid>/workspace.yaml for known sessions."""
    base = state_dir or (Path.home() / ".copilot" / "session-state")
    if not base.is_dir():
        return {}
    forks: dict[str, int] = {}
    for sess_list in sessions_by_ws.values():
        for sid, _, _ in sess_list:
            wf = base / sid / "workspace.yaml"
            if not wf.is_file():
                continue
            try:
                for line in wf.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.startswith("fork_count:"):
                        val = int(line.split(":", 1)[1].strip())
                        if val > 0:
                            forks[sid] = val
                        break
            except (OSError, ValueError):
                pass
    return forks


def detect_fork_detours(
    ws: WorkspaceItem,
    sessions: list[tuple[str, str, str]],
    session_forks: dict[str, int],
) -> tuple[int, list[str]]:
    """Return (total_fork_detours, short_summary_parts) from AI forks, extra git branches, and child workspaces."""
    ai_forks = sum(session_forks.get(sid, 0) for sid, _, _ in sessions)
    branch_items = [f"{r.name}:{b}" for r in ws.repos for b in r.extra_branches]
    child_ws = list(ws.fork_workspaces)
    total = ai_forks + len(branch_items) + len(child_ws)
    parts: list[str] = []
    if ai_forks:
        parts.append(f"{ai_forks} AI fork{'s' if ai_forks != 1 else ''}")
    if branch_items:
        preview = ", ".join(branch_items[:2]) + ("…" if len(branch_items) > 2 else "")
        parts.append(f"{len(branch_items)} branch{'es' if len(branch_items) != 1 else ''} ({preview})")
    if child_ws:
        parts.append(f"ws: {', '.join(child_ws[:2])}")
    return total, parts


def detect_current_workspace(root: Path, cwd: Path | None = None) -> str | None:
    try:
        rel = (cwd or Path.cwd()).resolve().relative_to(root.resolve())
    except ValueError:
        return None
    return rel.parts[0] if rel.parts else None


def find_latest_log(ws_path: Path) -> Path | None:
    """Return the most recently modified file inside ws_path/logs/."""
    logs_dir = ws_path / "logs"
    if not logs_dir.is_dir():
        return None
    newest: tuple[float, Path] | None = None
    try:
        for p in logs_dir.rglob("*"):
            if p.is_file():
                try:
                    mt = p.stat().st_mtime
                except OSError:
                    continue
                if newest is None or mt > newest[0]:
                    newest = (mt, p)
    except OSError:
        return None
    return newest[1] if newest else None


def dir_size_bytes(path: Path, timeout: float = 2.5) -> int:
    try:
        res = subprocess.run(["du", "-sk", str(path)], capture_output=True, text=True, timeout=timeout)
        if res.returncode == 0 and res.stdout.strip():
            kb = int(res.stdout.split()[0])
            return kb * 1024
    except (subprocess.SubprocessError, OSError, ValueError):
        pass
    return -1


def format_size(num_bytes: int) -> str:
    if num_bytes < 0:
        return "?"
    size = float(num_bytes)
    for unit in ("B", "K", "M", "G", "T"):
        if size < 1024.0 or unit == "T":
            return f"{size:.1f}{unit}" if unit in ("G", "T") else f"{int(round(size))}{unit}"
        size /= 1024.0
    return f"{num_bytes}B"


def emit_action(payload: str, cd_fd: int | None) -> None:
    text = payload + "\n"
    if cd_fd is not None:
        os.write(cd_fd, text.encode("utf-8"))
    else:
        sys.stdout.write(text)


def emit_cd_path(path: Path, cd_fd: int | None) -> None:
    emit_action(str(path), cd_fd)


# ──────────────────────────────────────────────────────────────────────────────
# Curses TUI
# ──────────────────────────────────────────────────────────────────────────────

def _safe_addnstr(win: Any, y: int, x: int, text: str, n: int, attr: int = 0) -> None:
    if n <= 0 or y < 0 or x < 0:
        return
    h, w = win.getmaxyx()
    if y >= h or x >= w:
        return
    max_n = min(n, w - x - (1 if y == h - 1 and x + n >= w else 0))
    if max_n <= 0:
        return
    try:
        win.addnstr(y, x, text, max_n, attr)
    except curses.error:
        pass


def _relative_time(ts: float) -> str:
    if not ts:
        return "n/a"
    delta = max(0, int(datetime.datetime.now().timestamp() - ts))
    if delta < 60:
        return f"{delta}s ago"
    if delta < 3600:
        return f"{delta // 60}m ago"
    if delta < 86400:
        return f"{delta // 3600}h ago"
    return f"{delta // 86400}d ago"


def match_repo_prs(
    ws: WorkspaceItem,
) -> tuple[dict[Path, list[tuple[str, str, str]]], list[tuple[str, str, str]]]:
    """Match workspace PRs to their corresponding sub-repo.

    Returns (repo_path -> [(short_num, url, state)], unmatched -> [(label, url, state)]).
    """
    by_repo: dict[Path, list[tuple[str, str, str]]] = {}
    unmatched: list[tuple[str, str, str]] = []
    sub_repos = [r for r in ws.repos if r.path != ws.path]

    for pr_raw in ws.prs:
        label, url = resolve_pr_link(pr_raw, ws.repos)
        pr_st = ws.pr_states.get(url or pr_raw, "")
        matched_repo: RepoInfo | None = None
        short_num = label
        m = re.search(r"/([^/]+/[^/]+)/pull/(\d+)", url)
        if m:
            pr_slug = m.group(1).lower()
            short_num = f"#{m.group(2)}"
            matched_repo = next((r for r in sub_repos if r.remote_slug.lower() == pr_slug), None)
            if matched_repo is None:
                pr_repo_norm = normalize_repo_name(pr_slug.split("/")[-1])
                matched_repo = next(
                    (r for r in sub_repos if normalize_repo_name(r.name) == pr_repo_norm),
                    None,
                )
        if matched_repo is not None:
            by_repo.setdefault(matched_repo.path, []).append((short_num, url, pr_st))
        else:
            unmatched.append((label, url, pr_st))

    return by_repo, unmatched


def detail_targets(
    ws: WorkspaceItem,
    sessions: list[tuple[str, str, str]] | None = None,
    session_forks: dict[str, int] | None = None,
) -> list[tuple[str, str, Path | str, bool]]:
    """Return grouped selectable (group, label, action_or_path, is_dirty) items for the right pane.

    Groups are ordered: 'repos', 'logs', 'dirs', 'sessions'. Never includes '.' / workspace root.
    """
    targets: list[tuple[str, str, Path | str, bool]] = []
    seen: set[Path] = {ws.path}

    for repo in sorted(ws.repos, key=lambda r: r.name.lower()):
        if repo.path in seen:
            continue
        seen.add(repo.path)
        dirty_s = f" *{repo.dirty}" if repo.dirty else ""
        stash_s = f" stash:{repo.stashes}" if repo.stashes else ""
        targets.append(("repos", f"{repo.name}  [{repo.branch}]{dirty_s}{stash_s}", repo.path, repo.dirty > 0))

    logs_dir = ws.path / "logs"
    if logs_dir.is_dir() and logs_dir not in seen:
        seen.add(logs_dir)
        info = f"{ws.log_count} files, latest {_relative_time(ws.latest_log_mtime)}" if ws.log_count else "empty"
        targets.append(("logs", f"logs/  ({info})", logs_dir, False))

    try:
        for child in sorted(ws.path.iterdir(), key=lambda p: p.name.lower()):
            if child.is_dir() and not child.name.startswith(".") and child not in seen:
                seen.add(child)
                targets.append(("dirs", f"{child.name}/", child, False))
    except OSError:
        pass

    for sid, s_date, s_sum in sessions or []:
        n_forks = (session_forks or {}).get(sid, 0)
        fork_tag = f" [{n_forks} fork{'s' if n_forks != 1 else ''}]" if n_forks else ""
        targets.append(("sessions", f"{s_date}  {s_sum}{fork_tag}  ({sid[:8]})", f"RESUME:{sid}:{ws.path}", False))

    return targets


class WorkspaceTUI:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.all_items: list[WorkspaceItem] = []
        self.filtered: list[WorkspaceItem] = []
        self.selected = 0
        self.scroll = 0
        self.pane = "list"  # "list" or "detail"
        self.detail_selected = 0
        self.detail_scroll = 0
        self.query = ""
        self.searching = False
        self.state_filter = "all"
        self.owner_filter = "all"
        self.show_non_repo_dirs = False
        self.show_archived = False
        self.show_sizes = False
        self.size_cache: dict[str, int] = {}
        self.marked: set[str] = set()
        self.sessions_by_ws: dict[str, list[tuple[str, str, str]]] = {}
        self.session_forks: dict[str, int] = {}
        self.graphify_bases: list[tuple[str, int, str]] = []
        self.status_msg = ""
        self.chosen_path: Path | None = None
        self._prev_osc8_spans: list[tuple[int, int, int]] = []

    def reload(self, keep_name: str | None = None) -> None:
        self.all_items = scan_workspaces(self.root)
        self.sessions_by_ws = load_recent_sessions(self.root)
        self.session_forks = load_session_forks(self.sessions_by_ws)
        self.graphify_bases = list_graphify_bases(self.root)
        self.apply_filter(keep_name=keep_name)

    def _get_size(self, ws: WorkspaceItem) -> int:
        if ws.name not in self.size_cache:
            self.size_cache[ws.name] = dir_size_bytes(ws.path)
        return self.size_cache[ws.name]

    def _load_all_sizes(self) -> None:
        missing = [w for w in self.all_items if w.name not in self.size_cache]
        if not missing:
            return
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            for w, sz in zip(missing, pool.map(lambda item: dir_size_bytes(item.path), missing)):
                self.size_cache[w.name] = sz

    def apply_filter(self, keep_name: str | None = None) -> None:
        q = self.query.lower().strip()
        out: list[WorkspaceItem] = []
        for ws in self.all_items:
            if not self.show_non_repo_dirs and ws.kind == "dir":
                continue
            if not self.show_archived and ws.state in ("archived", "archive") and self.state_filter not in ("archived", "archive"):
                continue
            if self.state_filter != "all" and ws.state != self.state_filter:
                continue
            if self.owner_filter != "all" and ws.created_by != self.owner_filter:
                continue
            if q:
                hay = f"{ws.name} {ws.description} {' '.join(r.name + ' ' + r.branch for r in ws.repos)}".lower()
                if q not in hay:
                    continue
            out.append(ws)
        self.filtered = out
        if keep_name:
            for idx, ws in enumerate(self.filtered):
                if ws.name == keep_name:
                    self.selected = idx
                    break
        if self.filtered:
            self.selected = max(0, min(self.selected, len(self.filtered) - 1))
        else:
            self.selected = 0
            self.scroll = 0

    def current(self) -> WorkspaceItem | None:
        if 0 <= self.selected < len(self.filtered):
            return self.filtered[self.selected]
        return None

    def _shift_select(self, delta: int) -> None:
        if not self.filtered:
            return
        idx = self.selected
        nxt = max(0, min(len(self.filtered) - 1, idx + delta))
        cur_name = self.filtered[idx].name
        nxt_name = self.filtered[nxt].name
        if nxt == idx:
            if cur_name in self.marked:
                self.marked.discard(cur_name)
            else:
                self.marked.add(cur_name)
        elif cur_name in self.marked and nxt_name in self.marked:
            self.marked.discard(cur_name)
            self.selected = nxt
        else:
            self.marked.add(cur_name)
            self.marked.add(nxt_name)
            self.selected = nxt
        self.detail_selected = 0
        self.detail_scroll = 0
        self.status_msg = f"{len(self.marked)} selected (Del to remove, Esc to clear)" if self.marked else "Selection cleared."

    def _init_colors(self) -> None:
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_GREEN, -1)    # active
        curses.init_pair(2, curses.COLOR_CYAN, -1)     # review / headers
        curses.init_pair(3, curses.COLOR_YELLOW, -1)   # paused
        curses.init_pair(4, curses.COLOR_MAGENTA, -1)  # merged
        curses.init_pair(5, curses.COLOR_RED, -1)      # dirty / warning
        curses.init_pair(6, curses.COLOR_WHITE, -1)    # dim / untracked
        curses.init_pair(7, curses.COLOR_BLACK, curses.COLOR_CYAN)  # selected row

    def _state_attr(self, state: str, selected: bool = False) -> int:
        if selected:
            return curses.color_pair(7) | curses.A_BOLD
        mapping = {
            "active": curses.color_pair(1) | curses.A_BOLD,
            "review": curses.color_pair(2) | curses.A_BOLD,
            "paused": curses.color_pair(3),
            "merged": curses.color_pair(4),
            "archived": curses.color_pair(6) | curses.A_DIM,
            "archive": curses.color_pair(6) | curses.A_DIM,
            "untracked": curses.color_pair(6) | curses.A_DIM,
        }
        return mapping.get(state, 0)

    def _prompt_form(
        self,
        stdscr: Any,
        title: str,
        fields: list[tuple[str, str, list[str] | None]],
    ) -> dict[str, str] | None:
        """Simple modal form. fields = [(label, initial_value, optional_choices)]."""
        values = [v for _, v, _ in fields]
        focus = 0
        curses.curs_set(1)
        try:
            while True:
                h, w = stdscr.getmaxyx()
                box_w = min(w - 4, 72)
                box_h = len(fields) * 2 + 6
                top = max(1, (h - box_h) // 2)
                left = max(1, (w - box_w) // 2)

                win = curses.newwin(box_h, box_w, top, left)
                win.keypad(True)
                win.erase()
                win.box()
                _safe_addnstr(win, 0, 2, f" {title} ", box_w - 4, curses.color_pair(2) | curses.A_BOLD)

                for i, (label, _, choices) in enumerate(fields):
                    y = 2 + i * 2
                    is_f = i == focus
                    lbl_attr = curses.A_BOLD if is_f else 0
                    hint = f" ({'/'.join(choices)})" if choices else ""
                    _safe_addnstr(win, y, 2, f"{label}{hint}:", box_w - 4, lbl_attr)
                    val_attr = curses.A_REVERSE if is_f else curses.A_UNDERLINE
                    val_str = values[i]
                    field_w = box_w - 6
                    display_val = val_str[-(field_w - 1):] if len(val_str) >= field_w else val_str
                    _safe_addnstr(win, y + 1, 3, display_val.ljust(field_w), field_w, val_attr)

                footer = "[Tab/Up/Down] field  [Left/Right] cycle choice  [Enter] save  [Esc] cancel"
                _safe_addnstr(win, box_h - 2, 2, footer, box_w - 4, curses.A_DIM)
                # Place cursor on active field
                cur_y = 2 + focus * 2 + 1
                cur_x = min(box_w - 3, 3 + len(values[focus]))
                try:
                    win.move(cur_y, cur_x)
                except curses.error:
                    pass
                win.refresh()

                ch = win.getch()
                choices = fields[focus][2]
                if ch == 27:  # Esc
                    return None
                elif ch in (10, 13, curses.KEY_ENTER):
                    return {fields[i][0]: values[i].strip() for i in range(len(fields))}
                elif ch in (9, curses.KEY_DOWN):
                    focus = (focus + 1) % len(fields)
                elif ch in (curses.KEY_BTAB, curses.KEY_UP):
                    focus = (focus - 1) % len(fields)
                elif choices and ch in (curses.KEY_LEFT, curses.KEY_RIGHT):
                    idx = choices.index(values[focus]) if values[focus] in choices else 0
                    step = 1 if ch == curses.KEY_RIGHT else -1
                    values[focus] = choices[(idx + step) % len(choices)]
                elif ch in (curses.KEY_BACKSPACE, 127, 8):
                    if not choices:
                        values[focus] = values[focus][:-1]
                elif 32 <= ch <= 126:
                    if choices:
                        # Match first choice starting with typed char
                        c_char = chr(ch).lower()
                        for opt in choices:
                            if opt.startswith(c_char):
                                values[focus] = opt
                                break
                    else:
                        values[focus] += chr(ch)
        finally:
            curses.curs_set(0)

    def _modal_clean(self, stdscr: Any, ws: WorkspaceItem) -> bool:
        if ws.kind == "archived":
            self.status_msg = f"'{ws.name}' is already archived in _shared/archive/workspaces/"
            return False
        self.status_msg = f"Checking git & PR status for {ws.name}..."
        self._draw(stdscr)
        safe, report = check_cleanup_safety(ws)

        typed = ""
        curses.curs_set(1)
        try:
            while True:
                h, w = stdscr.getmaxyx()
                box_w = min(w - 4, 78)
                max_lines = min(len(report), max(3, h - 11))
                box_h = max_lines + 8
                top = max(1, (h - box_h) // 2)
                left = max(1, (w - box_w) // 2)

                win = curses.newwin(box_h, box_w, top, left)
                win.keypad(True)
                win.erase()
                win.box()
                hdr = f" Cleanup: {ws.name} ({'SAFE' if safe else 'WARNING: UNMERGED/DIRTY'}) "
                hdr_attr = (curses.color_pair(1) if safe else curses.color_pair(5)) | curses.A_BOLD
                _safe_addnstr(win, 0, 2, hdr, box_w - 4, hdr_attr)

                for i, line in enumerate(report[:max_lines]):
                    _safe_addnstr(win, 2 + i, 2, line, box_w - 4)

                prompt_y = 3 + max_lines
                _safe_addnstr(
                    win,
                    prompt_y,
                    2,
                    f"Archive docs & DELETE '{ws.name}' — type 'yes' + Enter (Esc cancel):",
                    box_w - 4,
                    curses.A_BOLD,
                )
                _safe_addnstr(win, prompt_y + 1, 3, typed.ljust(box_w - 6), box_w - 6, curses.A_REVERSE)
                win.refresh()

                ch = win.getch()
                if ch == 27:
                    return False
                elif ch in (10, 13, curses.KEY_ENTER):
                    if typed.strip().lower() == "yes":
                        try:
                            archive_and_delete_workspace(ws.name, root=self.root)
                            return True
                        except Exception as exc:
                            self.status_msg = f"Archive/delete failed for {ws.name}: {exc}"
                            return False
                    self.status_msg = "Cancelled (did not type 'yes')"
                    return False
                elif ch in (curses.KEY_BACKSPACE, 127, 8):
                    typed = typed[:-1]
                elif 32 <= ch <= 126:
                    typed += chr(ch)
        finally:
            curses.curs_set(0)

    def _modal_delete(self, stdscr: Any, targets: list[WorkspaceItem]) -> int:
        targets = [w for w in targets if w.kind != "archived"]
        if not targets:
            self.status_msg = "Archived entries are preserved in _shared/archive/workspaces/"
            return 0
        all_merged = all(w.state == "merged" for w in targets)
        if not all_merged and len(targets) == 1:
            if self._modal_clean(stdscr, targets[0]):
                self.marked.discard(targets[0].name)
                self.size_cache.pop(targets[0].name, None)
                return 1
            return 0

        lines: list[str] = []
        any_warn = False
        for w in targets:
            dirty_s = " [DIRTY]" if w.is_dirty else ""
            if w.is_dirty or w.state != "merged":
                any_warn = True
            lines.append(f"  - {w.name}  ({w.state}){dirty_s}")

        if all_merged:
            title = (
                f" Delete merged workspace: {targets[0].name} "
                if len(targets) == 1
                else f" Delete {len(targets)} merged workspaces "
            )
            hdr_attr = (curses.color_pair(5 if any_warn else 1)) | curses.A_BOLD
            while True:
                h, w = stdscr.getmaxyx()
                box_w = min(w - 4, 76)
                max_lines = min(len(lines), max(3, h - 10))
                box_h = max_lines + 7
                top = max(1, (h - box_h) // 2)
                left = max(1, (w - box_w) // 2)

                win = curses.newwin(box_h, box_w, top, left)
                win.keypad(True)
                win.erase()
                win.box()
                _safe_addnstr(win, 0, 2, title, box_w - 4, hdr_attr)
                for i, ln in enumerate(lines[:max_lines]):
                    _safe_addnstr(win, 2 + i, 2, ln, box_w - 4)
                if len(lines) > max_lines:
                    _safe_addnstr(win, 2 + max_lines, 2, f"  ... +{len(lines) - max_lines} more", box_w - 4, curses.A_DIM)
                _safe_addnstr(
                    win,
                    box_h - 2,
                    2,
                    f"Archive docs -> _shared/archive/ & delete {len(targets)} merged? [y/N]",
                    box_w - 4,
                    curses.A_BOLD,
                )
                win.refresh()

                ch = win.getch()
                if ch in (ord("y"), ord("Y")):
                    deleted = 0
                    for ws in targets:
                        archive_and_delete_workspace(ws.name, root=self.root)
                        self.marked.discard(ws.name)
                        self.size_cache.pop(ws.name, None)
                        deleted += 1
                    return deleted
                elif ch in (ord("n"), ord("N"), 27, 10, 13, curses.KEY_ENTER, ord("q")):
                    return 0

        # Multi-select containing non-merged workspace(s): require typing DELETE
        typed = ""
        curses.curs_set(1)
        try:
            while True:
                h, w = stdscr.getmaxyx()
                box_w = min(w - 4, 78)
                max_lines = min(len(lines), max(3, h - 11))
                box_h = max_lines + 8
                top = max(1, (h - box_h) // 2)
                left = max(1, (w - box_w) // 2)

                win = curses.newwin(box_h, box_w, top, left)
                win.keypad(True)
                win.erase()
                win.box()
                _safe_addnstr(
                    win,
                    0,
                    2,
                    f" WARNING: Delete {len(targets)} workspaces (includes non-merged) ",
                    box_w - 4,
                    curses.color_pair(5) | curses.A_BOLD,
                )
                for i, ln in enumerate(lines[:max_lines]):
                    _safe_addnstr(win, 2 + i, 2, ln, box_w - 4)
                prompt_y = 3 + max_lines
                _safe_addnstr(win, prompt_y, 2, "Archive docs & DELETE — type 'yes' + Enter (Esc to cancel):", box_w - 4, curses.A_BOLD)
                _safe_addnstr(win, prompt_y + 1, 3, typed.ljust(box_w - 6), box_w - 6, curses.A_REVERSE)
                win.refresh()

                ch = win.getch()
                if ch == 27:
                    return 0
                elif ch in (10, 13, curses.KEY_ENTER):
                    if typed.strip().lower() == "yes":
                        deleted = 0
                        for ws in targets:
                            try:
                                archive_and_delete_workspace(ws.name, root=self.root)
                                self.marked.discard(ws.name)
                                self.size_cache.pop(ws.name, None)
                                deleted += 1
                            except Exception as exc:
                                self.status_msg = f"Failed on {ws.name}: {exc}"
                                break
                        return deleted
                    self.status_msg = "Cancelled (did not type 'yes')"
                    return 0
                elif ch in (curses.KEY_BACKSPACE, 127, 8):
                    typed = typed[:-1]
                elif 32 <= ch <= 126:
                    typed += chr(ch)
        finally:
            curses.curs_set(0)

    def _draw(self, stdscr: Any) -> None:
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        if h < 8 or w < 30:
            _safe_addnstr(stdscr, 0, 0, "Terminal too small", w)
            stdscr.refresh()
            return

        # Header counts
        counts: dict[str, int] = {}
        visible_pool = [
            x for x in self.all_items
            if (self.show_non_repo_dirs or x.kind != "dir")
            and (self.show_archived or x.state not in ("archived", "archive"))
        ]
        for x in visible_pool:
            counts[x.state] = counts.get(x.state, 0) + 1
        summary = " · ".join(
            f"{counts[s]} {s}" for s in STATES if counts.get(s, 0) > 0
        ) or "empty"
        header = f" ws — {self.root} ({len(visible_pool)} shown · {summary}) "
        _safe_addnstr(stdscr, 0, 0, header.ljust(w), w, curses.color_pair(2) | curses.A_BOLD)

        # Filter bar
        q_display = f"{self.query}_" if self.searching else (self.query or "(press /)")
        non_repo_lbl = "on" if self.show_non_repo_dirs else "off"
        arch_lbl = "on" if self.show_archived else "off"
        fbar = (
            f" Filter: {q_display}  |  State[f]: {self.state_filter}"
            f"  |  By[o]: {self.owner_filter}  |  Dirs[a]: {non_repo_lbl}  |  Arch[A]: {arch_lbl}"
        )
        _safe_addnstr(stdscr, 1, 0, fbar, w, curses.A_DIM if not self.searching else curses.A_BOLD)
        _safe_addnstr(stdscr, 2, 0, "─" * w, w, curses.A_DIM)

        body_top = 3
        show_graph_pane = h >= 14
        body_h = h - (7 if show_graph_pane else 5)  # reserve bottom bars (+ optional 2-line graphify pane)
        split = w >= 74
        left_w = max(34, int(w * 0.44)) if split else w

        # List column header
        size_hdr = "  SIZE" if self.show_sizes else ""
        hdr_pad = 25 if self.show_sizes else 19
        _safe_addnstr(stdscr, body_top, 1, "NAME".ljust(max(10, left_w - hdr_pad)) + "BY " + "STATE".ljust(STATE_COL_W) + size_hdr, left_w - 1, curses.A_DIM | curses.A_BOLD)
        list_top = body_top + 1
        list_h = max(1, body_h - 1)

        if self.selected < self.scroll:
            self.scroll = self.selected
        elif self.selected >= self.scroll + list_h:
            self.scroll = self.selected - list_h + 1

        if not self.filtered:
            _safe_addnstr(stdscr, list_top + 1, 2, "(no matching workspaces)", left_w - 3, curses.A_DIM)
        else:
            name_w = max(10, left_w - (27 if self.show_sizes else 21))
            for row in range(list_h):
                idx = self.scroll + row
                if idx >= len(self.filtered):
                    break
                ws = self.filtered[idx]
                is_sel = idx == self.selected
                is_marked = ws.name in self.marked
                prefix = (">+" if is_marked else "> ") if is_sel else (" +" if is_marked else "  ")
                disp_name = ws.name if len(ws.name) <= name_w else ws.name[: name_w - 2] + ".."
                owner_b = OWNER_BADGE.get(ws.created_by, "--")
                state_b = STATE_BADGE.get(ws.state, "untracked").ljust(STATE_COL_W)
                dirty_mark = "*" if ws.is_dirty else " "
                graph_mark = "+" if ws.has_graphify else " "
                size_col = f" {format_size(self.size_cache.get(ws.name, -1)):>5}" if self.show_sizes else ""
                if is_sel and self.pane == "list":
                    row_attr = curses.color_pair(7) | curses.A_BOLD
                elif is_sel:
                    row_attr = curses.A_REVERSE | curses.A_DIM
                elif is_marked:
                    row_attr = curses.color_pair(3) | curses.A_BOLD
                else:
                    row_attr = 0

                y = list_top + row
                line_left = f"{prefix}{disp_name.ljust(name_w)} {owner_b} "
                if is_sel:
                    _safe_addnstr(stdscr, y, 0, (line_left + state_b + dirty_mark + graph_mark + size_col).ljust(left_w), left_w, row_attr)
                else:
                    _safe_addnstr(stdscr, y, 0, line_left, left_w, row_attr)
                    _safe_addnstr(stdscr, y, len(line_left), state_b, STATE_COL_W, self._state_attr(ws.state))
                    if ws.is_dirty:
                        _safe_addnstr(stdscr, y, len(line_left) + STATE_COL_W, "*", 1, curses.color_pair(5) | curses.A_BOLD)
                    if ws.has_graphify:
                        _safe_addnstr(stdscr, y, len(line_left) + STATE_COL_W + 1, "+", 1, curses.color_pair(1) | curses.A_BOLD)
                    if size_col:
                        _safe_addnstr(stdscr, y, len(line_left) + STATE_COL_W + 2, size_col, len(size_col), curses.A_DIM)

        # Right detail pane
        osc8_links: list[tuple[int, int, str, str]] = []
        if split:
            for r in range(body_h):
                _safe_addnstr(stdscr, body_top + r, left_w, "│", 1, curses.color_pair(2) if self.pane == "detail" else curses.A_DIM)
            rx = left_w + 2
            rw = w - rx - 1
            ws = self.current()
            if ws and rw > 10:
                y = body_top
                _safe_addnstr(stdscr, y, rx, ws.name, rw, curses.A_BOLD | curses.color_pair(2))
                y += 1
                _safe_addnstr(stdscr, y, rx, "─" * min(rw, 40), rw, curses.A_DIM)
                y += 1
                desc = ws.description or "(no description — press 'e' to add)"
                _safe_addnstr(stdscr, y, rx, desc, rw, 0 if ws.description else curses.A_DIM)
                y += 2
                _safe_addnstr(stdscr, y, rx, f"State:   {ws.state:<12} Owner: {ws.created_by}", rw)
                y += 1
                sz_str = format_size(self._get_size(ws))
                _safe_addnstr(stdscr, y, rx, f"Updated: {ws.display_date:<12} Size:  {sz_str}", rw)
                y += 1
                ws_sessions = self.sessions_by_ws.get(ws.name, [])
                fork_count, fork_parts = detect_fork_detours(ws, ws_sessions, self.session_forks)
                if ws.phase or ws.plan.exists or fork_count:
                    ph_lbl = ws.phase or ("plan" if ws.plan.exists else "spec")
                    bar = render_progress_bar(ws.plan.done, ws.plan.total) if ws.plan.exists else ""
                    cnt = f" {ws.plan.done}/{ws.plan.total}" if ws.plan.exists else ""
                    det = f" · {ws.plan.detours} detour{'s' if ws.plan.detours != 1 else ''}" if ws.plan.detours else ""
                    frk = f" · {fork_count} fork{'s' if fork_count != 1 else ''}" if fork_count else ""
                    spec_tag = "" if (ws.has_spec or not ws.plan.exists) else " (no SPEC.md)"
                    _safe_addnstr(
                        stdscr,
                        y,
                        rx,
                        f"Phase:   {ph_lbl:<8} {bar}{cnt}{det}{frk}{spec_tag}",
                        rw,
                        curses.color_pair(1) if ws.plan.total and ws.plan.done == ws.plan.total else curses.color_pair(2),
                    )
                    y += 1
                    if ws.plan.next_task:
                        _safe_addnstr(stdscr, y, rx, f"Next:    {ws.plan.next_task}", rw, curses.A_DIM)
                        y += 1
                    if fork_parts:
                        _safe_addnstr(stdscr, y, rx, f"Forks:   {' · '.join(fork_parts)}", rw, curses.color_pair(3))
                        y += 1
                jira_keys = extract_jira_keys(ws)
                if jira_keys:
                    jbase = jira_base_url()
                    _safe_addnstr(stdscr, y, rx, "Jira:    ", rw)
                    cx = rx + 9
                    for idx_j, jkey in enumerate(jira_keys):
                        sep = ", " if idx_j > 0 else ""
                        if cx + len(sep) + len(jkey) >= rx + rw:
                            break
                        if sep:
                            _safe_addnstr(stdscr, y, cx, sep, rx + rw - cx)
                            cx += len(sep)
                        if jbase:
                            _safe_addnstr(stdscr, y, cx, " " * len(jkey), rx + rw - cx)
                            osc8_links.append((y, cx, jkey, f"{jbase}/browse/{jkey}"))
                        else:
                            _safe_addnstr(stdscr, y, cx, jkey, rx + rw - cx)
                        cx += len(jkey)
                    y += 1
                repo_prs_map, unmatched_prs = match_repo_prs(ws)
                if unmatched_prs:
                    _safe_addnstr(stdscr, y, rx, "PRs:     ", rw)
                    cx = rx + 9
                    for idx_p, (label, url, pr_st) in enumerate(unmatched_prs):
                        st_suffix = f"({pr_st})" if pr_st else ""
                        sep = ", " if idx_p > 0 else ""
                        total_len = len(sep) + len(label) + len(st_suffix)
                        if cx + total_len >= rx + rw:
                            y += 1
                            cx = rx + 9
                            sep = ""
                        if sep:
                            _safe_addnstr(stdscr, y, cx, sep, rx + rw - cx)
                            cx += len(sep)
                        avail = max(0, rx + rw - cx)
                        short_lbl = label[:avail]
                        if url and short_lbl:
                            _safe_addnstr(stdscr, y, cx, " " * len(short_lbl), avail)
                            osc8_links.append((y, cx, short_lbl, url))
                        else:
                            _safe_addnstr(stdscr, y, cx, short_lbl, avail)
                        cx += len(short_lbl)
                        if st_suffix and cx < rx + rw:
                            st_attr = (
                                curses.color_pair(4) if pr_st == "MERGED"
                                else curses.color_pair(1) if pr_st == "OPEN"
                                else curses.A_DIM
                            )
                            _safe_addnstr(stdscr, y, cx, st_suffix, rx + rw - cx, st_attr)
                            cx += len(st_suffix)
                    y += 1
                _safe_addnstr(stdscr, y, rx, f"Path:    {ws.path}", rw, curses.A_DIM)
                y += 2

                targets = detail_targets(ws, ws_sessions, self.session_forks)
                if targets:
                    self.detail_selected = max(0, min(self.detail_selected, len(targets) - 1))
                else:
                    self.detail_selected = 0

                group_titles = {
                    "repos": "Git Repos",
                    "logs": "Logs",
                    "dirs": "Directories",
                    "sessions": "AI Sessions",
                }
                group_counts: dict[str, int] = {}
                for grp, _, _, _ in targets:
                    group_counts[grp] = group_counts.get(grp, 0) + 1

                # Build display rows: (is_header, selectable_idx, text, is_dirty, target_path_or_action)
                rows: list[tuple[bool, int | None, str, bool, Path | str | None]] = []
                last_grp = ""
                selected_row_pos = 0
                for idx_t, (grp, label, t_path, is_dirty) in enumerate(targets):
                    if grp != last_grp:
                        if rows:
                            rows.append((True, None, "", False, None))
                        title = group_titles.get(grp, grp)
                        hdr_suffix = f" ({group_counts[grp]})" if grp != "logs" else ""
                        if not rows and self.pane == "detail":
                            hdr_suffix += "  [Enter: cd · Tab/Esc: back]"
                        elif not rows:
                            hdr_suffix += "  [Tab to browse]"
                        rows.append((True, None, f"{title}{hdr_suffix}", False, None))
                        last_grp = grp
                    if idx_t == self.detail_selected:
                        selected_row_pos = len(rows)
                    rows.append((False, idx_t, label, is_dirty, t_path))

                if not rows:
                    _safe_addnstr(stdscr, y, rx, "(no subdirectories)", rw, curses.A_DIM)
                else:
                    avail_h = max(1, (body_top + body_h) - y)
                    if selected_row_pos < self.detail_scroll:
                        self.detail_scroll = max(0, selected_row_pos - 1)
                    elif selected_row_pos >= self.detail_scroll + avail_h:
                        self.detail_scroll = selected_row_pos - avail_h + 1

                    # Compute fixed column widths across all repo PRs in this workspace
                    has_any_pr = any(repo_prs_map.values())
                    max_num_w = max((len(p[0]) for prs in repo_prs_map.values() for p in prs), default=0)
                    max_st_w = max((len(p[2]) for prs in repo_prs_map.values() for p in prs), default=0)
                    pr_col_w = (max_num_w + (1 + max_st_w if max_st_w else 0)) if has_any_pr else 0

                    repo_graph_set = {r.path for r in ws.repos if r.has_graphify}
                    for r_off in range(avail_h):
                        r_idx = self.detail_scroll + r_off
                        if r_idx >= len(rows):
                            break
                        is_hdr, sel_idx, text, is_dirty, t_path = rows[r_idx]
                        row_y = y + r_off
                        if is_hdr:
                            hdr_attr = (curses.color_pair(2) | curses.A_BOLD) if self.pane == "detail" else curses.A_BOLD
                            _safe_addnstr(stdscr, row_y, rx, text, rw, hdr_attr)
                        else:
                            is_dsel = self.pane == "detail" and sel_idx == self.detail_selected
                            has_g = isinstance(t_path, Path) and t_path in repo_graph_set
                            prefix = (">+ " if has_g else " > ") if is_dsel else (" + " if has_g else " • ")
                            r_prs = repo_prs_map.get(t_path, []) if t_path else []
                            reserve = (pr_col_w + 2) if (r_prs and pr_col_w < rw - 12) else 0
                            left_budget = max(10, rw - reserve)
                            left_text = f"{prefix}{text}"
                            if len(left_text) > left_budget:
                                left_text = left_text[: max(1, left_budget - 2)] + ".."

                            if is_dsel:
                                _safe_addnstr(stdscr, row_y, rx, left_text.ljust(rw), rw, curses.color_pair(7) | curses.A_BOLD)
                            else:
                                attr = curses.color_pair(5) if is_dirty else 0
                                if has_g:
                                    _safe_addnstr(stdscr, row_y, rx, " + ", 3, curses.color_pair(1) | curses.A_BOLD)
                                    _safe_addnstr(stdscr, row_y, rx + 3, left_text[3:], max(0, left_budget - 3), attr)
                                else:
                                    _safe_addnstr(stdscr, row_y, rx, left_text, left_budget, attr)

                            if r_prs and pr_col_w and pr_col_w < rw - 12:
                                # Pick primary PR (prefer OPEN > DRAFT > MERGED > first)
                                prio = {"OPEN": 0, "DRAFT": 1, "MERGED": 2, "CLOSED": 3}
                                num, url, st = sorted(r_prs, key=lambda p: prio.get(p[2], 9))[0]
                                col_x = rx + rw - pr_col_w
                                num_x = col_x + (max_num_w - len(num))
                                if url:
                                    _safe_addnstr(stdscr, row_y, num_x, " " * len(num), len(num))
                                    osc8_links.append((row_y, num_x, num, url))
                                else:
                                    _safe_addnstr(stdscr, row_y, num_x, num, len(num))
                                if max_st_w and st:
                                    st_x = col_x + max_num_w + 1
                                    st_attr = (
                                        (curses.color_pair(7) | curses.A_BOLD) if is_dsel
                                        else curses.color_pair(4) if st == "MERGED"
                                        else curses.color_pair(1) if st == "OPEN"
                                        else curses.color_pair(3) if st == "DRAFT"
                                        else curses.A_DIM
                                    )
                                    _safe_addnstr(stdscr, row_y, st_x, st.ljust(max_st_w), max_st_w, st_attr)

        # Bottom Graphify bases strip (when terminal tall enough)
        if show_graph_pane:
            gy = h - 4
            _safe_addnstr(stdscr, gy, 0, "─" * w, w, curses.A_DIM)
            _safe_addnstr(stdscr, gy, 2, " Graphify bases (_shared/graphify) · [K] seed ", w - 4, curses.color_pair(1) | curses.A_BOLD)
            if not self.graphify_bases:
                _safe_addnstr(stdscr, gy + 1, 2, "(none — run 'ws graphify save <repo>')", w - 4, curses.A_DIM)
            else:
                cx = 2
                for idx_b, (bname, bsz, _bdt) in enumerate(self.graphify_bases):
                    sep = "  " if idx_b > 0 else ""
                    sz_txt = f" ({format_size(bsz)})"
                    need = len(sep) + 1 + len(bname) + len(sz_txt)
                    if cx + need >= w - 1:
                        break
                    if sep:
                        _safe_addnstr(stdscr, gy + 1, cx, sep, w - cx)
                        cx += len(sep)
                    _safe_addnstr(stdscr, gy + 1, cx, "+", 1, curses.color_pair(1) | curses.A_BOLD)
                    cx += 1
                    _safe_addnstr(stdscr, gy + 1, cx, bname, w - cx, 0)
                    cx += len(bname)
                    _safe_addnstr(stdscr, gy + 1, cx, sz_txt, w - cx, curses.A_DIM)
                    cx += len(sz_txt)

        # Bottom status + keybar
        _safe_addnstr(stdscr, h - 2, 0, "─" * w, w, curses.A_DIM)
        if self.status_msg:
            _safe_addnstr(stdscr, h - 2, 2, f" {self.status_msg} ", w - 4, curses.color_pair(3))
        keys = " [Enter] cd [Tab] pane [F] factory [m/M] plan/spec [u] sync [L] log [Shift+↑↓/Spc] sel [Del] rm [q] quit "
        _safe_addnstr(stdscr, h - 1, 0, keys, w, curses.A_REVERSE)
        stdscr.refresh()
        self._prev_osc8_spans = emit_osc8_links(osc8_links, self._prev_osc8_spans)

    def _edit_doc(self, stdscr: Any, ws: WorkspaceItem, filename: str) -> None:
        scaffold_factory_docs(ws.path, name=ws.name, description=ws.description, jira_keys=extract_jira_keys(ws))
        doc_path = ws.path / filename
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or shutil.which("vim") or shutil.which("vi") or "vi"
        curses.endwin()
        try:
            subprocess.run(shlex.split(editor) + [str(doc_path)], check=False)
        finally:
            stdscr.refresh()
            curses.doupdate()
        self.reload(keep_name=ws.name)
        self.status_msg = f"Updated {filename}"

    def _modal_reopen(self, stdscr: Any, ws: WorkspaceItem) -> bool:
        if ws.kind != "archived":
            self.status_msg = f"'{ws.name}' is not archived (press [A] to browse archived workspaces)"
            return False
        mf = load_manifest(ws.path)
        raw_repos = mf.get("archived_repos") or []
        repo_lines = [
            f"  • {r.get('name', '?')} ({r.get('branch', '')}) <- {r.get('remote_url', '')}"
            for r in raw_repos if isinstance(r, dict) and r.get("remote_url")
        ]
        while True:
            h, w = stdscr.getmaxyx()
            box_w = min(w - 4, 82)
            box_h = min(h - 4, 10 + max(1, len(repo_lines)))
            top = max(1, (h - box_h) // 2)
            left = max(1, (w - box_w) // 2)
            for row in range(top, top + box_h):
                _safe_addnstr(stdscr, row, left, " " * box_w, box_w, curses.A_NORMAL)
            _safe_addnstr(
                stdscr, top, left,
                f" Re-open archived workspace: {ws.name} ".ljust(box_w),
                box_w, curses.color_pair(1) | curses.A_BOLD,
            )
            r = top + 2
            _safe_addnstr(stdscr, r, left + 2, f"Restore docs -> {self.root / ws.name} (state -> active)", box_w - 4, curses.A_BOLD)
            r += 1
            if repo_lines:
                _safe_addnstr(stdscr, r, left + 2, f"Recorded repos to re-clone & seed graphify ({len(repo_lines)}):", box_w - 4, curses.color_pair(2))
                r += 1
                for rl in repo_lines[: max(1, box_h - 7)]:
                    _safe_addnstr(stdscr, r, left + 2, rl, box_w - 4, curses.A_DIM)
                    r += 1
            else:
                _safe_addnstr(stdscr, r, left + 2, "No recorded repo URLs — will restore docs & logs/ only.", box_w - 4, curses.A_DIM)
                r += 1
            _safe_addnstr(
                stdscr, top + box_h - 2, left + 2,
                "[y] Re-open + clone repos   [d] Docs only (no clone)   [Esc] Cancel",
                box_w - 4, curses.color_pair(3) | curses.A_BOLD,
            )
            stdscr.refresh()
            ch = stdscr.getch()
            if ch in (27, ord("n"), ord("N"), ord("q")):
                return False
            if ch in (ord("y"), ord("Y"), ord("d"), ord("D")):
                clone = ch in (ord("y"), ord("Y"))
                self.status_msg = f"Re-opening {ws.name}{' (cloning repos...)' if clone else ''}..."
                self._draw(stdscr)
                try:
                    _, cloned, seeded, warns = reopen_archived_workspace(
                        ws.name, root=self.root, clone_repos=clone, seed_graphify=True
                    )
                    parts = [f"Re-opened {ws.name}"]
                    if cloned:
                        parts.append(f"cloned: {', '.join(cloned)}")
                    if seeded:
                        parts.append(f"graphify+: {', '.join(seeded)}")
                    if warns:
                        parts.append(f"warn: {warns[0]}")
                    self.status_msg = " · ".join(parts)
                    return True
                except Exception as exc:
                    self.status_msg = f"Re-open failed: {exc}"
                    return False

    def _modal_factory(self, stdscr: Any, ws: WorkspaceItem) -> str | None:
        cur_phase = ws.phase if ws.phase in [s[0] for s in FACTORY_STAGES] else "spec"
        sel = [s[0] for s in FACTORY_STAGES].index(cur_phase)
        while True:
            h, w = stdscr.getmaxyx()
            box_w = min(w - 4, 84)
            box_h = len(FACTORY_STAGES) + 7
            top = max(1, (h - box_h) // 2)
            left = max(1, (w - box_w) // 2)

            win = curses.newwin(box_h, box_w, top, left)
            win.keypad(True)
            win.erase()
            win.box()
            _safe_addnstr(win, 0, 2, f" Feature Factory — {ws.name} ", box_w - 4, curses.color_pair(2) | curses.A_BOLD)
            for i, (stage, desc) in enumerate(FACTORY_STAGES):
                mark = "*" if stage == ws.phase else " "
                line = f"{'> ' if i == sel else '  '}{mark}{stage:<7}  {desc}"
                attr = (curses.color_pair(7) | curses.A_BOLD) if i == sel else 0
                _safe_addnstr(win, 2 + i, 2, line.ljust(box_w - 4), box_w - 4, attr)
            _safe_addnstr(
                win,
                box_h - 3,
                2,
                f"Docs: SPEC.md={'yes' if ws.has_spec else 'no'}  PLAN.md={'yes' if ws.plan.exists else 'no'} ({ws.plan.done}/{ws.plan.total})",
                box_w - 4,
                curses.A_DIM,
            )
            _safe_addnstr(
                win,
                box_h - 2,
                2,
                "[Enter] launch AI stage  [i] init docs  [m] PLAN  [M] SPEC  [Esc] cancel",
                box_w - 4,
                curses.A_DIM,
            )
            win.refresh()

            ch = win.getch()
            if ch in (27, ord("q")):
                return None
            elif ch in (curses.KEY_DOWN, ord("j")):
                sel = min(len(FACTORY_STAGES) - 1, sel + 1)
            elif ch in (curses.KEY_UP, ord("k")):
                sel = max(0, sel - 1)
            elif ch == ord("i"):
                c_spec, c_plan = scaffold_factory_docs(
                    ws.path, name=ws.name, description=ws.description, jira_keys=extract_jira_keys(ws)
                )
                save_manifest(
                    ws.path,
                    description=ws.description,
                    created_by=ws.created_by if ws.created_by in EDITABLE_OWNERS else "human",
                    state=ws.state if ws.state in EDITABLE_STATES else "active",
                    phase=ws.phase or "spec",
                )
                self.reload(keep_name=ws.name)
                created = [f for f, ok in (("SPEC.md", c_spec), ("PLAN.md", c_plan)) if ok]
                self.status_msg = f"Created {', '.join(created)}" if created else "SPEC.md & PLAN.md already exist."
                return None
            elif ch == ord("m"):
                self._edit_doc(stdscr, ws, "PLAN.md")
                return None
            elif ch == ord("M"):
                self._edit_doc(stdscr, ws, "SPEC.md")
                return None
            elif ch in (10, 13, curses.KEY_ENTER):
                stage = FACTORY_STAGES[sel][0]
                scaffold_factory_docs(ws.path, name=ws.name, description=ws.description, jira_keys=extract_jira_keys(ws))
                save_manifest(
                    ws.path,
                    description=ws.description,
                    created_by=ws.created_by if ws.created_by in EDITABLE_OWNERS else "human",
                    state=ws.state if ws.state in EDITABLE_STATES else "active",
                    phase=stage,
                )
                return f"FACTORY:{stage}:{ws.path}"

    def _modal_resume_session(self, stdscr: Any, ws: WorkspaceItem) -> str | None:
        sessions = self.sessions_by_ws.get(ws.name, [])
        if not sessions:
            self.status_msg = f"No Copilot sessions recorded for {ws.name}."
            return None
        if len(sessions) == 1:
            return f"RESUME:{sessions[0][0]}:{ws.path}"

        sel = 0
        while True:
            h, w = stdscr.getmaxyx()
            box_w = min(w - 4, 84)
            box_h = min(len(sessions) + 6, max(8, h - 4))
            top = max(1, (h - box_h) // 2)
            left = max(1, (w - box_w) // 2)

            win = curses.newwin(box_h, box_w, top, left)
            win.keypad(True)
            win.erase()
            win.box()
            _safe_addnstr(win, 0, 2, f" Resume Copilot Session ({ws.name}) ", box_w - 4, curses.color_pair(2) | curses.A_BOLD)
            for i, (sid, s_date, s_sum) in enumerate(sessions[: box_h - 5]):
                line = f"{'> ' if i == sel else '  '}{s_date}  {s_sum}  ({sid[:8]})"
                attr = (curses.color_pair(7) | curses.A_BOLD) if i == sel else 0
                _safe_addnstr(win, 2 + i, 2, line.ljust(box_w - 4), box_w - 4, attr)
            _safe_addnstr(win, box_h - 2, 2, "[Enter] resume session  [Esc] cancel", box_w - 4, curses.A_DIM)
            win.refresh()

            ch = win.getch()
            if ch in (27, ord("q")):
                return None
            elif ch in (curses.KEY_DOWN, ord("j")):
                sel = min(len(sessions) - 1, sel + 1)
            elif ch in (curses.KEY_UP, ord("k")):
                sel = max(0, sel - 1)
            elif ch in (10, 13, curses.KEY_ENTER):
                return f"RESUME:{sessions[sel][0]}:{ws.path}"

    def _modal_batch_clean_merged(self, stdscr: Any) -> int:
        merged = [w for w in self.all_items if w.state == "merged"]
        if not merged:
            self.status_msg = "No merged workspaces to clean."
            return 0
        self.status_msg = f"Sizing {len(merged)} merged workspaces..."
        self._draw(stdscr)
        total_b = sum(max(0, self._get_size(w)) for w in merged)

        deleted = self._modal_delete(stdscr, merged)
        if deleted:
            self.reload()
            self.status_msg = f"Cleaned {deleted}/{len(merged)} merged workspaces (pool was {format_size(total_b)})."
        else:
            self.status_msg = f"No merged workspaces deleted (total reclaimable: {format_size(total_b)})."
        return deleted

    def _open_latest_log(self, stdscr: Any, ws: WorkspaceItem) -> None:
        log_file = find_latest_log(ws.path)
        if not log_file:
            self.status_msg = f"No log files in {ws.name}/logs/"
            return
        pager = shutil.which("less")
        cmd = [pager, "+F", str(log_file)] if pager else ["tail", "-n", "100", str(log_file)]
        curses.endwin()
        try:
            subprocess.run(cmd, check=False)
        finally:
            stdscr.refresh()
            curses.doupdate()
        self.status_msg = f"Viewed {log_file.name}"

    def _modal_open_prs(self, stdscr: Any, ws: WorkspaceItem) -> None:
        links = [(label, url) for pr in ws.prs for label, url in [resolve_pr_link(pr, ws.repos)] if url]
        if not links:
            self.status_msg = "No PR URLs found for this workspace."
            return
        if len(links) == 1:
            _, url = links[0]
            _, msg = open_url(url)
            self.status_msg = msg
            return

        sel = 0
        while True:
            h, w = stdscr.getmaxyx()
            box_w = min(w - 4, 84)
            box_h = min(len(links) + 6, max(8, h - 4))
            top = max(1, (h - box_h) // 2)
            left = max(1, (w - box_w) // 2)

            win = curses.newwin(box_h, box_w, top, left)
            win.keypad(True)
            win.erase()
            win.box()
            _safe_addnstr(win, 0, 2, f" PR URLs ({ws.name}) ", box_w - 4, curses.color_pair(2) | curses.A_BOLD)
            for i, (label, url) in enumerate(links[: box_h - 5]):
                line = f"{'> ' if i == sel else '  '}{url}"
                attr = (curses.color_pair(7) | curses.A_BOLD) if i == sel else 0
                _safe_addnstr(win, 2 + i, 2, line.ljust(box_w - 4), box_w - 4, attr)
            _safe_addnstr(win, box_h - 2, 2, "[Enter] open/copy selected  [Esc] cancel", box_w - 4, curses.A_DIM)
            win.refresh()

            ch = win.getch()
            if ch in (27, ord("q")):
                return
            elif ch in (curses.KEY_DOWN, ord("j")):
                sel = min(len(links) - 1, sel + 1)
            elif ch in (curses.KEY_UP, ord("k")):
                sel = max(0, sel - 1)
            elif ch in (10, 13, curses.KEY_ENTER):
                _, url = links[sel]
                _, msg = open_url(url)
                self.status_msg = msg
                return

    def run(self, stdscr: Any) -> str | None:
        curses.curs_set(0)
        stdscr.keypad(True)
        self._init_colors()
        cur_ws = detect_current_workspace(self.root)
        self.reload(keep_name=cur_ws)
        if cur_ws and not any(w.name == cur_ws for w in self.filtered) and any(w.name == cur_ws for w in self.all_items):
            self.show_non_repo_dirs = True
            self.apply_filter(keep_name=cur_ws)

        while True:
            self._draw(stdscr)
            ch = stdscr.getch()
            self.status_msg = ""

            if self.searching:
                if ch in (27, 10, 13, curses.KEY_ENTER):
                    self.searching = False
                elif ch in (curses.KEY_BACKSPACE, 127, 8):
                    self.query = self.query[:-1]
                    self.apply_filter()
                elif 32 <= ch <= 126:
                    self.query += chr(ch)
                    self.apply_filter()
                continue

            if ch == ord("q"):
                return None
            elif ch == ord("p"):
                cur = self.current()
                if cur:
                    self._modal_open_prs(stdscr, cur)
            elif ch == ord("u"):
                cur = self.current()
                if cur:
                    self.status_msg = f"Syncing PRs for {cur.name}..."
                    self._draw(stdscr)
                    prs, _, new_st = sync_workspace_prs(cur)
                    self.reload(keep_name=cur.name)
                    self.status_msg = f"Synced {cur.name}: {len(prs)} PR(s), state={new_st}"
            elif ch == ord("R"):
                cur = self.current()
                if cur:
                    action = self._modal_resume_session(stdscr, cur)
                    if action:
                        return action
            elif ch == ord("F"):
                cur = self.current()
                if cur:
                    action = self._modal_factory(stdscr, cur)
                    if action:
                        return action
            elif ch == ord("m"):
                cur = self.current()
                if cur:
                    self._edit_doc(stdscr, cur, "PLAN.md")
            elif ch == ord("M"):
                cur = self.current()
                if cur:
                    self._edit_doc(stdscr, cur, "SPEC.md")
            elif ch == ord("L"):
                cur = self.current()
                if cur:
                    self._open_latest_log(stdscr, cur)
            elif ch == ord("U"):
                cur = self.current()
                if cur and self._modal_reopen(stdscr, cur):
                    self.reload(keep_name=cur.name)
            elif ch == ord("K"):
                cur = self.current()
                if cur:
                    seeded, skipped = seed_graphify_workspace(cur, root=self.root)
                    if seeded:
                        self.reload(keep_name=cur.name)
                        self.status_msg = f"Seeded graphify: {', '.join(seeded)}"
                    else:
                        self.status_msg = f"Graphify: {skipped[0] if skipped else 'no repos to seed'}"
            elif ch == ord("d"):
                self.show_sizes = not self.show_sizes
                if self.show_sizes:
                    self.status_msg = "Calculating workspace sizes..."
                    self._draw(stdscr)
                    self._load_all_sizes()
                    self.status_msg = "Disk sizes loaded."
            elif ch == ord("C"):
                self._modal_batch_clean_merged(stdscr)
            elif ch == 27:
                if self.marked:
                    self.marked.clear()
                    self.status_msg = "Selection cleared."
                elif self.pane == "detail":
                    self.pane = "list"
                else:
                    return None
            elif ch == curses.KEY_SF:  # Shift+Down: multi-select / unselect downward
                if self.pane == "list" and self.filtered:
                    self._shift_select(1)
            elif ch == curses.KEY_SR:  # Shift+Up: multi-select / unselect upward
                if self.pane == "list" and self.filtered:
                    self._shift_select(-1)
            elif ch == ord(" "):  # Space: toggle multi-select
                if self.pane == "list" and self.filtered:
                    nm = self.filtered[self.selected].name
                    if nm in self.marked:
                        self.marked.remove(nm)
                    else:
                        self.marked.add(nm)
                    self.selected = min(len(self.filtered) - 1, self.selected + 1)
                    self.detail_selected = 0
                    self.detail_scroll = 0
                    self.status_msg = f"{len(self.marked)} selected" if self.marked else "Selection cleared."
            elif ch in (9, curses.KEY_BTAB):
                cur = self.current()
                if self.pane == "list" and cur is not None:
                    if detail_targets(cur, self.sessions_by_ws.get(cur.name, [])):
                        self.pane = "detail"
                        self.detail_selected = 0
                        self.detail_scroll = 0
                    else:
                        self.status_msg = f"No subdirectories or sessions in {cur.name}"
                else:
                    self.pane = "list"
            elif ch in (curses.KEY_RIGHT, ord("l")) and self.pane == "list":
                cur = self.current()
                if cur is not None and detail_targets(cur, self.sessions_by_ws.get(cur.name, [])):
                    self.pane = "detail"
                    self.detail_selected = 0
                    self.detail_scroll = 0
            elif ch in (curses.KEY_LEFT, ord("h")) and self.pane == "detail":
                self.pane = "list"
            elif ch in (curses.KEY_DOWN, ord("j")):
                if self.pane == "detail":
                    cur = self.current()
                    if cur:
                        n_t = len(detail_targets(cur, self.sessions_by_ws.get(cur.name, [])))
                        self.detail_selected = min(max(0, n_t - 1), self.detail_selected + 1)
                elif self.filtered:
                    self.selected = min(len(self.filtered) - 1, self.selected + 1)
                    self.detail_selected = 0
                    self.detail_scroll = 0
            elif ch in (curses.KEY_UP, ord("k")):
                if self.pane == "detail":
                    self.detail_selected = max(0, self.detail_selected - 1)
                elif self.filtered:
                    self.selected = max(0, self.selected - 1)
                    self.detail_selected = 0
                    self.detail_scroll = 0
            elif ch == curses.KEY_NPAGE:
                if self.pane == "detail":
                    cur = self.current()
                    if cur:
                        n_t = len(detail_targets(cur, self.sessions_by_ws.get(cur.name, [])))
                        self.detail_selected = min(max(0, n_t - 1), self.detail_selected + 10)
                elif self.filtered:
                    self.selected = min(len(self.filtered) - 1, self.selected + 10)
                    self.detail_selected = 0
                    self.detail_scroll = 0
            elif ch == curses.KEY_PPAGE:
                if self.pane == "detail":
                    self.detail_selected = max(0, self.detail_selected - 10)
                elif self.filtered:
                    self.selected = max(0, self.selected - 10)
                    self.detail_selected = 0
                    self.detail_scroll = 0
            elif ch == ord("g"):
                if self.pane == "detail":
                    self.detail_selected = 0
                else:
                    self.selected = 0
                    self.detail_selected = 0
                    self.detail_scroll = 0
            elif ch == ord("G"):
                if self.pane == "detail":
                    cur = self.current()
                    if cur:
                        self.detail_selected = max(0, len(detail_targets(cur, self.sessions_by_ws.get(cur.name, []))) - 1)
                elif self.filtered:
                    self.selected = len(self.filtered) - 1
                    self.detail_selected = 0
                    self.detail_scroll = 0
            elif ch == ord("/"):
                self.pane = "list"
                self.searching = True
            elif ch == ord("f"):
                opts = ("all",) + STATES
                self.state_filter = opts[(opts.index(self.state_filter) + 1) % len(opts)]
                self.pane = "list"
                self.apply_filter()
            elif ch == ord("o"):
                opts = ("all", "human", "ai", "unknown")
                self.owner_filter = opts[(opts.index(self.owner_filter) + 1) % len(opts)]
                self.pane = "list"
                self.apply_filter()
            elif ch == ord("a"):
                self.show_non_repo_dirs = not self.show_non_repo_dirs
                self.pane = "list"
                self.apply_filter()
            elif ch == ord("A"):
                self.show_archived = not self.show_archived
                self.pane = "list"
                self.apply_filter()
                self.status_msg = f"Archived workspaces: {'shown' if self.show_archived else 'hidden'}"
            elif ch == ord("r"):
                cur = self.current()
                self.reload(keep_name=cur.name if cur else None)
                self.status_msg = "Refreshed."
            elif ch in (10, 13, curses.KEY_ENTER):
                cur = self.current()
                if cur:
                    if self.pane == "detail":
                        targets = detail_targets(cur, self.sessions_by_ws.get(cur.name, []))
                        if 0 <= self.detail_selected < len(targets):
                            return str(targets[self.detail_selected][2])
                    return str(cur.path)
            elif ch == ord("s"):
                cur = self.current()
                if cur:
                    nxt = EDITABLE_STATES[
                        (EDITABLE_STATES.index(cur.state) + 1) % len(EDITABLE_STATES)
                        if cur.state in EDITABLE_STATES
                        else 0
                    ]
                    save_manifest(
                        cur.path,
                        description=cur.description,
                        created_by=cur.created_by if cur.created_by in EDITABLE_OWNERS else "human",
                        state=nxt,
                        prs=cur.prs,
                    )
                    self.reload(keep_name=cur.name)
                    self.status_msg = f"{cur.name} -> {nxt}"
            elif ch == ord("e"):
                cur = self.current()
                if cur:
                    res = self._prompt_form(
                        stdscr,
                        f"Edit {cur.name}",
                        [
                            ("Description", cur.description, None),
                            ("State", cur.state if cur.state in EDITABLE_STATES else "active", list(EDITABLE_STATES)),
                            ("Owner", cur.created_by if cur.created_by in EDITABLE_OWNERS else "human", list(EDITABLE_OWNERS)),
                            ("PRs (comma-sep)", ", ".join(cur.prs), None),
                        ],
                    )
                    if res is not None:
                        prs = [p.strip() for p in res["PRs (comma-sep)"].split(",") if p.strip()]
                        save_manifest(
                            cur.path,
                            description=res["Description"],
                            created_by=res["Owner"],
                            state=res["State"],
                            prs=prs,
                        )
                        self.reload(keep_name=cur.name)
                        self.status_msg = f"Saved {cur.name}/workspace.json"
            elif ch == ord("n"):
                res = self._prompt_form(
                    stdscr,
                    "New Workspace",
                    [
                        ("Name", "", None),
                        ("Description", "", None),
                        ("State", "active", list(EDITABLE_STATES)),
                        ("Owner", "human", list(EDITABLE_OWNERS)),
                        ("Clone URL (opt)", "", None),
                    ],
                )
                if res and res["Name"]:
                    try:
                        urls = [res["Clone URL (opt)"]] if res["Clone URL (opt)"] else []
                        new_path = create_workspace(
                            res["Name"],
                            description=res["Description"],
                            owner=res["Owner"],
                            state=res["State"],
                            clone_urls=urls,
                            root=self.root,
                        )
                        self.reload(keep_name=new_path.name)
                        self.status_msg = f"Created {new_path.name}"
                    except ValueError as exc:
                        self.status_msg = f"Error: {exc}"
            elif ch in (ord("c"), curses.KEY_DC):
                if self.marked:
                    targets = [w for w in self.filtered if w.name in self.marked]
                else:
                    cur = self.current()
                    targets = [cur] if cur else []
                if targets:
                    deleted = self._modal_delete(stdscr, targets)
                    if deleted:
                        self.reload()
                        self.status_msg = f"Deleted {deleted} workspace{'s' if deleted != 1 else ''}."
                    else:
                        self.status_msg = "Deletion cancelled."


SHELL_SNIPPET = """# ws — workspace switcher wrapper
ws() {
  case "$1" in
    list|edit|sync|clean|init-feature|stage-prompt|graphify|init-shell|-h|--help)
      ws-cli "$@"
      return $?
      ;;
  esac
  local action
  action=$(ws-cli --cd-fd 3 "$@" 3>&1 1>&2)
  local rc=$?
  if [ $rc -eq 0 ] && [ -n "$action" ]; then
    case "$action" in
      RESUME:*)
        local rest="${action#RESUME:}"
        local sid="${rest%%:*}"
        local dir="${rest#*:}"
        [ -d "$dir" ] && cd "$dir" && copilot --resume "$sid"
        ;;
      FACTORY:*)
        local rest="${action#FACTORY:}"
        local stage="${rest%%:*}"
        local dir="${rest#*:}"
        local prompt
        prompt=$(ws-cli stage-prompt "$stage")
        [ -d "$dir" ] && cd "$dir" && copilot -i "$prompt"
        ;;
      *)
        [ -d "$action" ] && cd "$action" || return 1
        ;;
    esac
  fi
  return $rc
}
"""


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ws", description="Manage and switch ~/workspace feature projects.")
    p.add_argument("--cd-fd", type=int, default=None, help=argparse.SUPPRESS)
    sub = p.add_subparsers(dest="cmd")

    p_list = sub.add_parser("list", help="List workspaces")
    p_list.add_argument("--state", choices=("all",) + STATES, default="all")
    p_list.add_argument("--owner", choices=("all",) + OWNERS, default="all")
    p_list.add_argument("--all", action="store_true", help="Include non-repo directories")
    p_list.add_argument("--archived", action="store_true", help="Include archived workspaces from _shared/archive/workspaces/")
    p_list.add_argument("--size", action="store_true", help="Include disk usage column")
    p_list.add_argument("--json", action="store_true", dest="as_json")

    p_cd = sub.add_parser("cd", help="Switch to a workspace by exact or partial name")
    p_cd.add_argument("query")

    p_resume = sub.add_parser("resume", help="Switch to workspace and resume latest Copilot CLI session")
    p_resume.add_argument("query")

    p_stage = sub.add_parser("stage", help="Launch a Feature Factory stage in Copilot CLI")
    p_stage.add_argument("query")
    p_stage.add_argument("phase", choices=[s[0] for s in FACTORY_STAGES])

    p_sp = sub.add_parser("stage-prompt", help="Print the Copilot prompt for a factory stage")
    p_sp.add_argument("phase", choices=[s[0] for s in FACTORY_STAGES])

    p_initf = sub.add_parser("init-feature", help="Scaffold SPEC.md & PLAN.md in a workspace")
    p_initf.add_argument("query")

    p_gr = sub.add_parser("graphify", help="Manage shared base graphify graphs (_shared/graphify)")
    gr_sub = p_gr.add_subparsers(dest="gr_cmd", required=True)
    gr_sub.add_parser("list", help="List shared base graphify graphs")
    p_gr_save = gr_sub.add_parser("save", help="Save a repo's graphify-out/ as the shared base")
    p_gr_save.add_argument("repo_path")
    p_gr_seed = gr_sub.add_parser("seed", help="Seed graphify-out/ into a workspace or repo from shared base")
    p_gr_seed.add_argument("target")
    p_gr_seed.add_argument("--force", action="store_true", help="Overwrite existing graphify-out/")

    p_sync = sub.add_parser("sync", help="Sync GitHub PR URLs and merge states into workspace.json")
    p_sync.add_argument("name", nargs="?", default=None, help="Optional single workspace name")

    p_clean = sub.add_parser("clean", help="Archive docs and delete merged workspaces")
    p_clean.add_argument("--merged", action="store_true", help="Target all workspaces in merged state")
    p_clean.add_argument("--no-archive", action="store_true", help="Delete without archiving docs to _shared/archive/")

    p_reopen = sub.add_parser("reopen", help="Re-open an archived workspace (restore docs + re-clone & seed graphify)")
    p_reopen.add_argument("name", help="Archived workspace name")
    p_reopen.add_argument("--no-clone", action="store_true", help="Restore docs only without re-cloning repos")

    p_new = sub.add_parser("new", help="Create a new feature workspace")
    p_new.add_argument("name")
    p_new.add_argument("-d", "--description", default="")
    p_new.add_argument("--owner", choices=EDITABLE_OWNERS, default="human")
    p_new.add_argument("--state", choices=EDITABLE_STATES, default="active")
    p_new.add_argument("--clone", action="append", default=[], help="Git URL to clone into workspace")

    p_edit = sub.add_parser("edit", help="Edit workspace.json metadata")
    p_edit.add_argument("name")
    p_edit.add_argument("-d", "--description", default=None)
    p_edit.add_argument("--owner", choices=EDITABLE_OWNERS, default=None)
    p_edit.add_argument("--state", choices=EDITABLE_STATES, default=None)
    p_edit.add_argument("--pr", action="append", default=None)

    sub.add_parser("init-shell", help="Print bash shell wrapper function")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = workspace_root()

    if args.cmd == "init-shell":
        sys.stdout.write(SHELL_SNIPPET)
        return 0

    if args.cmd == "list":
        items = scan_workspaces(root)
        out = [
            w for w in items
            if (args.all or w.kind != "dir")
            and (args.archived or args.state in ("archived", "archive") or w.state not in ("archived", "archive"))
            and (args.state == "all" or w.state == args.state)
            and (args.owner == "all" or w.created_by == args.owner)
        ]
        sizes: dict[str, int] = {}
        if args.size:
            with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
                for w, sz in zip(out, pool.map(lambda item: dir_size_bytes(item.path), out)):
                    sizes[w.name] = sz
        if args.as_json:
            payload = []
            for w in out:
                d = w.to_dict()
                if args.size:
                    d["size_bytes"] = sizes.get(w.name, -1)
                payload.append(d)
            print(json.dumps(payload, indent=2))
            return 0
        for w in out:
            dirty = f"*{w.total_dirty}" if w.is_dirty else " "
            sz_col = f" {format_size(sizes.get(w.name, -1)):>6}" if args.size else ""
            print(
                f"{w.name:<34} {OWNER_BADGE.get(w.created_by, '--'):<2} "
                f"{STATE_BADGE.get(w.state, 'untracked'):<9} {dirty:<3}{sz_col} {w.display_date:<10} {w.description}"
            )
        return 0

    if args.cmd == "sync":
        items = [w for w in scan_workspaces(root) if w.repos]
        if args.name:
            items = [w for w in items if w.name == args.name]
            if not items:
                sys.stderr.write(f"ws: no git workspace named '{args.name}'\n")
                return 1
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda w: (w.name, *sync_workspace_prs(w)), items))
        for name, prs, pr_states, new_st in results:
            st_summary = ", ".join(f"{resolve_pr_link(u, [])[0]}:{pr_states.get(u, '?')}" for u in prs) or "-"
            print(f"{name:<34} {STATE_BADGE.get(new_st, 'untracked'):<9} {st_summary}")
        return 0

    if args.cmd == "graphify":
        if args.gr_cmd == "list":
            bases = list_graphify_bases(root)
            if not bases:
                print(f"No shared graphify bases in {graphify_store_dir(root)}")
                return 0
            print(f"{'REPO':<28} {'SIZE':>8}  UPDATED")
            print("-" * 50)
            for name, sz, dt in bases:
                print(f"{name:<28} {format_size(sz):>8}  {dt}")
            return 0
        if args.gr_cmd == "save":
            try:
                key, dst = save_graphify_base(Path(args.repo_path).expanduser(), root=root)
            except ValueError as exc:
                sys.stderr.write(f"ws graphify save: {exc}\n")
                return 1
            print(f"Saved shared graphify base '{key}' -> {dst}")
            return 0
        if args.gr_cmd == "seed":
            tpath = Path(args.target).expanduser()
            if tpath.is_dir() and (tpath / ".git").exists():
                info = inspect_git_repo(tpath)
                ok, msg = seed_graphify_repo(tpath, root=root, remote_slug=info.remote_slug, force=args.force)
                print(("Seeded: " if ok else "Skipped: ") + msg)
                return 0 if ok else 1
            items = scan_workspaces(root)
            q = args.target.lower()
            matches = [w for w in items if w.name.lower() == q] or [w for w in items if q in w.name.lower()]
            if len(matches) != 1:
                msg = f"no workspace matching '{args.target}'" if not matches else f"ambiguous: {', '.join(m.name for m in matches[:6])}"
                sys.stderr.write(f"ws graphify seed: {msg}\n")
                return 1
            seeded, skipped = seed_graphify_workspace(matches[0], root=root, force=args.force)
            for m in seeded:
                print(f"Seeded:  {m}")
            for m in skipped:
                print(f"Skipped: {m}")
            return 0

    if args.cmd == "stage-prompt":
        sys.stdout.write(FACTORY_PROMPTS[args.phase] + "\n")
        return 0

    if args.cmd == "init-feature":
        items = scan_workspaces(root)
        q = args.query.lower()
        matches = [w for w in items if w.name.lower() == q] or [w for w in items if q in w.name.lower()]
        if len(matches) != 1:
            msg = f"no workspace matching '{args.query}'" if not matches else f"ambiguous: {', '.join(m.name for m in matches[:6])}"
            sys.stderr.write(f"ws: {msg}\n")
            return 1
        w = matches[0]
        c_spec, c_plan = scaffold_factory_docs(w.path, name=w.name, description=w.description, jira_keys=extract_jira_keys(w))
        save_manifest(
            w.path,
            description=w.description,
            created_by=w.created_by if w.created_by in EDITABLE_OWNERS else "human",
            state=w.state if w.state in EDITABLE_STATES else "active",
            phase=w.phase or "spec",
        )
        print(f"{w.name}: SPEC.md={'created' if c_spec else 'exists'}, PLAN.md={'created' if c_plan else 'exists'}")
        return 0

    if args.cmd == "stage":
        items = scan_workspaces(root)
        q = args.query.lower()
        matches = [w for w in items if w.name.lower() == q] or [w for w in items if q in w.name.lower()]
        if len(matches) != 1:
            msg = f"no workspace matching '{args.query}'" if not matches else f"ambiguous: {', '.join(m.name for m in matches[:6])}"
            sys.stderr.write(f"ws: {msg}\n")
            return 1
        w = matches[0]
        scaffold_factory_docs(w.path, name=w.name, description=w.description, jira_keys=extract_jira_keys(w))
        save_manifest(
            w.path,
            description=w.description,
            created_by=w.created_by if w.created_by in EDITABLE_OWNERS else "human",
            state=w.state if w.state in EDITABLE_STATES else "active",
            phase=args.phase,
        )
        emit_action(f"FACTORY:{args.phase}:{w.path}", args.cd_fd)
        return 0

    if args.cmd == "resume":
        items = scan_workspaces(root)
        q = args.query.lower()
        matches = [w for w in items if w.name.lower() == q] or [w for w in items if q in w.name.lower()]
        if len(matches) != 1:
            msg = f"no workspace matching '{args.query}'" if not matches else f"ambiguous: {', '.join(m.name for m in matches[:6])}"
            sys.stderr.write(f"ws: {msg}\n")
            return 1
        ws_item = matches[0]
        sessions = load_recent_sessions(root).get(ws_item.name, [])
        if not sessions:
            sys.stderr.write(f"ws: no Copilot sessions found for '{ws_item.name}'\n")
            return 1
        emit_action(f"RESUME:{sessions[0][0]}:{ws_item.path}", args.cd_fd)
        return 0

    if args.cmd == "reopen":
        try:
            target, cloned, seeded, warns = reopen_archived_workspace(
                args.name, root=root, clone_repos=not args.no_clone, seed_graphify=True
            )
        except ValueError as exc:
            sys.stderr.write(f"ws: {exc}\n")
            return 1
        print(f"Re-opened {target}")
        if cloned:
            print(f"  Cloned:   {', '.join(cloned)}")
        if seeded:
            print(f"  Graphify: seeded {', '.join(seeded)}")
        for w_msg in warns:
            print(f"  Warning:  {w_msg}")
        emit_cd_path(target, args.cd_fd)
        return 0

    if args.cmd == "clean":
        items = scan_workspaces(root)
        targets = [w for w in items if w.state == "merged"] if args.merged else [w for w in items if w.state == "merged"]
        if not targets:
            print("No merged workspaces to clean.")
            return 0
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            sizes = dict(zip([w.name for w in targets], pool.map(lambda w: dir_size_bytes(w.path), targets)))
        total_b = sum(max(0, v) for v in sizes.values())
        print(f"Found {len(targets)} merged workspaces (~{format_size(total_b)} total):\n")
        deleted = 0
        for w in targets:
            safe, report = check_cleanup_safety(w)
            tag = "SAFE" if safe else "WARNING"
            print(f"=== {w.name} ({format_size(sizes.get(w.name, -1))}) [{tag}] ===")
            for line in report:
                print(f"  {line}")
            ans = input(f"Archive docs -> _shared/archive/ & DELETE '{w.name}'? [y/N]: ").strip().lower()
            if ans == "y":
                arch_dir, n_files = archive_and_delete_workspace(w.name, root=root, archive=not args.no_archive)
                deleted += 1
                arch_msg = f" (archived {n_files} doc(s) -> {arch_dir})" if arch_dir else ""
                print(f"  Deleted {w.name}{arch_msg}\n")
            else:
                print("  Skipped.\n")
        print(f"Deleted {deleted}/{len(targets)} workspaces.")
        return 0

    if args.cmd == "cd":
        items = scan_workspaces(root)
        q = args.query.lower()
        exact = [w for w in items if w.name.lower() == q]
        matches = exact or [w for w in items if q in w.name.lower()]
        if len(matches) == 1:
            emit_cd_path(matches[0].path, args.cd_fd)
            return 0
        if not matches:
            sys.stderr.write(f"ws: no workspace matching '{args.query}'\n")
            return 1
        sys.stderr.write(f"ws: ambiguous '{args.query}': {', '.join(m.name for m in matches[:8])}\n")
        return 1

    if args.cmd == "new":
        try:
            path = create_workspace(
                args.name,
                description=args.description,
                owner=args.owner,
                state=args.state,
                clone_urls=args.clone,
                root=root,
            )
        except ValueError as exc:
            sys.stderr.write(f"ws: {exc}\n")
            return 1
        emit_cd_path(path, args.cd_fd)
        return 0

    if args.cmd == "edit":
        try:
            path = validate_feature_name(args.name, root=root)
        except ValueError as exc:
            sys.stderr.write(f"ws: {exc}\n")
            return 1
        if not path.is_dir():
            sys.stderr.write(f"ws: workspace '{args.name}' does not exist\n")
            return 1
        existing = load_manifest(path) or {}
        save_manifest(
            path,
            description=args.description if args.description is not None else existing.get("description", ""),
            created_by=args.owner or existing.get("created_by", "human"),
            state=args.state or existing.get("state", "active"),
            prs=args.pr if args.pr is not None else existing.get("prs", []),
        )
        sys.stderr.write(f"Updated {path / 'workspace.json'}\n")
        return 0

    # Default: launch interactive TUI
    tui = WorkspaceTUI(root)
    action = curses.wrapper(tui.run)
    if action:
        emit_action(action, args.cd_fd)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
