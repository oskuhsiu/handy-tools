# cxa

`cxa` caches and switches file-based ChatGPT authentication for Codex CLI, and
provides a keyboard-driven editor for Codex settings. It never runs
`codex login` or `codex logout`, and it never reads, writes, or deletes Codex
session transcripts.

## Install

The launcher requires Python 3.10 or later. Link it from the repository root.

```shell
mkdir -p ~/.local/bin
ln -s "$(pwd)/cxa/cxa.py" ~/.local/bin/cxa
```

Make sure `~/.local/bin` is in `PATH`.

Private account snapshots are stored under `$CODEX_HOME/.cxa` (normally
`~/.codex/.cxa`). The directory and files use Unix modes `0700` and `0600`.

## Workflow

```shell
# Cache the account currently selected by Codex.
cxa add --alias personal

# Use the official Codex login flow yourself, then cache that account.
codex login
cxa add --alias work

cxa list
cxa switch personal
cxa switch work
```

Before switching, `cxa` checks for running Codex executables and shows their
executable names and process IDs. In an interactive terminal, it asks before
closing them and warns that closing a CLI process may interrupt active work. If
you accept, cxa asks the Codex desktop app to quit and sends a normal termination
signal to CLI/helper processes; it never force-kills them. The account switch is
cancelled if any detected Codex process stays open. Declining the prompt leaves
both the processes and account unchanged. Non-interactive runs stop and ask you
to close the listed processes manually.

This avoids clients keeping credentials in memory or refreshing `auth.json`
with the previous account. Reopen Codex after switching. The saved session files
remain in place and can be resumed after switching back.

## Commands

```shell
cxa add [--alias NAME]
cxa list [--refresh]
cxa switch SELECTOR
cxa remove SELECTOR
cxa remove --all --yes
cxa alias SELECTOR NAME
cxa alias SELECTOR --clear
cxa import FILE_OR_DIRECTORY [--alias NAME]
cxa export DIRECTORY [SELECTOR]
cxa clear [--yes]
cxa settings [--local]
cxa settings --update
```

A selector can be a list row, exact alias, exact email, or account ID prefix.
If one email has more than one ChatGPT workspace, assign aliases before
switching by email.

## Codex settings

`cxa settings` opens an interactive table for user settings in
`$CODEX_HOME/config.toml`. `cxa settings --local` targets
`<repository>/.codex/config.toml`; Codex loads repository settings only for
trusted projects.

```text
↑/↓       select a setting
Enter     toggle a boolean
←/→       cycle an option (including inherited/unset)
Tab       next category (Shift-Tab goes back)
/         type a filter; Enter applies and Esc cancels filter editing
x         clear the filter
s         save
r         restore values from when the screen opened
Esc       cancel unsaved edits or exit after a save
```

The Common category contains frequently changed settings and intentionally
overlaps the topic categories; each occurrence edits the same draft value.
Filters match setting keys, descriptions, types, and option values within the
current category. The table includes concrete boolean and option settings.
Model and reasoning choices come from the installed Codex CLI. Dynamic settings
that require a name, path, number, list, or table remain available through
`config.toml`.

The bundled setting catalog comes from Codex's official JSON Schema. Refresh it
after upgrading Codex:

```shell
cxa settings --update
```

Updating is explicitly opt-in. It downloads
`https://learn.chatgpt.com/docs/config-schema.json`, combines it with the
installed CLI's feature list, and caches the result under
`$CODEX_HOME/.cxa/settings-catalog.json`. Normal settings use does not download
the schema. Reads and writes go through a short-lived local
`codex app-server` stdio process; no settings are sent over the network.

## Usage data

`cxa list` reads only the latest usable rate-limit snapshot in local Codex
rollout files. It displays the five-hour and weekly remaining percentages, plus
the weekly reset time in the system's local timezone. Cached local and remote
windows are merged by duration so refreshing one window does not discard
another. Cached accounts show the last usage saved while they were active.
Missing data is shown as `unknown`.

`cxa list --refresh` is explicitly opt-in. It sends each cached access token
only to OpenAI's undocumented endpoint:

```text
GET https://chatgpt.com/backend-api/wham/usage
```

Undocumented endpoints can change without notice and may carry account or terms
of service risk. The default `list` command does not make network requests.

## Security notes

- Cached and exported auth files contain refresh tokens. Treat them as passwords.
- Export never writes credentials to stdout.
- Import, live auth, registry, and snapshot symlinks are rejected.
- `remove` and `clear` delete only cxa-managed snapshots. They leave the live
  `auth.json`, sessions, history, configuration, plugins, and skills untouched.
- ChatGPT accounts are identified by both user ID and account/workspace ID, not
  by email alone.

## Tests

Run the tests from the repository root. They use synthetic JWTs and temporary Codex homes.

```shell
python3 -m unittest discover -s cxa/tests -v
```
