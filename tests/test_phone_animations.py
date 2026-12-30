"""Status marks that turn while an agent works stand still on a phone (#6046)."""

import re
from pathlib import Path

import pytest

from agentdeck.web.static_files import stylesheet as compiled_css

WEB = Path(__file__).parents[1] / "src/agentdeck/web"
PHONE = "@media (hover: none) and (pointer: coarse) {"

#: Endless animations a phone keeps: each ends by itself, or shows an open microphone.
KEPT = {
    ".refresh-nav-link.is-refreshing svg",
    '.inject-form [data-voice-mic][data-voice-state="listening"]',
    '.inject-form .speech-button[aria-pressed="true"]',
    '.new-chat .speech-button[aria-pressed="true"]',
    ".send-spinner",
    ".inject-result.start-status.waiting::before",
    ".diff-spinner",
    ".fr.fr-opening .fr-mark::after",
    "html.nav-pending body::before",
}


def _selectors(text: str) -> set[str]:
    return {" ".join(part.split()) for part in text.split(",")}


def _rules(css: str) -> list[tuple[str, str]]:
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    return re.findall(r"([^{}]+)\{([^{}]*)\}", css)


def _sheets() -> dict[str, str]:
    page = (WEB / "templates/live_prototype.html").read_text()
    return {
        "app.css": compiled_css(WEB / "static").decode(),
        "live_prototype.html": page.split("<style>", 1)[1].split("</style>", 1)[0],
    }


def test_every_endless_animation_is_still_on_a_phone_or_named_as_kept():
    for name, css in _sheets().items():
        endless = set()
        for selector, body in _rules(css):
            if re.search(r"animation[^;]*\binfinite\b", body):
                endless |= _selectors(selector)
        still = set()
        for block in css.split(PHONE)[1:]:
            selector, body = block.split("}", 1)[0].split("{")
            if "animation: none" in body:
                still |= _selectors(selector)
        assert endless, name
        assert endless - KEPT == still, name


@pytest.mark.browser
async def test_a_phone_draws_the_working_marks_still_and_a_computer_moves_them():
    from playwright.async_api import async_playwright

    marks = (
        '<div style="display: flex"><b class="ch-typing">working<i></i><i></i><i></i></b>'
        '<span class="dot thinking"></span></div>'
        '<div class="subagent-row working"><span class="subagent-state"></span></div>'
        '<span class="subagent-hint working"></span>'
    )
    running = "document.getAnimations().map(a => a.effect.target.className || 'dot').sort()"
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        seen = {}
        for device, options in (
            ("phone", {"is_mobile": True, "has_touch": True}),
            ("computer", {}),
        ):
            page = await browser.new_page(viewport={"width": 390, "height": 844}, **options)
            await page.set_content(marks + '<span class="send-spinner"></span>')
            await page.add_style_tag(content=_sheets()["app.css"])
            seen[device] = await page.evaluate(running)
            assert await page.locator(".dot.thinking").is_visible()
            assert "working" in await page.locator(".ch-typing").inner_text()
        await browser.close()
    assert seen["phone"] == ["send-spinner"]
    assert len(seen["computer"]) == 7
