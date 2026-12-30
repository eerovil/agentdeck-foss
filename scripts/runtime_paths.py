#!/usr/bin/env python3
"""Print the repository files the persistent runtime loads, one per line.

`scripts/deploy-live.sh` restarts the runtime only when a merge touches one of
these. The list used to be kept by hand and drifted: `jobs.py` was missing, so
#2826's spill to the dev cluster deployed as a web-only change and never went
live (#2835). Walking the imports instead means a new runtime module is covered
by the deploy that adds it.

Each root below is printed, and every ``agentdeck`` module its imports reach is
printed too, imports inside functions included, because the runtime imports
lazily. ``__main__.py`` is printed but not followed: it is also the web
server's entry point and imports the whole web app at the top, so following it
would restart the runtime for every merge.

Standard library only and no ``agentdeck`` import, so it reads whichever
checkout it is pointed at. Exits non-zero when ``runtime.py`` is missing or a
file does not parse; the deploy then assumes the runtime moved.

``--services`` lists the services process's files instead (#4016): the Work router and the
merge release, which the deploy restarts after the web when one of them moved. The projects'
settings files are among them, as the process reads their labels when it starts (#4794),
and the rule folder, which it writes a Work's first message from.

``--runner`` lists the files of the new core's runner (#6692). It is the same walk, except for
imports that only a type checker reads and the few in ``RUNNER_NOT_FOLLOWED``, which the runner
never comes to;
``tests/test_core_borders.py`` proves that with a real one.

``--speech`` lists the files of voice mode's speech program, which imports none of the deck's.

Usage: runtime_paths.py [--runtime | --services | --runner | --speech] [REPO]
(defaults to ``--runtime`` and this script's repository)
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

PACKAGE = "agentdeck"
SRC = Path("src")

# Files the runtime loads that no import walk finds, or must not follow.
FIXED = (
    "pyproject.toml",
    "uv.lock",
    ".python-version",  # another Python rebuilds the environment it runs from
    "systemd/agentdeck-codex.service",
    "src/agentdeck/__main__.py",
)

# Where the walk starts: the runtime itself, and the modules its workers run.
ROOTS = (
    "src/agentdeck/runtime.py",
    "src/agentdeck/providers/claude_code/restart.py",
    "src/agentdeck/providers/claude_code/usage.py",
    "src/agentdeck/providers/claude_code/worker.py",
    "src/agentdeck/providers/codex/appserver.py",
    "src/agentdeck/providers/codex/runtime_client.py",
    "src/agentdeck/providers/codex/worker.py",
    "src/agentdeck/providers/delivery.py",
    "src/agentdeck/providers/usage.py",
)


# Voice mode's speech program: imports none of the deck's code, so its files are listed.
SPEECH = ("scripts/speech_server.py", "systemd/agentdeck-speech.service")

# The services process (``agentdeck services``), walked the same way.
SERVICES_FIXED = (
    "pyproject.toml",
    "uv.lock",
    ".python-version",  # another Python rebuilds the environment it runs from
    "systemd/agentdeck-services.service",
    "src/agentdeck/__main__.py",
)
SERVICES_ROOTS = ("src/agentdeck/services_process.py",)


# The new core's runner (``python -m agentdeck.core.runner``).
RUNNER_FIXED = (
    "pyproject.toml",
    "uv.lock",
    ".python-version",  # another Python rebuilds the environment it runs from
    "systemd/agentdeck-runner.service",
)
RUNNER_ROOTS = ("src/agentdeck/core/runner.py",)
# (the module that imports, what it imports): not followed for the runner.
RUNNER_NOT_FOLLOWED = frozenset(
    {
        # Looked up only when somebody asks this package for a provider.
        ("agentdeck.providers", "agentdeck.providers.known"),
        # Which account speaks on GitHub: the poller's side of it.
        ("agentdeck.github_accounts", "agentdeck.poller_ops"),
    }
)


def _module_file(repo: Path, dotted: str) -> Path | None:
    """The file a dotted ``agentdeck`` module name lives in, if it exists."""
    parts = dotted.split(".")
    if not parts or parts[0] != PACKAGE:
        return None
    base = repo / SRC / Path(*parts)
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def _package_of(repo: Path, path: Path) -> list[str]:
    """The dotted package a file sits in, as parts: ``agentdeck/x/y.py`` -> x."""
    # A package's own __init__ sits in that package, like any module beside it.
    return list(path.relative_to(repo / SRC).parts[:-1])


class _RunCode(ast.NodeTransformer):
    """Takes out what only a type checker reads."""

    def visit_If(self, node: ast.If) -> ast.AST | list[ast.stmt]:
        if isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
            return node.orelse
        return self.generic_visit(node)


def _imports(repo: Path, path: Path, *, run_code_only: bool = False) -> set[str]:
    """Every dotted ``agentdeck`` name ``path`` imports, at any depth."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    if run_code_only:
        tree = _RunCode().visit(tree)
    package = _package_of(repo, path)
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                if node.level > len(package):
                    continue
                anchor = package[: len(package) - (node.level - 1)]
                base = ".".join([*anchor, *([node.module] if node.module else [])])
            else:
                base = node.module or ""
            names.add(base)
            # `from . import x` and `from .pkg import mod` may name submodules.
            names.update(f"{base}.{alias.name}" for alias in node.names)
    return {name for name in names if name == PACKAGE or name.startswith(PACKAGE + ".")}


def runtime_paths(repo: Path, roots=ROOTS, fixed=FIXED, not_followed=frozenset()) -> list[str]:
    seen: set[Path] = set()
    if not (repo / roots[0]).is_file():
        raise FileNotFoundError(f"{roots[0]} is missing from {repo}")
    # The other roots are reached from the runtime anyway; naming them only keeps
    # a lazily imported worker module listed if that import ever moves.
    pending = [repo / root for root in roots if (repo / root).is_file()]
    while pending:
        path = pending.pop()
        if path in seen:
            continue
        seen.add(path)
        dotted = path.relative_to(repo / SRC).with_suffix("").parts
        module = ".".join(dotted).removesuffix(".__init__")
        for name in _imports(repo, path, run_code_only=bool(not_followed)):
            if any(
                module == at and (name == cut or name.startswith(f"{cut}."))
                for at, cut in not_followed
            ):
                continue
            parts = name.split(".")
            # Importing a.b.c runs every package __init__ on the way down.
            for depth in range(1, len(parts) + 1):
                found = _module_file(repo, ".".join(parts[:depth]))
                if found is not None and found not in seen:
                    pending.append(found)
    walked = {str(path.relative_to(repo)) for path in seen}
    return sorted(walked | set(fixed))


def main(argv: list[str]) -> int:
    args = argv[1:]
    if "--speech" in args:
        print("\n".join(SPEECH))
        return 0
    services = "--services" in args
    runner = "--runner" in args
    args = [arg for arg in args if arg not in ("--services", "--runner", "--runtime")]
    repo = Path(args[0]) if args else Path(__file__).resolve().parent.parent
    roots, fixed = (SERVICES_ROOTS, SERVICES_FIXED) if services else (ROOTS, FIXED)
    if runner:
        roots, fixed = RUNNER_ROOTS, RUNNER_FIXED
    try:
        paths = runtime_paths(
            repo.resolve(), roots, fixed, RUNNER_NOT_FOLLOWED if runner else frozenset()
        )
        if services:
            manifests = sorted(repo.glob("poller/manifests/*/poller.toml"))
            # A Work's first message is made from the rules, read once a process (#6675).
            rules = sorted(repo.glob("src/agentdeck/agent_guide/rules/**/*.txt"))
            paths += [str(path.relative_to(repo)) for path in (*manifests, *rules)]
    except (OSError, SyntaxError, ValueError) as exc:
        print(f"runtime_paths: {exc}", file=sys.stderr)
        return 1
    print("\n".join(paths))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
