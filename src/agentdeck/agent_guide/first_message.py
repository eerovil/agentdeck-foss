"""A Work's first message, from its repository's settings (#6675)."""

from __future__ import annotations

from ..config import WorkControllerRepository
from ..work_controller.policy import work_branch
from .composer import Composer, WorkFacts


def write(
    issue: str,
    repo: WorkControllerRepository,
    into: WorkControllerRepository | None = None,
    *,
    branch: str = "",
    asked: str = "",
) -> str:
    """``into`` is the repository its pull request goes into, when not ``repo``. ``issue`` is
    empty for a Work whose issue is still being filed; ``asked`` is then what it will say."""
    into = into or repo
    return Composer().first_message(
        WorkFacts(
            issue=issue,
            branch=branch or work_branch(issue, repo),
            repository=repo.repository,
            into=into.repository,
            base=into.base,
            asked=asked,
            checks=tuple(into.required_checks),
            tests=tuple(test.name for test in into.tests),
            copy_questions=repo.copy_questions,
            agent_tests=into.agent_tests,
            nightly_tests=into.nightly_tests,
        )
    )
