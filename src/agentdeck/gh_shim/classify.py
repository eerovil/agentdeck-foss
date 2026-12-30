"""Decide what one ``gh`` invocation is, and what identifies its answer.

Three questions, kept together because they share one table: is this argv a read
worth caching, a write that passes through, or a poll that should be refused
outright; and if it is a read, which other invocations mean the same question.
A write passes through untouched with one exception: ``gh issue create`` in a
repository a poller manages gains that project's ownership label (#2505).

The allowlist is deliberately closed.  An unrecognized subcommand passes through
uncached rather than being guessed at, because a wrong cache hit is a wrong
answer while an uncached read is only an expensive one.  `gh`'s subcommand set
is versioned outside this repo and grows without telling us.
"""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import subprocess
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

from .. import github_identity
from ..poller_engine import github_authority
from ..poller_engine.rate_limits import credential_identity as _credential_identity

# Read commands worth serving from cache, as (group, verb) pairs.  Everything
# here answers a question about state that already exists on GitHub; nothing
# here changes it.  Taken from the same ground the `ghx` project's allowlist
# covers (#814), minus the verbs this deck's workers never run.
READ_COMMANDS: frozenset[tuple[str, str]] = frozenset(
    {
        ("issue", "view"),
        ("issue", "list"),
        ("issue", "status"),
        ("pr", "view"),
        ("pr", "list"),
        ("pr", "status"),
        ("pr", "checks"),
        ("pr", "diff"),
        ("repo", "view"),
        ("run", "list"),
        ("run", "view"),
        ("workflow", "list"),
        ("workflow", "view"),
        ("release", "list"),
        ("release", "view"),
        ("label", "list"),
        ("search", "issues"),
        ("search", "prs"),
        ("search", "repos"),
        ("search", "commits"),
        ("search", "code"),
    }
)

# Flags that turn a read into a wait.  These are polls by construction — the
# whole failure mode this shim exists to stop — so they are refused rather than
# cached, which would only make the loop cheap enough to keep.
WATCH_FLAGS: frozenset[str] = frozenset({"--watch", "--watch-interval"})

# Subcommands that *are* the wait, with no flag to spot it by.  These have to be
# named as their own case: they are not in READ_COMMANDS, so without this they
# would fall through to the passthrough branch and run as an unbounded,
# uncached poll — the exact loop this shim exists to stop.
WATCH_COMMANDS: frozenset[tuple[str, str]] = frozenset(
    {("run", "watch"), ("pr", "checks-watch")}
)

# Flags that only change how the answer is printed, not which answer is
# fetched.  They still take part in the key: `gh` applies them server-side or
# inside its own formatter, and this shim caches `gh`'s stdout rather than a
# parsed document, so two spellings genuinely produce two different stdouts.
# Filtering them out locally instead would need a jq implementation here; that
# is a later optimization, not a correctness requirement (#814).
_FORMAT_FLAGS: frozenset[str] = frozenset({"--jq", "-q", "--template", "-t"})

# Flags whose value is a comma-separated set, where order carries no meaning.
_SET_VALUED_FLAGS: frozenset[str] = frozenset({"--json", "--label", "-l"})

# How long a locally resolved repository remote may be trusted.  It is read
# from git config, costs no API call, and cannot change under a worker mid-task.
_REMOTE_TIMEOUT_S = 5.0


@dataclass(frozen=True)
class Invocation:
    """What the shim decided about one argv.

    ``kind`` is ``read`` (serve from cache), ``write`` (pass through, then
    invalidate) or ``refuse`` (a watch loop).  ``key`` is set only for a read.
    ``invalidates`` names the key prefix a write makes stale.
    """

    kind: str
    key: str = ""
    invalidates: str = ""
    reason: str = ""
    # The subcommand this argv resolved to.  Carried rather than re-derived by
    # the caller: a second, simpler parser disagrees with this one the moment a
    # flag takes a value (`gh --repo o/x pr view` reads as group "o/x"), and
    # the two answers then key and interpret the same call differently.
    group: str = ""
    verb: str = ""


def _split_flags(args: list[str]) -> tuple[list[str], list[tuple[str, str]]]:
    """Separate positionals from flags, normalizing ``--flag=value`` spellings.

    A flag's value is only consumed when it does not itself look like a flag
    and ``gh`` expects a value for the flag in this subcommand, so ``--paginate
    repos/o/r/…`` keeps the path a positional (#5262).
    """
    positionals: list[str] = []
    flags: list[tuple[str, str]] = []
    index = 0
    while index < len(args):
        token = args[index]
        if not token.startswith("-"):
            positionals.append(token)
            index += 1
            continue
        if "=" in token:
            name, _, value = token.partition("=")
            flags.append((name, value))
            index += 1
            continue
        following = args[index + 1] if index + 1 < len(args) else ""
        if (
            following
            and not following.startswith("-")
            and not github_identity.takes_no_value(token, positionals)
        ):
            flags.append((token, following))
            index += 2
        else:
            flags.append((token, ""))
            index += 1
    return positionals, flags


def _normalize(name: str, value: str) -> str:
    """Render one flag so that equivalent spellings render identically."""
    if name in _SET_VALUED_FLAGS and value:
        members = sorted({part.strip() for part in value.split(",") if part.strip()})
        return f"{name}={','.join(members)}"
    return f"{name}={value}" if value else name


def repo_identity(cwd: str | None = None, remote: str | None = None) -> str:
    """Which repository a bare ``gh issue view 5`` is actually asking about.

    Resolved from git's own config rather than `gh repo view`, because asking
    GitHub which repository we are in would spend the quota this shim exists to
    protect.  An unresolvable remote falls back to the directory itself: two
    checkouts then key separately, which costs a duplicate fetch but never
    serves one repository's answer for another's.
    """
    if remote is not None:
        return remote
    try:
        done = subprocess.run(  # noqa: S603 — fixed argv, no shell
            ["git", "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
            timeout=_REMOTE_TIMEOUT_S,
            check=False,
            cwd=cwd,
        )
    except (OSError, subprocess.SubprocessError):
        return cwd or ""
    resolved = (done.stdout or "").strip()
    return resolved or (cwd or "")


def repo_flag(argv: list[str]) -> str:
    """The ``--repo owner/name`` this invocation names, or ``""``.

    Split out from the cache key because the credential has to be chosen before
    anything else happens (#2105), and answering this costs no subprocess —
    which is the whole point of asking it before falling back to the remote.
    """
    _positionals, flags = _split_flags(argv)
    for name, value in flags:
        if name in ("-R", "--repo") and value:
            return value
    return ""


def target_repo(argv: list[str], *, remote: str | None = None) -> str:
    """Which ``owner/name`` this invocation is about, or ``""`` when unclear.

    ``--repo``, a ``repos/<o>/<n>`` path, a ``github.com`` URL, or else the
    checkout's remote. A positional merely shaped like ``owner/name`` — a branch
    such as ``agent/issue-2289`` — is not a repository (#2289).
    """
    explicit = repo_flag(argv)
    if explicit:
        return explicit if github_identity.owner_of(explicit) else ""
    positionals, _flags = _split_flags(argv)
    for part in positionals:
        segments = [segment for segment in part.split("?", 1)[0].split("/") if segment]
        if len(segments) >= 3 and segments[0] == "repos":
            return f"{segments[1]}/{segments[2]}"
        if "github.com" in part and github_identity.owner_of(part):
            return part
    resolved = repo_identity(remote=remote) if remote is not None else ""
    return resolved if github_identity.owner_of(resolved) else ""


#: ``repos/<owner>/<name>/issues/<n>/sub_issues``: linking a sub-issue under ``#<n>`` (#5124),
#: relative or as a full API URL, ``{owner}``/``{repo}`` placeholders kept for the caller.
_SUB_ISSUES_PATH = re.compile(
    r"^(?:https://api\.github\.com)?/?repos/([^/\s]+)/([^/\s]+)/issues/(\d+)/sub_issues/?$"
)


_FIELD_FLAGS = ("--field", "--raw-field", "--input")


def api_method(argv: list[str]) -> str:
    """The HTTP method a ``gh api`` call uses, ``""`` for its default GET (#5124).

    One reading for the write test and the sub-issue link check, over the raw arguments so
    every spelling counts: ``-X POST``, ``-XPOST``, ``-X=POST``, ``--method[=]POST``, and a
    field (``-f``/``-F`` attached or not, ``--field``, ``--raw-field``, ``--input``), which
    makes a call without a method a POST."""
    method, fields = "", False
    for index, token in enumerate(argv):
        following = argv[index + 1] if index + 1 < len(argv) else ""
        if token in ("-X", "--method"):
            method = following.upper()
        elif token.startswith("--method="):
            method = token.partition("=")[2].upper()
        elif token.startswith("-X"):
            method = token[2:].removeprefix("=").upper()
        elif token.startswith(("-f", "-F")) and not token.startswith("--"):
            fields = True
        elif token.split("=", 1)[0] in _FIELD_FLAGS:
            fields = True
    return method or ("POST" if fields else "")


_PUBLIC_HOSTS = ("github.com", "www.github.com", "api.github.com")
_REMOTE_HOSTS = ("github.com", "www.github.com")


def _github_path(
    value: str, schemes: tuple[str, ...], hosts: tuple[str, ...] = _PUBLIC_HOSTS
) -> str:
    """Match gh on the parsed hostname and once-decoded path."""
    try:
        # urlsplit strips leading spaces and control characters that gh rejects.
        if value.startswith(" ") or re.search(r"[\x00-\x1f\x7f]", value):
            return ""
        url = urlsplit(value)
        if url.scheme not in schemes or url.hostname not in hosts:
            return ""
        # gh accepts arbitrary digit ports. Its URL parser leaves the query raw.
        user, _, host = url.netloc.rpartition("@")
        if not re.fullmatch(r"[a-zA-Z0-9._~!$&'()*+,;=:@%-]*", user):
            return ""
        if not re.fullmatch(r"[^:]+(?::[0-9]*)?", host):
            return ""
        if any(re.search(r"%(?![0-9a-fA-F]{2})", part) for part in (user, url.path, url.fragment)):
            return ""
        return unquote(url.path, errors="strict")
    except ValueError:
        pass
    return ""


def _github_repo_url(value: str, hosts: tuple[str, ...] = _PUBLIC_HOSTS) -> str:
    """gh strips a literal .git suffix from URLs only, never from OWNER/REPO."""
    value = re.sub(r"^git@([a-zA-Z0-9.-]+):", r"ssh://git@\1/", value, flags=re.I)
    path = _github_path(value, ("https", "http", "ssh", "git"), hosts)
    match = re.fullmatch(r"/([\w.-]+/[\w.-]+)/?", path)
    return match[1].removesuffix(".git") if match else ""


def _close_default_repo() -> str:
    """Apply gh's remote priority to configured defaults, then to fetch URLs."""

    def git(*args: str) -> str:
        result = subprocess.run(  # noqa: S603
            ["git", *args],
            env={**os.environ, "LC_ALL": "C"},
            capture_output=True,
            text=True,
            timeout=_REMOTE_TIMEOUT_S,
            check=False,
        )
        if result.returncode == 1 and args[0] == "config":
            return ""  # No matching config key.
        result.check_returncode()
        return result.stdout

    try:
        # Git applies url.*.insteadOf before listing the fetch URLs.
        fetches = dict(re.findall(r"^(\S+)\t(.+) \(fetch\)", git("remote", "-v"), re.M))
        defaults = git("config", "--get-regexp", r"^remote\..*\.gh-resolved$")
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return ""
    settings = {}
    for line in defaults.splitlines():
        key, _, value = line.partition(" ")
        name = key.removeprefix("remote.").removesuffix(".gh-resolved")
        if "." not in name:
            settings[name] = value
    priority = {"upstream": 0, "github": 1, "origin": 2}
    first = ""
    for name in sorted(fetches, key=lambda n: priority.get(n, 3)):
        # gh accepts api.github.com in -R and URLs but skips it as a remote (#5494).
        repo = _github_repo_url(fetches[name], _REMOTE_HOSTS)
        if not repo:
            continue
        first = first or repo
        if value := settings.get(name):
            return repo if value == "base" else value
    return first


FRESH_FLAG = "--agentdeck-fresh"


def prepare_close(argv: list[str], env: dict[str, str]) -> tuple[list[str], str] | None:
    """Bind the checked issue to the actual worker write. None means another command."""
    if "issue" not in argv or "close" not in argv:
        return None
    cleaned = []
    positions = []
    options = {}
    names = {"-R": "--repo", "-r": "--reason", "-c": "--comment"}
    args = iter(argv)
    parsing = True
    supported = True
    show_help = False
    for arg in args:
        if parsing and arg == FRESH_FLAG:
            continue
        cleaned.append(arg)
        if not parsing or not arg.startswith("-"):
            positions.append(len(cleaned) - 1)
            continue
        if arg == "--":
            parsing = False
            continue
        name, sep, value = arg.partition("=")
        if arg[:2] in names and len(arg) > 2:
            # gh treats a lone equals sign as the short flag’s literal value.
            name, sep, value = arg[:2], "=", arg[3:] if len(arg) > 3 and arg[2] == "=" else arg[2:]
        name = names.get(name, name)
        if name == "--help":
            # gh accepts Go boolean spellings. A bare --help takes no value.
            show_help = not sep or value in ("1", "t", "T", "true", "True", "TRUE")
            if not show_help and value not in ("0", "f", "F", "false", "False", "FALSE"):
                supported = False
            continue
        if name not in ("--repo", "--reason", "--comment", "--duplicate-of"):
            supported = False
            continue
        if not sep:
            value = next(args, None)
            if value is None:
                supported = False
                break
            cleaned.append(value)
        options[name] = value
    if [cleaned[i] for i in positions[:2]] != ["issue", "close"]:
        return None
    if (
        len(positions) != 3
        or not supported
        or show_help
        or options.get("--reason", "completed").lower() != "completed"
        or options.get("--duplicate-of")
        or not env.get("AGENTDECK_URL")
        or not any(
            env.get(k)
            for k in ("AGENTDECK_SESSION_KEY", "CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID")
        )
    ):
        return cleaned, ""
    index = positions[2]
    issue = _completion_target(cleaned[index], options.get("--repo", ""), env)
    if issue:
        repo, number = issue.split("#")
        cleaned[index] = f"https://github.com/{repo}/issues/{number}"
    return cleaned, issue


def _completion_target(target: str, repo: str, env: dict[str, str]) -> str:
    path = _github_path(target, ("https", "http"))
    url = re.match(r"/([\w.-]+/[\w.-]+)/(?:issues|pull)/([0-9]+)", path)
    if url:
        repo, number = url.groups()
    else:
        number = target.removeprefix("#").removeprefix("+")
        if not number.isascii() or not number.isdecimal():
            return ""
        repo = repo or env.get("GH_REPO") or _close_default_repo()
        remote = _github_repo_url(repo)
        if remote:
            repo = remote
        elif repo.count("/") == 2:
            host, _, repo = repo.partition("/")
            if host.lower() not in _PUBLIC_HOSTS:
                return ""
        elif env.get("GH_HOST", "github.com").lower() not in _PUBLIC_HOSTS:
            return ""
    repo = repo.lower()
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or len(number) > 20:
        return ""
    return f"{repo}#{int(number)}"


def sub_issue_parent(argv: list[str]) -> tuple[str, int] | None:
    """The ``(owner/name, number)`` an invocation links a sub-issue under, or None (#5124).

    Only ``gh api`` POSTing to an issue's ``sub_issues``; a GET of that list or a reorder
    (``sub_issues/priority``) is not one. The endpoint is found among the raw arguments, not
    the positionals, so a boolean flag before it (``--silent``) cannot hide it; ``-XPOST``
    counts as a method. ``owner/name`` may still hold ``{owner}``/``{repo}`` placeholders."""
    positionals, _flags = _split_flags(argv)
    if not positionals or positionals[0] != "api" or api_method(argv) != "POST":
        return None
    for token in argv[1:]:
        match = _SUB_ISSUES_PATH.match(token.split("?", 1)[0])
        if match is not None:
            return f"{match.group(1)}/{match.group(2)}".lower(), int(match.group(3))
    return None


def target_owner(argv: list[str], *, remote: str | None = None) -> str:
    """Which owner's authority this invocation needs, or ``""`` to refuse it (#2289).

    ``--repo`` wins, then ``gh search --owner`` (#6835), then what the positionals name
    (a URL, ``repos/<o>/…``, ``orgs/<o>``, ``users/<o>``), then the checkout's own remote.
    A search naming several owners has no one authority, so it is refused.
    """
    explicit = repo_flag(argv)
    if explicit:
        return github_identity.owner_of(explicit)
    positionals, flags = _split_flags(argv)
    if positionals[:1] == ["search"]:
        owners = {
            owner.strip().lower()
            for name, value in flags
            if name == "--owner"
            for owner in value.split(",")
        }
        if owners:
            return owners.pop() if len(owners) == 1 else ""
    named = github_authority.owner_in_positionals(positionals)
    if named:
        return named
    resolved = repo_identity(remote=remote) if remote is not None else ""
    return github_identity.owner_of(resolved)


def label_values(argv: list[str]) -> list[str]:
    """Every label an invocation names, case-folded and stripped, empties dropped.

    ``--label X``, ``--label=X``, ``-l X``, ``-lX`` and ``gh issue edit``'s ``--add-label``,
    repeated or comma-separated, as ``gh`` itself accepts them. ``_split_flags`` keeps
    ``-lX`` whole as a flag name, so that spelling is read off the name.
    """
    _positionals, flags = _split_flags(argv)
    values: list[str] = []
    for name, value in flags:
        if name in ("--label", "-l", "--add-label"):
            raw = value
        elif name.startswith("-l") and not name.startswith("--"):
            raw = name[2:]
        else:
            continue
        values.extend(part.strip().casefold() for part in raw.split(",") if part.strip())
    return values


def ownership_label_to_add(
    argv: list[str], repository: str, targets: object
) -> str | None:
    """The ownership label a ``gh issue create`` should gain, or ``None`` (#2505).

    ``targets`` is ``poller_ops.issue_label_targets``' answer. Nothing is added for a
    repository no poller manages, or when the call already names one of that project's
    ownership labels (aliases included). A repository two
    manifests declare honours either's labels and gains the first one's canonical label.
    """
    matches = _label_targets(repository, targets)
    if not matches:
        return None
    owned = _labels_of(matches)
    for value in label_values(argv):
        if value in owned:
            return None
    return matches[0].ownership_labels[0]


def names_assignee(argv: list[str]) -> bool:
    """Whether a ``gh issue create`` names any assignee: ``--assignee X``, ``-a X``, ``-aX``,
    ``--assignee=X`` (#4455). A value that only starts with ``-a`` (a title such as
    ``"-a b"``) is not a flag: a flag name holds no space."""
    _positionals, flags = _split_flags(argv)
    return any(
        name in ("--assignee", "-a")
        or (name.startswith("-a") and not name.startswith("--") and " " not in name)
        for name, _value in flags
    )


def misplaced_start_label(
    argv: list[str], repository: str, targets: object
) -> tuple[str, str] | None:
    """``(label named, the label that starts a Work here)`` when the wrong one is used (#4141).

    The label an invocation names starts a Work in some other repository but not in this
    managed one, so the issue would wait in silence. ``None`` when it also names one that
    works here, when the repository is not managed, or for any label that starts nothing
    anywhere, which is just a label.
    """
    matches = _label_targets(repository, targets)
    if not matches:
        return None
    named = label_values(argv)
    if _labels_of(matches).intersection(named):
        return None
    elsewhere = _labels_of(
        target for target in (targets or ()) if getattr(target, "ownership_labels", ())
    )
    wrong = next((value for value in named if value in elsewhere), None)
    return (wrong, matches[0].ownership_labels[0]) if wrong else None


def _label_targets(repository: str, targets: object) -> list:
    """The ``targets`` that declare ``repository`` and have ownership labels."""
    wanted = github_authority.repository_of(repository)
    if not wanted:
        return []
    return [
        target
        for target in (targets or ())
        if github_authority.repository_of(getattr(target, "repository", "")) == wanted
        and getattr(target, "ownership_labels", ())
    ]


def _labels_of(targets) -> set[str]:
    return {label.strip().casefold() for target in targets for label in target.ownership_labels}


def credential_identity(environment: dict[str, str] | None = None) -> str:
    """A short digest of *whose* view of GitHub this invocation gets.

    Two credentials do not see the same issues — a worker can run on its own
    ``GH_CONFIG_DIR`` and the poller's PAT is repository-scoped — so a cached
    answer fetched under one must never be served to another.  Only a digest is
    kept: the key lands in a shared SQLite file that is not a secret store.
    """
    return _credential_identity(dict(os.environ) if environment is None else environment)


def classify(
    argv: list[str],
    *,
    cwd: str | None = None,
    remote: str | None = None,
    environment: dict[str, str] | None = None,
) -> Invocation:
    """Decide what ``argv`` (without the ``gh`` itself) is."""
    positionals, flags = _split_flags(argv)
    if not positionals:
        return Invocation("write", reason="no subcommand")

    group = positionals[0]
    verb = positionals[1] if len(positionals) > 1 else ""

    if (group, verb) in WATCH_COMMANDS:
        return Invocation(
            "refuse", reason=f"`gh {group} {verb}` is a poll, not a read", group=group, verb=verb
        )

    if group == "api" and verb == "graphql":
        cacheable = _graphql_is_a_query(flags)
    elif group == "api":
        # `gh api` is a read only for GET, which is its default until a method
        # or a field is named.  Anything that can mutate goes straight through.
        method = api_method(argv)
        if method not in ("", "GET"):
            return Invocation("write", reason=f"gh api {method}", group=group, verb=verb)
        cacheable = True
    else:
        cacheable = (group, verb) in READ_COMMANDS

    if not cacheable:
        return Invocation(
            "write",
            invalidates=_prefix(group, cwd=cwd, remote=remote, environment=environment),
            reason=f"{group} {verb}".strip(),
            group=group,
            verb=verb,
        )

    for name, _value in flags:
        if name in WATCH_FLAGS:
            return Invocation(
                "refuse", reason=f"{name} is a poll, not a read", group=group, verb=verb
            )

    rendered = sorted(_normalize(name, value) for name, value in flags)
    # `--repo` names the target explicitly; without it the answer depends on
    # where the worker happens to stand, so the resolved remote joins the key.
    scope = ""
    for name, value in flags:
        if name in ("-R", "--repo") and value:
            scope = value
    if not scope:
        scope = repo_identity(cwd=cwd, remote=remote)

    material = "\x00".join([scope, *positionals, *rendered])
    digest = hashlib.sha256(material.encode("utf-8", "replace")).hexdigest()[:32]
    identity = credential_identity(environment)
    return Invocation(
        "read",
        key=f"gh-shim:v1:{identity}:{group}:{digest}",
        reason=" ".join(shlex.quote(part) for part in positionals[:2]),
        group=group,
        verb=verb,
    )


_GRAPHQL_MUTATION = re.compile(r"\bmutation\b", re.IGNORECASE)


def _graphql_is_a_query(flags: list[tuple[str, str]]) -> bool:
    """Is this ``gh api graphql`` asking a question rather than changing something?

    GraphQL is the poller's expensive path and it travels by POST, so the
    method test above would wave every one of these through ungated — leaving
    the shim's whole GraphQL floor unable to gate any GraphQL at all.  Instead
    the query text itself decides.  Anything this cannot read outright — a
    mutation, a ``@file`` reference, a body on stdin — is treated as a write,
    because guessing wrong towards "read" would cache a mutation's answer.
    """
    for name, value in flags:
        if name in ("--input", "--method") or name.startswith("-X"):
            return False
        if name in ("-f", "--field", "-F", "--raw-field"):
            field, _, body = value.partition("=")
        elif name.startswith(("-f", "-F")) and not name.startswith("--"):
            # Attached, as `api_method` reads it too: `-fquery=…` splits into the
            # name `-fquery` and the body (#5263 review).
            field, body = name[2:], value
        else:
            continue
        if body.startswith("@"):
            return False
        # Only the operation text, but anywhere in it: a leading `# comment` or a
        # second operation picked by `operationName` would otherwise pass a
        # mutation as a read. A variable that says "mutation" is not one (#5263).
        if field == "query" and _GRAPHQL_MUTATION.search(body):
            return False
    return True


def _prefix(
    group: str,
    *,
    cwd: str | None,
    remote: str | None,
    environment: dict[str, str] | None,
) -> str:
    """The key prefix a write against ``group`` makes stale."""
    del cwd, remote  # Invalidation is per credential and group, not per repo.
    return f"gh-shim:v1:{credential_identity(environment)}:{group}:"


def is_terminal(group: str, verb: str, payload: object) -> bool:
    """Can this answer still change on GitHub?

    Only claimed where `gh` was asked for the state outright and said the thing
    is finished.  Everything else is treated as still open, because the cost of
    guessing wrong is an hour of serving a stale answer.
    """
    if (group, verb) not in (("issue", "view"), ("pr", "view")):
        return False
    if not isinstance(payload, dict):
        return False
    state = payload.get("state")
    return isinstance(state, str) and state.upper() in ("CLOSED", "MERGED")
