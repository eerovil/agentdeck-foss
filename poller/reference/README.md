# The AgentDeck Reference Poller Project

> **Cards are gone (#3732).** The poller holds no cards and runs no workers: the deck runs every
> Work (ADR 0008). A wake is the project's housekeeping — extensions and the issues they propose,
> the deck's bug reports, scheduled tasks and health. The card-era sections of this page (work
> starting, shipping, workspaces and `worker-control`) went in #3741.

This directory is the canonical example a fresh operator copies (#183). It contains the two files
a Poller Project is made of, and nothing else — the engine, the loop that runs it and the
extension programs all live in AgentDeck and are never copied into a
project. (Extensions only became true of that sentence in #377: before it, they were findable
only under a project's own checkout, so every project but this one had to vendor a copy. Point
`overlay.paths.extensions` at this repo's `poller/extensions` folder.)

| File | What it is |
| --- | --- |
| `poller.toml` | The **Poller Manifest**: portable, committed, readable. Names the board and repos semantically, states the rules, and carries one block per enabled extension. No secrets, no machine paths, no GitHub node ids. |
| `overlay.example.toml` | A template for the **Host Overlay**: credentials, the agent account, and paths. The real file is machine-local and never committed. |

## Bringing it up

For one repository, `uv run agentdeck-init` does all of this for you. By hand:

```sh
# 1. make the project's folder and fill in this machine's half
mkdir -p ~/.local/share/agentdeck/poller/instances/agentdeck
cp poller/reference/overlay.example.toml \
   ~/.local/share/agentdeck/poller/instances/agentdeck/overlay.toml
$EDITOR ~/.local/share/agentdeck/poller/instances/agentdeck/overlay.toml

# 2. check both files offline: no network, no credentials, every problem at once
scripts/poller_engine.py inspect \
  --manifest poller/reference/poller.toml \
  --overlay ~/.local/share/agentdeck/poller/instances/agentdeck/overlay.toml

# 3. check the deck's GitHub login for the owner, and add the labels the project needs
scripts/poller_engine.py set-up \
  --manifest poller/reference/poller.toml \
  --overlay ~/.local/share/agentdeck/poller/instances/agentdeck/overlay.toml

# 4. turn it on: link the settings file into the folder
ln -s "$PWD/poller/reference/poller.toml" \
  ~/.local/share/agentdeck/poller/instances/agentdeck/poller.toml
```

Step 4 is the switch: the services process (`agentdeck-services`) visits every folder that has both
files, and starts with this one within about two minutes. From then on the project files real issues
for whatever its extensions and timed tasks find. Step 3 only ever adds what is missing, so running
it again is harmless.

## How work starts

Label an issue with the ownership label (`agent` or `claude`, as `ownership_label` lists) and the
deck starts its Work; comment `/claude <what you want done>` on it to steer that Work. The poller
plays no part in either: see the Work-first dashboard in
[web UI live updates](../../.claude/codebase/web-ui-live-updates.md). What the wake still opens —
an extension's proposal, a scheduled task's run, a bug report — it opens already labelled, so the
deck starts those Works the same way.

## Changing the settings

Edit the settings file the link points at. The next visit uses it; there is no copy to update and
nothing to approve (#6096). Settings that do not load stop that one project, and the Pollers page
says what is wrong. Run step 2 first to see it before that, and step 3 after adding a label or an
issue repository.

## What lives in the instance directory

Everything a running instance owns is under `~/.local/share/agentdeck/poller/instances/<id>/`,
made in step 1 and never shared with another instance:

- `poller.toml` — a link to the settings file the project is written in.
- `overlay.toml` — the machine-local Host Overlay: credentials, the agent account, and paths.
- `state.json` — the durable engine state, with its last-valid `.bak` and its transaction `.lock`
  beside it.
- Leftovers nothing reads any more, safe to delete: `binding.json`, `activation.json`, `current` and
  `generations/` (the approved copies, gone in #6096; make sure `poller.toml` does not still point
  into them), `dispatch-acks/`, `dispatch-deferrals/`, `review-verdicts/`,
  `ownership.json`, `turn-watch/`, `turn-ends/`.
- `canary-evidence.json` — written by `scripts/poller_canary.py` and the acceptance artifact for
  #115: it records what each capability was judged on, and a step with no positive evidence is
  recorded as `unknown` rather than as a pass.

## A board, or none

`project_number = 0` is a deliberate placeholder: the offline check refuses it. Either:

- **Leave `[board]` out** and put its `org` and label settings at the top level. That is how a
  manifest says it has no board. A deck speaking as the GitHub App needs this for a personal
  account, whose boards an App cannot reach.
- **Use an organization board**, with its number from the URL. This makes one with the right columns,
  keeps the columns an existing one has, and prints the number:

  ```sh
  python3 scripts/create_poller_board.py --owner <organization> --title "My Poller"
  ```

  Creating a board needs a login with the `project` scope (`gh auth refresh -s
  project,read:project`).

## Watching it run

Do not run the engine's `cycle` by hand to try things: it files real issues. The loop's lines are
in the services journal, each opening with the project's name:

```sh
journalctl --user -u agentdeck-services -f
```

Every wake also writes a health record to the project's state, and that record is what the Pollers
page shows (#107). A visit missed while the host was down is not replayed; the next one carries on.

## Why the Reference Project runs the full preset

It exists to demonstrate every capability, so work control, guarded release, merge review,
deployment observation and artifacts are all on (#113); the deck reads them for its Works.
`screenshots` is the one extension it enables. `sentry-autofix` is left out: it needs a Sentry
organization and token this project does not have. The extension is shipped and contract-tested
regardless — enabling it is a per-project choice.
