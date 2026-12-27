"""The engine's command line: the host operations a Poller Instance is driven through (#178).

The engine runs under the checkout's venv, from the same deployed AgentDeck checkout as the
host adapter (#2153, #2597) — ``scripts/poller_engine.py`` is its launcher — so this is its
whole entry point. It exposes the host operations:

* ``inspect`` — the offline configuration check (#177 stage 1). No network, no secrets, so
  it is safe to run against every checked-in Manifest before a deploy.
* ``set-up`` — the same check, then the labels a new project's repositories need (#6096).
* ``cycle`` — one wake (#176).
* ``propose`` — stage one operator-supplied reference through an extension for the next wake.
* ``contract-test`` — check an extension program against the hook protocol (#179).
* ``reap-worktrees`` — list, and only on request release, the host worktrees no Work
  claims. Operator-driven and dry-run by default; no wake ever calls it.

``cycle`` composes the pieces: the config layer loads and checks the two settings files, and
the GitHub adapter supplies the reads and performs the effects. The engine holds no cards and
starts no workers: the deck runs every Work (#3732).
"""

from __future__ import annotations

import argparse
import math
import os
import sys
import tempfile
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from . import authorization as auth
from . import config, extensions, github, github_authority, reaper


def allowed_hooks(manifest) -> dict:
    """Each enabled extension's hook allow-list, which is its Manifest ``hooks`` list (#2158)."""
    return {
        name: frozenset(extensions.Hook(hook) for hook in hooks)
        for name, hooks in manifest.extension_hooks.items()
    }


def _enabled_extensions(manifest, overlay, *, wake=False) -> tuple[list, list]:
    """The extension programs this Manifest enables, and everything wrong with finding them.

    Offline, an extension that has no hook allow-list, cannot be found, will not say what it
    implements, or lacks an allowed hook is a problem rather than a silent omission: a project
    set up believing something is being watched, when nothing is, is worse than one refused. A
    ``wake`` loads the same extension refused instead — reported degraded, invoked at no hook —
    because one broken extension must not stop an otherwise healthy poller, and a refused
    release gate still holds its release.
    """
    roots = [Path(path).expanduser() for path in (overlay.checkouts or {}).values()]
    shared = [Path(overlay.extensions_dir).expanduser()] if overlay.extensions_dir else []
    return extensions.discover(
        # The merged settings (#386): what an extension is *given* includes the host's half, so a
        # credential the Overlay supplies is present by the time the program runs.
        config.effective_extensions(manifest, overlay),
        roots,
        allowed=allowed_hooks(manifest),
        extra_dirs=shared,
        interpreter=sys.executable,
        wake=wake,
    )


def _extension_table(draft) -> tuple[dict, list]:
    """The config validators for a draft's enabled extensions, for the offline check."""
    found, problems = _enabled_extensions(draft.manifest, draft.overlay)
    return (
        {ext.name: extensions.config_validator(ext) for ext in found},
        problems,
    )


def _inspected(args: argparse.Namespace) -> config.Draft:
    """The offline check with each enabled extension's own settings check in it."""
    first = config.inspect(args.manifest, args.overlay)
    validators, discovery_problems = _extension_table(first)
    draft = config.inspect(args.manifest, args.overlay, extension_validators=validators)
    draft.report.extend(discovery_problems)
    return draft


def _cmd_inspect(args: argparse.Namespace) -> int:
    draft = _inspected(args)
    if draft.ok:
        print(f"ok: contract {draft.manifest.contract}, {len(draft.manifest.repos)} repositories")
        return 0
    # Collect-all: every problem at once, so one run tells the whole story (#177).
    print(draft.report.render(), file=sys.stderr)
    print(f"\n{len(draft.report)} problem(s); the project cannot run until they are fixed",
          file=sys.stderr)
    return 1


def _cmd_contract_test(args: argparse.Namespace) -> int:
    """Run an extension's declared hooks against the fixture context (#112's harness)."""
    try:
        hooks = frozenset(extensions.Hook(name) for name in args.hook)
    except ValueError as exc:
        print(f"unknown hook: {exc}", file=sys.stderr)
        return 2
    extension = extensions.Extension(
        name=args.name, program=tuple(args.program), hooks=hooks, config={}
    )
    problems = extensions.contract_test(extension)
    if not problems:
        print(f"ok: {args.name} answers every declared hook as the engine expects")
        return 0
    for problem in problems:
        print(str(problem), file=sys.stderr)
    return 1


def _instance_gh(manifest) -> github.Gh:
    """The one `gh` path this instance speaks through: its owner's authority (#2289).

    The credential is fetched per call, so an App installation token that expires during a
    wake is minted again. An owner with no authority gives a `Gh` whose every call refuses
    with the reason; `_authority` is what refuses the wake itself up front.
    """
    owner = manifest.board.org

    def token_source() -> str:
        return github_authority.token(github_authority.authority_for(owner))

    try:
        name = github_authority.authority_for(owner).name
    except github_authority.Refusal:
        name = ""
    return github.Gh(authority=name, token_source=token_source)


def _authority(manifest) -> github_authority.Authority:
    """This instance's authority, with a credential that can actually be produced.

    Raises ``github_authority.Refusal``: an empty or unreadable credential stops the wake
    here, with its reason, rather than letting any call reach GitHub as somebody else.
    """
    authority = github_authority.authority_for(manifest.board.org)
    github_authority.token(authority)
    return authority


def _policy(manifest, authority: github_authority.Authority) -> auth.Policy:
    """The controller policy, with the engine's own account set to the authority it speaks as.

    The bot must be the identity the engine's comments are signed with, or the engine could
    authorize itself. A Manifest that names a different bot is refused rather than trusted;
    one that names none gets the authority's login.
    """
    policy = auth.parse_policy(manifest.authorization)
    login = authority.login.lower()
    if policy.bot and policy.bot != login:
        raise github_authority.Refusal(
            f"the Manifest names bot {policy.bot!r}, but this instance speaks as "
            f"{authority.login}; set [authorization] bot = \"{authority.login}\""
        )
    return replace(policy, bot=login)


def _hand_token_to_extensions(installed: list, loaded, authority) -> list | None:
    """Give every extension the instance's own credential, and nothing wider (#2289).

    One 0600 file beside the instance's state, rewritten each wake so an installation token in
    it is always fresh. ``github_token_file`` names it, and ``github_token_files`` maps the
    instance's case-folded owner to the same file. No human token is ever exposed to an
    extension.

    Until #3741 the map also held the owner of the review-chat repository, for the
    ``chatgpt-nudge`` extension that read its chats; that extension is retired, so no instance
    holds another owner's credential any more.
    """
    state = Path(loaded.overlay.state_path)
    path = state.with_name("github-token")
    try:
        _write_credential(path, github_authority.token(authority))
    except (OSError, github_authority.Refusal) as exc:
        # Refused rather than degraded: an extension run without its handed credential
        # would read GitHub as whatever it could find instead.
        print(f"deferred: the extensions' GitHub credential was not written: {exc}",
              file=sys.stderr)
        return None
    files = {authority.owner: str(path)}
    # A file for another owner (the review-chat owner's, before #3741) is removed, so no copy
    # of a credential outlives its grant.
    for stale in state.parent.glob("github-token-*"):
        stale.unlink(missing_ok=True)
    return [
        replace(
            ext,
            config={**ext.config, "github_token_file": str(path), "github_token_files": files},
        )
        if isinstance(ext.config, dict)
        else ext
        for ext in installed
    ]


def _write_credential(path: Path, credential: str) -> None:
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".github-token-")
    try:
        os.fchmod(handle, 0o600)
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(credential + "\n")
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _adapter(loaded: config.PollerConfig) -> github.GitHubAdapter:
    """The GitHub adapter for this project, speaking only as the instance's authority."""
    gh = _instance_gh(loaded.manifest)
    return github.GitHubAdapter(
        org=loaded.manifest.board.org,
        issue_repos=loaded.manifest.issue_repos(),
        ownership_label=loaded.manifest.board.ownership_label,
        comment_guide=loaded.manifest.comment_guide,
        api=gh,
        host=gh,
        graphql_reserve=loaded.manifest.graphql_reserve,
        core_reserve=loaded.manifest.core_reserve,
    )


# How often a project's passes read GitHub; a timed task that is due is read for
# at once. Local work (bug report files, Sentry, alerts) is looked at on every pass.
GITHUB_READ_EVERY_S = 300


def _cmd_cycle(args: argparse.Namespace) -> int:
    """One wake: read the settings, run the cycle, and log what it did."""
    from .cycle import run_cycle
    from .state import EnginePaths, StateStore

    try:
        loaded = config.load(args.manifest, args.overlay)
    except config.ConfigError as exc:
        # Settings this host cannot use stop this project alone, and its health says why, or it
        # would simply go quiet and read as stale (#107).
        print(exc.report.render(), file=sys.stderr)
        _record_drift(args, exc)
        return 78

    # Each extension runs at the hooks its Manifest allows, whatever build of it is deployed
    # (#2158). One that cannot run is loaded refused — reported, invoked at no hook — rather
    # than refusing the wake.
    installed, problems = _enabled_extensions(loaded.manifest, loaded.overlay, wake=True)
    if problems:
        # Running without an extension the Manifest enables would silently stop watching
        # something the project believes is watched.
        for problem in problems:
            print(str(problem), file=sys.stderr)
        return 78

    # The instance's GitHub authority, before anything reaches GitHub (#2289). No authority,
    # no credential, or a Manifest bot that is not that authority stops the wake, and the
    # health record says why; nothing falls back to another identity.
    try:
        authority = _authority(loaded.manifest)
        policy = _policy(loaded.manifest, authority)
    except github_authority.TransientRefusal as refusal:
        # GitHub could not mint the token just now: the next wake tries again.
        print(f"deferred: github: {refusal}", file=sys.stderr)
        return 75  # EX_TEMPFAIL
    except github_authority.Refusal as refusal:
        print(f"refused: github: {refusal}", file=sys.stderr)
        _record_drift(args, f"GitHub authority refused: {refusal}")
        return 77  # EX_NOPERM
    installed = _hand_token_to_extensions(installed, loaded, authority)
    if installed is None:
        return 75  # EX_TEMPFAIL: the credential could not be handed over this wake

    paths = EnginePaths.from_base(loaded.overlay.state_path)
    store = StateStore(paths)
    adapter = _adapter(loaded)
    outcome = run_cycle(
        store,
        adapter,
        now=datetime.now(UTC),
        issue_repos=frozenset(loaded.manifest.issue_repos()),
        enabled_extensions=installed,
        policy=policy,
        proposal_daily_cap=loaded.manifest.proposal_daily_cap,
        github_every_s=min(loaded.manifest.webhook_skip_s, GITHUB_READ_EVERY_S),
        spec_only_label=loaded.manifest.board.spec_only_label,
    )
    for line in outcome.log:
        # One journal holds every project's lines, so each says whose it is.
        print(f"{Path(args.manifest).parent.name}: {line}", file=sys.stderr)
    return 0 if not outcome.halted else 75


def _cmd_propose(args: argparse.Namespace) -> int:
    """Resolve one reference through an extension allowed `propose`, and stage its requests."""
    from .cycle import extension_memory, stage_proposals, valid_proposal_request
    from .state import EnginePaths, StateStore

    try:
        loaded = config.load(args.manifest, args.overlay)
    except config.ConfigError as exc:
        print(exc.report.render(), file=sys.stderr)
        return 78

    installed, problems = _enabled_extensions(loaded.manifest, loaded.overlay, wake=True)
    if problems:
        for problem in problems:
            print(str(problem), file=sys.stderr)
        return 78
    extension = next((item for item in installed if item.name == args.extension), None)
    if extension is None:
        print(f"extension {args.extension!r} is not enabled", file=sys.stderr)
        return 64
    if not extension.implements(extensions.Hook.PROPOSE):
        print(f"extension {args.extension!r} does not accept proposals", file=sys.stderr)
        return 64

    response = extensions.invoke(
        extension,
        extensions.Hook.PROPOSE,
        context={
            "reference": args.reference,
            # So a reference resolves to the key the observer gave it (#2691).
            "memory": extension_memory(
                StateStore(EnginePaths.from_base(loaded.overlay.state_path)).read(),
                extension.name,
            ),
        },
        mode=extensions.Mode.LIVE,
    )
    if not response.ok:
        print(response.degraded, file=sys.stderr)
        return 75
    if response.problems:
        for problem in response.problems:
            print(f"{problem.location}: {problem.what}; {problem.fix}", file=sys.stderr)
        return 65
    if any(r.kind is extensions.RequestKind.QUEUE_WORK for r in response.requests):
        # It asked for work on a card; the engine holds none since #3732.
        print(
            f"extension {args.extension!r} asked to queue work on a card, and the deck runs "
            "every Work; only an issue to open (open-work) can be proposed",
            file=sys.stderr,
        )
        return 65
    requests = tuple(
        request for request in response.requests
        if request.kind is extensions.RequestKind.OPEN_WORK
    )
    if not requests:
        print(f"extension {args.extension!r} proposed no work", file=sys.stderr)
        return 65
    if any(not valid_proposal_request(request) for request in requests):
        print(
            f"extension {args.extension!r} returned a malformed proposal request",
            file=sys.stderr,
        )
        return 65

    allowed = frozenset(loaded.manifest.issue_repos())
    refused = [
        str(request.payload.get("repo") or "")
        for request in requests
        if str(request.payload.get("repo") or "") not in allowed
    ]
    if refused:
        print(f"refused issue repository: {refused[0]!r}", file=sys.stderr)
        return 65

    store = StateStore(EnginePaths.from_base(loaded.overlay.state_path))
    with store.transaction() as state:
        added = stage_proposals(state, extension.name, requests)
    if not added:
        print(f"already proposed: {args.reference}")
        return 0
    print(f"queued {args.reference} through {extension.name} for the next wake")
    return 0


def _record_drift(args: argparse.Namespace, exc) -> None:
    """Write a refusal to load this project's settings into its health record.

    The state path is read from the Overlay, or is the file beside it when the Overlay is what
    does not parse. The cycle's drift branch returns before it touches the port, which is why
    none is needed here.
    """
    from .cycle import run_cycle
    from .state import EnginePaths, StateStore

    draft = config.inspect(args.manifest, args.overlay)
    base = draft.overlay.state_path or Path(args.overlay).with_name("state.json")
    try:
        store = StateStore(EnginePaths.from_base(base))
        # The first problem rides along, so the record says *what* no longer loads.
        problems = getattr(getattr(exc, "report", None), "problems", None) or []
        detail = f"{exc}: {problems[0]}" if problems else str(exc)
        run_cycle(store, None, now=datetime.now(UTC), drift=detail)
    except OSError as write_failure:  # an unwritable state dir is already its own symptom
        print(f"could not record the refusal: {write_failure}", file=sys.stderr)


def _format_size(size: int | None) -> str:
    if size is None:
        return "?"
    value = float(size)
    for unit in ("B", "K", "M", "G"):
        if value < 1024 or unit == "G":
            return f"{value:.0f}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    return f"{value:.1f}G"


def _work_claimed_paths(socket_path: str) -> list[str] | None:
    """Every path an active Work workspace claim holds, or None when unreadable (#2149)."""
    payload = github._runtime_get(socket_path, github.WORK_WORKSPACE_CLAIMS_PATH)
    rows = payload.get("claims") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return None
    return [str(row["path"]) for row in rows if isinstance(row, dict) and row.get("path")]


def _cmd_reap_worktrees(args: argparse.Namespace) -> int:
    """List the host worktrees no Work claims, and release them only when asked.

    The default is a report. `--apply` is the whole difference between this command and a
    deletion, and it is deliberately not the default: the engine has no way to tell a
    forgotten card's leftovers from a live worker's checkout except the conservative rules in
    `reaper`, so a person reads the list first.
    """
    draft = config.inspect(args.manifest, args.overlay)
    if not draft.overlay or not draft.overlay.state_path:
        print(draft.report.render(), file=sys.stderr)
        return 78  # EX_CONFIG: without an Overlay there is nothing to scan and nothing to trust

    overlay = draft.overlay
    # Work claims (#2149) are the one owner of a worktree (#2195): a Work's worktree outlives
    # any card record, and every card worktree is one. They are host-wide, so a checkout two
    # instances share is covered too. Unread, they are unknown rather than absent, so a report
    # says so and an apply refuses.
    # The engine never names the runtime's socket itself; `scripts/poller_engine.py` supplies it.
    claimed: list[str] = []
    work_claims = _work_claimed_paths(args.runtime_socket) if args.runtime_socket else None
    if work_claims is None:
        print(
            "Work workspace claims could not be read from the runtime; a worktree a Work "
            "owns may be listed as reapable",
            file=sys.stderr,
        )
        if args.apply:
            print("refused: --apply needs the runtime's Work claims", file=sys.stderr)
            return 75
    else:
        claimed.extend(work_claims)

    checkouts = sorted(set((overlay.checkouts or {}).values()))
    if not checkouts:
        print("no checkouts configured for this instance; nothing to scan")
        return 0

    if args.apply and args.save_after_days and args.leftovers:
        for path in reaper.recover_hidden(checkouts):
            print(f"  keep  {'save-stuck':<12} {path} (could not be moved back to resume)")
    verdicts = reaper.plan(
        reaper.scan(checkouts, now=datetime.now(UTC)),
        claimed,
        min_age_days=args.min_age_days,
    )
    reapable = [item for item in verdicts if item.reap]
    kept = [item for item in verdicts if not item.reap]

    print(
        f"scanned {len(verdicts)} worktrees under {len(checkouts)} checkouts: "
        f"{len(reapable)} reapable, {len(kept)} kept"
    )
    for item in sorted(kept, key=lambda held: (held.reason, held.path)):
        print(f"  keep  {item.reason:<12} {item.path}")
    total = 0
    for item in sorted(reapable, key=lambda ready: ready.path):
        size = reaper.directory_size(item.path) if args.size else None
        if size:
            total += size
        stamp = f" {_format_size(size):>7}" if args.size else ""
        print(f"  reap {stamp} {item.path}")
    if args.size and reapable:
        print(f"  reclaimable: {_format_size(total)}")

    saved = _save_idle_leftovers(kept, args)

    if not args.apply:
        if reapable:
            print("dry run: nothing was removed. Re-run with --apply to release these.")
        return 0

    cleanup = github.GitHubAdapter.remove_worktrees([item.path for item in reapable])
    # A candidate the scan judged clean can have been written to since, and the removal
    # itself re-checks (#1718). Such a path is kept, not failed: nothing went wrong, the
    # directory simply stopped being reapable between the two reads.
    for path, reason in cleanup.retained:
        print(f"  keep  {'dirty-now':<12} {path} ({reason})")
    released = len(reapable) - len(cleanup.failed) - len(cleanup.retained)
    if cleanup.failed:
        for path in cleanup.failed:
            print(f"  failed {path}", file=sys.stderr)
        print(f"released {released}, {len(cleanup.failed)} failed")
        return 1
    print(f"released {released} worktrees")
    return 0 if saved else 1


def _save_days(text: str) -> float:
    """``--save-after-days``: 0 for off, else a finite number of days above zero.

    A negative or NaN count would put the idle cutoff in the future or make every
    comparison false, and either would let a worktree edited today pass as idle.
    """
    try:
        days = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number of days: {text!r}") from None
    if not math.isfinite(days) or days < 0:
        raise argparse.ArgumentTypeError(f"must be 0 (off) or a positive number: {text!r}")
    return days


def _save_idle_leftovers(kept: list[reaper.Verdict], args: argparse.Namespace) -> bool:
    """Save and remove kept dirty or unmerged worktrees idle ``--save-after-days`` (#4267).

    Off unless both ``--save-after-days`` and ``--leftovers`` are given, and only acts on
    ``--apply``. A leftovers folder that is missing (the hard disk not mounted) saves
    nothing rather than filling the disk being cleaned. False when a save failed; a worktree
    with submodules, which Git never moves, is a keep and not a failure (#6397).
    """
    if not args.save_after_days or not args.leftovers:
        return True
    leftovers = Path(args.leftovers)
    if not leftovers.is_dir():
        print(f"leftovers folder {leftovers} is missing; nothing saved")
        return True
    now = datetime.now(UTC)
    use = reaper.paths_in_use()
    if use is None:
        print("the process list could not be read; nothing saved")
        return True
    ok = True
    for item in sorted(kept, key=lambda held: held.path):
        # A ``.<name>.saving`` this cleanup noted moving is a save a cut-off run started: it
        # resumes at once, since the move itself made it look new, whatever the reaper calls
        # it now. One only named like that waits out the idle days like any other.
        resume = reaper.moved_aside(item.candidate) and item.reason not in (
            reaper.CLAIMED,
            reaper.UNREGISTERED,
        )
        if not resume:
            if item.reason not in (reaper.DIRTY, reaper.UNMERGED):
                continue
            if reaper.untouched_for(item.path, args.save_after_days, now=now) is not True:
                continue
        why = reaper.unknown_use(use, item.path)
        if why:
            print(f"  keep  {'maybe-in-use':<12} {item.path} ({why})")
            continue
        if not args.apply:
            print(f"  would save {item.path}")
            continue
        why = reaper.save_and_remove(item.candidate, leftovers, now=now)
        if why == reaper.SUBMODULES:  # no retry can change it, so it must not fail every run
            print(f"  keep  {'submodules':<12} {item.path} ({why})")
        elif why:
            print(f"  keep  {'save-failed':<12} {item.path} ({why})")
            ok = False
        else:
            print(f"  saved {item.path} to {leftovers}")
    return ok


def _labels(manifest) -> dict[str, str]:
    """Every label a project's issue repositories need, and what each one says."""
    from .schedules import LABEL as SCHEDULED_LABEL

    board = manifest.board
    labels = dict.fromkeys(board.accepted_ownership_labels, "The Poller Engine owns this card")
    if board.boardless:
        # These labels are the project's board (#1481): a status write to a label the
        # repository does not define fails.
        for role in config.Role:
            labels[config.status_label(role)] = f"Poller card status: {role.value}"
    if board.spec_only_label:
        labels[board.spec_only_label] = (
            "Write a specification only; wait for human approval before implementation"
        )
    # Every project can hold scheduled tasks (#2517).
    labels[SCHEDULED_LABEL] = "A repeating task: files a new card on the schedule in its When: line"
    return labels


def _cmd_set_up(args: argparse.Namespace) -> int:
    """Check a project's settings, then make what its first pass needs (#6096).

    Only ever adds what is missing, so running it again is harmless.
    """
    draft = _inspected(args)
    if not draft.ok:
        print(draft.report.render(), file=sys.stderr)
        return 78
    manifest = draft.manifest
    try:
        _policy(manifest, _authority(manifest))
    except github_authority.Refusal as refusal:
        print(f"refused: github: {refusal}", file=sys.stderr)
        return 77  # EX_NOPERM
    Path(draft.overlay.state_path).parent.mkdir(parents=True, exist_ok=True)
    gh = _instance_gh(manifest)
    failed = False
    for repo in manifest.issue_repos():
        slug = f"{manifest.board.org}/{repo}"
        for name, description in _labels(manifest).items():
            code, _out, err = gh.run(
                "label", "create", name, "-R", slug, "--description", description
            )
            if code and "already exists" not in (err or "").lower():
                print(f"could not make the label {name} in {slug}: {err}".rstrip(), file=sys.stderr)
                failed = True
    return 75 if failed else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="poller-engine", description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)

    def with_config(name: str, help_text: str) -> argparse.ArgumentParser:
        sub = subcommands.add_parser(name, help=help_text)
        sub.add_argument("--manifest", required=True, help="path to the Poller Manifest (TOML)")
        sub.add_argument("--overlay", required=True, help="path to the Host Overlay (TOML)")
        return sub

    with_config("inspect", "offline configuration check").set_defaults(handler=_cmd_inspect)
    with_config(
        "set-up", "check a new project's settings and make the labels it needs"
    ).set_defaults(handler=_cmd_set_up)
    cycle = with_config("cycle", "run one wake")
    cycle.set_defaults(handler=_cmd_cycle)
    propose = with_config("propose", "stage one extension proposal for the next wake")
    # Accepted and unused (#6096): the issue skill's command still passes it.
    propose.add_argument("--binding", help=argparse.SUPPRESS)
    propose.add_argument("--extension", required=True, help="enabled extension to resolve the ref")
    propose.add_argument("reference", help="extension-specific reference to propose")
    propose.set_defaults(handler=_cmd_propose)

    reap = with_config(
        "reap-worktrees", "list host worktrees no Work claims (dry run by default)"
    )
    reap.add_argument(
        "--min-age-days",
        type=float,
        default=reaper.DEFAULT_MIN_AGE_DAYS,
        help="how quiet a worktree must have been before it is even considered",
    )
    reap.add_argument("--size", action="store_true", help="also report what each one holds")
    reap.add_argument(
        "--save-after-days",
        type=_save_days,
        default=0.0,
        help="also save to --leftovers and remove a kept dirty or unmerged worktree nothing"
        " has changed in for this many days (0, the default, never does)",
    )
    reap.add_argument("--leftovers", default="", help="where --save-after-days saves to")
    reap.add_argument(
        "--runtime-socket",
        default="",
        help="the runtime whose Work workspace claims must be respected (the launcher supplies"
        " the live one; without it --apply refuses)",
    )
    # `--dry-run` is what this command already does. It exists so the safe spelling can be
    # written out explicitly in a runbook, and so it cannot be confused for the opposite.
    mode = reap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="report only (the default)")
    mode.add_argument("--apply", action="store_true", help="actually release the listed worktrees")
    reap.set_defaults(handler=_cmd_reap_worktrees)

    contract = subcommands.add_parser(
        "contract-test", help="check an extension program against the hook protocol"
    )
    contract.add_argument("--name", required=True, help="the extension's name")
    contract.add_argument(
        "--hook",
        action="append",
        required=True,
        help="a hook the extension implements (repeatable)",
    )
    contract.add_argument("program", nargs="+", help="the program to run, and its arguments")
    contract.set_defaults(handler=_cmd_contract_test)
    return parser


def main(argv: list[str] | None = None) -> int:
    # No inherited GitHub credential survives into this process or anything it starts —
    # extensions included: the instance's own authority is the only one (#2289).
    for name in github_authority.TOKEN_VARS:
        os.environ.pop(name, None)
    args = build_parser().parse_args(argv)
    return int(args.handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
