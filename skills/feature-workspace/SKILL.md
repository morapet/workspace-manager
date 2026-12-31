---
name: feature-workspace
description: Manage local feature workspaces and repository checkouts. Use before cloning repositories, starting feature work, choosing working directories, running local tests or dev environments, or cleaning up merged features. Always use ~/workspace/<feature>/<repo>, store local run logs in ~/workspace/<feature>/logs/, never Git worktrees, and remove feature checkouts after the entire feature is merged.
---

# Feature workspaces

## Layout and checkout

- Start every feature under `~/workspace/` , regardless of the current directory. Use `~/workspace/<feature-name>/` as the feature root.
- Choose a short, descriptive feature directory name, using an issue identifier when available. Keep it a single path component; reject empty names, `.` and `..`, path separators, and names escaping the workspace root.
- Clone each required repository into its own directory under the feature root: `~/workspace/<feature-name>/<repo-name>/`.
- Always normalize local clone directory names to lowercase kebab-case. Split CamelCase words before lowercasing: `TaskService` becomes `task-service`. Set `WS_REPO_PREFIXES` to remove optional project or organization prefixes.
- Use the normalized name as the explicit destination of `git clone`, for example `git clone <TaskService-url> task-service`. Keep the actual remote repository name and URL unchanged. If normalized names collide within a feature, ask for distinct lowercase, prefix-free names before cloning.
- Multiple repositories may share the same feature root. Different features use independent clones, even when they involve the same repository.
- Never create or use Git worktrees. Use ordinary, independent `git clone` checkouts and branches instead.
- Before reusing an existing directory, verify its repository identity, feature branch, and working-tree state. Do not overwrite another feature's work or reset existing changes.
- Keep feature-specific artifacts, measurements, and backups inside the feature root, not in `/tmp`. Explain that they will be removed with the completed feature; preserve anything the user needs elsewhere before cleanup.
- Run all feature commands from the appropriate repository directory under this layout. Do not modify or relocate unrelated checkouts merely because they exist elsewhere.

Example:

```text
~/workspace/
  task-timeout-fix/
    workspace.json
    logs/
    task-service/
    cache-client/
  batch-api/
    workspace.json
    task-service/
```

## Workspace metadata (`workspace.json`)

- Maintain a `workspace.json` file at `~/workspace/<feature-name>/workspace.json` for every feature workspace.
- Create it when starting a feature and update `state`, `prs`, and `updated_at` as work progresses (e.g., when opening PRs or pausing).
- Schema:

```json
{
  "description": "Short summary of what this workspace is for",
  "created_by": "ai",
  "state": "active",
  "phase": "build",
  "prs": [],
  "pr_states": {},
  "created_at": "2026-12-11T00:00:00Z",
  "updated_at": "2026-12-11T00:00:00Z"
}
```

- Allowed `created_by` values: `"ai"`, `"human"`.
- Allowed `state` values: `"active"`, `"review"`, `"paused"`, `"merged"`, `"archive"`.
- Allowed `phase` values: `"spec"`, `"plan"`, `"build"`, `"verify"`, `"review"`, `"merged"`.
- Keep non-feature persistent directories (backups, shared tools, perf archives) under `~/workspace/_shared/` so top-level entries stay focused on features.

## Feature Factory (`SPEC.md` & `PLAN.md`)

- For non-trivial features, maintain `SPEC.md` (problem statement, Jira keys, measurable acceptance criteria, out-of-scope) and `PLAN.md` (ordered `- [ ]` / `- [x]` repo tasks, `## Detours & Side Investigations`, and `## Verification & Evidence` referencing `logs/`) in `~/workspace/<feature-name>/`.
- When entering an existing feature workspace, read `SPEC.md` and `PLAN.md` first if present. Update checkboxes, active detours, verification measurements, and `workspace.json` `phase` as work progresses.

## Shared Graphify Knowledge Graphs

- Shared base graphs live under `~/workspace/_shared/graphify/<normalized-repo-name>/graphify-out/`.
- Immediately after cloning a repository into `~/workspace/<feature-name>/<repo-name>/`, seed its local `graphify-out/` from the shared base (if available) via `ws graphify seed <repo-path>` (which copies the base, rewrites `.graphify_root`, and adds `graphify-out/` to `.git/info/exclude`). Never symlink `graphify-out/` across features so `/graphify --update` stays isolated per feature.
- After building or refreshing a clean base graph on a main/release checkout, promote it with `ws graphify save <repo-path>`.

## Local test and development logs

- Always store logs for local runs, including unit/integration tests, performance tests, and development environments, under `~/workspace/<feature-name>/logs/`, shared by all repositories in the feature.
- Create the logs directory before starting a run. Capture both stdout and stderr, including startup output and failures; terminal or tool-session output alone is not sufficient.
- Use a unique, descriptive filename or run subdirectory identifying the repository or service, run type, and timestamp. Never overwrite logs from earlier runs.
- Configure application, container, and test-runner log destinations under this directory too. Do not leave run logs in `/tmp`, repository directories, or unrelated shared locations.
- When streaming output with `tee`, enable `set -o pipefail` so logging does not hide a failed command. For background processes, redirect both output streams to a log file under this directory.
- Treat logs as feature artifacts during cleanup: preserve any requested logs outside the feature root before removing the completed feature.

## Completion and cleanup

- After the entire feature is merged, archive uncommitted top-level docs (`workspace.json`, `SPEC.md`, `PLAN.md`, `HANDOFF.md`, loose `*.md`/`*.txt`, and non-git `docs/`/`notes*`) into `~/workspace/_shared/archive/workspaces/<feature-name>/`, then remove its local repository checkouts, logs, and feature directory. Do not clean up merely because one repository or one PR has merged.
- Identify every participating repository and feature PR, including dependent PRs. Verify their merge status through the hosting service, for example `gh pr view <pr> --repo <owner/repo> --json state,mergedAt,url`. A closed, unmerged PR does not count as merged. If the feature's scope or merge status cannot be established, stop cleanup and ask the user.
- Before deletion, inspect every checkout for staged, unstaged, untracked, and ignored files, stashes, and local-only branches or commits. Refresh remote refs when necessary to establish what is preserved remotely. Squash and rebase merges may change commit IDs: use PR merge evidence rather than assuming an ancestry mismatch means unmerged work.
- Do not discard local-only work, unrelated branches, artifacts, or backups without the user's explicit approval. Preserve requested items outside the feature root before removing it. If safety cannot be established, leave the feature in place and explain the blocker.
- Resolve and inspect the exact feature path before deleting anything. It must be a named, direct child of the resolved `~/workspace/` root, never the workspace root, home directory, filesystem root, or an unrelated directory. Reject symlinked feature roots or checkout paths that resolve outside the feature root.
- Stop only processes known to belong to this feature, by their specific process IDs, and leave the feature directory before removing it.
- Delete only explicitly resolved, inspected paths for this completed feature. Never use wildcard cleanup, broad recursive deletion, or deletion of `~/workspace/` itself.
- Confirm that the feature directory is gone. Leave other feature directories untouched.
