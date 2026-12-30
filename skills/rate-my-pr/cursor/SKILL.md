---
name: rate-my-pr
description: Combined review of the current diff (or a PR#) — a correctness bug scan plus an architect pass that judges whether the change was a good idea at all (right problem/approach/place, scope, UX, over-engineering) and proposes a concrete alternative when it wasn't. Use for "/rate-my-pr", "rate my PR", "was this change a good idea", "architect review my diff". Provider-agnostic skill; this is the Cursor flavour.
---

# rate-my-pr (Cursor flavour)

Review the current change for correctness **and** for whether it was a good idea
in the first place. Read-only: never edits code, never merges, never posts unless
the user explicitly asks.

## One chat

Do the whole review yourself, in this chat, and start no other agent or chat (#5510).

## Verify every file you read here

Cursor's `read` tool has returned empty or partial content while reporting
`status: "success"`, on files as small as 4.5 KB (#767). `REVIEW.md` is ~36 KB.
After reading it, check what you got against `wc -c` / `wc -l` on the same path;
if it is empty, short, or missing its last section, *Notes for the whole review*,
re-read it through the shell in chunks (`sed -n '1,120p' REVIEW.md`, then `'121,240p'`, …). Never review from a
procedure you did not fully receive.

## Procedure

Read `REVIEW.md` in this skill folder and follow it verbatim. It defines the
arguments (`[effort] [PR#]`), what effort scales (how widely you read for correctness —
the architecture pass always runs), the correctness and architecture passes, the
verdict, and the exact output format.

Invocation examples:
- `/rate-my-pr` — correctness and architecture review of the working diff, in one chat (effort `solo`).
- `/rate-my-pr high` — a wider correctness read on the working diff, still in one chat.
- `/rate-my-pr solo` — both passes in this one chat (the Solo shape in `REVIEW.md`).
- `/rate-my-pr max 2646` — full review of PR #2646.
