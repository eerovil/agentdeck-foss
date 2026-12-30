"""The style sheet every page shares, read as text (#6739): colours that can be read in the
light look, one rule that hides what is hidden, and no style or colour name left behind."""

import re
from functools import cache
from pathlib import Path

import pytest

from agentdeck.web.static_files import stylesheet as compiled_css

WEB = Path(__file__).parents[1] / "src/agentdeck"
SURFACES = ("bg", "panel", "panel2")
SIGNALS = ("live", "warn", "crit", "remote", "wt-cloud", "wt-secretary", "muted")


@cache
def _css() -> str:
    static = WEB / "web/static"
    text = compiled_css(static).decode() + (static / "chat/page.css").read_text()
    return re.sub(r"/\*.*?\*/", "", text, flags=re.S)


@cache
def _program(part: str = "") -> str:
    return "\n".join(
        path.read_text()
        for path in sorted((WEB / part).rglob("*"))
        if path.suffix in {".html", ".js", ".py"} and not path.name.endswith(".min.js")
    )


def _block(selector: str, *, light: bool) -> dict[str, str]:
    """The colours one rule gives, in the light look or in the one without a condition."""
    light_blocks = re.findall(
        r"@media \(prefers-color-scheme: light\) \{((?:[^{}]*\{[^{}]*\})*)\s*\}", _css()
    )
    source = (
        "\n".join(light_blocks)
        if light
        else re.sub(r"@media[^{]*\{(?:[^{}]*\{[^{}]*\})*\s*\}", "", _css())
    )
    found = {}
    for body in re.findall(
        rf"(?:^|[{{}}])\s*{re.escape(selector)}(?:,[^{{}}]*)? \{{([^{{}}]*)\}}", source
    ):
        found.update(re.findall(r"--([\w-]+):\s*(#[0-9a-fA-F]{3,6})\b", body))
    return found


def _luminance(colour: str) -> float:
    digits = colour.lstrip("#")
    if len(digits) == 3:
        digits = "".join(digit * 2 for digit in digits)
    parts = [int(digits[i : i + 2], 16) / 255 for i in (0, 2, 4)]
    red, green, blue = (p / 12.92 if p <= 0.04045 else ((p + 0.055) / 1.055) ** 2.4 for p in parts)
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def _contrast(one: str, other: str) -> float:
    low, high = sorted((_luminance(one), _luminance(other)))
    return (high + 0.05) / (low + 0.05)


@pytest.mark.parametrize("page", [":root", ".calm"])
def test_signal_colours_can_be_read_in_the_light_look(page):
    colours = _block(":root", light=True)
    if page != ":root":
        own = _block(page, light=True)
        assert {"live", "warn", "crit", "remote"} <= own.keys()
        colours |= own
    pale = {
        (name, surface): round(_contrast(colours[name], colours[surface]), 2)
        for name in SIGNALS
        for surface in SURFACES
        if _contrast(colours[name], colours[surface]) < 4.5
    }
    assert not pale


@pytest.mark.parametrize("light", [True, False])
def test_text_on_a_green_fill_can_be_read(light):
    colours = _block(":root", light=light)
    assert _contrast(colours["on-live"], colours["live"]) >= 4.5


def test_hidden_is_said_once():
    """`[hidden] { display: none !important; }` covers every control, so none says it again."""
    rules = re.findall(r"([^{}]+)\{([^{}]*)\}", _css())
    again = [
        part.strip()
        for selectors, body in rules
        if re.fullmatch(r"\s*display: none( !important)?;?\s*", body)
        for part in re.split(r",(?![^(]*\))", selectors)
        if part.strip().endswith("[hidden]")
    ]
    assert again == ["[hidden]"]
    assert "[hidden] { display: none !important; }" in _css()


def _unused(css: str, pages: str, program: str) -> list[str]:
    """Class and id names no page writes. A name built from parts, as ``is-{{ state }}``, counts
    as written when its first part is built on somewhere and the rest is a word of the
    program. That is too long to split into words, so only the rests the pages lack are sought."""
    words = set(re.findall(r"[A-Za-z0-9_-]+", pages))
    stems = set(re.findall(r"([A-Za-z][\w-]*[-_])(?=\{|\$\{|[\"'`]\s*[+~]|%s)", pages))
    selectors = re.sub(r"\"[^\"]*\"", "", re.sub(r"\{[^{}]*\}", "{}", css))
    names = set(re.findall(r"[.#]([A-Za-z_][\w-]*)", selectors))

    def said(rest: str) -> bool:
        word = re.escape(rest).replace(r"\-", "[- ]")
        # The word comes first, so that the search jumps from one to the next.
        return re.search(rf"{word}(?![\w-])(?<![\w-]{word})", program) is not None

    def written(name: str) -> bool:
        if name in words:
            return True
        rests = [name[len(stem) :] for stem in stems if name.startswith(stem)]
        return any(rest in words for rest in rests) or any(said(rest) for rest in rests)

    return sorted(name for name in names if not written(name))


def _never_given(css: str, program: str) -> list[str]:
    given = set(re.findall(r"(--[\w-]+)\s*:", css))
    given |= set(re.findall(r"(--[\w-]+)[\"'`]?\s*[:,]", program))
    return sorted(set(re.findall(r"var\(\s*(--[\w-]+)", css)) - given)


def test_every_picture_a_style_names_is_there():
    """An address is read from the file it stands in, so a rule moved to another folder loses it.

    The page parts are served inside the one shared sheet, from its folder.
    """
    static = WEB / "web/static"
    for sheet in static.rglob("*.css"):
        folder = static if sheet.parent.name == "pages" else sheet.parent
        for address in re.findall(r"""url\(["']?([^"')]+)""", sheet.read_text()):
            if not address.startswith(("data:", "#")):
                assert (folder / address).is_file(), f"{sheet.name}: {address}"


def test_every_style_is_used_and_every_name_is_given():
    unused = _unused(_css(), _program("web"), _program())
    assert unused == [], "no page writes these: remove their rules"
    assert _never_given(_css(), _program("web")) == [], "used in app.css, but given nowhere"


def test_the_check_names_what_is_left_behind():
    css = ".kept, .is-open { color: var(--fg); } .gone { color: var(--nothing); }"
    css += " :root { --fg: #fff; }"
    pages = '<p class="kept is-{{ state }}">'
    assert _unused(css, pages, 'state = "open"') == ["gone"]
    assert _unused(css, pages, 'state = "opened"') == ["gone", "is-open"]
    assert _never_given(css, pages) == ["--nothing"]
