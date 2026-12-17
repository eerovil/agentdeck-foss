"""The design sentences shared by the chat messages and routes: owner-wait (#4807), dropped (#5145).

Its own module, importing nothing, so the chat messages in ``work_release`` and the routes in
``design_review`` share them without ``work_release`` importing the design review.
"""

#: A design review's verdict does not answer the owner's own question (#4476, #4807): while the
#: owner's question box about a redesign answering a design finding is open, every "build to it"
#: waits on every answer in that box, and then the owner's pick decides, which may be something
#: other than the redesign; "build to it" is only for a design that is no such redesign.
OWNER_WAIT = (
    "If this design is a redesign answering a design finding, the owner's answers in your"
    " question box decide what you build, not this verdict: while any question there (the"
    " redesign or a mechanism check) is unanswered, write no code for that problem (fix other"
    " findings as usual); once all are answered, do what they picked, whether that is the"
    " redesign, a narrow fix, simplifying, accepting it as is, rethinking it together or"
    " shipping now."
)

#: What an agent does with a design whose change the owner dropped (#5145): it withdraws it with
#: #4762's mark rather than posting a new design for the work left. Told beside every design
#: gap, since before only the code review's design-finding message named the mark.
DROPPED_MARK = "**Design (withdrawn, the owner dropped it):**"
DROPPED_ASK = (
    "If the owner dropped the change this design describes (they picked, in your question box,"
    " not to make it, or to make only a change with no shared row, lock or retry;"
    " a simplified design is no drop), withdraw the design instead: edit its comment so its"
    " first line opens"
    f" `{DROPPED_MARK}`. A withdrawn design holds no code review, and work left with no"
    " shared row, lock or retry needs no new design."
)

CORRECTION = (
    "This Work gets one design review. Do not resubmit. Before coding, record the correction"
    " and any amendments on the issue and in the linked acceptance snapshot. Follow the"
    " corrected design and test each case for code review. Resolve incomplete findings."
    " Ask the owner in your question box for any missing decision, wait for their answer"
    " and record it before dependent code. Owner decisions override suggestions. " + OWNER_WAIT
)
