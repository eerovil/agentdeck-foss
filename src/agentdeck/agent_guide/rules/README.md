# The rules agents are told

Every word the deck tells its agents at a start, on a guide page or in a Work's first message.
The web program puts the start texts on a shelf (`publish.py`), from where chats are started
and running chats are told what changed. A few sentences are also said by code, in the same
words (`rare_fault.py`, `meta_chat.WORK_START_CHECK`, `work_message.DISMISS_QUESTION_STEPS`,
`session_roles.LOCKED_SYSTEM_PROMPT`): change both, or `tests/test_instructions.py` fails.

A file is a list of rules, each like this:

    === clock
    why: "After it resets" does not tell the user when.
    issue: #2779
    asked: unknown

    Give times as clock times in the user's time zone, not "after it resets".

- The name is short, unique and **read by the agent**, which hears of a change by it. Keep it when
  the wording changes.
- `why`, `issue` and `asked` (who) are for whoever changes the rule. Write `unknown` when you do
  not know; never invent a reason.
- `only: codex` or `claude_code`: for that program. `needs: mac-off`: only where that is true
  (`Facts.flags` and `WorkFacts.flags` in `composer.py` list the words). `not: deck` or
  `work/codex`: these kinds leave it out. `also: reviewer`: a kind outside the file gets it too.
- A text needed twice is in `pieces.txt`, or is a rule already, and is pulled in with
  `{{> its-name}}`.

| File | Who reads it |
|---|---|
| `shared.txt` | Work, general, deck and delegated chats; reviewers only what says `also: reviewer` |
| `work.txt`, `general.txt`, `deck.txt`, `delegated.txt` | that kind, after the shared rules |
| `limited.txt`, `research.txt` | that kind, and nothing else |
| `pages/<topic>.txt` | whoever asks for `/api/guide/<topic>`; `when` is its moment, and `listed: yes` puts that in the start texts. A page no start text lists is named by a rule |
| `first-message.txt` | a Work's agent, once |
| `private/` | the same files again, for what the public copy leaves out |

See any finished text with `python -m agentdeck.agent_guide work claude_code`.
When you merge or cut rules, keep every full address, limit, condition and exception.
