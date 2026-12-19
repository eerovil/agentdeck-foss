"""Accounting and receipt ownership for project-opted-in pre-review jobs."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path

from . import github_identity, issue_post, poller_ops
from .models import IssueRef, PullRequestRef
from .review_paperwork import REFS_GENERAL, refs_line
from .work import WorkRef


@dataclass(frozen=True)
class Binding:
    session: str
    issue: str
    pull: str

    @property
    def account(self) -> str:
        return ":".join(self.session.split(":", 2)[:2])

    @property
    def work(self) -> WorkRef:
        return WorkRef.from_issue(IssueRef.parse(self.issue))

    def record(self, head: str) -> Path:
        if not re.fullmatch("[0-9a-f]{40}", head):
            raise ValueError("the helpers need a full checked commit")
        key = hashlib.sha256(f"{self.pull}@{head}".encode()).hexdigest()
        return Path.home() / ".local/share/agentdeck/helper-results" / key

    def verify(self, db, config) -> None:
        """A store that cannot be read refuses with a reason, never a server error."""
        try:
            self._verify(db, config)
        except sqlite3.Error as exc:
            raise ValueError(f"cannot read the helper's bindings: {exc}") from None

    def _verify(self, db, config) -> None:
        target = self.work
        if not poller_ops.codex_work(config.poller.root, target.repository):
            raise ValueError("the project's Codex policy changed or is unreadable")
        if not db.session_key_has_token(self.session, strict=True):
            raise ValueError("the helper's submitting session is no longer bound")
        allowed = poller_ops.work_accounts(config.poller.root).get(target.repository)
        if (
            allowed is None
            or (allowed and self.account not in allowed)
            or self.account not in {a.key for a in config.build_accounts()}
        ):
            raise ValueError("the submitting account is unavailable")
        legs, works = db.helper_membership(self.session)
        if target.work_id not in works:
            raise ValueError("the submitting chat does not own this Work")
        registered = db.load_session_pull_requests_or_raise()
        pull = PullRequestRef.parse(self.pull)
        owners = {
            r.work_id for k in legs for r in registered.get(k, ()) if r.identity == pull.identity
        }
        if owners != {target.work_id} and not (owners == {""} and works == {target.work_id}):
            raise ValueError("register this pull request for its specific Work first")


def moved_from(kept, binding: Binding) -> str:
    """The Work a commit's kept run was for, when its pull request has since moved to
    ``binding``'s Work (#5674); "" when the run is this Work's own or is unreadable.

    Only for a binding ``admission`` made: it proves the Work is the pull request's sole owner,
    so a kept run naming another Work can only be from before a move."""
    if not isinstance(kept, dict) or kept.get("pull") != binding.pull:
        return ""
    issue = kept.get("issue")
    return issue if isinstance(issue, str) and issue != binding.issue else ""


def owner(db, actual, given):
    """Neither an issue override nor a missing Work field can change the payer."""
    from . import pre_review_helpers as helpers

    pull = PullRequestRef(actual.repository, actual.number)
    registered = db.load_session_pull_requests_or_raise()
    registrations = set()
    for session, rows in registered.items():
        for row in rows:
            if row.identity != pull.identity:
                continue
            if row.work_id:
                registrations.add(row.work_id)
            else:
                _, works = db.helper_membership(session)
                if len(works) != 1:
                    raise ValueError("register this pull request for its specific Work first")
                registrations.update(works)
    named = {
        WorkRef(*ref).work_id
        for ref, text in helpers.issue_references(actual)
        if "/pull/" not in text
    }
    owners = registrations | named
    if given:
        claimed = WorkRef(*helpers.issue_of(actual, given))
        if owners != {claimed.work_id}:
            raise ValueError(_not_this_work(pull, registrations, named, claimed))
        return claimed
    if len(owners) == 1:
        work = WorkRef.from_work_id(next(iter(owners)))
        if work:
            return work
        raise ValueError("cannot establish the pull request's owning Work")
    if owners:
        raise ValueError(
            f"the pull request is tied to more than one Work ({_issues(owners)}): its"
            " registration and the `Refs` or `Closes` lines of its body must name only one"
        )
    raise ValueError(_NO_WORK + f"write {REFS_GENERAL}")


_NO_WORK = (
    "the pull request is not registered for a Work and its body names no issue: register it, and "
)


def _issues(works) -> str:
    """Work ids as the issues a person reads, ``owner/repo#n``."""
    return ", ".join(sorted(work.partition(":")[2] for work in works))


def _not_this_work(pull: PullRequestRef, registrations: set, named: set, claimed: WorkRef) -> str:
    """Why ``--issue`` is not the pull request's one Work, and the line that mends it (#5762).
    A bare ``#n`` for an issue in another repository names another issue, and is the usual cause."""
    ref = f"{pull.repository}#{pull.number}"
    line = refs_line(ref, claimed.source_key)
    body_others = named - {claimed.work_id}
    registered_others = registrations - {claimed.work_id}
    registered_too = claimed.work_id in registrations
    found = []
    # A body that only agrees with the one registration is mended by that sentence below.
    if body_others and (registered_too or body_others != registered_others):
        found.append(
            f"the pull request body names {_issues(body_others)}, but --issue is"
            f" {claimed.source_key}: write {line} and name no other issue with `Refs` or `Closes`"
            + ("" if registrations else ", and register the pull request for that Work")
        )
    if registered_others and registered_too:
        found.append(
            f"the pull request is registered for {_issues(registrations)}: one Work owns it,"
            " so remove the wrong registration"
        )
    elif registered_others:
        why = (
            f"the pull request is registered for {_issues(registered_others)}, not"
            f" {claimed.source_key}: remove that registration, register it for the right Work,"
            f" write {line} in its body and name no other issue there with `Refs` or `Closes`"
        )
        if len(registered_others) == 1:
            (right,) = registered_others
            issue = right.partition(":")[2]
            why += (
                f". Or, if {issue} is the right Work, pass `--issue {issue}`"
                f" and write only {refs_line(ref, issue)} there"
            )
        found.append(why)
    return "; ".join(found) or _NO_WORK + f"write {line}"


def admission(db, config, body) -> Binding | None:
    """The CLI's explicit session and Work fields are claims, never credentials.

    A store that cannot be read refuses the job with a reason (422), never a server error."""
    try:
        return _admission(db, config, body)
    except sqlite3.Error as exc:
        raise ValueError(f"cannot read the helper's bindings: {exc}") from None


def _admission(db, config, body) -> Binding | None:
    from .jobs import is_helpers_command

    if not is_helpers_command(body.command):
        return None
    from . import pre_review_helpers as helpers

    try:
        args = helpers.argument_parser().parse_args(body.command[2:])
    except SystemExit:
        raise ValueError("invalid helper arguments") from None
    checkout = str(Path(body.cwd) / Path(args.cwd).expanduser())
    try:
        actual = helpers.read_pull(args.pull, checkout)
        issue = owner(db, actual, args.issue)
    except helpers.NotRun as exc:
        raise ValueError(str(exc)) from exc
    pull = PullRequestRef(actual.repository, actual.number)
    if body.work_id and body.work_id != issue.work_id:
        raise ValueError("the submitted Work contradicts --issue")
    policy = poller_ops.codex_work(config.poller.root, issue.repository)
    if policy is None:
        raise ValueError("cannot read the helper project's policy")
    if not policy:
        return None
    session = (
        db.session_key_for_token(body.helper_token, strict=True) if body.helper_token else None
    )
    if not session or body.session_key != session:
        raise ValueError("submit helpers with the original session token and matching leg")
    binding = Binding(
        session,
        f"{issue.repository.lower()}#{issue.number}",
        f"{pull.repository.lower()}#{pull.number}",
    )
    # Adopt first: a moved leg's own account need not be allowed, as it pays nothing.
    binding = adopt(db, binding, actual.head_oid)
    binding.verify(db, config)
    return binding


def adopt(db, binding: Binding, head: str) -> Binding:
    """A later leg of the chat whose leg ran this commit's checks continues that run (#5502).

    A usage move continues a chat as a new leg with its own token. Its run on the same
    commit takes the kept binding, so it reads back the kept report, names its own job for
    the receipt and never pays a second account. Only the database can tell a leg of the
    same chat from another chat of the Work, so this is decided here, at admission."""
    if not re.fullmatch("[0-9a-f]{40}", head or ""):
        return binding
    try:
        kept = Binding(**json.loads((binding.record(head) / "binding").read_text()))
    except FileNotFoundError:
        return binding
    except (OSError, ValueError, TypeError):
        raise ValueError("cannot read this commit's kept helper binding") from None
    if kept == binding or (kept.issue, kept.pull) != (binding.issue, binding.pull):
        return binding
    try:
        legs = db.helper_membership(kept.session)[0]
    except sqlite3.Error as exc:
        raise ValueError(f"cannot read the chat's legs: {exc}") from None
    if binding.session not in legs:
        # Another chat: the run refuses this commit before anything is shown or spent.
        return binding
    return kept


async def receipt(db, config, binding: Binding, head: str, text: str, token: str) -> str:
    """One writer per checked commit. An uncertain post is only ever read back."""
    from .review_paperwork import _read, login

    if not text.strip() or not token:
        raise ValueError("the submitting leg and its judgement are required")
    if len(text.strip()) > issue_post.MAX_TEXT:
        raise ValueError("shorten the judgement before posting")
    # The caller first: another chat learns nothing about this commit's report (#5502).
    # Any leg of the chat whose leg ran the checks may post their judgement: a usage move
    # continues the chat as a new leg with its own token. The payer stays put.
    try:
        caller = db.session_key_for_token(token, strict=True)
        legs = db.helper_membership(binding.session)[0]
    except sqlite3.Error as exc:
        raise ValueError(f"cannot read the chat's legs: {exc}") from None
    if not caller or caller not in legs:
        raise ValueError("the judgement must come from the chat that ran these checks")
    directory = binding.record(head)
    try:
        kept = json.loads((directory / "binding").read_text())
    except (OSError, ValueError):
        kept = None
    ours = kept == asdict(binding) or moved_from(kept, binding)
    if not ours or not (directory / "report").is_file():
        raise ValueError("no finished report for this Work and commit")
    binding.verify(db, config)
    target = binding.work
    key = hashlib.sha256(f"{binding.issue} {binding.pull} {head}".encode()).hexdigest()
    action = f"helper-receipt-{key}"
    marker = f"<!-- helper-receipt {binding.issue} {binding.pull} {head} -->"
    db.release_failed_work_action(action)
    reserved = db.reserve_work_action(action, target.work_id, "helper-receipt")
    if reserved is None:
        raise ValueError("cannot reserve the helper receipt")
    if not reserved:
        press = db.work_action(action)
        if press and press.outcome == issue_post.DONE:
            return press.result
        thread = await _read(
            [
                "gh",
                "issue",
                "view",
                str(target.number),
                "--repo",
                target.repository,
                "--json",
                "comments",
            ],
            binding.issue,
        )
        author = login(github_identity.authority_for(target.repository).login)
        for row in (thread or {}).get("comments", []):
            if (
                row.get("body", "").rstrip().endswith(marker)
                and login((row.get("author") or {}).get("login")) == author
                and row.get("url")
            ):
                db.settle_work_action(action, issue_post.DONE, row["url"])
                return row["url"]
        raise ValueError("the receipt may already have landed; no second post was sent")
    body = f"Helper checks: {binding.pull}\n\n{issue_post.quote_operator_text(text)}\n\n{marker}"
    outcome = await issue_post.post(db, action_id=action, target=target, comment=body)
    if outcome.code != issue_post.DONE:
        raise ValueError(outcome.text)
    return outcome.url
