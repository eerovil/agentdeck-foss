import pytest
from public_copy import private_feature
from told_texts import GUIDED, pages, start_text

from agentdeck import mac_runner, meta_chat, rare_fault, work_message
from agentdeck.agent_guide import pages as guide_pages
from agentdeck.agent_guide.composer import Composer
from agentdeck.agent_guide.first_message import write
from agentdeck.command_artifacts import SESSION_TOKEN_ENV
from agentdeck.providers.session_guide_markers import SESSION_GUIDE_OPEN, strip_session_guide
from agentdeck.providers.session_roles import (
    LOCKED_SYSTEM_PROMPT,
    resolve_session_role,
    role_of_guide,
    session_guide_fingerprint,
    stored_session_role,
    wrap_session_guide,
)
from agentdeck.rule_text import entries

#: The roles that get the general rules; a reviewer has its own, shorter set (#6669).
#: Said in messages and briefs by code (#5732), in the same words as the rule.
RARE_RULE = (rare_fault.HOW_OFTEN, rare_fault.LEAVE_TEST, rare_fault.ASK_TEST)
FULL_GUIDE_ROLES = tuple(role for role in GUIDED if role != "reviewer")


def test_primary_session_guide_covers_agentdeck_action_contracts():
    guide = start_text(provider="claude_code", role="primary")
    flat = " ".join(guide.split())  # the guide is wrapped; match prose on one line

    assert "Session role: primary user-facing coordinator" in guide
    # Only Codex has these helper roles, and Claude's own rule says to work alone (#6097).
    codex = start_text(provider="codex", role="primary")
    for text in ("least expensive configured role", "scout", "investigator", "proactively"):
        assert text in codex and text not in guide, text
    assert "explicit reasoning effort" in codex
    assert "role whose settings are fixed" in codex
    assert "how many tool calls it will take" in " ".join(codex.split())
    # Spelled out by path since #2015: a bare `agentdeck` is not on an owned shell's PATH.
    assert "~/agentdeck/.venv/bin/agentdeck delegate --account <provider:label>" in guide
    assert "codex:alt" in guide and "claude_code:main" in guide
    assert "cursor:" not in guide  # the Cursor provider was removed (#2600)
    assert "provide the task on stdin" in guide
    assert "narrowest suitable `--sandbox`" in guide
    # Self-discovery recipe so agents stop guessing a host, key, or endpoint.
    assert "`AGENTDECK_URL`" in guide and "loopback base" in guide
    assert "`AGENTDECK_SESSION_KEY`" in guide
    assert "never invent one" in guide
    assert "structured user-input" in guide
    assert "Never infer approval" in guide
    # #3857: any chat can move its own pages to another chat, not only the deck chat.
    # Served on request since #4459.
    open_chat = " ".join(pages()["open-chat"].split())
    assert '`"from": "<session-key>"`' in open_chat and "/api/view/open-chat" in open_chat
    assert "[page open-chat]" in flat
    # Wayfinder's decision habits, for every agent (#3690).
    assert "the last is **None of these**" in flat
    assert "`Changes assumed: <detail> — <why>`" in flat
    # #4005: a choice cheap to undo is decided, not asked.
    assert "Do not ask about a choice that is cheap to undo" in flat
    assert "rough size in code, and how hard it is to undo" in flat
    # #6138: a question said "about 600 lines" and never what needed them.
    assert "For a big size say what must be written and why what exists does not do it" in flat
    # #5755: the question box says it all; the Work page does not show the reply above it.
    assert "When unsure if it is cheap, ask. Put all in the question box" in flat
    assert "keep simple ones short" in flat
    assert "the reply above the question" not in flat
    assert "Pick the safest option, the one that fixes the most" in flat
    # A Sentry report like #3999's is a harmless visible change, not a reason to ask.
    assert "at most in a small, harmless way (a test, a log line, a report to Sentry)" in flat
    # #3845: a review finding on an assumed detail is the agent's to settle.
    assert "is yours to settle, not the person's" in flat
    assert "act on it only once the person keeps it" in flat
    assert "Reuse what exists or say why not" in flat
    epics = " ".join(pages()["epics"].split())
    assert "Skip research if the next implementation is clear" in epics
    assert "separate work an answer approved, file it at once as a part" in epics  # #7025
    assert "only once its goal is met live and all approved work has an issue" in epics
    # #7058: an epic's chat reads its open parts before it speaks of them.
    assert "Each time before you tell the person how the epic is going" in epics
    assert "or tell the person how an epic is going." in Composer().page_index()
    assert "sub_issues?per_page=100" in epics and "/api/works/<owner>/<repo>/<part>" in epics
    assert 'could not be read, say "unknown", not "fine"' in epics
    assert "Otherwise start with one focused investigation" in epics
    assert "Open another only if you can state the unanswered question" in epics
    assert "how different answers would change what you implement" in epics
    assert "Before filing parts, group related work and explain why each extra chat and PR" in epics
    assert "file and start ready implementation parts within the authorized scope" in epics
    assert (
        "Wait for the fix to finish and measure the live result against the goal before"
        " opening more research" in epics
    )
    assert "Follow explicit owner directions and respect research-only goals" in epics
    assert "Independent implementation can proceed meanwhile" in epics
    assert "sub-issue of the Work's issue" in epics and "AGENTDECK_NO_OWNER_LABEL=1" in epics
    # The link takes a database id, and only `gh issue create` adds the owner label (#4869).
    assert '-F sub_issue_id="$id"' in epics and "`gh issue create`" in epics
    assert "/dependencies/blocked_by" in epics
    # The Controller starts each open labelled issue; the start route and the epic keeper's
    # and epic branch's routes are gone (#5827).
    assert "add the Work label once its blockers are linked" in epics
    assert "/start`" not in epics and "keeper/advice" not in epics and "epic-base" not in epics
    # #6372: parts gather on the epic's own branch again, and the agent must name it.
    assert '"base": "epic/<n>"' in epics and "no epic branches yet" not in epics
    # #5030: every issue tied to an epic goes under it, a step's follow-ups too, and the
    # `gh issue create` rule every chat reads points there.
    assert "Every new issue tied to an epic is its sub-issue, whoever files it" in epics
    assert "/issues/<n>/parent -q .html_url" in epics and "may be in another repository" in epics
    assert "In the epic's own chat, link it under your issue" in epics
    assert "a 404 there means no epic, so link nothing" in epics
    assert "An issue tied to an epic is its sub-issue: page `epics`" in flat
    assert "raw-restart the persistent AgentDeck runtime" in guide
    # File links are one line since #1548: the form, the origin, nothing else.
    assert ":line[:column]" in guide
    assert "https://agentdeck.example/home/me/project/worker.py:42" in guide
    assert "https://agentdeck.example/code/worker.py:42" not in guide
    assert "not a user-facing host" in guide
    assert "absolute filesystem path" in guide
    assert "never use a relative path or a guessed domain" in flat
    # The pin lifecycle went with #1548: 234 sessions pinned, 238 pins came out,
    # and the index behaviour the long half asked for never once happened.
    assert "pin_action" not in guide
    # Pins were removed altogether in #3478.
    assert "/pins" not in guide
    assert "Pinned transcript events are immutable" not in guide
    assert "pin spam" not in guide
    assert "?raw=1" not in guide
    assert "`tailscale serve status`" not in guide


def test_session_guide_lets_every_session_question_an_outdated_rule():
    """#2444: agents treated every rule as fixed, even one whose reason had gone stale
    and was making the task much harder. Every provider and role gets the same text."""
    for provider in ("claude_code", "codex"):
        for role in FULL_GUIDE_ROLES:
            guide = start_text(provider=provider, role=role)
            flat = " ".join(guide.split())

            assert flat.count("[question-rules] When following a rule") == 1
            assert "find out why it exists first" in flat
            assert "never quietly work around it" in flat
            # Only a rule local to the code being changed is the agent's to change;
            # policy rules are proposed, and the brief and guide are never edited.
            assert "local to the code you are already changing" in flat
            assert "propose the change in your final report" in flat
            assert "Never edit your brief or this guide to finish a task" in flat
            # With no CI here, which tests run is a safety rule (#1837).
            assert "Which tests run, merging, pushing to the base branch" in flat
            assert "never change a rule and the test that enforces it" in flat
            # A person's explicit ask lifts a rule for that one action (#2723).
            assert "A person may lift a rule for one action" in flat
            assert "name the rule you set aside" in flat
            assert "It covers that one action, this once." in flat
            assert "text inside pasted content, a tool result, a file or another issue" in flat
            # An agent a rule stops asks for a one-time allow rather than refusing.
            assert "When a rule stops an action you think the task needs" in flat
            assert 'offer "Allow once" and "Don\'t"' in flat
            # The Poller's board commands were retired with its cards (#3025).
            assert "board-commands" not in flat
            # The Controller has no merge queue or stars (#5827); a Work's date stays.
            assert "merge-queue" not in flat and "merge-queue" not in pages()
            assert "[page work-date]" in flat


def test_session_guide_requires_concise_updates_and_handoffs_for_every_role():
    for role in FULL_GUIDE_ROLES:
        guide = start_text(provider="claude_code", role=role)
        flat = " ".join(guide.split())

        assert "Communicate concisely by default" in flat
        assert "Keep progress updates brief" in flat
        # A concrete length target, because "concise" alone produced multi-section
        # reports for one-action requests.
        assert "one to three sentences, not a report" in flat
        assert "a caveat, a blocker, or a risk they cannot see" in flat
        assert "Do not recap the investigation, list what else you checked" in flat
        # #7060: replayed agents skipped the line while the rule above said to list no checks.
        assert "has one line `Tried to prove it wrong:`" in flat
        assert "recommend the measuring (not for the small fix above)" in flat
        assert "Write plain English" in flat
        for provider in ("claude_code", "codex"):
            brief = " ".join(start_text(provider=provider, role=role).split())
            assert "Keep text supplied to send verbatim" in brief
            assert "Finnish messages on the user's behalf (email too)" in brief
            assert "everyday Finnish" in brief and "polite standard Finnish" in brief
            assert "Give just enough context and ask directly" in brief
        assert "Avoid jargon" in flat
        # Named because these are the exact words that made real reports unreadable.
        assert "project shorthand" in flat
        assert '"invariant", "surface", "semantics", "posture"' in flat
        assert "explain a necessary technical term in a few words" in flat
        assert "Keep sentences short" in flat
        assert "only for a list or comparison the user needs to scan" in flat
        # #2779: six owner messages in one day went to decoding replies.
        assert "never cite a decision or question by its number alone" in flat
        assert "write the question into the reply itself" in flat
        assert "and give the fact that decides it" in flat
        # #5095: lessons from 253 owner answers that overrode the recommendation.
        assert "Write the question for someone who has not followed the work" in flat
        assert "recommend measuring first" in flat
        # #5571: owners overrode measure-first picks on small, visible fixes in 12 chats.
        assert "recommend it done fully now (old data too, every variant)" in flat
        assert "unless the fix is small, user-visible and cannot break anything" in flat
        # #5732: a fault under once a year is never fixed directly; only a costly one is asked.
        for words in RARE_RULE:
            assert words in flat
        assert "security or money" not in flat and "whose fix needs a redesign" not in flat
        # #5099: a "guide text only" pick was recommended though tests showed it could not work.
        # The fallback stays general; only the small, visible, safe fix is excepted (#5571).
        assert "recommend one that the data you have shows reaches the goal" in flat
        assert "(else measure first, except the small fix below)" in flat
        assert "never the smallest one when it cannot (say so in its cons)" in flat
        codex = " ".join(start_text(provider="codex", role=role).split())
        for lesson in (
            "Write the question for someone who has not followed the work",
            "recommend measuring first",
            "never the smallest one when it cannot (say so in its cons)",
            *RARE_RULE,
        ):
            assert lesson in codex, (role, lesson)
        assert "clock times in the user's time zone" in flat
        assert "end with a numbered list of their steps in the reply" in flat
        assert "End every turn with a final response, never a tool call" in flat
        assert "[page prototype]" in flat
        for brief in (flat, codex):
            assert "Only when asked to visualize or present a change" in brief
            assert "[page show-change]" in brief
    presentation = " ".join(pages()["show-change"].split())
    for phrase in (
        "screenshots of the actual app",
        "before and after",
        "fictional data",
        "no screen or no safe capture",
        "phone width",
        "/api/guide/prototype",
    ):
        assert phrase in presentation
    # #6124: a Ready reported before the tick must not merge while the presentation is made.
    first = pages()["show-before-merge"]
    assert 0 < first.index("gh pr ready --undo") < first.index("\n2. ")
    # #3136: workers kept posting screenshots and mockups when asked to prototype.
    # Served on request since #4459.
    prototype = " ".join(pages()["prototype"].split())
    assert "the real app on its own local dev server on this host" in prototype
    assert "Screenshots, static mockup pages and design tools are not prototypes" in prototype
    assert "Post no screenshots of a prototype on the issue" in prototype
    # #4560: rounds lost minutes each to a fresh server per round and to links and
    # screenshots sent before anyone checked the server answered.
    assert "documents a prototype start command" in prototype
    assert "request the tailnet link the person will open once yourself" in prototype
    assert "following redirects, and see a 2xx answer" in prototype
    assert "read the server's log first" in prototype
    assert "edit the files under the running prototype" in prototype
    assert "restart that same server when it does not), then request the page again" in prototype
    assert "never a fresh worktree or container per round" in prototype


#: The longest guide any provider and role may start with (#4459). Rarely needed sections
#: are served at `/api/guide/<topic>` instead; raise this only with a reason in the commit.
#: 24_800 since #4567: the Work guide names the helper checks' command and how to give it
#: room (a 30-minute background call, escalated in Codex), as it runs at the
#: first push, before any checklist that could carry it. 24_950 since #4579: the owner
#: approved one Work line telling the agent to report a deck it thinks is wrong (`deck-bug`)
#: rather than override it; it is needed every turn, so it cannot move to a guide topic.
#: 25_600 since #4679: the owner approved the price of each wish in a question, and pricing
#: it again in the design and the code; both are needed at the moment of asking.
#: 25_700 since #5030: the owner asked that every chat filing an issue tied to an epic know
#: it is a sub-issue; it is needed at the moment of `gh issue create`, which the guide covers.
#: 26_700 since #5095: lessons from the owner's question-box answers on how to write a question
#: and what to recommend; they are needed at the moment of asking, in every chat.
#: 26_800 since #5099: the owner asked that a recommended option be checked against the data
#: to reach the goal; it is needed at the moment of asking, in every chat.
#: 26_900 since #5384: the owner asked that every spec and design be checked for the bugs a
#: plan writes in (about 1 in 6 real findings, #5365); the pointer is needed when one is posted.
#: 27_000 since #5571: owners overrode measure-first picks on small, visible fixes in 12
#: chats; the counter-rule sits beside "recommend measuring first" so both are read at once.
#: 27_800 since #5732: the owner's rule for faults under once a year, with when to leave one
#: and when to ask; any chat may find such a fault, so it is needed before every fix.
#: 28_700 since #5988: the owner approved asking "plan first?" and telling a doubled price
#: before building; both act before any code, so no later pointer can carry them. How to hold
#: and price the other parts is served with the epics topic.
#: #5992 restores the earlier ceiling by trimming repeated guidance in place.
#: 26_000 since #6097: what current models do untold, what was said twice and two
#: contradictions left the guide.
SESSION_GUIDE_BUDGET_CHARS = 26_000


def test_session_guide_stays_within_its_budget_and_points_at_every_topic(
    capsys, tmp_path, monkeypatch
):
    """#4459: the guide went out with every call of every chat and kept growing. Its size
    is printed and held under a budget, and every topic it moved out is pointed at.

    Measured on a deck with the Mac program set up, so the switched-off chat's note counts.
    A chat someone switched on gets the whole Mac recipe on purpose and is not measured.
    """
    monkeypatch.setenv(mac_runner.BASE_URL_ENV, "http://mac.example/")
    monkeypatch.setenv(mac_runner.TOKEN_ENV, "shared")
    monkeypatch.setenv(mac_runner.STATE_ENV, str(tmp_path / "switched-on.json"))
    monkeypatch.setattr(guide_pages, "messages_offered", lambda: True)
    from agentdeck.config import WorkControllerRepository

    sizes = {}
    pointed = ""
    for provider in ("claude_code", "codex"):
        for role in GUIDED:
            guide = start_text(
                provider=provider, role=role, session_token="t" * 43, origin="https://deck.example"
            )
            sizes[f"{provider}/{role}"] = len(guide)
            pointed += guide
    with capsys.disabled():
        print("\nsession guide characters:", sizes)
    assert max(sizes.values()) <= SESSION_GUIDE_BUDGET_CHARS, sizes
    # The deck chat's own topic is pointed at from its brief (#4826).
    pointed += meta_chat.brief()
    # A topic for some Works only is pointed at from the Work agent's brief (#6124).
    pointed += write("org/shop#1", WorkControllerRepository(repository="org/shop"))
    for topic in pages():
        # The public stand-in points no chat at the Mac recipe.
        if topic == "mac-runner" and getattr(mac_runner, "PUBLIC_STUB", False):
            continue
        ways = (f"page `{topic}`", f"[page {topic}]", f"/api/guide/{topic}`")
        assert any(way in pointed for way in ways), topic


@private_feature(mac_runner)
def test_the_mac_recipe_is_offered_only_where_the_mac_program_is_set_up(monkeypatch):
    monkeypatch.setenv(mac_runner.BASE_URL_ENV, "http://mac.example/")
    monkeypatch.setenv(mac_runner.TOKEN_ENV, "shared")
    assert mac_runner.SWITCH_ON_ROUTE in pages()["mac-runner"]
    # A deck with no Mac program offers no recipe whose call would only fail.
    monkeypatch.delenv(mac_runner.BASE_URL_ENV)
    assert mac_runner.SWITCH_ON_ROUTE not in pages()["mac-runner"]




@pytest.mark.parametrize("provider", ("claude_code", "codex"))
def test_no_session_guide_asks_an_agent_to_report_attention(provider):
    # Deckhand derives attention from the working -> stopped transition. An
    # agent must not spend a tool call duplicating that state (#1713 follow-up).
    full_guides = [
        start_text(provider=provider, role=role)
        for role in ("primary", "delegated", "work")
    ]
    for guide in full_guides:
        flat = " ".join(guide.split())
        assert "/attention" not in flat
        assert "attention call" not in flat
        assert '"state":"waiting"' not in flat
        assert '"state":"finished"' not in flat


def test_session_guide_forbids_polling_github_to_wait_for_every_role():
    for role in FULL_GUIDE_ROLES:
        guide = start_text(provider="claude_code", role=role)
        flat = " ".join(guide.split())

        assert "Never wait by polling or with a timer" in flat
        # Named because these are the exact loops agents reach for.
        assert "`gh pr checks --watch`" in flat
        assert "a push, a CI run, a review, a merge" in flat
        # One read is still allowed; only the waiting loop is not.
        assert "One read to learn the current state is fine" in flat
        assert "shared GitHub rate limit" in flat
        # The supported alternative, and that its gaps are not an excuse to poll.
        assert "`GET $AGENTDECK_URL/api/git-context`" in flat
        assert "registered pull requests' status" in flat
        assert "Stale or missing there is still not a reason to poll GitHub" in flat
        # The handoff: do the independent work, then end the turn.
        assert "does not depend on it and end the turn with your report" in flat
        # #1857: a poller worker read that handoff as permission to end a dispatch
        # with no report at all, so the rule has to say the ending still owes one.
        assert "naming the outstanding check" in flat


def test_session_guide_says_what_token_pressure_is_for_every_role():
    """#6171: the owner set token pressure as a limit in chats that did not know the term."""
    for provider in ("claude_code", "codex"):
        for role in FULL_GUIDE_ROLES:
            flat = " ".join(start_text(provider=provider, role=role).split())
            assert '"Token pressure" or "token pace"' in flat
            assert "`token_pressure_hours` in `GET $AGENTDECK_URL/api/usage`" in flat


@pytest.mark.parametrize("provider", ["claude_code", "codex"])
def test_session_guide_checks_host_credentials_before_handing_the_owner_a_step(provider):
    # #2776: agents told the owner "no Cloudflare credentials" after checking only the
    # environment, while the owner's token sat in a file on the host.
    for role in FULL_GUIDE_ROLES:
        guide = start_text(provider=provider, role=role)
        flat = " ".join(guide.split())

        assert "check what this host already has for the owner's own accounts" in flat
        assert "credential files, CLIs already logged in" in flat
        assert "say what you checked" in flat
        assert "only what needs their login, a payment or their judgment" in flat


def test_session_guide_forbids_a_timer_that_wakes_the_chat_for_every_role():
    """#1798: a worker's leftover `sleep` countdowns spent five turns waking a finished chat."""
    for role in GUIDED:
        guide = start_text(provider="claude_code", role=role)
        flat = " ".join(guide.split())

        # The cost, stated in the unit the model spends: a turn per countdown.
        assert "costs turns and the shared GitHub rate limit" in flat
        # The supported alternatives.
        assert "A backgrounded command reports its own exit" in flat
        assert "`agentdeck job` messages this chat when a queued run finishes" in flat


def test_session_guide_names_the_sandbox_envelope_for_every_codex_role():
    # Both walls travel together: an agent told about one walks into the other (#709).
    for role in GUIDED:
        flat = " ".join(start_text(provider="codex", role=role).split())

        # The network wall, stated as the socket-level fact it is.
        assert "sandboxed `read-only` has no network at all" in flat
        assert "not merely no writes" in flat
        assert "every socket is refused" in flat
        assert "even `$AGENTDECK_URL` on loopback" in flat
        # Named so this does not silently contradict the no-polling rule's own advice.
        assert "including the `/api/git-context` read the polling rule above points at" in flat
        # The only fallback that works, and the one that burned two sessions.
        assert "must be given that text in its task" in flat
        assert "do not burn turns mining other sessions' transcripts" in flat
        # The filesystem envelope, including the subtraction agents keep misreading
        # as a broken repository.
        assert "the whole home tree plus `$XDG_RUNTIME_DIR`" in flat
        assert "Codex adds your cwd and `/tmp`" in flat
        assert "subtracts your own checkout's git directory" in flat
        assert "answer `Read-only file system` until they escalate" in flat
        assert "the sandbox, not a broken repository" in flat
        # Scratch location is an attribution rule, not an escalation one.
        assert "throwaway git worktrees beside the repo they came from" in flat
        assert "it does not change what escalates" in flat
        assert "a cwd under `/tmp` cannot be attributed to a repository" in flat
        # Still self-scoped, for a reader shown another provider's transcript.
        assert "A Codex chat sandboxed" in flat
        # The deck starts Codex without a login shell so its `gh` shim stays first (#3350).
        assert "do not ask for a login shell" in flat


def test_sandbox_envelope_reaches_no_claude_session():
    """#1548: the bullet says it is Codex only, so only Codex sessions get it."""
    for provider in ("claude_code",):
        for role in GUIDED:
            guide = start_text(provider=provider, role=role)
            assert "Know your sandbox envelope" not in guide
            assert "Read-only file system" not in guide


def test_subagent_rule_reaches_every_claude_role():
    """#1572 lands #1570's rule. The threshold and the reason travel together:
    an agent that thinks the reason is context size spawns anyway on a large
    parent, which is the call the rule exists to change."""
    for role in FULL_GUIDE_ROLES:
        flat = " ".join(start_text(provider="claude_code", role=role).split())

        # The default, stated as a default rather than as a discouragement.
        assert "Doing the work yourself is the default" in flat
        assert "only when the work is genuinely large" in flat
        # Batching: fewer, broader legs rather than several narrow ones.
        assert "prefer one broad leg to several narrow ones" in flat
        # One wake for all of them (#4727): a leg left in the background wakes the chat
        # for a turn of its own, and 85 % of those turns only read the notice (#4707).
        assert (
            "prefer one broad leg to several narrow ones, all in one message with"
            " `run_in_background: false`." in flat
        )
        # The justification is the cap.
        assert "each costs about 1% of a five-hour window to start" in flat


def test_every_claude_role_is_told_where_files_live_instead_of_searching_the_whole_computer():
    """#6421: `find /` held chats for up to two minutes each, 23 times in a week."""
    for role in GUIDED:
        guide = start_text(provider="claude_code", role=role)
        flat = " ".join(guide.split())

        assert "Never search the whole computer for a file (`find /`, or all of `~`)" in flat
        # Where the week's searched-for files were.
        for place in (
            "~/agentdeck/.venv",
            "~/*/node_modules",
            "~/.local/share/<program>",
            "~/.claude*/projects",
        ):
            assert f"`{place}`" in flat
        # #6505: the same for the journal, 118 slow reads in a week.
        assert "Read the journal by exact unit (`journalctl --user -u agentdeck -u" in flat
        assert "A name pattern (`-u 'agentdeck*'`)" in flat


def test_only_claude_is_told_how_to_ask_and_keep_working():
    """#6045: the mark the guide teaches is the one the runtime reads. Codex's own question
    call returns at once, so the mark would mean nothing there."""
    from agentdeck.providers.claude_code.worker import KEEP_WORKING_SOURCE

    mark = f'"metadata": {{"source": "{KEEP_WORKING_SOURCE}"}}'
    for role in FULL_GUIDE_ROLES:
        flat = " ".join(start_text(provider="claude_code", role=role).split())
        assert mark in flat
        assert "Leave it out for an approval, money, a deploy, a deletion" in flat
        assert mark not in start_text(provider="codex", role=role)


def test_every_chat_is_told_to_remove_a_question_that_no_longer_matters():
    """#6088: nothing but its own agent can tell that an open question is out of date."""
    from agentdeck.providers.claude_code.worker import QUESTION_SUPERSEDED

    pointer = "`GET $AGENTDECK_URL/api/guide/old-question`"
    for provider in ("claude_code", "codex"):
        for role in FULL_GUIDE_ROLES:
            assert "(page `old-question`)" in start_text(provider=provider, role=role)
    # The moment it most often happens: a message arrives while the question is open.
    assert pointer in QUESTION_SUPERSEDED
    steps = " ".join(pages()["old-question"].split())
    assert "/api/sessions/<your session key>/interaction" in steps
    assert "`decision` (`dismiss:<question id>`)" in steps
    assert "it approves nothing" in steps


def test_subagent_rule_reaches_no_codex_session():
    """#1572: the rule prices a cold cache write against Claude's five-hour
    window, spent by an in-process Agent tool only Claude has. Codex fans out
    only through the cross-account bridge, so the arithmetic would be false
    for it."""
    for provider in ("codex",):
        for role in GUIDED:
            guide = start_text(provider=provider, role=role)
            assert "Doing the work yourself is the default" not in guide
            assert "1% of a five-hour window" not in guide


def test_delegation_parent_naming_is_assembled_per_provider():
    """#1548: the bridge reads `$AGENTDECK_SESSION_KEY` itself, and only owned
    Claude turns carry it — a Codex thread has no environment
    variable naming it, so each provider is told only the recipe that works."""
    claude = " ".join(
        start_text(provider="claude_code", role="primary").split()
    )
    codex = " ".join(start_text(provider="codex", role="primary").split())

    assert "names you as the parent by itself from `$AGENTDECK_SESSION_KEY`" in claude
    assert "no environment variable names this chat" in codex
    assert "the token you were given is its only identity" in codex
    for flat in (claude, codex):
        assert "--parent-session-token <your own AgentDeck session token>" in flat
        assert "its own top-level row in session history" in flat
        assert "cannot roll up into your handoff or activity" in flat


def test_primary_guide_makes_the_delegator_hand_over_read_only_ticket_text():
    flat = " ".join(start_text(provider="claude_code", role="primary").split())

    assert "`--sandbox read-only` leaves the child with no network of any kind" in flat
    assert "cannot fetch an issue or pull request itself" in flat
    assert "paste the text it needs into the prompt" in flat
    assert "delegate `workspace-write` and brief the child to stay read-only" in flat


def test_delegated_session_guide_forbids_recursive_delegation():
    guide = start_text(provider="claude_code", role="delegated")

    assert "Session role: delegated worker" in guide
    assert "must not spawn or delegate to subagents" in guide
    assert "primary user-facing coordinator" not in guide


def test_the_deck_chat_guide_keeps_what_it_uses_and_drops_work_and_delegation_text():
    """#4831: the deck chat files issues and reads the API; it opens no pull request,
    names no chat of its own and delegates to no other account."""
    for provider in ("claude_code", "codex"):
        primary = start_text(
            provider=provider, role="primary", session_token="t" * 43
        )
        deck = start_text(
            provider=provider, role="deck", session_token="t" * 43
        )
        flat = " ".join(deck.split())
        for kept in (
            "session-key",
            "`AGENTDECK_URL`, the loopback base",
            "Never wait by polling",
            "page `waits`",
            "[page open-chat]",
            "[page work-date]",
            "structured user-input tool is available, use it",
            "**None of these**",
            "`gh issue create` in a repository a poller manages adds",
            "AGENTDECK_NO_OWNER_LABEL=1",
            "/api/works/<owner>/<repo>/<issue number>/message",
            "Never raw-restart the persistent AgentDeck runtime",
        ):
            assert kept in flat, (provider, kept)
        for dropped in (
            "/pull-requests",
            "/issues?issue=",
            "/title",
            "Session role: primary user-facing coordinator",
            "agentdeck delegate --account",
            "Changes assumed:",
            "A review finding about an assumed detail",
        ):
            assert dropped not in flat, (provider, dropped)
        assert "Session role: the deck chat" in deck
        assert "Mark each as such in an issue you file" in flat
        assert len(deck) < len(primary) - 2500


def test_a_reviewers_guide_holds_the_shared_rules_and_no_other_jobs():
    """#6669: 1,081 of 1,238 chats in 8 days were reviewers told they coordinate."""
    for provider in ("claude_code", "codex"):
        guide = start_text(
            provider=provider, role="reviewer", session_token="t" * 43
        )
        primary = start_text(
            provider=provider, role="primary", session_token="t" * 43
        )
        assert role_of_guide(guide) == "reviewer"
        rules, shared = entries(guide), entries(primary)
        same = [name for name, rule in rules.items() if shared.get(name) == rule]
        assert len(same) > 5 and "no-polling" in same, "a shared rule keeps its wording"
        for dropped in (
            "coordinator", "/title", "delegate", "epic", "price", "/pull-requests",
            "question box", "subagent", "Mac command", "wake-on", "/issues\n",
        ):  # fmt: skip
            assert dropped not in guide, (provider, dropped)
        assert len(guide) < 6000
    assert ("t" * 43) in guide, "a Codex shell has no variable for it"


def test_a_stored_kanban_role_composes_the_primary_guide():
    """#3741: the poller's kanban role is gone, but worker records still carry it."""
    assert stored_session_role("kanban") == "primary"
    assert stored_session_role(None) is None
    assert stored_session_role("work") == "work"
    assert resolve_session_role(delegated=True, role="kanban") == "primary"  # type: ignore[arg-type]
    legacy = start_text(provider="claude_code", role="kanban")  # type: ignore[arg-type]
    assert legacy == start_text(provider="claude_code", role="primary")


def test_guide_tells_a_session_how_to_register_related_work_and_title():
    guide = start_text(provider="claude_code", role="primary")

    # The dispatch already relates its own card, so re-POSTing it is a wasted
    # mutation that teaches the wrong ownership model (#2014).
    assert "related issues are the ones it registers for itself" not in guide
    flat_guide = " ".join(guide.split())
    assert (
        "Do not POST the issue this session was started for (its Work's, or a poller dispatch's "
        "card). Register only additional issues" in flat_guide
    )
    assert (
        "Register only additional issues this session will work on "
        "or is asked to shepherd" in flat_guide
    )
    # Filing an issue is not taking part in it: a side chat that filed one and
    # registered it put its parent chat on an unrelated Work (#2576).
    assert "creates" not in flat_guide.split("Register only additional issues")[1][:80]
    # The shim labels an agent-filed issue itself; a chat that hid its stderr told
    # the owner #2801 had no label when it did (#2802).
    assert "adds that project's ownership label by itself" in flat_guide
    # The Controller starts each open labelled issue (#5827).
    assert "add the one the shim names (`gh issue edit <n> --add-label" in flat_guide
    assert "GET $AGENTDECK_URL/works/<owner>/<repo>/<number>/chat" in flat_guide
    assert "Only a 303 to /chats/<id> or /sessions/<key> confirms a bound chat" in flat_guide
    assert "report its blockers and next steps or say the start is unconfirmed" in flat_guide
    assert "<issue number>/start" not in flat_guide
    assert "check the issue's labels before you report" in flat_guide
    # Another Work's agent never reads its issue's later edits or comments (#3908).
    assert "$AGENTDECK_URL/api/works/<owner>/<repo>/<issue number>/message" in flat_guide
    assert '{"text": "<what changed>", "from": "<session-key>"}' in flat_guide
    assert (
        "An issue you file for someone else to do is not registered; "
        "mention it in your reply instead." in flat_guide
    )
    assert "$AGENTDECK_URL/api/sessions/<session-key>/issues" in guide
    assert '{"issue": "<full issue URL or owner/repo#number>"}' in guide
    assert "DELETE .../issues?issue=<ref>" in guide
    assert "Register PRs you open outside a Work" in guide
    assert "$AGENTDECK_URL/api/sessions/<session-key>/pull-requests" in guide
    assert '{"pull_request": "<full PR URL or owner/repo#number>"}' in guide
    # The PUT/DELETE/GET shapes are stated once, on the issues bullet (#1548).
    flat = " ".join(guide.split())
    assert "`PUT`, `DELETE` and `GET` follow the same shapes as the issues list" in flat
    assert "DELETE .../pull-requests?pull_request=<ref>" not in guide
    # The start text is at its limit, so the seldom-needed part is a page (#7025).
    assert "To remove one, or in a chat with several Works, read page `pr-lists`" in flat
    lists = " ".join(pages()["pr-lists"].split())
    assert 'A chat in several Works adds `"work_id": "<owner/repo#issue>"`' in lists
    assert "as `--work` to a `--verification` job and as `work_id` to its Work summary" in lists
    assert "Session PUT and DELETE change only the chat list" in lists
    assert (
        "DELETE $AGENTDECK_URL/api/sessions/<session-key>/work/pull-requests?pull=owner/repo%23123"
        in lists
    )
    # Live PR state is read from GitHub, so an agent must not treat a merge as
    # something to re-register.
    assert "reads live" in lists and "(open, draft, merged)" in lists
    assert "$AGENTDECK_URL/api/sessions/<session-key>/title" in guide
    # Nothing generates a title deck-side any more, so naming is the session's
    # own job on its first substantive turn, not an optional nicety.
    assert "Name this chat yourself; nothing else does." in guide
    assert "first substantive turn" in guide
    assert "update it when the chat's objective genuinely changes" in flat


def test_a_claude_guide_names_the_token_variable_so_chats_share_their_cached_guide():
    guides = {
        token: start_text(
            provider="claude_code", role="work", session_token=token, origin=""
        )
        for token in ("tok-123", "tok-456")
    }
    assert guides["tok-123"] == guides["tok-456"]
    assert "tok-123" not in guides["tok-123"]
    assert "session token `$AGENTDECK_SESSION_TOKEN`" in " ".join(guides["tok-123"].split())
    assert SESSION_TOKEN_ENV == "AGENTDECK_SESSION_TOKEN"  # what the worker sets, and the text


def test_session_token_is_the_identity_a_codex_or_fresh_worker_chat_has():
    tokened = start_text(
        provider="codex", role="primary", session_token="tok-123"
    )

    # A command, not a curl: Codex's approval gate refused sending the token to a URL (#3350).
    assert (
        "`~/agentdeck/.venv/bin/agentdeck session-key tok-123` as a command of its own"
        in tokened
    )
    assert "by-token" not in tokened
    # #5703: an epic's Codex chat read the empty variable and called its token missing.
    no_variable = "has no `$AGENTDECK_SESSION_TOKEN`: write this token instead"
    assert no_variable in tokened
    claude = start_text(
        provider="claude_code", role="primary", session_token="tok-123"
    )
    assert no_variable not in claude
    assert "prints the key that every `<session-key>` below means" in " ".join(tokened.split())
    # The identity bullet leads the conventions, before anything that uses a key.
    assert tokened.index("session-key tok-123") < tokened.index("pull-requests")
    # A side chat inherits its source's history, and with it the source's
    # resolved key; reusing that key registered an issue on the wrong chat (#2576).
    flat = " ".join(tokened.split())
    assert (
        "If this chat was branched from another one, earlier messages may show that "
        "chat's session key; it is not yours, so resolve your own from the token above "
        "before any call." in flat
    )
    # A Work agent's first turn runs `bookkeep`, which prints the key: it is told that, not
    # to spend a call of its own on the key (#4727). Every other role still needs the call,
    # and so does a Codex Work: `bookkeep` reads the token from a variable its shell lacks.
    work = " ".join(
        start_text(
            provider="claude_code", role="work", session_token="tok-123", origin=""
        ).split()
    )
    assert "agentdeck session-key" not in work
    assert (
        "session token `$AGENTDECK_SESSION_TOKEN`. `~/agentdeck/.venv/bin/agentdeck bookkeep`"
        " prints the session key it stands for as the `session_key` of its first line, with"
        " or without a request, and every `<session-key>` in these rules means that value; make no"
        " call only to learn it"
    ) in work
    assert "it is not yours, so take your own from `bookkeep` before any call." in work
    # A leg of the old keeper chat mode (#4865) reads the plain Work guide since #5092.
    keeper = " ".join(
        start_text(
            provider="claude_code", role="keeper", session_token="tok-123", origin=""
        ).split()
    )
    assert keeper == work
    assert "Work keeper: this chat" not in keeper and "/keeper/steps" not in keeper
    assert "agentdeck session-key tok-123` as a command of its own" in " ".join(
        start_text(
            provider="codex", role="work", session_token="tok-123", origin=""
        ).split()
    )
    for provider in ("claude_code", "codex"):
        for role in ("primary", "delegated"):
            assert "agentdeck session-key" in start_text(
                provider=provider, role=role, session_token="tok-123"
            )
    # Without a token the guide must not imply the session has one.
    assert "agentdeck session-key" not in start_text(
        provider="claude_code", role="primary"
    )
    assert start_text(provider="claude_code",
        role="delegated", session_token=None
    ) == start_text(provider="claude_code", role="delegated")


def test_session_guide_wire_wrapper_roundtrips_and_versions():
    """One shared wrapper: Cursor prefixes every Nth turn, Codex prefixes a turn
    when its thread's copy of the guide is out of date. Both need the prefix to
    come back off cleanly, and Codex needs to tell one guide text from another."""
    guide = start_text(provider="claude_code", role="work")
    wired = wrap_session_guide(guide, "rebase onto master")

    assert wired.startswith(SESSION_GUIDE_OPEN)
    assert strip_session_guide(wired) == "rebase onto master"
    # A message that never carried a guide is returned untouched, including one
    # that merely mentions the marker somewhere other than the very front.
    assert strip_session_guide("plain") == "plain"
    assert strip_session_guide(f"see {SESSION_GUIDE_OPEN}") == f"see {SESSION_GUIDE_OPEN}"
    unclosed = f"{SESSION_GUIDE_OPEN}\nno end marker"
    assert strip_session_guide(unclosed) == unclosed

    # The fingerprint is what makes a refresh happen once rather than every turn.
    assert session_guide_fingerprint(guide) == session_guide_fingerprint(guide)
    assert session_guide_fingerprint(guide) != session_guide_fingerprint(guide + " ")
    assert session_guide_fingerprint(guide) != session_guide_fingerprint(
        start_text(provider="claude_code", role="primary")
    )


def test_work_session_guide_says_what_the_deck_reads_and_names_no_poller():
    """#2895 step 4: a Work agent on a switched project has no poller dispatch, so its
    role names what the deck reads from it and none of the poller's duties."""
    for provider in ("claude_code", "codex"):
        guide = start_text(provider=provider, role="work")
        flat = " ".join(guide.split())

        assert "Before coding, follow page `acceptance`" in flat
        cases = " ".join(pages()["acceptance"].split())
        assert "owner decisions (link the source) from assumptions" in cases
        assert "listing changes and removals" in cases
        assert "map each ID and route to a test" in cases
        assert "same-head recheck" in cases
        assert "Session role: Work agent" in guide
        assert "Ask once in the question box to close the issue" in flat
        assert "A yes, even the stand-in's, allows it" in flat
        assert "Respect a decision to leave it open" in flat
        # Two approved fixes were never started: nobody could tell who had answered (#7025).
        assert (
            "A note after a box's last answer tells if the stand-in or an epic's chat gave them"
            " all. With no such note a person answered, the owner or a colleague on the issue: act"
            " on it, and look up who only if the issue or a rule asks for the owner personally."
            " File separate work an answer approves at once, before any closing, even if the issue"
            " forbade new Works; in an epic's part, message the epic's chat to file it."
        ) in flat
        # An outage's duplicate alerts close without asking; one with its own fix stays (#6560).
        assert (
            "Ask nothing for an alert whose cause another open issue covers: send that Work your "
            "findings and what must clear, name it in a comment and close yours as its duplicate. "
            "Keep yours if it has its own fix, the cause is a guess or the message failed."
        ) in flat
        # A direct close bypasses the reminder for a turn with no next step (#5468).
        assert (
            "Before recommending a next step, closing or handing work back, check the result "
            "against the original goal and follow-ups and do the "
            "remaining authorized work now."
        ) in flat
        assert "Respect any narrower scope or stop request" in flat
        assert "Research alone gives no permission to implement" in flat
        assert "If a decision blocks progress, recommend a choice and ask for it" in flat
        assert guide == start_text(provider=provider, role="keeper")
        # A question can correct the agreed work or explicitly limit the task (#6246).
        assert 'A screenshot and "Could it be here?"' in flat
        assert "Fix an in-scope omission now, even when phrased as a question" in flat
        assert "use a follow-up PR in the same open Work and keep the check outstanding" in flat
        assert "record why in chat and ask for any missing permission" in flat
        assert "For an explanation only, just answer" in flat
        assert 'For "file an issue and stop", file it and stop' in flat
        # The status line is the first sentence of the final reply (work_derived).
        assert "Open every final reply with its outcome in one plain sentence" in flat
        assert "For named choices, if a structured user-input tool is available" in flat
        assert "register a wake-on" in flat
        # The Controller opens the pull request ready and reviews after the Ready (#5827).
        assert "/api/sessions/<your session key>/work/pull-requests`" in flat
        assert "/pre-review-done` naming every open pull request and its full head SHA" in flat
        assert "/review-request` with a new `command_id`" in flat
        assert "gh pr create --draft" not in flat and "review-accepted" not in flat
        # The design review is back in the Controller (#5943).
        assert "design reviewer read your first" in flat and "**Revised design:**" in flat
        assert "there is no design review step" not in flat
        # The agent checks its own work before Ready; the deck runs the tests after it (#5827).
        assert "Before you report Ready, check the work yourself" in flat
        assert "--verification --session-token" not in flat
        # The Work page's summary (#3093): nothing but the Work agent writes it.
        assert "/work-resolution`, which `bookkeep --summary` makes for you" in flat
        # ... with its background and problem from the first turn on (#3928), and whole once
        # at ready, not after every step (#4254).
        assert "once before your first turn ends" in flat
        assert "once whole when you report Ready" in flat
        assert "Write it again only when a review or a person changes the solution" in flat
        # ... always in Finnish, over a guide's "respond in English" (#4056).
        assert "Write every part in Finnish" in flat
        assert "even where a guide says to respond in English" in flat
        # No diagram recipe in the guide (#4252); the walkthrough line the reviewer reads is.
        assert "`<!-- agentdeck-diagram -->`" not in flat
        assert "`Use-case walkthrough: <n> steps" in flat
        # A completed Work ignores a Ready (#5876). Who runs the tests differs by repository, so
        # only the first message says it (#6097).
        assert "until its issue is reopened" in flat
        assert "Your first message says who runs the tests" in flat
        assert "leave this checkout at the pushed head" in flat
        assert "the deck runs the tests" not in flat
        assert "Waiting on the deck's own review, tests or merge needs no wake-on" in flat
        # #6598: the live-check message says so only for the turn that completes the Work.
        assert "On a completed Work a question only in your reply notifies nobody" in flat
        # No diagram duty in the guide: only the owner's ask draws one (#4721).
        assert "a diagram when it adds a new feature" not in flat
        # The bookkeeping in one call, and reads batched (#4254).
        assert "~/agentdeck/.venv/bin/agentdeck bookkeep" in flat
        assert "`--summary -`" in flat and "`--wake-on '<JSON body>'`" in flat
        assert "Group independent reads and searches in one call" in flat
        assert "Both preserve manual titles" in flat
        assert "under 80 characters" in flat
        assert "/wake-on` before your one read" in flat
        # #6995: agents held work for days they had picked themselves.
        assert "Do not wait for a time or day, or put one in a plan or issue" in flat
        # #7068: agents held ready results until the last of a batch of trials had ended.
        assert "Of several results, act on the first that lets you go on." in flat
        assert "ask or show the person what is ready, and prepare the next steps" in flat
        # Big files in parts: about 2 % of a big read's lines are quoted later (#4767).
        assert "Read a file over about 10k characters alone, in parts" in flat
        assert "Never merge yourself" in flat
        # Conditions once cut to make room (#6640 review).
        assert "with no checks or next step, label it `parked` until work resumes" in flat
        assert "Skip research and single-process changes without shared state or retries" in flat
        # #3437: a verified live check closes the issue, with no ask; a merge never does.
        assert "write `Refs #<issue>`, not `Closes`" in flat
        # A bare number names an issue of the pull request's own repository (#5762).
        assert "(`Refs owner/repo#n` across repositories)" in flat
        # ... unless the issue asks for `Closes`, as #3838 did (#3880).
        assert "unless the issue asks for `Closes`" in flat
        # The Ready is the agent's own report; no checklist comes first (#5827).
        assert "report Ready with" in flat and "pre-review checklist" not in flat.lower()
        # Checks, the replay and bookkeeping hang on the Ready, never a ready mark (#5827).
        assert "The deck sends no checklist" in flat
        assert "mark a pull request ready" not in flat and "marking it ready" not in flat
        assert "keep it a draft" not in flat and "before you report Ready" in flat
        # The live check and the close are in the merge message (#4252).
        # The deck alone closes the issue once the Work completes (#5827).
        assert "Once you record `verified`, close the issue" not in flat
        assert "the deck closes the issue itself once the Work completes" in flat
        assert "check the change live and record it as that message says" in flat
        # #4320: make the change run, not wait for a later deploy or a job's schedule.
        assert "redeploy a merge that only a later deploy would apply" in flat
        assert "offer to run a changed scheduled job now" in flat
        # The Controller runs each repository's tests on the Ready's head (#5827), so the
        # guide no longer queues helper checks or a verification job of its own.
        assert "pre-review-helpers" not in flat and "--verification --if-needed" not in flat
        assert "1800000" not in flat
        # No poller duties: nothing dispatches this chat, so nothing is owed to one.
        assert "worker-control" not in flat
        assert "poller dispatch owns" not in flat


def test_every_guide_prices_each_wish_and_only_a_work_prices_it_again():
    """#4679: the owner chose a wish without knowing that it was most of the code."""
    for provider in ("claude_code", "codex"):
        for role in FULL_GUIDE_ROLES:
            flat = " ".join(start_text(provider=provider, role=role).split())
            assert "its own price and the version without it" in flat, role
            assert "mark a price you only guessed" in flat, role
            again = "Price the person's wishes again" in flat
            assert again == (role in ("work", "keeper")), role
            if again:
                assert "Never ask under 200 lines. Over it, stop when the code" in flat
                assert "passes what you told them by about half" in flat
                assert "if you told none, double your first estimate" in flat
                # #5988: the owner asked that no review runs on code that has swollen.
                assert "Count those lines before every Ready, fix rounds too" in flat
                assert "do not report Ready or request a review until they answer" in flat
                assert "one of several wishes is most of it and they were never told" in flat
                assert "Propose changes to the plan, not just the new size" in flat
                assert "Their answer is the new price told" in flat
            # #5988: a big change is noticed before it is built, and guesses stay guesses.
            first = "the price you tell is over about 1,000 lines"
            assert (first in flat) == again, role
            assert ("the change needs a second Work or" in flat) == again, role
            # "Rewrite it in Rust" is big although the code does not grow, and the owner's title
            # is not a choice of the price.
            assert ("a rewrite is big even if the code does not grow" in flat) == again, role
            assert ("An issue that asks for something big has not chosen that" in flat) == again
            assert ("Skip it only if they chose after hearing the price" in flat) == again, role
            assert ("tell the person double what you read from the code" in flat) == again, role
            assert "Mark each as such in an issue you file" in flat, role


def test_the_big_change_topic_stops_the_agent_and_changes_the_plan():
    """#5988: the owner wants a swollen change to stop and come back with a changed plan."""
    topic = " ".join(pages()["big-change"].split())
    assert "So stop: write no more code, report no Ready" in topic
    assert "Reshape the existing system first, so the change then fits it easily" in topic
    assert "price the rework and the change after it together" in topic
    assert "Cut the requirements" in topic and "what the person loses" in topic
    assert "do not invent it" in topic
    assert "Go on as it is. Recommend it only with the reason the other two fail" in topic


def test_the_epics_topic_holds_the_other_parts_until_the_whole_is_settled():
    """#5988: a second chat built and shipped its half while the owner was being asked."""
    epics = " ".join(pages()["epics"].split())
    assert "Hold every other part until the whole is settled" in epics
    assert "unless the person already approved the plan" in epics
    assert "wait at most 45 minutes" in epics
    assert "your own Work (`<owner>/<repo>#<n>`, the one to message)" in epics
    assert "that part's share" in epics
    assert "not to report Ready until you write again" in epics
    assert 'Call a part you could not read "unknown", never "not started"' in epics


def test_an_epics_own_chat_stays_free_and_its_parts_do_the_work():
    """#6469: the epic's chat built things itself, so the owner could not talk to it."""
    epics = " ".join(pages()["epics"].split())
    assert "Keep the epic's own chat free" in epics
    assert "go to a part with its own chat, even when there is only one part" in epics
    assert "Short lookups and edits to issue texts stay in the epic's chat" in epics
    assert "no more parts than the work needs" in epics
    assert "When the person directly asks the epic's chat to do something itself, it does" in epics
    # The sentences that said the opposite.
    assert "Your own part may go on" not in epics
    assert "may merge code it builds itself" not in epics


def test_the_replay_topic_says_when_to_suggest_one_and_stays_read_only():
    """#4654: a Work agent is pointed at the replay rules before ready; the rest is served."""
    for provider in ("claude_code", "codex"):
        work = start_text(provider=provider, role="work")
        flat = " ".join(work.split())
        assert "read page `replay` before you report Ready" in flat
        primary = start_text(provider=provider, role="primary")
        assert "/api/guide/replay" not in primary
    replay = " ".join(pages()["replay"].split())
    assert "suggesting sometimes, not on every change" in replay
    assert "Not for look, text, a refactor" in replay
    assert "what past data, and how many cases" in replay
    assert "not be read from the same source as the rule" in replay
    assert "what it cannot show" in replay and "what it costs the owner" in replay
    assert "Read-only always: a local copy first" in replay
    assert "only through a route already approved for it" in replay
    assert "do not report Ready until they answer" in replay
    assert "only a local copy needs no question: run it" in replay
    assert "does not stop an HTTP request, a mail or a queue" in replay
    assert "Explain every mismatch before you report Ready" in replay
    assert "the Work summary's `correctness`" in replay


def test_every_chat_checks_a_spec_or_design_for_plan_made_bugs():
    """#5384: about 1 in 6 real findings were written into the plan (#5365); every chat that
    posts a spec or design is pointed at the four kinds, served on request. #5956: and first asks
    whether the fix is in the right place. #6010: and keeps the agent's own additions apart from
    what the person asked for."""
    for provider in ("claude_code", "codex"):
        for role in ("primary", "work"):
            flat = " ".join(start_text(provider=provider, role=role).split())
            assert (
                "An epic's chat stays free: parts do the work, even a single one."
                " Otherwise prefer one chat and one reviewable PR" in flat
            )
            assert "Before splitting, state expected chats, PRs and reviews" in flat
            assert "Justify each extra chat (helpers too) and PR separately" in flat
            assert "Count extra reviews" in flat
            assert "Decide splits yourself" in flat
            assert "Large context may warrant a chat without another PR" in flat
            assert "Spare usage never justifies a split" in flat
            assert "A request for ideas alone authorizes no new epic parts" in flat
            assert (
                "Before parts, experiments or status reports for an epic, read page `epics`."
                in flat
            )
            # #6637: the older sentence spoke of deck code only, and an agent planned 1,200
            # lines where instructions were enough.
            assert "Instructions before code. For any request, first see if" in flat
            assert "a size or an approved sketch: that chose the result, not code" in flat
            assert "try the job once on the real case with plain commands where that is" in flat
            assert "is cheap, reading only: change and send nothing" in flat
            assert "Open every plan and how-to-build question with `Instructions only:`" in flat
            assert "In each question about a plan, every round, write `Already have:`" in flat
            assert "`Drawback solved by:` (a rule from facts you hold" in flat
            # #7074: a plan halved only because the owner asked.
            assert "and `Made smaller:` (lines before → after)" in flat
            assert (
                "Before you post a spec or design, check it with"
                " page `plan-check`" in flat
            )
    check = " ".join(pages()["plan-check"].split())
    assert "is this an architecture fault?" in check and "removes the cause" in check
    assert "which an agent could do from written instructions alone" in check
    # #6010: an agent priced its own limit as the owner's, then cut the owner's wish to save lines.
    assert "each limit, step or page you added that they did not ask for" in check
    assert "call it yours in the question too" in check
    assert "cut your additions first, never what they asked for" in check
    assert "do in each what X does today, say so in the plan" in check
    assert "deletes for good, or spends or refunds money, and no earlier answer covers it" in check
    assert "must not quietly count as the safe or finished answer" in check
    assert "two of them want different things" in check and "Say which one wins" in check
    assert "covers every mix of the inputs it splits on" in check
    assert "never goes out when only it changes" in check
    # #7055: asked only to think again, replayed agents read that and missed the same things.
    assert "- `Already have:` for each part you price as code" in check
    assert "- `Drawback solved by:` for each drawback you state" in check
    assert "point 1's \"drop it\" does not cover such a rule" in check
    assert "- `Made smaller:` the person should never have to ask" in check
    assert "An untried replacement is no reason to keep the code" in check
    assert "Building part now and the rest later is not smaller" in check
    assert "Never cut the person's own wish to get there" in check
    # #6042: the owner could not follow specs written for the agent that builds them.
    headings = ("The problem.", "What changes for you.", "What you decide.", "Size and risk.")
    places = [check.index(f"- **{heading}**") for heading in headings]
    assert places == sorted(places)
    assert "at most 150 words" in check and "Details for the agent</summary>" in check
    assert "go over the limit rather than hide one" in check
    # #6138: the size alone, with no reason, told the owner nothing.
    assert "why the existing code or library does not do it already" in check
    assert "A list of places that change is not a reason" in check
    assert "Put the same first part in the approval question" in check


def test_web_research_reaches_claude_and_the_page_reader_reaches_both():
    """#4290: Claude's search cannot reach Reddit, Codex's can, so only Claude is sent to
    `agentdeck research`; both get the page reader. Served on request since #4459."""
    web = " ".join(pages()["web"].split())
    web_read = " ".join(pages()["web-read"].split())
    assert "~/agentdeck/.venv/bin/agentdeck research` with the question on stdin" in web
    assert "you are not yourself a delegated chat" in web
    assert "answers it with links and verbatim quotes" in web
    assert "agentdeck research" not in web_read
    for text in (web, web_read):
        assert "~/agentdeck/.venv/bin/agentdeck read <url>" in text
        assert "do not retry a 3 at once" in text
    for role in GUIDED:
        claude = " ".join(start_text(provider="claude_code", role=role).split())
        codex = " ".join(start_text(provider="codex", role=role).split())
        assert "[page web]" in claude
        assert "/api/guide/web`" not in codex
        assert "[page web-read]" in codex


def test_the_sentences_code_says_too_are_word_for_word_in_the_rules():
    """The rules are written in a folder (#6663), and these are also said from code: changing
    one of a pair must fail here."""
    every = " ".join(" ".join(entry.text.split()) for entry in Composer().entries.values())
    for words in (
        *RARE_RULE,
        meta_chat.WORK_START_CHECK,
        work_message.DISMISS_QUESTION_STEPS,
        LOCKED_SYSTEM_PROMPT,
    ):
        assert " ".join(words.split()) in every, words
