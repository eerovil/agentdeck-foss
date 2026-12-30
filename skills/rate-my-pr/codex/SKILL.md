---
name: rate-my-pr
description: Combined review of the current diff (or a PR#) — a correctness bug scan plus an architect pass that judges whether the change was a good idea at all (right problem/approach/place, scope, UX, over-engineering) and proposes a concrete alternative when it wasn't. Use for "rate my PR", "was this change a good idea", "architect review my diff". Provider-agnostic skill; this is the Codex flavour.
metadata:
  short-description: Correctness + architect review of the current diff/PR
---

# rate-my-pr (Codex flavour)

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

Receive all of it before you review: a long output is cut short, and about a third of Codex
reviewers missed part of the rules that way (#6031). Print it with `cat` in a tool call of
its own, joined with no diff or other file, and allow about 12,000 tokens of output. Codex cuts
a long output in the middle, so check both that there is no `tokens truncated` marker in it and
that its last section, *Notes for the whole review*, arrived; if either check fails, read the
missing part first.

Invocation examples:
- `rate-my-pr` — correctness and architecture review of the working diff, in one chat (effort `solo`).
- `rate-my-pr high` — a wider correctness read on the working diff, still in one chat.
- `rate-my-pr solo` — both passes in this one chat (the Solo shape in `REVIEW.md`).
- `rate-my-pr max 2646` — full review of PR #2646.
