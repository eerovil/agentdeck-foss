# Connecting AgentDeck to GitHub

AgentDeck reads issues and pull requests, starts a Work for each issue you label, and posts
back as it goes. It never uses your personal `gh` login for that: every repository owner is
mapped to an identity of its own, and an owner with none is refused. This page sets that up.

`agentdeck-init` does steps 1 to 3 for one repository: it creates the
App through GitHub's App-manifest flow, writes the file in step 2 and a board-less poller
project. Use this page for an organization board, more repositories, or webhooks.

## 1. Create a GitHub App for your deck

Create your own App: GitHub → Settings → Developer settings → GitHub Apps → New GitHub App.
Your App's key stays with you, its rate limit is yours, and its webhooks come to you.

- **Homepage URL:** anything, for example your fork's address.
- **Webhook:** off for now; step 4 turns it on if you want it.
- **Repository permissions:** Contents, Issues and Pull requests: read and write. Actions,
  Checks, Commit statuses and Metadata: read only. Leave **Workflows** at No access: with it an
  agent could change a CI file on its own branch and run code with the repository's secrets.
  A deck with a reviewer also shows each review as a GitHub check, which needs Checks at read
  and write; refused, the deck logs it once an hour and goes on without the check.
- **Organization permissions** (only if you will use an organization Project board):
  Projects, read and write.
- **Where can this App be installed:** only on this account.

Create it. Note the App ID and the slug (the last part of the App's public URL), and
generate a private key. Save the key as `~/.config/agentdeck/github-app.pem`, readable
only by you (`chmod 600`).

Install the App (its page → Install App) on your personal account, your organization, or
both. Choose **Only select repositories** and pick the ones the deck should work on, never
"All repositories": `agentdeck-init` refuses an installation that takes them all. Open each
installation's settings page; the number at the end of its URL is the installation ID.

On an organization, also protect the branch that deploys: a branch ruleset with **Restrict
updates**, with the people who merge by hand (and your own deck's App, if it should merge) on its
bypass list. An App can merge any pull request it can push to, and the ruleset is what stops it.

## 2. Tell the deck which owner uses which identity

`~/.config/agentdeck/github-authority.toml`:

```toml
[owners]
your-login = "app:your-login"
your-org = "app:your-org"

[app]
app_id = 123456
slug = "your-app-slug"
private_key_file = "~/.config/agentdeck/github-app.pem"
installations = { your-login = 11111111, your-org = 22222222 }
```

Check it with `agentdeck github-account show` and `agentdeck github-account prove`. The
proof reads each installation's repositories and fails loudly on anything it cannot reach.
An owner that is not listed is refused, with this file named in the refusal.

An App works on repositories under a personal account as well as an organization's. The one
thing it cannot reach is a **Project board owned by a personal account**. A poller for
personal repositories runs without a board: Works start from the issues you label.
Organization boards work.

## 3. Start a poller for a project

A poller watches one project's repositories and starts Works. Copy the example project in
`poller/reference/` and follow its README:

```sh
python3 scripts/install_poller_host.py --instance my-project
cp poller/reference/overlay.example.toml \
   ~/.local/share/agentdeck/poller/instances/my-project/overlay.toml
$EDITOR ~/.local/share/agentdeck/poller/instances/my-project/overlay.toml
scripts/poller_engine.py inspect --manifest poller/reference/poller.toml \
  --overlay ~/.local/share/agentdeck/poller/instances/my-project/overlay.toml
```

The example deliberately refuses to activate until you set `board.project_number` to your
organization board's number (the number in its URL). For repositories under a personal
account, which an App cannot give a board, leave the `[board]` table out and move its `org`
(your login) and its label settings to the top level: that absence is how a manifest says it
has no board, and the poller then keeps each card's status in a `status:*` label on its issue.

The poller only watches. The **Work Controller** starts the agents, has their pull requests
reviewed and merges them, so also list each repository under `[work_controller]` in
`~/.config/agentdeck/config.toml` (`config.example.toml` has a block to copy) and run
`systemctl --user restart agentdeck-services agentdeck`. Without it **New work** only files an
issue.

With that alone, the poller notices new issues, labels and reviews on its timer: a few
minutes after they happen.

## 4. Optional: webhooks, for changes within seconds

GitHub can tell the deck about each change at once, but it needs an address on the
internet, and the deck itself must never be on the internet (it has no login).
`scripts/webhook_gateway.py` is the one piece that is: it checks GitHub's signature on each
delivery and forwards only those to the deck over your private network.

Pick a long random secret and give it to both halves as `AGENTDECK_WEBHOOK_SECRET` (in the
deck's systemd unit, and in the gateway's environment). Then run the gateway where GitHub
can reach it. You do not need a server for this:

- **Tailscale Funnel** (if you already reach the deck over Tailscale): run the gateway on
  the deck's own machine and publish only its port.

  ```sh
  AGENTDECK_WEBHOOK_SECRET=... python3 scripts/webhook_gateway.py \
      --port 8090 --target http://127.0.0.1:8756 &
  tailscale funnel --bg --https=8443 http://127.0.0.1:8090
  ```

  Funnel can publish ports 443, 8443 and 10000 only.
- **Cloudflare Tunnel**: the same idea with a Cloudflare account and a domain of yours.
- **A small server** you already have: run the gateway there with `--target` set to the
  deck's address on your private network.

In the App's settings, turn the webhook on, set its URL to the public address followed by
`/github/webhook` (for example `https://your-machine.your-tailnet.ts.net:8443/github/webhook`)
and the same secret, and subscribe to: Issues, Issue comment, Pull request, Pull request
review, Push, Check run, Check suite, Status and Deployment status.

Then run `agentdeck github-account prove`. It names each repository your projects declare that
the App is not installed on, so its webhook never reaches the deck. For one the App does cover
that has simply had no event yet, it creates the repository's empty webhook log, so the poller
can skip quiet ticks instead of reading GitHub in full every time.

If the gateway is down, nothing breaks: the pollers still find every change on their timer.

## 5. Optional: sharing a repository with another deck

The easy way is to keep the project's settings in the project itself. Commit its
`poller.toml` to one of its repositories as `.agentdeck/poller.toml`, and name whose deck is
the main one:

```toml
[decks]
main = "their-login"
```

Every other person then runs `uv run agentdeck-project join <owner>/<repo>` once (with
`--instance <name>` and `--checkouts <folder>` if they want other than the owner's name and
`~/<name>`). It reads the file as the deck's App, finds the clones already under the folder
(cloning the missing ones), writes the machine's own `overlay.toml` (or adds checkouts for new
repositories to one already there), turns the project on, and switches on its timer. The main
deck runs the extensions, so join stops there and says which machine settings (a token, a
kubeconfig) to add to `overlay.toml` before running it again.
On a deck that is not the main one, the deck takes only issues assigned to its person and runs
none of the project's extensions, so nothing is filed twice. Turning it on needs only the
project's Work role (`triage` by default), not the role that merges. A change to the project is a
commit to that file; the Pollers page then says so, and `uv run agentdeck-project update <name>`
applies it. The steps below are the same rules written by hand, for a project without a
shared file.

When someone else's deck watches the same repository, the issue's assignee decides which deck
works it, so both never start an agent on one issue.

1. On each deck, name the person it works for in `github-authority.toml`:

   ```toml
   [deck]
   person = "your-login"
   ```

   `agentdeck github-account show` prints it. A deck then leaves alone every issue assigned to
   someone else. Only the first assignee counts.
2. Exactly one deck also takes the issues assigned to nobody. On every other deck, add this to
   the project's `overlay.toml`:

   ```toml
   [claims]
   unassigned = false
   ```

   That deck's Not started list then shows only issues assigned to its person (assign yourself
   on GitHub to pick one up), and its Start agent and New work assign the issue to its person.
   Its poller never
   moves the shared board's cards: no poller holds cards since #3732.
3. To hand an issue over, reassign it on GitHub. The deck it now belongs to starts an agent on
   the same `agent/issue-<n>` branch if it carries the start label; the deck that lost it
   stops its agent and tells it why. Assigning it back tells the old agent to carry on.

A deck that sees another deck's "started an agent" comment on an issue it works tells its agent
to stop pushing and ask you who keeps it.

Each deck also lists the other decks' issues on its front page, in a folded **Other decks** group
under Other activity: the ones another deck's agent works, and the other person's issues no agent
has started that were opened in the last 14 days. Opening one shows a read-only page with the
issue, whose deck has it and its open pull request. Its one button, **Take over** (or **Start
here** for one not started), does step 3 for you: it makes you the issue's only assignee, adds
the start label when none is on, and for a started one posts a comment saying who took it over
from whom. The new agent starts on the pushed branch and registers the open pull request.
