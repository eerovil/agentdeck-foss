"""The one rule for a fault that happens less than once a year (#5732).

The owner's words (2026-12-16): such a fault is never fixed directly. Cheap ones are left as
they are with no question; about 1,000 euros or more each time, a security hole or personal
data is a question to the owner. Before it, each guide and message had its own wording: the
session guide's covered only large fixes and never money, so one Work fixed a gift code given
back twice for a case seen twice in four years. The session guide, the messages about review
findings and the reviewers' briefs all build on these texts, so they cannot drift apart.
"""

#: How an agent or a reviewer works out "how often" (assumed in #5732, not the owner's pick).
HOW_OFTEN = (
    "Count how often from real data where it exists (orders, logs, jobs) and name the period"
    " and the count; without data, call it an estimate. A frequency you cannot estimate is not"
    " rare."
)
#: What one occurrence costs: everything it hits added up, so 100 orders losing 20 euros each
#: are a costly fault. Every text that names the limit builds on it (#5733 review).
TOGETHER = "each time (every order and customer it hits, together)"
#: The costly side of the limit. Reads after "a case that" or "or".
COSTLY = f"costs about 1,000 euros or more {TOGETHER}"
#: A fault left as it is, with no question. Reads after "where" or "when".
LEAVE_TEST = (
    f"it happens less than once a year, costs less than about 1,000 euros {TOGETHER}, and is"
    " no security hole and loses or leaks no personal data"
)
#: A fault the owner is asked about before anyone writes a fix. Reads after "where" or "when".
ASK_TEST = (
    f"it happens less than once a year and either {COSTLY}, is a security hole, or loses or"
    " leaks personal data"
)
