"""Uploads and attachments service layer (ADR 0204 §3-4, issue 0196; IT-5)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import time
from urllib.parse import parse_qs, urlsplit

import pytest

from issue_tracker.config import DEFAULT_SECRET_KEY
from issue_tracker.domain.models import Attachment, IssueEvent, Upload
from issue_tracker.services.linear_issues import LinearIssueService
from issue_tracker.services.teams import WEA_STATES, TeamService
from issue_tracker.services.tracker import DomainError, IssueService, ProjectService
from issue_tracker.services.uploads import (
    MAX_UPLOAD_BYTES,
    AttachmentService,
    UploadRejected,
    UploadService,
    asset_url,
    attachment_url,
    safe_filename,
    sign,
    write_limited,
)

SECRET = "a-random-test-secret-0123456789abcdef"
BASE = "http://tracker.test"
PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 24


@pytest.fixture
def teams(session):
    service = TeamService(session)
    wea = service.create_team("WEA", "Weather", WEA_STATES, "Pending", next_number=9001)
    other = service.create_team("OTH", "Other", WEA_STATES, "Pending")
    return wea, other


@pytest.fixture
def uploads(session, tmp_path):
    return UploadService(session, SECRET, tmp_path / "uploads", BASE)


def _query(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


async def _chunks(*parts: bytes):
    for part in parts:
        yield part


def _store(uploads: UploadService, pending, body: bytes = PNG):
    q = _query(pending.upload_url)
    upload = uploads.verify_put(pending.upload.uuid, q["exp"], q["sig"], pending.upload.content_type)
    temp = uploads.temp_path(upload)
    asyncio.run(write_limited(_chunks(body), temp, upload.size))
    return uploads.finalize(upload, temp)


# fileUpload ----------------------------------------------------------------------------------


def test_create_pending_signs_with_a_derived_key_and_builds_urls(session, teams, uploads):
    now = 1_800_000_000
    pending = uploads.create_pending(teams[0].id, "screen shot.png", "image/png", len(PNG), now=now)

    upload = session.get(Upload, pending.upload.id)
    assert (upload.status, upload.team_id, upload.filename) == ("pending", teams[0].id, "screen_shot.png")
    assert upload.size == 32
    assert upload.storage_path == upload.uuid
    assert pending.asset_url == f"{BASE}/assets/{upload.uuid}/screen_shot.png"
    assert pending.headers == [{"key": "Content-Type", "value": "image/png"}]
    parts = urlsplit(pending.upload_url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == f"{BASE}/uploads/{upload.uuid}"
    q = _query(pending.upload_url)
    assert int(q["exp"]) == now + 15 * 60 == pending.expires_at
    derived = hmac.new(SECRET.encode(), b"upload-url-v1", hashlib.sha256).digest()
    message = f"{upload.uuid}|{q['exp']}|image/png|32".encode()
    assert q["sig"] == hmac.new(derived, message, hashlib.sha256).hexdigest()
    # The secret itself never signs.
    assert q["sig"] != hmac.new(SECRET.encode(), message, hashlib.sha256).hexdigest()


@pytest.mark.parametrize("secret", [DEFAULT_SECRET_KEY, "local-dev-change-me", "", None])
def test_upload_urls_refused_with_a_placeholder_secret(session, teams, tmp_path, secret):
    with pytest.raises(DomainError, match="APP_SECRET_KEY"):
        UploadService(session, secret, tmp_path, BASE).create_pending(teams[0].id, "a.png", "image/png", 10)


@pytest.mark.parametrize(
    "content_type",
    ["image/svg+xml", "text/html", "application/octet-stream", "", None, "image/png\x00", "image/png; x"],
)
def test_content_type_allowlist(teams, uploads, content_type):
    with pytest.raises(DomainError, match="Content type"):
        uploads.create_pending(teams[0].id, "a.png", content_type, 10)


@pytest.mark.parametrize("content_type", ["image/png", "IMAGE/JPEG", " image/gif ", "image/webp", "application/pdf"])
def test_allowed_content_types_are_normalised(teams, uploads, content_type):
    pending = uploads.create_pending(teams[0].id, "a", content_type, 10)
    assert pending.upload.content_type == content_type.strip().lower()


@pytest.mark.parametrize("size", [0, -1, MAX_UPLOAD_BYTES + 1, True, "10", 1.5, None])
def test_size_limit(teams, uploads, size):
    with pytest.raises(DomainError):
        uploads.create_pending(teams[0].id, "a.png", "image/png", size)


def test_size_limit_is_inclusive_and_team_must_exist(teams, uploads):
    assert uploads.create_pending(teams[0].id, "a.png", "image/png", MAX_UPLOAD_BYTES).upload.size == MAX_UPLOAD_BYTES
    with pytest.raises(DomainError, match="Team"):
        uploads.create_pending(999_999, "a.png", "image/png", 10)


@pytest.mark.parametrize(
    "name,expected",
    [
        ("../../etc/passwd", "passwd"),
        ("..\\..\\windows\\x.png", "x.png"),
        ("/abs/path/y.pdf", "y.pdf"),
        ("a\x00b.png", "ab.png"),
        (".htaccess", "htaccess"),
        ("..", "file"),
        ("", "file"),
        (None, "file"),
        ("résumé (1).pdf", "r_sum_1_.pdf"),
        ("x\r\nSet-Cookie: a=b.png", "xSet-Cookie_a_b.png"),
    ],
)
def test_safe_filename_strips_paths_and_unsafe_characters(name, expected):
    assert safe_filename(name) == expected


def test_safe_filename_caps_length_and_keeps_extension():
    name = safe_filename("a" * 500 + ".png")
    assert len(name) == 160 and name.endswith(".png")


def test_traversal_filename_never_reaches_the_filesystem(session, teams, uploads, tmp_path):
    pending = uploads.create_pending(teams[0].id, "../../../escape.png", "image/png", len(PNG))
    stored = _store(uploads, pending)
    files = [p.relative_to(tmp_path / "uploads") for p in (tmp_path / "uploads").rglob("*")]
    assert [str(p) for p in files] == [stored.uuid]
    assert not (tmp_path / "escape.png").exists()


# PUT verification ----------------------------------------------------------------------------


def _pending(uploads, teams, **kw):
    pending = uploads.create_pending(teams[0].id, "shot.png", "image/png", len(PNG), **kw)
    return pending, _query(pending.upload_url)


def test_verify_put_accepts_the_signed_request(teams, uploads):
    pending, q = _pending(uploads, teams)
    upload = uploads.verify_put(pending.upload.uuid, q["exp"], q["sig"], "image/png", str(len(PNG)))
    assert upload.id == pending.upload.id


@pytest.mark.parametrize(
    "mutate",
    [
        lambda u, q: (u, q["exp"], q["sig"][:-1] + ("0" if q["sig"][-1] != "0" else "1")),  # tampered sig
        lambda u, q: (u, str(int(q["exp"]) + 3600), q["sig"]),  # extended expiry
        lambda u, q: (u, q["exp"], None),
        lambda u, q: (u, None, q["sig"]),
        lambda u, q: (u, "-1", q["sig"]),
        lambda u, q: (u, "1e9", q["sig"]),
        lambda u, q: (u, "١٢", q["sig"]),  # non-ASCII digits
        lambda u, q: (u, q["exp"], "é" * 64),
        lambda u, q: ("not-a-uuid", q["exp"], q["sig"]),
        lambda u, q: (u + "\x00", q["exp"], q["sig"]),
        lambda u, q: ("00000000-0000-4000-8000-000000000000", q["exp"], q["sig"]),
    ],
)
def test_verify_put_refuses_tampered_or_garbage_urls(teams, uploads, mutate):
    pending, q = _pending(uploads, teams)
    uuid, exp, sig = mutate(pending.upload.uuid, q)
    with pytest.raises(UploadRejected) as exc:
        uploads.verify_put(uuid, exp, sig, "image/png")
    assert exc.value.status_code == 403


def test_signature_does_not_transfer_to_another_upload(teams, uploads):
    first, q = _pending(uploads, teams)
    second, _ = _pending(uploads, teams)
    with pytest.raises(UploadRejected) as exc:
        uploads.verify_put(second.upload.uuid, q["exp"], q["sig"], "image/png")
    assert exc.value.status_code == 403


def test_verify_put_refuses_expired_urls(teams, uploads):
    pending, q = _pending(uploads, teams, now=time.time() - 16 * 60)
    with pytest.raises(UploadRejected) as exc:
        uploads.verify_put(pending.upload.uuid, q["exp"], q["sig"], "image/png")
    assert exc.value.status_code == 403
    # Still valid one second before expiry.
    assert uploads.verify_put(pending.upload.uuid, q["exp"], q["sig"], "image/png", now=int(q["exp"]) - 1)


def test_url_signed_under_another_secret_is_refused(session, teams, uploads, tmp_path):
    pending, q = _pending(uploads, teams)
    other = UploadService(session, "another-random-secret-0123456789", tmp_path / "uploads", BASE)
    with pytest.raises(UploadRejected) as exc:
        other.verify_put(pending.upload.uuid, q["exp"], q["sig"], "image/png")
    assert exc.value.status_code == 403
    placeholder = UploadService(session, DEFAULT_SECRET_KEY, tmp_path / "uploads", BASE)
    forged = sign(DEFAULT_SECRET_KEY, pending.upload.uuid, int(q["exp"]), "image/png", len(PNG))
    with pytest.raises(UploadRejected):
        placeholder.verify_put(pending.upload.uuid, q["exp"], forged, "image/png")


@pytest.mark.parametrize("content_type", [None, "", "image/jpeg", "text/html", "application/pdf"])
def test_verify_put_requires_the_signed_content_type(teams, uploads, content_type):
    pending, q = _pending(uploads, teams)
    with pytest.raises(UploadRejected) as exc:
        uploads.verify_put(pending.upload.uuid, q["exp"], q["sig"], content_type)
    assert exc.value.status_code == 400


@pytest.mark.parametrize("length", ["0", "33", "31", "abc", "-32", "٣٢"])
def test_verify_put_checks_content_length_against_the_signed_size(teams, uploads, length):
    pending, q = _pending(uploads, teams)
    with pytest.raises(UploadRejected) as exc:
        uploads.verify_put(pending.upload.uuid, q["exp"], q["sig"], "image/png", length)
    assert exc.value.status_code == 400


# Storing -------------------------------------------------------------------------------------


def test_store_writes_once_and_replay_is_refused(session, teams, uploads):
    pending, q = _pending(uploads, teams)
    stored = _store(uploads, pending)
    assert stored.status == "stored"
    path = uploads.path_for(stored)
    assert path.read_bytes() == PNG and path.name == stored.uuid

    with pytest.raises(UploadRejected) as exc:  # the same URL again
        uploads.verify_put(pending.upload.uuid, q["exp"], q["sig"], "image/png")
    assert exc.value.status_code == 409


def test_finalize_is_a_compare_and_set(session, teams, uploads):
    """Two PUTs that both passed verification: only the first stores, the second file is discarded."""
    pending, q = _pending(uploads, teams)
    first = uploads.verify_put(pending.upload.uuid, q["exp"], q["sig"], "image/png")
    temp_a, temp_b = uploads.temp_path(first), uploads.temp_path(first)
    asyncio.run(write_limited(_chunks(PNG), temp_a, first.size))
    asyncio.run(write_limited(_chunks(b"y" * len(PNG)), temp_b, first.size))
    uploads.finalize(first, temp_a)
    with pytest.raises(UploadRejected) as exc:
        uploads.finalize(first, temp_b)
    assert exc.value.status_code == 409
    assert uploads.path_for(first).read_bytes() == PNG
    assert not temp_b.exists()


@pytest.mark.parametrize("parts,status", [((PNG, b"z"), 413), ((PNG[:-1],), 400), ((b"",), 400)])
def test_write_limited_enforces_the_signed_size(tmp_path, parts, status):
    target = tmp_path / ".x.partial"
    with pytest.raises(UploadRejected) as exc:
        asyncio.run(write_limited(_chunks(*parts), target, len(PNG)))
    assert exc.value.status_code == status
    assert not target.exists()


def test_stored_asset_requires_stored_status_and_exact_filename(teams, uploads):
    pending, _ = _pending(uploads, teams)
    with pytest.raises(DomainError):
        uploads.stored_asset(pending.upload.uuid, "shot.png")  # still pending
    _store(uploads, pending)
    upload, path = uploads.stored_asset(pending.upload.uuid, "shot.png")
    assert path.read_bytes() == PNG
    for bad in ("other.png", "../shot.png", "shot.png\x00", ""):
        with pytest.raises(DomainError):
            uploads.stored_asset(pending.upload.uuid, bad)
    for bad in ("garbage", "\x00", upload.uuid + "x"):
        with pytest.raises(DomainError):
            uploads.stored_asset(bad, "shot.png")


def test_get_is_team_scoped(teams, uploads):
    pending, _ = _pending(uploads, teams)
    assert uploads.get(pending.upload.uuid, team_id=teams[0].id).id == pending.upload.id
    with pytest.raises(DomainError, match="not found"):
        uploads.get(pending.upload.uuid, team_id=teams[1].id)


def test_path_for_refuses_a_storage_path_outside_the_root(session, teams, uploads):
    pending, _ = _pending(uploads, teams)
    pending.upload.storage_path = "../escape"
    with pytest.raises(DomainError):
        uploads.path_for(pending.upload)
    session.rollback()


# attachmentCreate ----------------------------------------------------------------------------


@pytest.fixture
def issues(session, teams):
    service = TeamService(session)
    wea_project = service.create_project(teams[0].id, "weather-app")
    oth_project = service.create_project(teams[1].id, "other-app")
    linear = LinearIssueService(session)
    return linear.create(wea_project.id, "WEA issue"), linear.create(oth_project.id, "OTH issue")


def test_attach_own_asset_stores_the_upload_uuid(session, teams, uploads, issues):
    pending, _ = _pending(uploads, teams)
    _store(uploads, pending)
    attachment = AttachmentService(session, BASE).create(
        issues[0].id, " Screenshot ", pending.asset_url, actor="api-key:relay67"
    )

    row = session.get(Attachment, attachment.id)
    assert (row.upload_uuid, row.url, row.title) == (pending.upload.uuid, None, "Screenshot")
    # Rendered from the base URL at read time, never stored.
    assert attachment_url(row, BASE) == pending.asset_url
    assert attachment_url(row, "https://it.example") == f"https://it.example/assets/{pending.upload.uuid}/shot.png"
    event = session.query(IssueEvent).filter_by(issue_id=issues[0].id, event_type="attachment").one()
    assert event.actor == "api-key:relay67" and attachment.uuid in event.message
    assert [a.id for a in AttachmentService(session, BASE).list(issues[0].id)] == [attachment.id]


def test_attach_refuses_another_teams_upload(session, teams, uploads, issues):
    pending, _ = _pending(uploads, teams)  # WEA upload
    _store(uploads, pending)
    with pytest.raises(DomainError, match="another team"):
        AttachmentService(session, BASE).create(issues[1].id, "Leak", pending.asset_url)
    # Also when the URL names this tracker by another host spelling.
    other_host = pending.asset_url.replace(BASE, "http://10.0.0.1:8000")
    with pytest.raises(DomainError, match="another team"):
        AttachmentService(session, BASE).create(issues[1].id, "Leak", other_host)
    assert session.query(Attachment).count() == 0


def test_attach_refuses_pending_unknown_or_mismatched_assets(session, teams, uploads, issues):
    service = AttachmentService(session, BASE)
    pending, _ = _pending(uploads, teams)
    with pytest.raises(DomainError, match="not been stored"):
        service.create(issues[0].id, "t", pending.asset_url)
    _store(uploads, pending)
    with pytest.raises(DomainError, match="does not match"):
        service.create(issues[0].id, "t", pending.asset_url.replace("shot.png", "other.png"))
    with pytest.raises(DomainError, match="not found"):
        service.create(issues[0].id, "t", f"{BASE}/assets/00000000-0000-4000-8000-000000000000/x.png")
    for bad in (f"{BASE}/assets/garbage/x.png", f"{BASE}/assets/{pending.upload.uuid}", f"{BASE}/assets/a/b/c"):
        with pytest.raises(DomainError):
            service.create(issues[0].id, "t", bad)


def test_attach_external_url_is_stored_as_given(session, issues):
    url = "https://github.com/spacemanspiff99/issue-tracker/pull/60?x=1#y"
    attachment = AttachmentService(session, BASE).create(issues[0].id, "PR", url)
    assert (attachment.url, attachment.upload_uuid) == (url, None)
    assert attachment_url(attachment, BASE) == url
    # An external URL that only looks like an asset URL (unknown uuid, other host) is external.
    lookalike = "https://cdn.example/assets/00000000-0000-4000-8000-000000000000/a.png"
    assert AttachmentService(session, BASE).create(issues[0].id, "CDN", lookalike).url == lookalike


@pytest.mark.parametrize(
    "title,url",
    [
        ("", "https://a.example"),
        ("   ", "https://a.example"),
        ("t\x00", "https://a.example"),
        ("x" * 251, "https://a.example"),
        (None, "https://a.example"),
        ("t", ""),
        ("t", "javascript:alert(1)"),
        ("t", "data:text/html,<b>x</b>"),
        ("t", "/relative/path"),
        ("t", "https://a.example/\x00"),
        ("t", "https://a.example/" + "a" * 2048),
        ("t", "http://[::1"),
        ("t", 42),
    ],
)
def test_attach_validation_is_a_domain_error(session, issues, title, url):
    with pytest.raises(DomainError):
        AttachmentService(session, BASE).create(issues[0].id, title, url)
    session.rollback()
    assert session.query(Attachment).count() == 0


def test_attach_is_linear_only_and_team_scoped(session, teams, issues):
    service = AttachmentService(session, BASE)
    project = ProjectService(session).create_project("legacy")
    legacy = IssueService(session).create_issue(project.id, "Legacy", "- [ ] pass")
    with pytest.raises(DomainError, match="Linear"):
        service.create(legacy.id, "t", "https://a.example")
    with pytest.raises(DomainError, match="not found"):
        service.create(issues[0].id, "t", "https://a.example", team_id=teams[1].id)
    with pytest.raises(DomainError, match="not found"):
        service.create(999_999, "t", "https://a.example")
    assert service.create(issues[0].id, "t", "https://a.example", team_id=teams[0].id).issue_id == issues[0].id


def test_attach_caps_the_actor(session, issues):
    AttachmentService(session, BASE).create(issues[0].id, "t", "https://a.example", actor="x" * 500)
    event = session.query(IssueEvent).filter_by(event_type="attachment").one()
    assert event.actor == "x" * 120


def test_asset_url_quotes_the_filename():
    upload = Upload(uuid="u", filename="a b.png")
    assert asset_url(upload, BASE + "/") == f"{BASE}/assets/u/a%20b.png"


def test_signatures_never_reach_logs(session, teams, uploads, caplog):
    caplog.set_level(logging.DEBUG)
    pending, q = _pending(uploads, teams)
    _store(uploads, pending)
    with pytest.raises(UploadRejected):
        uploads.verify_put(pending.upload.uuid, q["exp"], q["sig"], "image/png")
    assert q["sig"] not in caplog.text and SECRET not in caplog.text
