# browser: a shared, logged-in browser on this host

One Chromium on this host, with one profile that the owner has signed in to (their Google
account and any site they log in to there). Use it to look at a website as the owner would:
a dashboard, an account's settings, a page behind a login. `browser.py` beside this file
drives it. Use AgentDeck’s Python because the system Python may lack Playwright.
If the interpreter or Playwright is missing, report that prerequisite and stop.

```
B="$HOME/agentdeck/.venv/bin/python -P <this skill folder>/browser.py --owner <your session key>"
$B goto https://dashboard.example.com/   # opens the page and prints a snapshot
$B snapshot                  # page text and controls [s1a2.7] ...
$B click s1a2.7              # every action prints a fresh snapshot
$B type s1a2.3 "text" [--enter]
$B press Enter | press s1a2.3 Tab
$B select s1a2.5 "Option label"
$B scroll [down|up] | back | reload
$B tabs | tab 1              # a click that opens a tab switches to it
$B screenshot [--full]       # only when text is not enough; then read the PNG it names
$B eval "document.querySelectorAll('tr').length"   # a read, result as JSON
$B release                   # when you are done: lets other chats in
$B status                    # who holds it, and whether it runs
```

Your session key is the `session_key` that `~/agentdeck/.venv/bin/agentdeck bookkeep`
prints, or `$AGENTDECK_SESSION_KEY`. Use `--max <chars>` before the command to see more page
text.

## How it behaves

- One chat at a time. The first command takes a 10-minute lease, renewed by each command.
  Another chat gets `busy` (exit 2) until you `release` or the lease runs out. Release as soon
  as you are done.
- Refs (`s1a2.7`) belong to the latest snapshot. After the page changes, a ref is refused as
  stale (exit 4): read the new snapshot and pick again. Nothing is ever retried.
- Every command ends within 90 seconds. When one fails or is cut off, it says whether the click
  or typing was not started, was done, or may have gone through. After the last two, look at
  the page before you decide; never just repeat it.
- A frozen page makes every later command fail. Run `$B stop`, which does not wait for the stuck
  command, then open the page again. The logins are kept.
- No command takes a picture but `screenshot`. Pictures are deleted after a day.
- Each command prints `the page sent (may change data): POST https://...` for every request
  the page sent that was not a plain read, and logs it with your session key in
  `~/.local/share/agentdeck-browser/writes.log`. Many sites send such requests just to log
  usage or to read data; check that nothing you did not mean changed.
- Chromium runs headless and stops by itself after an hour with no command. The profile keeps
  the logins.

## Signing in

The browser has the owner's logins. Never type a password, a one-time code or a secret
yourself, and never ask the owner to send you one.

When a page asks you to sign in, or the session has run out:

1. Run `$B login <the page's address>`. It opens the page and gives the owner 30 minutes of
   sign-in time.
2. Ask the owner to open the deck's `/browser` page (the deck's own address plus `/browser`),
   sign in there on the live picture of the page and press **Done**. End your turn while you
   wait: Done sends this chat a message and leaves you the browser for ten minutes.
3. Carry on with the login kept. Do not drive the browser while the owner is signing in.

Passkeys cannot work here: the browser runs on this host with no passkey dialog, so it refuses
them at once. Tell the owner to choose their password (on Google: "Try another way", then "Enter
your password"). If a page still waits for a passkey, run `$B stop` and then `login` again: the
logins are kept, and the new browser refuses passkeys from its first page. Other extensions, such
as a password manager from the owner's Google account, are off here for the same reason.

## What you may do

- Read freely: open pages, click through menus, tabs and filters, read settings and reports.
- **Ask the owner first, with your structured question tool, before anything that changes
  data, spends money, or reaches people**: saving or deleting, changing settings, buying or
  upgrading, sending a message or an invite, accepting terms. Name the site, the page and the
  exact change. Their yes covers that one change.
- The profile is signed in to the owner's whole Google account. Open only what your task
  needs: no mail, Drive files or other accounts unless the owner asked for them.
- Screenshots and page text can hold personal or business data. Keep them out of commits,
  issues and pull requests unless the owner asks; quote only what the task needs.
