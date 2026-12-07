"""Write the owner's voiceprint for voice mode's owner check (#5126).

The speech service silences speech that is not the owner's before it makes words of
a phrase (``owner_voice`` in ``speech_server.py``). It compares each stretch of
speech with the voiceprint this writes: the owner's averaged voice vector, and the
owner's usual level on each close microphone (a headset or AirPods), which judges a
stretch too short to tell voices apart.

It learns from the phrases the deck kept (``[speech] keep_audio_dir`` in the deck
config, or ``--kept``), and only from
close microphones: speech at the usual level of a microphone at the owner's mouth is
the owner's. Each such microphone's usual level is the median of its long stretches;
stretches of ``ENROLL_MIN_S`` or more within ``LEVEL_BAND_DB`` of it make a first
voice, and those that score under ``AGREE_SCORE`` against it are left out of the
second, final one. Each named microphone, the laptop's own as much as a headset,
also gets the owner's voice as it hears it (#5130): the mean of its long stretches
that score ``AGREE_SCORE`` or more against the final voice. Run it in the speech
service's virtualenv, again to refresh::

    ~/.local/share/agentdeck/speech-venv/bin/python scripts/owner_voice_enroll.py

The file is written to a temporary name and renamed, so the service never reads half
of one; it rereads the file when it changes.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import sys
import tempfile
import time
import tomllib
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import speech_server as speech  # noqa: E402 - the folder is put on the path first

KEPT_DIR = "~/.local/share/agentdeck/speech/kept"
KEPT_LOG = "kept.jsonl"
ENROLL_MIN_S = 2.5
LEVEL_BAND_DB = 4.0
AGREE_SCORE = 0.5
# The newest stretches of each microphone are enough; more only costs time.
MOST_SPANS = 300
LEAST_SPANS = 10
# What a browser calls a microphone it will not name, or whichever is the default:
# each label stands for many microphones, so none gets a voice of its own (#5130).
# Measured on the kept phrases, a voice of their own on "Default" and "unnamed" would
# have let through requests likely someone else's ("Soita keittiössä joululauluja").
GENERIC_MICS = {"", "default", "oletus", "unnamed"}


def named_mic(mic: str) -> bool:
    """Whether ``mic`` (a phrase's ``?mic=`` label) names one microphone heard alone."""
    if any(mark in mic for mark in speech.NOT_CLOSE_MIC):
        return False
    return mic.removesuffix(" · call").strip().lower() not in GENERIC_MICS


def kept_dir(config: str) -> str:
    """``[speech] keep_audio_dir`` from the deck config at ``config``, as
    ``speech_bench.py`` reads it, else ``KEPT_DIR``."""
    path = Path(config).expanduser()
    try:
        speech_config = tomllib.loads(path.read_text()).get("speech", {})
    except (OSError, tomllib.TOMLDecodeError):
        speech_config = {}
    return str(speech_config.get("keep_audio_dir") or KEPT_DIR)


def kept_rows(folder: Path) -> list[dict]:
    """The kept phrases heard on a close or a named microphone, newest last."""
    rows = []
    try:
        lines = (folder / KEPT_LOG).read_text().splitlines()
    except OSError:
        return []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        mic = str(row.get("mic") or "")
        if row.get("id") and row.get("text") and (speech.close_mic(mic) or named_mic(mic)):
            rows.append(row)
    return rows


def stretches(folder: Path, rows: list[dict]) -> list[tuple[str, float, object]]:
    """Each long stretch of speech in ``rows`` as ``(mic, level_db, samples)``."""
    found = []
    for row in rows:
        try:
            samples = speech.read_wav((folder / f"{row['id']}.wav").read_bytes())
        except (OSError, ValueError, EOFError, wave.Error):
            continue
        for span in speech.speech_spans(samples):
            part = samples[span["start"] : span["end"]]
            if len(part) >= ENROLL_MIN_S * speech.SAMPLE_RATE:
                found.append((str(row["mic"]), speech.level_db(part), part))
    return found


def mean_direction(vectors: list[list[float]]) -> list[float]:
    """The mean of ``vectors``, scaled to length one."""
    mean = [math.fsum(column) / len(vectors) for column in zip(*vectors, strict=True)]
    norm = math.sqrt(speech.dot(mean, mean)) or 1.0
    return [x / norm for x in mean]


def voiceprint(found: list[tuple[str, float, object]], embed) -> dict:
    """The voiceprint file's contents from the stretches ``found``."""
    vectors: dict[int, list[float]] = {}

    def vector(i: int) -> list[float]:
        if i not in vectors:
            vectors[i] = [float(x) for x in embed(found[i][2])]
        return vectors[i]

    by_mic: dict[str, list[float]] = {}
    for mic, level, _ in found:
        if speech.close_mic(mic):
            by_mic.setdefault(mic, []).append(level)
    usual = {mic: statistics.median(levels) for mic, levels in by_mic.items()}
    # The newest stretches of each microphone, so a busy headset never pushes another
    # close mic's level out of the voiceprint.
    owners: list[int] = []
    for each in usual:
        owners += [
            i
            for i, (mic, level, _) in enumerate(found)
            if mic == each and abs(level - usual[mic]) <= LEVEL_BAND_DB
        ][-MOST_SPANS:]
    if len(owners) < LEAST_SPANS:
        raise SystemExit(f"only {len(owners)} long stretches at a close mic's usual level")
    first = mean_direction([vector(i) for i in owners])
    agree = [i for i in owners if speech.dot(vector(i), first) >= AGREE_SCORE]
    if len(agree) < LEAST_SPANS:
        raise SystemExit(f"only {len(agree)} stretches agree on one voice")
    final = mean_direction([vector(i) for i in agree])
    levels: dict[str, list[float]] = {}
    for i in agree:
        levels.setdefault(found[i][0], []).append(found[i][1])
    # Each named microphone's own: its newest stretches that are the owner's voice.
    mics = {}
    # Named mics left without one, with how many of their stretches were the owner's:
    # printed, so a mic that still silences the owner is seen at once (#5130).
    short = {}
    for each in dict.fromkeys(mic for mic, _, _ in found):
        if not named_mic(each):
            continue
        newest = [i for i, (mic, _, _) in enumerate(found) if mic == each][-MOST_SPANS:]
        theirs = [vector(i) for i in newest if speech.dot(vector(i), final) >= AGREE_SCORE]
        if len(theirs) >= LEAST_SPANS:
            mics[each] = [round(float(x), 6) for x in mean_direction(theirs)]
        else:
            short[each] = len(theirs)
    return {
        "vector": [round(float(x), 6) for x in final],
        "levels": {mic: round(statistics.median(lv), 1) for mic, lv in levels.items()},
        "mics": mics,
        "too_few": short,
        "stretches": len(agree),
        "made": round(time.time()),
    }


def with_unheard_mics(data: dict, rows: list[dict]) -> dict:
    """``data`` with every named mic of ``rows`` that had no long stretch at all
    named in ``too_few`` too, at 0, so the report misses none."""
    for row in rows:
        mic = str(row.get("mic") or "")
        if named_mic(mic) and mic not in data["mics"]:
            data["too_few"].setdefault(mic, 0)
    return data


def write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".owner-voice-")
    with os.fdopen(fd, "w") as out:
        json.dump(data, out)
    os.replace(name, path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--kept", default="", help="default [speech] keep_audio_dir")
    parser.add_argument(
        "--config",
        default=os.environ.get("AGENTDECK_CONFIG", speech.CONFIG),
        help="the deck config, as the speech service finds it",
    )
    parser.add_argument("--out", default=speech.OWNER_VOICE)
    parser.add_argument("--voice-model", default=speech.VOICE_MODEL)
    args = parser.parse_args(argv)
    folder = Path(args.kept or kept_dir(args.config)).expanduser()
    voice = speech.OwnerVoice(args.out, args.voice_model)
    if voice.loaded() is None:
        raise SystemExit(f"no voice model: {voice.model_failed}")
    rows = kept_rows(folder)
    data = with_unheard_mics(voiceprint(stretches(folder, rows), voice.embed), rows)
    write(Path(args.out).expanduser(), data)
    print(
        f"wrote {args.out}: {data['stretches']} stretches, levels {data['levels']}, "
        f"own voices for {sorted(data['mics'])}"
    )
    for mic, count in data["too_few"].items():
        print(f"no own voice for {mic!r}: {count} of the owner's stretches, {LEAST_SPANS} needed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
