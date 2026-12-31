# workspace-manager (`ws`)

Zero-dependency Python 3 terminal UI & CLI for managing feature-scoped multi-repo workspaces under `~/workspace/<feature>/<repo>`, paired with a Copilot CLI skill (`feature-workspace`) so AI sessions automatically keep `workspace.json` metadata up to date.

## Features

- **Split-pane TUI (`ws`)** — filter by name (`/`), state (`f`), owner (`o`), or non-repo dirs (`a`), and `cd` directly into any workspace or subdirectory (`Enter`).
- **Grouped right pane (`Tab`)** — browse **Git Repos** (with right-aligned clickable PR links & live status), **Logs**, **Directories**, and **AI Sessions** (hit `Enter` on any session to resume it in Copilot CLI).
- **Clickable OSC 8 links** — short clickable PR (`#42`) and Jira (`DEMO7-101`) hyperlinks that work natively over SSH (`Ctrl+Click` / `Cmd+Click`), plus `[p]` to copy URLs via OSC 52.
- **Live PR sync (`[u]` / `ws sync`)** — queries `gh` to populate PR URLs & `OPEN`/`DRAFT`/`MERGED` states and auto-marks workspaces `merged` once all PRs are merged.
- **Archive-on-cleanup & browsable history (`Del` / `[c]` / `[C]` / `ws clean --merged`, toggle with `[A]` / `ws list --archived`, re-open with `[U]` / `ws reopen <name>`)** — checks `git status`, stashes, disk usage, and `gh` PR status, archives uncommitted docs (`workspace.json` stamped `state: "archived"` + recorded repo URLs/branches, `SPEC.md`, `PLAN.md`, `HANDOFF.md`, loose text docs, and non-git `docs/`/`notes*`) to `_shared/archive/workspaces/<name>/`, and deletes git checkouts & logs. Archived workspaces are hidden by default and can be toggled on with `[A]` (or `State[f]: archived`) to browse past specs/plans or re-opened with `[U]` / `ws reopen <name>` (restoring docs, re-cloning repos, and seeding Graphify).
- **Quick log viewer (`[L]`)** — opens the newest file in `<feature>/logs/` with `less +F`.
- **Feature Factory (`[F]` / `[m]` / `[M]` / `ws stage`)** — tracks `SPEC.md` (requirements & measurable acceptance criteria) + `PLAN.md` (repo task checklist, detours, verification evidence), renders a live progress bar in the right pane, and launches stage-specific Copilot CLI sessions (`spec` → `plan` → `build` → `verify` → `review`).
- **Shared Graphify base (`[K]` / `ws graphify`)** — stores one reusable `graphify-out/` per repo under `_shared/graphify/<repo>/` and copies it into new checkouts on `ws new` (rewriting `.graphify_root` + adding `graphify-out/` to `.git/info/exclude`) so `/graphify query` is instant and `/graphify --update` never overwrites other features.

## Install

Requires Python 3.10+ (`curses` stdlib) and `git` (`gh` optional for PR sync/cleanup).

```bash
git clone git@github.com:morapet/workspace-manager.git ~/workspace/tools/ws
~/workspace/tools/ws/install.sh
source ~/.bashrc
```

## Usage

```bash
ws                                        # launch interactive TUI
ws cd <partial-name>                      # jump directly to a workspace
ws new <name> -d "desc" --clone <git-url> # scaffold workspace + logs/ + workspace.json
ws sync [name]                            # sync PR URLs & merge states via gh
ws list [--state active] [--size] [--json]
ws resume <partial-name>                  # cd + resume latest Copilot CLI session
ws clean --merged                         # interactive safe cleanup of merged workspaces
```

### TUI Keybindings

| Key | Action |
|---|---|
| `j` / `k` / `↑` / `↓` | Move selection |
| `Tab` / `→` / `←` | Switch focus between workspace list and right pane |
| `Enter` | `cd` into selected workspace / repo / dir, or resume selected AI session |
| `/` | Live search |
| `f` / `o` / `a` | Filter by state / owner (`me`/`ai`) / toggle non-repo dirs |
| `u` | Sync PR URLs & statuses via `gh` |
| `F` | Open Feature Factory modal (launch `spec`/`plan`/`build`/`verify`/`review` in Copilot) |
| `m` / `M` | Edit `PLAN.md` / `SPEC.md` in `$EDITOR` |
| `p` | Copy/open PR URL (OSC 52 over SSH) |
| `R` | Resume Copilot CLI session |
| `L` | Tail newest file in `logs/` (`less +F`) |
| `d` | Show disk usage column |
| `n` / `e` / `s` | New workspace / edit `workspace.json` / cycle state |
| `Shift+↑` / `Shift+↓` / `Space` | Multi-select / unselect workspaces (`Esc` clears) |
| `Del` / `c` / `C` | Delete selected (`[y/N]` for `merged`; typed confirm otherwise) / batch-clean all `merged` |
| `q` | Quit |

## Configuration

| Env var | Default | Description |
|---|---|---|
| `WS_ROOT` | `~/workspace` | Root directory for feature workspaces |
| `WS_JIRA_URL` | Unset | Your Jira base URL; issue keys display as plain text when unset |
| `WS_REPO_PREFIXES` | Unset | Comma-separated project prefixes to remove from clone directory names (e.g. `DEMO7,ACME`) |

## `workspace.json` Schema

Each feature directory stores its metadata at `~/workspace/<feature>/workspace.json` (maintained automatically by the included `skills/feature-workspace/SKILL.md` Copilot skill):

```json
{
  "description": "Short summary of what this workspace is for",
  "created_by": "ai",
  "state": "active",
  "prs": ["https://github.com/example-org/example-repo/pull/123"],
  "pr_states": {},
  "created_at": "2026-12-11T00:00:00Z",
  "updated_at": "2026-12-11T00:00:00Z"
}
```

## Tests

```bash
python3 -m unittest discover -s ~/workspace/tools/ws -v
```

## License

MIT; see [LICENSE](LICENSE). This local preparation does not establish authorization
to redistribute the original repository.
