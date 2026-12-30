"""One moment of a talk the voice bench saved, again and again with the real quick model.

    uv run python scripts/voice_moment.py <case.json> <talk.json> "<owner's words>" [commit ...]

For a fault seen now and then in ``voice_bench.py``: three clean talks do not show that it is
gone. The new voice of each commit (``HEAD`` unless named) gets the talk up to the owner's line
that holds these words, and that line, ``--times`` times. It counts how often the answer had a
``>>`` line. ``--waits "<text>"``: a reply of the deck chat that waits to be read then.
``--note "<text>"``: anything else the model is told with it. About a third of a cent each.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from voice_bench import claude, outside_env, unpack

AT_ONCE = 8
WHO = {"OWNER": "Owner", "HELPER": "You", "DECK": "Deck chat"}


def moment(talk: dict, words: str) -> tuple[list[str], str]:
    """The lines before the owner's first one that holds ``words``, and that one."""
    before = []
    for row in talk["rows"]:
        if row["who"] == "OWNER" and words in row["text"]:
            return before, row["text"]
        before.append(f"{WHO[row['who']]}: {row['text']}")
    raise SystemExit(f"The owner did not say {words!r} in this talk.")


async def answers(args: argparse.Namespace, code: str) -> None:
    from agentdeck.voice import chat, mind, places

    # Else every commit would be tested with the installed code.
    assert Path(places.__file__).is_relative_to(code), places.__file__
    so_far, words = moment(json.loads(args.talk.read_text()), args.words)
    notes = [chat.WAITING.format(text=args.waits)] if args.waits else []
    ask = mind.Ask(
        words,
        notes=(*notes, *args.note),
        so_far=tuple(so_far),
        facts=tuple(json.loads(args.case.read_text())["facts"]),
    )
    streams = ("--input-format", "stream-json", "--output-format", "stream-json")
    command = claude(
        "sonnet", places.DECK.prompt, *streams, "--include-partial-messages", "--verbose"
    )
    slots = asyncio.Semaphore(AT_ONCE)

    async def start() -> asyncio.subprocess.Process:
        return await asyncio.create_subprocess_exec(
            *command, stdin=-1, stdout=-1, stderr=-3, cwd="/", env=outside_env(), limit=4 << 20
        )

    async def once() -> str | None:
        async with slots:
            quick = mind.Mind(start)
            try:
                found = [piece async for piece in quick.ask(ask)]
            except mind.MindFailed:
                return None
            finally:
                await quick.close()
        return " ".join((">> " if isinstance(p, mind.Wish) else "") + p.text for p in found)

    said = await asyncio.gather(*(once() for _ in range(args.times)))
    whole = [text for text in said if text is not None]
    print(f"  >> written {sum('>>' in text for text in whole)} of {len(whole)}", end="")
    print(f", {len(said) - len(whole)} failed" if len(whole) < len(said) else "")
    for text in sorted(whole, key=lambda text: ">>" in text)[:3]:
        print(f"    {text[:200]}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("case", type=Path)
    parser.add_argument("talk", type=Path)
    parser.add_argument("words")
    parser.add_argument("commits", nargs="*", default=["HEAD"])
    parser.add_argument("--times", type=int, default=20)
    parser.add_argument("--waits", default="")
    parser.add_argument("--note", action="append", default=[])
    args = parser.parse_args()
    if code := os.environ.get("VOICE_MOMENT_CODE"):
        asyncio.run(answers(args, code))
        return
    with tempfile.TemporaryDirectory() as made:
        for n, commit in enumerate(args.commits):
            code = str(Path(made, str(n)))
            print(commit, unpack(commit, Path(code))[:12], flush=True)
            env = {**os.environ, "PYTHONPATH": code, "VOICE_MOMENT_CODE": code}
            subprocess.run([sys.executable, *sys.argv], check=True, env=env)


if __name__ == "__main__":
    main()
