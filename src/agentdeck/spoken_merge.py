"""Whether the owner's own message asks to merge one Work (#4643).

The deck chat says which Work it took the owner to mean; the deck checks that against the
owner's words, so a pasted text, a notice or the chat's own idea presses nothing. The check
is a short list of words that may stand in such a message: anything else in it (a question, a
"not", an "after", another number, a quote) is not a plain request, and the chat asks again.

The owner need not say the number (#4956): "yhdistä se" or a bare "merge" means the one Work
the chat's own reply just before it named, and a bare "kyllä" answers that reply's question
whether to merge it. A reply naming no Work leaves the number needed.

With no number said, one word of the Work's title's lead name, as heard ("varastatyö",
"varastomuutoksen" for "Varasto: ..."), may end the message (#5113): after the word for
merge, with only fillers after it. Any other word, before the verb or after it, would change
the ask ("avoid merge 390", "merge 390 tomorrow"). When the reply named several Works, that
word picks this one only if it fits none of the others' titles. A refusal says why in plain
words (``refusal``).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

from .voice_mode import without_voice_line


def _fold(word: str) -> str:
    """A word with its umlauts lost, as speech recognition sometimes writes it."""
    return word.replace("ä", "a").replace("ö", "o").replace("å", "a")


_VERBS = frozenset(
    "merge mergeä mergeää mergaa mergaas mergee mergetä mergata yhdistä"
    # Finnish forms the owner says, and speech recognition's spellings of them (#4956): the
    # infinitive for the imperative, "let's merge", a lost umlaut, "merketä". Not the polite
    # "yhdistäisitkö": it is a question, and speech recognition drops its "?".
    " yhdistää yhdistäkää yhdistetään mergetään"
    " yhdista yhdistaa mergeta mergea merketä merkeä mergettä"
    # The button said as one word, and how the speech recognition hears it.
    " mergenappi mergenappia mergenapin merkinappi merkinappia merkinapin"
    # How speech recognition wrote "mergettää" (#5113). Not "merkitse"/"merkitä": "mark".
    " mergettää merkittää merkettää mergetää merkitää".split()
)
# The words for Release, the merge of an epic the deck releases (#5261): they count only for
# such an epic, so "release 12" never merges an ordinary Work.
_RELEASE_VERBS = frozenset(
    "release releasee releasaa releasata julkaise julkaista julkaistaan julkaiskaa"
    " releasenappi releasenappia releasenapin julkaisunappi julkaisunappia".split()
)
_FILLERS = frozenset(
    "ok okay yes yeah joo kyllä hei hey please now nyt go ahead and the it that this work issue"
    " pull request pr number numero työ työn työtä se sen tuo toi hit press push paina"
    " button nappi nappia napin"
    # "voit mergettää se varastomuutoksen" (#5113): "you may", "the change", "the fix".
    # Not "voisit": the polite question, whose "-ko" and "?" speech recognition may drop.
    " voit saat vaan jo"
    " muutos muutoksen muutosta korjaus korjauksen korjausta".split()
)
# A title's word that would change what is asked, so it never counts as naming the Work.
_TITLE_STOP = frozenset(
    "after before until when once unless without dont don't kun jälkeen ennen kunnes vasta"
    " paitsi ilman"
    # Words that stop or hold the ask (#5113 helper check): "Stop the import" is no stand-in.
    " stop stopp hold wait pause cancel revert undo never later block skip disable"
    " odota pysäytä peru peruuta keskeytä estä myöhemmin sitten"
    # A negation, a modal, a maybe or an "if" (#5113 review): "cannot merge 390" under a
    # title "Cannot merge pending changes" is no consent, nor is "voisit".
    " not no cannot cant can could would should might may maybe will wont won doesn didn"
    " isn if ei älä en et emme ette eivät voisi voisit pitäisi pitää kannattaa tarvitsee"
    " jos ehkä saisi"
    # A time (#5113 review 4): "merge 390 tomorrow" is no request to merge now.
    " today tomorrow tonight yesterday morning evening afternoon soon next week weekend"
    " monday tuesday wednesday thursday friday saturday sunday"
    " tänään huomenna ylihuomenna illalla aamulla iltapäivällä yöllä pian kohta ensi"
    " viikolla viikonloppuna maanantaina tiistaina keskiviikkona torstaina perjantaina"
    " lauantaina sunnuntaina".split()
)
# A compound's tail after a title word: "varastatyö", "varastomuutoksen" (#5113).
# Whole forms only, so "varastotoimitus" is no "varasto" compound (#5113 helper check).
_COMPOUND_TAIL = re.compile(
    r"(?:tyo|tyon|tyota|muutos|muutoksen|muutosta|korjaus|korjauksen|korjausta)$"
)
# A Finnish case ending after a title word ("varaston", "varastoa"), and nothing else, so
# "varastoitu" (stored) is no title word.
_ENDINGS = frozenset("n a ta an on in lle lla lta ssa sta ksi na".split()) | {""}
# Not a plain spoken request: a question, a quote, code, a pasted block or a second line.
_NOT_PLAIN = re.compile(r"[?\"“”„»«`<>\n\r]")
_NUMBER = re.compile(r"#?\b(\d+)(?::?(?:n|ta|tä))?\b")
_REPO_ENDING = r"(?:i?n|i?a|i?ssa|i?sta)?"
# A yes, not an "ok" or "selvä", which only say the reply was heard.
_YES = frozenset("yes yeah yep joo juu kyllä".split())
# Each list as its words are compared: with lost umlauts too ("kylla", "tyon").
_VERBS, _RELEASE_VERBS, _FILLERS, _YES = (
    frozenset(map(_fold, each)) for each in (_VERBS, _RELEASE_VERBS, _FILLERS, _YES)
)
_STOPS = frozenset(map(_fold, _TITLE_STOP))
# The one question a bare yes answers: "Yhdistänkö työn 12?", "Shall I merge agentdeck 12?".
_ASKS_TO_MERGE = re.compile(
    r"\b(?:yhdistänkö|yhdistetäänkö|mergeänkö|mergetäänkö|painanko merge"
    r"|(?:shall|should) i (?:merge|press merge))\b"
)
_ASKS_TO_RELEASE = re.compile(
    r"\b(?:julkaisenko|julkaistaanko|painanko release"
    r"|(?:shall|should) i (?:release|press release))\b"
)
# A question offering another way too: "yhdistänkö vai odotanko testejä?"
_EITHER = re.compile(r"\b(?:vai|or)\b")
_SENTENCE = re.compile(r"[^.!?]*[.!?]?")
_CLOCK = re.compile(r"\b\d{1,2}[:.]\d{2}\b")
# A Finnish question word ("painaisitko", "yhdistetäänkö"): a question, "?" or not.
_QUESTION_WORD = re.compile(r"(?:ko|kö)s?$")
# A pull request's number in a reply: no Work's, whatever Work has that number.
_PULL_REF = re.compile(r"\b(?:pr|pull request)(?::?\w+)?\s*#?\d+")
# How a reply names a Work (#4956 review): "työ 12", "Work #12", "#12", "agentdeck 12", and
# the numbers listed after one ("työt 12 ja 13"). A bare number is a count or a time.
_WORK_WORD = r"(?:työ\w*|töi\w*|works?|issues?|numero\w*|numbers?|nro)"
_WORK_REF = re.compile(
    rf"(?:\b{_WORK_WORD}\s*#?|#)(\d+)((?:\s*(?:,|&|\bja\b|\band\b|\btai\b|\bor\b)\s*#?\d+)*)"
)


def _heard(name: str) -> str:
    # Letter by letter: speech recognition writes "agentdeck" as two words too.
    return r"[\W_]*".join(re.escape(letter) for letter in name if letter.isalnum())


def _project(repository: str) -> tuple[re.Pattern[str], str]:
    owner, _, name = repository.casefold().partition("/")
    pattern = rf"(?<!\w)(?P<owner>{_heard(owner)}[\W_]*)?{_heard(name)}{_REPO_ENDING}(?!\w)"
    return re.compile(pattern), name


def _names_project(found: re.Match[str] | None, name: str, rivals: list[str]) -> bool:
    return not rivals or (found is not None and (name not in rivals or bool(found["owner"])))


def asks(
    message: str,
    repository: str,
    number: int,
    *,
    others: Iterable[str] = (),
    reply: str = "",
    work_numbers: Iterable[int] = (),
    projects: Iterable[str] = (),
    title: str = "",
    titles: Mapping[int, Iterable[str]] | None = None,
    release: bool = False,
) -> bool:
    """Whether ``message`` is the owner's plain request to merge ``repository#number``.

    ``others`` are the other repositories with a Work of that number: then the message must
    name the project, and its owner too when another has the same name. ``reply`` is the
    chat's own reply the owner answered, ``work_numbers`` every Work's number on the deck and
    ``projects`` every repository with one: a message naming no number asks for the Work that
    reply alone named (``named_alone``). A word of the Work's ``title`` may stand in it after
    the word for merge, and picks this Work among several the reply named when it fits none
    of their titles (``titles``: every other Work's titles by number, #5113).
    """
    return not refusal(
        message,
        repository,
        number,
        others=others,
        reply=reply,
        work_numbers=work_numbers,
        projects=projects,
        title=title,
        titles=titles,
        release=release,
    )


def refusal(
    message: str,
    repository: str,
    number: int,
    *,
    others: Iterable[str] = (),
    reply: str = "",
    work_numbers: Iterable[int] = (),
    projects: Iterable[str] = (),
    title: str = "",
    titles: Mapping[int, Iterable[str]] | None = None,
    release: bool = False,
) -> str:
    """Why ``message`` is not a plain request to merge this Work, in plain words (#5113), or
    "" when it is one (``asks`` takes the same arguments). With ``release``, this Work is an
    epic the deck releases, whose merge is its Release: "release" and "julkaise" ask for it
    too (#5261)."""
    verbs = _VERBS | _RELEASE_VERBS if release else _VERBS
    text = without_voice_line(message).strip().casefold()
    if _NOT_PLAIN.search(text):
        return "it has a question mark, a quote, code or a second line"
    project, name = _project(repository)
    found = project.search(text)
    text = project.sub(" ", text)
    others, projects = list(others), list(projects)  # each is read more than once
    rivals = [other.casefold().partition("/")[2] for other in others]
    numbers = _NUMBER.findall(text)
    words = re.findall(r"\w+", _NUMBER.sub(" ", text))
    stems = _title_stems(title)
    if asked := next((word for word in words if _QUESTION_WORD.search(word)), None):
        return f"{asked!r} makes it a question"
    if not numbers:
        if not reply.strip():
            return (
                "it says no number, and the chat wrote no reply in the 15 minutes before it"
                " that could tell which Work it means"
            )
        named = _named(reply, repository, number, others, work_numbers, projects)
        if named is None or number not in named:
            return "it says no number, and the chat's reply just before it named no such Work"
        alone = named == {number}
        if not alone and not _picks_by_title(words, stems, named - {number}, titles or {}, verbs):
            return (
                "it says no number, and the chat's reply just before it named several Works,"
                " and it says no word of this Work's title that fits none of the others'"
            )
        if words and all(_fold(word) in _YES for word in words):
            if alone and _asked_to_merge(
                reply, repository, number, projects=projects, release=release
            ):
                return ""
            return (
                "a bare yes answers only a reply that named this Work alone and whose last"
                " question asks whether to merge it by its number"
            )
    elif not _names_project(found, name, rivals):
        return "it does not say the project, and another project has a Work of this number"
    elif stray := sorted({each for each in numbers if int(each) != number}):
        return f"it names another number ({', '.join(stray)})"
    verb = next((at for at, word in enumerate(words) if _fold(word) in verbs), None)
    if verb is None:
        return "it has no word for merge"
    # Only fillers ("voit", "ok") besides the word for merge, and, when no number names the
    # Work, one word of its title's lead name after it, with nothing but fillers following
    # (the owner's choice in #5113 review 4): "avoid merge 390" and "merge 390 tomorrow" are
    # no requests, whatever the title.
    rest = [
        (at, word)
        for at, word in enumerate(words)
        if _fold(word) not in verbs and _fold(word) not in _FILLERS
    ]
    named_by = (
        rest[0][1]
        if not numbers
        and len(rest) == 1
        and rest[0][0] > verb
        and not _stops(rest[0][1])
        and _says_title(rest[0][1], stems)
        else None
    )
    foreign = [word for _, word in rest if word != named_by]
    if foreign:
        return f"it says more than a merge request: {', '.join(repr(w) for w in foreign)}"
    return ""


def _picks_by_title(
    words: list[str],
    stems: set[str],
    others: set[int],
    titles: Mapping[int, Iterable[str]],
    verbs: frozenset[str] = _VERBS,
) -> bool:
    """Whether a title word said picks this Work among the ``others`` the reply named: it
    fits this title and none of theirs (#5113). Their titles are every project's Work of each
    number, so a number the reply gave without its project counts for all of them."""
    theirs = [_title_stems(each) for other in others for each in titles.get(other, ())]
    said = [
        word
        for word in words
        if _fold(word) not in _FILLERS | verbs and not _stops(word) and _says_title(word, stems)
    ]
    return bool(said) and not any(_says_title(word, stems_) for word in said for stems_ in theirs)


def _stops(word: str) -> bool:
    """Whether ``word`` would change the ask: a stop word, or an inflection of a long one
    ("stopping", "waiting", "cancelled")."""
    folded = _fold(word)
    return any(folded == stop or (len(stop) >= 4 and folded.startswith(stop)) for stop in _STOPS)


def _title_stems(title: str) -> set[str]:
    """The words of the title's lead name that may name the Work: the part before its colon
    ("Varasto" in "Varasto: import products"), else its first word (#5113 review 4)."""
    lead, colon, _ = title.casefold().partition(":")
    found = re.findall(r"\w+", lead)
    return {
        _fold(word)
        for word in (found if colon else found[:1])
        if len(word) >= 4 and not word.isdigit() and not _stops(word)
    }


def _says_title(word: str, stems: set[str]) -> bool:
    """Whether ``word`` is a title word as heard: inflected ("varaston"), one letter off
    ("varasta"), or a compound with "työ"/"muutos" ("varastatyö", "varastomuutoksen")."""
    folded = _fold(word)
    for said in {folded, _COMPOUND_TAIL.sub("", folded) or folded}:
        for stem in stems:
            if said.startswith(stem) and said[len(stem) :] in _ENDINGS:
                return True
            if len(stem) >= 5 and len(said) == len(stem):
                if sum(a != b for a, b in zip(said, stem, strict=True)) <= 1:
                    return True
    return False


def named_alone(
    reply: str,
    repository: str,
    number: int,
    *,
    others: Iterable[str] = (),
    work_numbers: Iterable[int] = (),
    projects: Iterable[str] = (),
) -> bool:
    """Whether the chat's ``reply`` names this Work and no other Work on the deck (#4956)."""
    return _named(reply, repository, number, others, work_numbers, projects) == {number}


def _named(
    reply: str,
    repository: str,
    number: int,
    others: Iterable[str],
    work_numbers: Iterable[int],
    projects: Iterable[str],
) -> set[int] | None:
    """The deck's Work numbers the chat's ``reply`` names, None when it cannot tell.

    Only a Work named as one counts (``_WORK_REF``: "työ 12", "#12", a project and its
    number): a bare number is a count or a time, and a pull request's number is no Work's.
    A number two projects share counts only with the project named as ``asks`` asks of the
    owner.
    """
    text = _plain_reply(reply)
    if not text.strip():
        return None
    others = list(others)
    found = _project(repository)[0].search(text)
    name = repository.casefold().partition("/")[2]
    rivals = [other.casefold().partition("/")[2] for other in others]
    if any(_project(other)[0].search(_project(repository)[0].sub(" ", text)) for other in others):
        return None  # another project's Work of the same number is named too
    if not _names_project(found, name, rivals):
        return None
    text = _PULL_REF.sub(" ", _as_work_words(text, repository, others, projects))
    named = set()
    for first, rest in _WORK_REF.findall(text):
        named |= {int(first), *(int(each) for each in re.findall(r"\d+", rest))}
    return named & (set(work_numbers) | {number})


def _plain_reply(reply: str) -> str:
    return _CLOCK.sub(" ", without_voice_line(reply).casefold()).replace("*", "")


def _as_work_words(text: str, *repositories: str | Iterable[str]) -> str:
    """``text`` with each project's name said as "työ", so its number reads as a Work's."""
    names: set[str] = set()
    for each in repositories:
        names |= {each} if isinstance(each, str) else set(each)
    for each in sorted(names, key=len, reverse=True):
        text = _project(each)[0].sub(" työ ", text)
    return text


def _asked_to_merge(
    reply: str,
    repository: str,
    number: int,
    *,
    projects: Iterable[str] = (),
    release: bool = False,
) -> bool:
    """Whether the reply's last question asks whether to merge this Work, and only that, so a
    bare yes answers it: it names this Work's number and no other number ("Yhdistänkö PR:n
    4012?" is not about the Work). A "Sano kyllä." may follow it."""
    text = _as_work_words(_plain_reply(reply), repository, projects)
    questions = [each.strip() for each in _SENTENCE.findall(text) if each.strip().endswith("?")]
    if not questions:
        return False
    last = questions[-1]
    numbers = {int(each) for each in re.findall(r"\d+", last)}
    return (
        numbers == {number}
        and (
            _ASKS_TO_MERGE.search(last) is not None
            or (release and _ASKS_TO_RELEASE.search(last) is not None)
        )
        and _EITHER.search(last) is None
    )
