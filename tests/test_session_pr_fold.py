"""#2711: finished pull requests fold behind one chip under the transcript."""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import async_playwright
from test_web import _app_with_state, _client, _live_server, _session_action_bar

from agentdeck.git_context import GitContext, PullRequestContext
from agentdeck.models import IssueRef
from agentdeck.web.render import fold_pull_requests

KEY = "claude_code:test:sid1"


def _pull(number, status="merged", draft=False, size=None):
    additions, deletions, files = size or (None, None, None)
    return PullRequestContext(
        additions=additions,
        deletions=deletions,
        source_files=files,
        repository="eerovil/store",
        number=number,
        title=f"Pull {number}",
        url=f"https://github.com/eerovil/store/pull/{number}",
        status=status,
        draft=draft,
    )


def test_two_or_more_finished_pull_requests_fold_and_open_ones_stay():
    pulls = (_pull(1), _pull(2, "open"), _pull(3), _pull(4, "open", draft=True), _pull(5))

    shown, fold = fold_pull_requests(pulls)

    assert [pull.number for pull in shown] == [2, 4]
    assert fold is not None and [pull.number for pull in fold.pulls] == [1, 3, 5]
    assert fold.label == "3 PRs merged"


def test_one_finished_pull_request_is_not_folded():
    pulls = (_pull(1), _pull(2, "open"))

    assert fold_pull_requests(pulls) == (pulls, None)
    assert fold_pull_requests(()) == ((), None)


def test_the_fold_names_its_status():
    assert fold_pull_requests((_pull(1, "closed"), _pull(2, "closed")))[1].label == "2 PRs closed"
    mixed = fold_pull_requests((_pull(1, "closed"), _pull(2)))[1]
    assert (mixed.label, mixed.status) == ("2 PRs done", "done")


def test_an_unknown_status_is_never_folded():
    # `is_terminal` is an explicit set, so a status GitHub invents later stays a chip.
    pulls = (_pull(1), _pull(2), _pull(3, "queued"))

    shown, fold = fold_pull_requests(pulls)

    assert [pull.number for pull in shown] == [3]
    assert [pull.number for pull in fold.pulls] == [1, 2]


async def test_the_session_page_folds_finished_pull_requests(tmp_path):
    app = _app_with_state(tmp_path, with_transcript=True)
    app.state.assistant._contexts.update(
        {
            KEY: GitContext(
                "eerovil/store",
                "agent/issue-502",
                False,
                (
                    _pull(3487, size=(4, 1, 1)),
                    _pull(3485),
                    _pull(3410),
                    _pull(3500, "open", size=(120, 30, 3)),
                ),
            )
        }
    )

    async with _client(app) as client:
        response = await client.get(f"/sessions/{KEY}")

    action_bar = " ".join(_session_action_bar(response.text).split())
    assert f'<details class="pr-fold" data-keep-open="related-prs:{KEY}">' in action_bar
    assert "3 PRs merged</summary>" in action_bar
    head, _, folded = action_bar.partition('<details class="pr-fold"')
    assert "PR #3500 · open" in head and "PR #3487" not in head
    for number in (3487, 3485, 3410):
        assert f"PR #{number} · merged" in folded
    # Its size, source files only, with the file count in the title (#4967); a chip whose
    # size is unknown reads as it did, and a folded chip carries its size too.
    assert "PR #3500 · open · <span class=\"pr-size\" data-pr-size>+120/\u221230</span>" in head
    assert "(3 source files; tests, docs and other non-code files left out)" in head
    assert "PR #3485 · merged </a>" in folded
    assert "+4/\u22121</span>" in folded and "(1 source file;" in folded
    assert "<details open" not in action_bar


@pytest.mark.browser
async def test_an_opened_fold_stays_open_through_a_push(tmp_path, monkeypatch):
    # The row is one live fragment, replaced whole whenever anything in it changes; an open
    # fold must not snap shut under the reader, and closed it adds no height to the row.
    app = _app_with_state(tmp_path, with_transcript=True)
    state = app.state.app_state
    state.add_issue(KEY, IssueRef("eerovil/issues", 502))
    state.update_session(
        replace(
            state.sessions[KEY],
            issue_url="https://github.com/eerovil/issues/issues/502",
            issue_status="open",
            issue_status_kind="open",
        )
    )
    context = GitContext(
        "eerovil/store",
        "agent/issue-502",
        False,
        (
            _pull(3487, size=(48, 12, 2)),
            _pull(3485),
            _pull(3410, size=(5, 0, 1)),
            # A sized chip is no taller than the fold's summary (#4967).
            _pull(3501, "open", size=(1240, 315, 14)),
        ),
    )
    app.state.assistant._contexts.update({KEY: context})

    async def resolve(sessions, *, force=False):
        return {session.key: context for session in sessions}

    # The stream re-resolves the chat's git context; keep it the one above, not this host's.
    monkeypatch.setattr(app.state.assistant.context_resolver, "resolve", resolve)
    shots = os.environ.get("AGENTDECK_SCREENSHOT_DIR")

    async with _live_server(app) as base, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        page = await browser.new_page(
            viewport={"width": 390, "height": 844}, service_workers="block"
        )
        await page.goto(f"{base}/sessions/{KEY}")
        # The stream's first news draws every part again, this row included; measured before
        # it lands, the summary can be swapped out between lookup and measurement.
        links = page.locator('[data-panel="related-links"]')
        drawn = "() => document.querySelector('[data-panel=related-links]').lastPanel"
        await page.wait_for_function(drawn)
        fold = links.locator("details.pr-fold")
        summary = fold.locator("summary")
        await summary.wait_for(state="visible")
        assert await summary.inner_text() == "3 PRs merged"
        assert await fold.evaluate("el => el.open") is False
        open_pr = links.locator("a.pr-link.pr-open")
        closed_height = (await summary.bounding_box())["height"]
        assert abs(closed_height - (await open_pr.bounding_box())["height"]) < 1
        # The ChatGPT review chip left chat pages (#2864).
        assert await links.locator(".chat-chip").count() == 0
        bar = page.locator("#session-action-bar")
        if shots:
            await bar.screenshot(path=str(Path(shots) / "issue-2711-folded.png"))

        await summary.click()
        merged = fold.locator("a.pr-link.pr-merged")
        await merged.first.wait_for(state="visible")
        assert await merged.count() == 3
        before = await page.evaluate(drawn)
        pulls = (*context.pull_requests, _pull(3502, "open"))
        context = replace(context, pull_requests=pulls)
        app.state.assistant._contexts.update({KEY: context})
        state.sessions_changed((KEY,))
        await page.wait_for_function(f"before => ({drawn})() !== before", arg=before)
        assert await fold.evaluate("el => el.open") is True
        assert await merged.count() == 3
        if shots:
            await bar.screenshot(path=str(Path(shots) / "issue-2711-opened.png"))
        await browser.close()
