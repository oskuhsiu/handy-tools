# hd-workflow

`hd` is a small workflow helper for **Herdr + Git worktree** development.

It treats a development context as:

```text
Git checkout / worktree
+ Herdr workspace
+ reusable Herdr layout
```

Current version: **0.7.4**

## Install

Requirements:

- `git`
- `herdr`
- `jq`
- `python3`

```bash
mkdir -p ~/.local/bin
cp hd ~/.local/bin/hd
chmod +x ~/.local/bin/hd
```

Make sure `~/.local/bin` is in `PATH`.

## Commands

```bash
hd [--layout NAME]
hd new <branch> [--base REF] [--layout NAME] [--no-open]
hd open <branch> [--layout NAME]
hd list [--json]
hd close [-y|--yes]
hd remove [branch|path]
hd rm [branch|path]
hd layout save [name]
hd layout init [name]
hd doctor
```

### Mental model

```text
hd
→ ensure/focus the current checkout in Herdr

hd new <branch>
→ create a Git worktree + Herdr workspace

hd new <branch> --no-open
→ create the Git worktree but leave its Herdr workspace closed

hd open <branch>
→ open an existing Git worktree in Herdr

hd close
→ close the current Herdr workspace; keep the Git checkout
```

`hd remove` and `hd rm` remove a linked worktree and **keep the Git branch**.

## Worktree behavior

```bash
hd new feature/login --base main
```

- branch missing → create branch + worktree
- branch exists but has no worktree → create worktree from existing branch
- branch already has a worktree → refuse and suggest `hd open`

By default, `hd new` lets Herdr create the checkout, applies the selected layout, and focuses the new workspace.

### Create a worktree without leaving a workspace open

For agents or batch workflows that should prepare checkouts without filling the Herdr sidebar:

```bash
hd new agent/task-a --no-open
hd new agent/task-b --no-open
hd new agent/task-c --no-open
```

`--no-open` still delegates worktree creation to Herdr, so Herdr's configured worktree path and branch/path rules remain authoritative. The workspace is created with `--no-focus` and immediately closed after the checkout is ready, leaving the Git worktree intact.

Later, open only the checkout you actually want to work in:

```bash
hd open agent/task-b
```

`--layout` cannot be combined with `--no-open`, because no layout is applied to a workspace that is immediately closed.

```bash
hd new feature/login --no-open --layout review
# ERROR
```

## Opening an existing worktree

```bash
hd open feature/login
```

- existing worktree → open/focus it in Herdr
- no worktree → refuse and suggest `hd new`

## Listing worktrees and agents

`hd list` shows each checkout, its Herdr workspace state, and the agents reported by Herdr.

```text
BRANCH                       HERDR    AGENT                        PATH
main                         open     Codex:working                /repo
feature/login                closed   -                            /worktrees/login
```

Multiple agent statuses appear as a comma-separated list. In the `AGENT` column, `-` means no agents were reported and `?` means the state is unavailable.

`hd list --json` returns `schema_version: 1` and a `worktrees` array. Each entry includes `branch`, `path`, `primary`, `herdr` (`open`, `closed`, or `unknown`), `workspace_id`, `agents_known`, and `agents`. Each agent includes `pane_id`, `agent`, `display_agent`, and `status`. Check `agents_known` before treating an empty array as evidence that no agents are running.

## Layouts

Layout lookup order:

```text
1. <primary-repo>/.herdr/layouts/<name>.json
2. ~/.config/herdr/layouts/<name>.json
```

Save the current Herdr tab as a global layout:

```bash
hd layout save dev
```

Create a repo-local copy from the global layout:

```bash
hd layout init dev
```

This creates:

```text
<primary-repo>/.herdr/layouts/dev.json
```

and adds this rule to the repo-root `.gitignore` when needed:

```gitignore
.herdr/
```

The repo-local layout is intentionally machine-local and is not meant to be committed.

### Layout JSON format

A layout is a recursive tree with two node types:

```text
pane
split
```

The root can be either one pane or a split containing more panes/splits.

#### Pane node

Common fields:

| Field | Required | Meaning |
| --- | --- | --- |
| `type` | yes | Must be `"pane"`. |
| `label` | no | Human-readable pane label. |
| `cwd` | no | Working directory used when Herdr creates the pane. `hd` rewrites pane `cwd` to the active repo/worktree root when applying a layout. |
| `command` | no | Command to launch, represented as an **argv array**. |
| `env` | no | Environment variables for the launched process as a JSON object. |
| `pane_id` | no | Runtime Herdr pane id. It is session-specific; `hd layout save` removes it. |

Minimal pane:

```json
{
  "type": "pane",
  "label": "shell"
}
```

Run Codex automatically:

```json
{
  "type": "pane",
  "label": "agent",
  "command": ["codex"]
}
```

Run keifu automatically:

```json
{
  "type": "pane",
  "label": "git",
  "command": ["keifu"]
}
```

`command` is an argv array, not a shell command string. Arguments are separate elements:

```json
{
  "type": "pane",
  "label": "tests",
  "command": ["gradle", "test"]
}
```

If shell syntax is intentionally required, invoke a shell explicitly:

```json
{
  "type": "pane",
  "label": "tests",
  "command": ["sh", "-c", "just test && echo done"]
}
```

Environment variables:

```json
{
  "type": "pane",
  "label": "agent",
  "command": ["codex"],
  "env": {
    "HD_ROLE": "agent"
  }
}
```

#### Split node

Common fields:

| Field | Required | Meaning |
| --- | --- | --- |
| `type` | yes | Must be `"split"`. |
| `direction` | yes | `"right"` or `"down"`. |
| `ratio` | yes | Split ratio for the first child, for example `0.65`. |
| `first` | yes | First child node (`pane` or another `split`). |
| `second` | yes | Second child node (`pane` or another `split`). |

Example:

```json
{
  "type": "split",
  "direction": "right",
  "ratio": 0.65,
  "first": {
    "type": "pane",
    "label": "agent",
    "command": ["codex"]
  },
  "second": {
    "type": "split",
    "direction": "down",
    "ratio": 0.7,
    "first": {
      "type": "pane",
      "label": "git",
      "command": ["keifu"]
    },
    "second": {
      "type": "pane",
      "label": "shell"
    }
  }
}
```

Visually this represents roughly:

```text
┌────────────────────────────┬───────────────────┐
│                            │                   │
│          codex             │      keifu        │
│                            │                   │
│                            ├───────────────────┤
│                            │      shell        │
└────────────────────────────┴───────────────────┘
```

When `hd` applies the layout, every pane's `cwd` is rewritten to the active checkout/worktree root. The layout therefore describes **structure and startup behavior**, not a hard-coded project path.

Herdr's declarative layout restore can recreate structure, labels, cwd, env, and optional argv commands. It does not restore live PTYs, scrollback, or already-running processes.

## Closing a Herdr workspace

From inside a Herdr workspace:

```bash
hd close
```

`hd close` keeps the Git checkout. It identifies the workspace before asking for confirmation. Press **`y` or `Y` once** to confirm. Any other key cancels.

`hd` first checks the current Herdr pane when `HERDR_PANE_ID` is available. In a Codex shell, it then looks for a unique pane matching `CODEX_THREAD_ID`. If that fails, it looks for a unique Codex pane whose foreground or pane directory is under the current Git root. If the caller remains ambiguous, `hd` stops. Outside Codex, it can validate `HERDR_WORKSPACE_ID` or match a unique workspace by directory.

After confirmation, `hd` closes other Codex panes in the selected workspace before asking Herdr to close the workspace. The calling pane stays open until Herdr closes the workspace. A cleanup error stops the workspace close.

If Herdr requires closing a whole worktree group, `hd` asks for a second confirmation. **Cancelling at the second prompt leaves previously closed Codex panes closed.** Both `hd close -y` and `hd close --yes` skip both prompts, including group confirmation.

Equivalent raw Herdr command:

```bash
herdr workspace close <workspace_id>
```

For a whole group:

```bash
herdr workspace close <workspace_id> --group
```

The default TUI key is:

```text
prefix + Shift+D
```

To actually delete a linked Git checkout, use `hd rm` instead. `hd close` never removes a Git worktree.

## Removing a worktree

```bash
hd remove feature/login
```

`hd remove` and its alias `hd rm` accept a branch or a checkout path. Omit the argument to select a linked worktree interactively.

Before removing the checkout, `hd` saves files from its top-level `plan/` and `plans/` directories in the primary checkout. The archive uses the worktree directory name, even when the branch name differs. The example below uses a checkout named `login-test`.

| Worktree | Primary checkout |
| --- | --- |
| `plan/notes.md` | `plan/login-test/notes.md` |
| `plans/auth/tickets/01.md` | `plans/login-test/auth/tickets/01.md` |

`hd` moves untracked files, including ignored files, and copies clean tracked files. Pending tracked changes, unrelated untracked files, or conflicting archive paths stop removal. `hd` never uses `--force`. If Git or Herdr fails after archiving, saved files remain in the primary checkout. You can retry after resolving the error.

To include another top-level directory, add its name to `WORKTREE_ARCHIVE_DIRS` in `hd` before installing.

If checkout files remain after Git removes the worktree registration, `hd rm` reports the remaining path and exits with an error. `hd list` shows worktrees that are still registered with Git.

## Checking Herdr compatibility

`hd doctor` checks dependencies, socket location, layouts, and stale worktree metadata. It also checks for Herdr's `pane list`, `pane current`, `pane close`, `workspace close`, and `worktree create/open/remove` commands. When Herdr exposes its API schema, `hd` checks `layout.apply` and `layout.export`. Missing dependencies or capabilities cause a nonzero exit. If the schema is unavailable, the layout checks report `unknown`.

## Herdr layout API

`hd` uses `layout.export` to save layouts and `layout.apply` to bootstrap panes.

For `layout.apply`, `hd` targets the existing tab with **`tab_id` only**; it does not send `workspace_id` at the same time.

## Suggested Herdr config

```toml
[worktrees]
directory = "~/Projects/.worktrees"
```
