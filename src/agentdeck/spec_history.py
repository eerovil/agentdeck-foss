"""One local replay for issue anchors predating repeat-report recognition."""

from pathlib import Path

from . import issue_latest_comment as latest
from . import issue_marks
from .chat_notes import stored_comments
from .github_cache import GitHubMetadata, Offer
from .spec_comments import is_spec, repeat
from .work_signals import SPEC_MARKER


def _records(path: Path, slug: str, stopped=lambda: False):
    for delivery in stored_comments(path, slug, stopped):
        payload = delivery.payload if delivery else {}
        issue, comment = payload.get("issue"), payload.get("comment")
        if isinstance(issue, dict) and "pull_request" in issue:
            continue
        action = payload.get("action")
        if (
            isinstance(issue, dict)
            and (number := latest._comment_id(issue.get("number")))
            and isinstance(comment, dict)
            and latest._comment_id(comment.get("id"))
            and isinstance(comment.get("body", ""), str)
            and action in ("created", "edited", "deleted")
        ):
            yield number, comment, action
        else:
            yield None


def _restore(cache, ref, position, reports, spec, version):
    # Repair the mark first. A crash here still leaves the stricter legacy anchor.
    def repair(held):
        mark = (held or {}).get("spec") or {}
        if mark.get("id") in reports and mark == reports[mark["id"]]:
            previous = held.get("spec_version", [])
            value = {
                **held,
                "spec": spec if version >= previous else None,
                "spec_version": max(previous, version),
            }
            return Offer(GitHubMetadata(value, terminal=True))
        return None

    def install(held):
        # Do not overwrite any live consumer decision or bridge a gap in retention.
        if not held or not held.get("id") or not position.get("relevant"):
            return None
        boundary = held.get("legacy", held["id"] if "high" not in held else None)
        if boundary not in reports or position["high"] > held["seen"]:
            return None
        value = dict(held)
        value.pop("legacy", None)
        if position["high"] > held.get("high", 0):
            value.update(high=position["high"], relevant=position["relevant"])
        return Offer(GitHubMetadata(value, terminal=True))

    cache.update(issue_marks.cache_key(ref), repair)
    cache.update(latest.cache_key(ref), install)


def rebuild(tailer, cache, stopped=lambda: False) -> bool:
    from .work_router import configured_own_logins

    own = configured_own_logins()
    changed = False
    for repo in tailer.streams():
        marker = f"spec-history:v1:{repo.slug}"
        if cache.peek(marker).value:
            continue
        rows = {}
        segment = 0
        for record in _records(tailer.path_for(repo), repo.slug, stopped):
            if record is None:
                # Only a new creation beyond the pre-gap ids can start fresh.
                # Keep both sides so a redelivery cannot reset this boundary.
                segment += 1
                continue
            number, comment, action = record
            cid = comment["id"]
            body = comment.get("body") or ""
            pos, reports, spec, version, created = rows.get(number, ({}, {}, None, [], 0))
            if pos.get("segment", 0) != segment:
                pos.update(segment=segment, floor=pos.get("seen", 0))
            exempt = action == "created" and repeat(comment, own)
            pos = latest.advance(pos, cid, action, exempt)
            mark = {
                "id": cid,
                "at": comment.get("created_at", ""),
                "url": comment.get("html_url", ""),
            }
            if exempt or (body.startswith("Reported again:") and SPEC_MARKER in body):
                reports[cid] = mark
            if not exempt:
                if action == "created":
                    created = max(created, cid)
                candidate = issue_marks.spec_version(comment, action)
                if candidate >= version:
                    version = candidate
                    spec = mark if action != "deleted" and is_spec(body) else None
            rows[number] = pos, reports, spec, version, created
        for number, (pos, reports, spec, version, created) in rows.items():
            if reports or pos["high"] != pos["seen"]:
                complete = spec is not None and (
                    not segment
                    or (pos.get("segment") == segment and created == pos["high"] > pos["floor"])
                )
                _restore(
                    cache,
                    f"{repo.slug}#{number}",
                    pos if complete else {},
                    reports,
                    spec if complete else None,
                    version,
                )
                changed = True
        cache.offer(marker, GitHubMetadata(True, terminal=True))
    return changed
