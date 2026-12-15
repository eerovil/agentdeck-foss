"""Shared attachment cleanup preserves filesystem and upload lifetimes."""

import asyncio
import importlib.util
import sys
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.datastructures import FormData, Headers, UploadFile

from agentdeck import attachments, inject
from agentdeck.config import InjectConfig
from agentdeck.models import Account, Capability, InjectResult, Session, SessionStatus
from agentdeck.web import uploads


def test_web_and_injector_share_the_attachment_cleanup_function():
    assert uploads.cleanup_uploaded_files is attachments.cleanup_uploaded_files
    assert inject.cleanup_uploaded_files is attachments.cleanup_uploaded_files


def test_injector_loads_without_the_web_upload_adapter(monkeypatch):
    # Execute the full application module with the web adapter unavailable.
    # The module alias avoids replacing the injector used by other tests.
    spec = importlib.util.spec_from_file_location("agentdeck._inject_without_web", inject.__file__)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    monkeypatch.setitem(sys.modules, "agentdeck.web.uploads", None)
    spec.loader.exec_module(module)
    assert module.cleanup_uploaded_files is attachments.cleanup_uploaded_files


@pytest.mark.parametrize("collection", [list, tuple])
def test_cleanup_is_idempotent_and_only_removes_empty_parent_directories(tmp_path, collection):
    empty_after = tmp_path / "first-upload"
    shared = tmp_path / "shared-upload"
    empty_after.mkdir()
    shared.mkdir()
    first, second, untouched = empty_after / "one", shared / "two", shared / "other"
    for path in (first, second, untouched):
        path.write_text("attachment")
    paths = collection((first, first, empty_after / "missing", second))
    uploads.cleanup_uploaded_files(paths)
    uploads.cleanup_uploaded_files(paths)
    uploads.cleanup_uploaded_files(collection())
    assert not first.exists() and not second.exists()
    assert not empty_after.exists()
    assert untouched.read_text() == "attachment"


def test_cleanup_unlinks_symlink_without_deleting_target(tmp_path):
    target = tmp_path / "original"
    target.write_text("keep me")
    directory = tmp_path / "upload"
    directory.mkdir()
    link = directory / "link"
    link.symlink_to(target)
    uploads.cleanup_uploaded_files([link])
    assert not directory.exists()
    assert target.read_text() == "keep me"


def test_unlink_failure_is_not_silently_ignored(tmp_path, monkeypatch):
    path = tmp_path / "denied"
    path.write_text("attachment")
    original = Path.unlink

    def unlink(self, *args, **kwargs):
        if self == path:
            raise PermissionError("synthetic unlink refusal")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", unlink)
    with pytest.raises(PermissionError, match="synthetic unlink refusal"):
        uploads.cleanup_uploaded_files([path])
    assert path.exists()


def _upload(name, data, content_type):
    return UploadFile(BytesIO(data), filename=name, headers=Headers({"content-type": content_type}))


@pytest.mark.parametrize("images", [False, True])
async def test_failed_upload_cleans_files_already_saved(tmp_path, monkeypatch, images):
    spool = tmp_path / "spool"
    image_dir = tmp_path / "images"
    image_dir.mkdir()
    monkeypatch.setattr(uploads, "GENERIC_UPLOAD_ROOT", spool)
    monkeypatch.setattr(uploads.tempfile, "mkdtemp", lambda **kwargs: str(image_dir))
    parts = (
        [_upload("one.png", b"\x89PNG\r\n\x1a\n", "image/png"),
         _upload("bad.png", b"not png", "image/png")]
        if images else
        [_upload("one.txt", b"small", "text/plain"),
         _upload("large.txt", b"x" * 20, "text/plain")]
    )
    config = SimpleNamespace(
        max_images=2,
        max_image_bytes=10,
        max_image_total_bytes=40,
        max_file_bytes=10,
        max_file_total_bytes=40,
    )
    form = FormData([("images", part) for part in parts])
    try:
        with pytest.raises(uploads.UploadError):
            await uploads.save_uploaded_files(form, config, action_id="upload-cleanup")
        assert not list(tmp_path.rglob("*.upload"))
        assert not list(tmp_path.rglob("*.png"))
        if images:
            assert not image_dir.exists()
        else:
            assert list(spool.iterdir()) == []
    finally:
        await form.close()


@pytest.mark.parametrize("send", ["deliver_now", "start", "start_new"])
@pytest.mark.parametrize(
    ("result", "kept"),
    [
        (InjectResult(True, session_id="cleanup"), True),
        (InjectResult(False, "refused"), False),
        # The write may have reached the agent, so it may hold the path.
        (InjectResult(False, "connection lost", write_uncertain=True), True),
    ],
)
async def test_real_injector_drops_a_refused_file_and_keeps_a_handed_over_one(
    tmp_path, send, result, kept
):
    directory = tmp_path / "private-upload"
    directory.mkdir()
    path = directory / "one.upload"
    path.write_text("attachment")

    async def cursor(*args):
        return 0, 0

    async def send_to_provider(*args, **kwargs):
        return result

    async def wait_for_session(*args, **kwargs):
        return InjectResult(True)

    provider = SimpleNamespace(
        transcript_cursor=cursor,
        steer=send_to_provider,
        inject=send_to_provider,
        start_session=send_to_provider,
        can_start_session=lambda account: True,
        wait_for_session=wait_for_session,
    )
    service = inject.InjectionService(InjectConfig(enabled=True, timeout_s=1))
    account = Account("codex:test", "codex", "test", tmp_path)
    session = Session(
        "codex:test:cleanup", account.key, "cleanup", SessionStatus.IDLE,
        capabilities=frozenset({Capability.INJECT}),
    )
    try:
        if send == "start_new":
            await service.start_new(account, provider, tmp_path, "read", files=[path])
            tasks = service._new_tasks
        else:
            await getattr(service, send)(account, session, provider, "read", files=[path])
            tasks = service._tasks
        await asyncio.wait_for(asyncio.gather(*tasks.values()), timeout=1)
        # The running turn's end must not remove it: the next turn may read it (#5308).
        assert not service._cleanup_tasks
        assert directory.exists() is kept
    finally:
        await service.stop()
