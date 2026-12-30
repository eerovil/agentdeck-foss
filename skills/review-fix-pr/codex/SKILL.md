---
name: review-fix-pr
description: End-to-end ship workflow — review the current branch's changes (or a PR#) under the rate-my-pr evidence contract, apply fixes for the findings, then open or update the pull request. Use when the user wants to "review, fix and PR", "ship this branch", or an AgentDeck poller review brief names this skill. Provider-agnostic skill; this is the Codex flavour.
metadata:
  short-description: Review the diff, fix the findings, open/update the PR
---

# review-fix-pr (Codex flavour)

Follow `PROCEDURE.md` in this skill folder. It defines the arguments, the four
phases (scope → review → fix → PR), and what the final report contains.

The review phase runs the installed sibling `rate-my-pr` procedure
(`../rate-my-pr/REVIEW.md`; in the tracked source, `../../rate-my-pr/REVIEW.md`).
Run it yourself, in this chat, and start no other agent or chat (#5510).

Unlike `rate-my-pr`, this skill **does** edit: the fix phase applies changes in
this chat. The review lanes themselves stay read-only. Commit-trailer and
PR-body conventions come from the repository's root guide.
