"""Crash recovery for the project's verified helper runs, under the PR head lock."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import time
from dataclasses import asdict
from pathlib import Path

from . import codex_helpers
from . import pre_review_helpers as h
from .helper_binding import Binding, moved_from


def save(path: Path, value) -> None:
    partial = path.with_suffix(".part")
    with partial.open("w") as stream:
        json.dump(value, stream)
        stream.flush()
        os.fsync(stream.fileno())
    partial.replace(path)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Attempt:
    def __init__(self, binding: Binding, head: str, continues: bool = False):
        self.binding = binding
        self.head = head
        self.directory = binding.record(head)
        # The Work whose kept run this one only reads back, after its pull request moved.
        self.moved_from = ""
        path = self.directory / "binding"
        # A file that holds no binding, even JSON null, is refused below, never read as absent.
        bound = path.exists()
        kept = json.loads(path.read_text()) if bound else None
        if continues and (not bound or moved_from(kept, binding)):
            # A moved leg was admitted to read back its chat's run on one commit (#5502): never
            # to start one, nor to take over or read another Work's on a newer head (#5674).
            raise h.NotRun(
                "this leg may only continue its chat's run on the commit it was submitted for;"
                " submit the helpers again for the new commit"
            )
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if bound:
            self.moved_from = moved_from(kept, binding)
            if self.moved_from and not any(
                (self.directory / name).exists() for name in ("plan", "report")
            ):
                # The plan is saved before any helper starts: without one the old Work spent
                # nothing, so this Work takes the commit over. The caller holds the head lock.
                save(path, asdict(binding))
                self.moved_from = ""
            elif self.moved_from:
                # Admission proved this Work is the pull request's only owner (#5674). Its run
                # may read a finished report, never continue a run another Work paid for.
                if not (self.directory / "report").is_file():
                    raise h.NotRun(
                        f"this commit's checks started under {self.moved_from}, before the pull"
                        " request moved here, and never finished; only a new commit is checked"
                        " again"
                    )
            elif kept != asdict(binding):
                raise h.NotRun("this commit already has a different submitting Work or leg")
        else:
            save(path, asdict(binding))

    def restore(self, part: int) -> h.Outcome | None:
        path = self.directory / f"result-{part}"
        if path.exists():
            return h.Outcome(**json.loads(path.read_text()))
        if (self.directory / f"intent-{part}").exists():
            output = self.directory / f"output-{part}"
            read = (
                codex_helpers.outcome
                if self.binding.account.startswith("codex:")
                else h.read_outcome
            )
            usage = read(part, output, 1, 0).usage if output.is_file() else {}
            return h.Outcome(
                part,
                exit="interrupted",
                failed="prior launch uncertain; spend unknown",
                usage={**(usage or {}), "unknown": True, "cost_usd": None},
            )
        return None

    def show(self, text: str) -> None:
        h._say(
            text + "\nJudge each finding as fixed (include commit) or dropped (explain why). "
            "Name any incomplete checks. Post only through this command with "
            "your judgement on stdin:\n"
            "~/agentdeck/.venv/bin/agentdeck pre-review-helpers "
            f"--receipt {os.environ['AGENTDECK_JOB_ID']} "
            f"--head {self.head} --session-token <session-token>"
        )

    def recover(self, pull, again: bool = False) -> bool:
        report = self.directory / "report"
        if report.exists():
            if again:
                # --again cannot buy a second paid check of a verified head; say so instead of
                # printing the old report as if it were new (#5496).
                when = time.strftime(" at %Y-%m-%d %H:%M", time.localtime(report.stat().st_mtime))
                ref = f"{pull.repository}#{pull.number}"
                h._say(h.AGAIN_VERIFIED.format(ref=ref, head=self.head[:12], when=when))
            text = json.loads(report.read_text())
            if self.moved_from:
                text = (
                    f"These checks ran under {self.moved_from}, before this pull request moved"
                    " here. Their judgement may already be posted there; post yours for this"
                    f" Work.\n\n{text}"
                )
            self.show(text)
            return True
        plan = self.directory / "plan"
        if not plan.exists():
            return False
        parts, base, warnings = json.loads(plan.read_text())
        results = [self.restore(part) for part in parts]
        if None in results:
            return False
        self.finish(pull, base, warnings, results)
        return True

    def launch(self, run, repos, prompts, env, root, pull, base, warnings, skipped=()):
        parts = [*prompts, *(outcome.part for outcome in skipped)]
        save(self.directory / "plan", [parts, base, warnings])
        for outcome in skipped:
            if self.restore(outcome.part) is None:
                save(self.directory / f"result-{outcome.part}", asdict(outcome))
        codex = self.binding.account.startswith("codex:")
        results = {part: self.restore(part) for part in parts}
        commands = {}
        for part, repo in repos.items():
            if results[part]:
                continue
            if codex:
                commands[part] = codex_helpers.prepare(repo, root, part)
            else:
                tmp = h.helper_tmp(repo)
                tmp.mkdir(exist_ok=True, parents=True)
                commands[part] = (
                    h.helper_command(repo=repo, part=part),
                    {**env, "TMPDIR": str(tmp)},
                    repo,
                )
        started = time.monotonic()
        for part, (argv, child_env, cwd) in commands.items():
            prompt = prompts[part]
            if codex:
                prompt = f"Use git -C {repos[part]} and absolute paths.\n" + prompt.replace(
                    "in your working directory, ", "at "
                )
            request = run.directory / f"prompt-{part}"
            request.write_text(prompt)
            with (
                request.open() as stdin,
                (self.directory / f"output-{part}").open("wb") as stdout,
                (run.directory / f"stderr-{part}").open("wb") as stderr,
            ):
                save(self.directory / f"intent-{part}", time.time())
                process = subprocess.Popen(
                    argv,
                    cwd=cwd,
                    env=child_env,
                    stdin=stdin,
                    stdout=stdout,
                    stderr=stderr if codex else subprocess.STDOUT,
                    preexec_fn=h._die_with_parent,
                )
                run.processes.append(process)
                run.parts.append(part)
        while len(run.ended) < len(run.processes):
            h.note_ended(run, started)
            for index, (code, wall) in run.ended.items():
                part = run.parts[index]
                if results[part] is None:
                    read = codex_helpers.outcome if codex else h.read_outcome
                    result = read(part, self.directory / f"output-{part}", code, wall)
                    save(self.directory / f"result-{part}", asdict(result))
                    results[part] = result
                    if not result.failed:
                        (self.directory / f"output-{part}").unlink(missing_ok=True)
            if len(run.ended) < len(run.processes):
                time.sleep(0.1)
        self.finish(pull, base, warnings, list(results.values()))

    def finish(self, pull, base, warnings, outcomes):
        self.export(outcomes)
        report = h.report(
            pull, self.binding.issue, self.head, base, self.binding.account, outcomes, warnings
        ).rsplit("\n---\n", 1)[0]
        save(self.directory / "report", report)
        self.show(report)

    def export(self, outcomes) -> None:
        # A writer killed between append and recording completion must not count twice.
        h.log_usage(
            self.binding.pull,
            self.head,
            self.binding.account,
            outcomes,
            attempt=self.directory.name,
        )


def append_usage(path: Path, lines: list[str], attempt: str) -> None:
    with path.open("a+b") as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        seen = set()
        if attempt:
            log.seek(0)
            for row in log:
                if attempt.encode() in row:
                    try:
                        item = json.loads(row)
                    except ValueError:
                        continue
                    if item.get("attempt") == attempt:
                        seen.add(item["helper"])
        if log.seek(0, os.SEEK_END):
            log.seek(-1, os.SEEK_END)
            if log.read(1) != b"\n":
                log.write(b"\n")
        for line in lines:
            if not attempt or json.loads(line)["helper"] not in seen:
                log.write(line.encode())
        log.flush()
        if attempt:
            os.fsync(log.fileno())
