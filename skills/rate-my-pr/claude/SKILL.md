---
name: rate-my-pr
description: Review the current diff (or a PR#) for correctness bugs, plus an architect pass on whether the change was a good idea at all — right problem, approach and place — proposing an alternative when it was not. Use for "/rate-my-pr" or "rate my PR". Claude flavour.
---

# rate-my-pr (Claude flavour)

Review the current change for correctness **and** for whether it was a good idea
in the first place. Read-only: never edits code, never merges, never posts unless
the user explicitly asks.

## One chat

Do the whole review yourself, in this chat, and start no other agent or chat (#5510).

## Procedure

Read `REVIEW.md` in this skill folder and follow it verbatim. It defines the
arguments (`[effort] [PR#]`), what effort scales (how widely you read for correctness —
the architecture pass always runs), the correctness and architecture passes, the
verdict, and the exact output format.

Receive all of it before you review: the shell cuts a long output short, and most Claude
reviewers missed part of the rules that way (#6031). Open it with the **Read tool**, with no
`offset` or `limit`; not with `cat`, `head` or `sed`. If Read is unavailable or stops early,
print it in parts of at most 150 lines, one call each. Check that its last section, *Notes
for the whole review*, arrived; if not, read the missing part first.

Invocation examples:
- `/rate-my-pr` — correctness and architecture review of the working diff, in one chat (effort `solo`).
- `/rate-my-pr high` — a wider correctness read on the working diff, still in one chat.
- `/rate-my-pr solo` — both passes in this one chat (the Solo shape in `REVIEW.md`).
- `/rate-my-pr max 2646` — full review of PR #2646.
