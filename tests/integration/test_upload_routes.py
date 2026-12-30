"""PUT /uploads/{uuid} and GET /assets/{uuid}/{filename} (ADR 0204 §4, issue 0196; IT-5)."""

from __future__ import annotations

import io
import json
import logging
import time
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from issue_tracker.config import get_settings
from issue_tracker.db import get_session
from issue_tracker.domain.models import Upload
from issue_tracker.logging import JsonFormatter
from issue_tracker.services.api_keys import ApiKeyService
from issue_tracker.services.teams import WEA_STATES, TeamService
from issue_tracker.services.uploads import UploadService
from issue_tracker.web import app as web_app

SECRET = "a-random-test-secret-0123456789abcdef"
BASE = "http://testserver"
PNG = b"\x89PNG\r\n\x1a\n" + b"p" * 40
PDF = b"%PDF-1.7\n" + b"d" * 30


@pytest.fixture
def env(engine, tmp_path, monkeypatch):
    upload_dir = tmp_path / "uploads"
    monkeypatch.setenv("APP_SECRET_KEY", SECRET)
    monkeypatch.setenv("UPLOAD_DIR", str(upload_dir))
    monkeypatch.setenv("APP_BASE_URL", BASE)
    get_settings.cache_clear()
    maker = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    app = web_app.create_app()

    def override_session():
        with maker() as session:
            yield session

    app.dependency_overrides[get_session] = override_session
    client = TestClient(app)
    client.post("/setup", data={"username": "admin", "password": "secret"})  # logs the client in
    with maker() as session:
        teams = TeamService(session)
        wea = teams.create_team("WEA", "Weather", WEA_STATES, "Pending", next_number=9001).id
        oth = teams.create_team("OTH", "Other", WEA_STATES, "Pending").id
    yield client, maker, upload_dir, wea, oth
    get_settings.cache_clear()


def _pending(env, body=PNG, content_type="image/png", filename="shot.png", team=None, now=None):
    _, maker, upload_dir, wea, _ = env
    with maker() as session:
        return UploadService(session, SECRET, upload_dir, BASE).create_pending(
            team or wea, filename, content_type, len(body), now=now
        )


def _path(url: str) -> str:
    parts = urlsplit(url)
    return parts.path + (f"?{parts.query}" if parts.query else "")


def _put(client, pending, body=PNG, content_type="image/png", url=None):
    headers = {} if content_type is None else {"Content-Type": content_type}
    return client.put(_path(url or pending.upload_url), content=body, headers=headers)


def _status(env, uuid):
    with env[1]() as session:
        return session.query(Upload).filter_by(uuid=uuid).one().status


def test_upload_then_serve_image_inline_with_safe_headers(env):
    client, _, upload_dir, _, _ = env
    pending = _pending(env)

    put = _put(client, pending)
    assert put.status_code == 200, put.text
    assert (upload_dir / pending.upload.uuid).read_bytes() == PNG
    assert _status(env, pending.upload.uuid) == "stored"

    got = client.get(_path(pending.asset_url))
    assert got.status_code == 200 and got.content == PNG
    assert got.headers["content-type"] == "image/png"
    assert got.headers["x-content-type-options"] == "nosniff"
    assert got.headers["content-security-policy"] == "default-src 'none'"
    assert got.headers["content-disposition"].startswith("inline")


def test_pdf_is_served_as_attachment(env):
    client = env[0]
    pending = _pending(env, body=PDF, content_type="application/pdf", filename="report.pdf")
    assert _put(client, pending, body=PDF, content_type="application/pdf").status_code == 200
    got = client.get(_path(pending.asset_url))
    assert got.status_code == 200 and got.content == PDF
    assert got.headers["content-disposition"] == 'attachment; filename="report.pdf"'
    assert got.headers["x-content-type-options"] == "nosniff"


def test_replayed_put_is_refused_and_file_is_unchanged(env):
    client, _, upload_dir, _, _ = env
    pending = _pending(env)
    assert _put(client, pending).status_code == 200
    replay = _put(client, pending, body=b"q" * len(PNG))
    assert replay.status_code == 409
    assert (upload_dir / pending.upload.uuid).read_bytes() == PNG


def test_tampered_or_expired_urls_are_refused(env):
    client, _, upload_dir, _, _ = env
    pending = _pending(env)
    url = pending.upload_url
    sig = url.rsplit("sig=", 1)[1]
    tampered = url.replace(sig, ("0" if sig[0] != "0" else "1") + sig[1:])
    assert _put(client, pending, url=tampered).status_code == 403
    exp = url.split("exp=", 1)[1].split("&", 1)[0]
    assert _put(client, pending, url=url.replace(f"exp={exp}", f"exp={int(exp) + 3600}")).status_code == 403
    assert _put(client, pending, url=url.split("?", 1)[0]).status_code == 403
    expired = _pending(env, now=time.time() - 16 * 60)
    assert _put(client, expired).status_code == 403
    assert _status(env, pending.upload.uuid) == "pending"
    assert not upload_dir.exists() or not any(upload_dir.iterdir())


@pytest.mark.parametrize(
    "body,content_type,status",
    [
        (PNG + b"!", "image/png", 400),  # Content-Length differs from the signed size
        (PNG[:-1], "image/png", 400),
        (PNG, "image/jpeg", 400),
        (PNG, "text/html", 400),
        (PNG, None, 400),
    ],
)
def test_size_and_type_mismatch_are_refused(env, body, content_type, status):
    client, _, upload_dir, _, _ = env
    pending = _pending(env)
    response = _put(client, pending, body=body, content_type=content_type)
    assert response.status_code == status
    assert _status(env, pending.upload.uuid) == "pending"
    assert not (upload_dir / pending.upload.uuid).exists()
    assert not list(upload_dir.glob(".*.partial"))
    # The URL still works for a correct upload afterwards.
    assert _put(client, pending).status_code == 200


def test_streamed_body_larger_than_signed_size_is_refused(env):
    """Without Content-Length (chunked), the size is enforced while streaming."""
    client, _, upload_dir, _, _ = env
    pending = _pending(env)

    def chunks():
        yield PNG
        yield b"extra"

    response = client.put(_path(pending.upload_url), content=chunks(), headers={"Content-Type": "image/png"})
    assert response.status_code == 413
    assert _status(env, pending.upload.uuid) == "pending"
    assert not any(p.is_file() for p in upload_dir.iterdir())


@pytest.mark.parametrize(
    "path",
    [
        "/uploads/..%2F..%2Fetc%2Fpasswd?exp=1&sig=x",
        "/uploads/%00?exp=1&sig=x",
        "/uploads/not-a-uuid?exp=99999999999&sig=" + "0" * 64,
    ],
)
def test_garbage_upload_paths_are_refused(env, path):
    response = env[0].put(path, content=b"x", headers={"Content-Type": "image/png"})
    assert response.status_code in {403, 404}


def test_assets_need_a_session(env):
    client = env[0]
    pending = _pending(env)
    assert _put(client, pending).status_code == 200
    anonymous = TestClient(client.app)
    response = anonymous.get(_path(pending.asset_url))
    assert response.status_code == 401
    assert response.headers["x-content-type-options"] == "nosniff"
    assert PNG not in response.content


def test_asset_lookups_that_do_not_match_are_not_found(env):
    client = env[0]
    pending = _pending(env)
    assert client.get(_path(pending.asset_url)).status_code == 404  # still pending
    assert _put(client, pending).status_code == 200
    base = f"/assets/{pending.upload.uuid}"
    for path in (
        f"{base}/other.png",
        f"{base}/..%2F..%2Fshot.png",
        f"{base}/shot.png%00",
        "/assets/not-a-uuid/shot.png",
        "/assets/00000000-0000-4000-8000-000000000000/shot.png",
        f"/assets/..%2F{pending.upload.uuid}/shot.png",
    ):
        assert client.get(path).status_code == 404, path


def test_api_key_seam_is_team_scoped(env, monkeypatch):
    """With the 0187 key dependency wired into the seam, a key sees only its own team's assets."""
    client, _, _, wea, oth = env
    pending = _pending(env)
    assert _put(client, pending).status_code == 200
    anonymous = TestClient(client.app)

    monkeypatch.setattr(web_app, "asset_api_key_team_id", lambda request, session: oth)
    assert anonymous.get(_path(pending.asset_url)).status_code == 404
    monkeypatch.setattr(web_app, "asset_api_key_team_id", lambda request, session: wea)
    own = anonymous.get(_path(pending.asset_url))
    assert own.status_code == 200 and own.content == PNG


def test_assets_accept_a_same_team_api_key_and_fail_closed(env):
    """The seam is wired to the API-key check (issue 0197): same team only, never a 401 for sessions."""
    client, maker, _, wea, oth = env
    pending = _pending(env)
    assert _put(client, pending).status_code == 200
    with maker() as session:
        own = ApiKeyService(session, SECRET).create(wea, "own").plaintext
        other = ApiKeyService(session, SECRET).create(oth, "other").plaintext
        revoked = ApiKeyService(session, SECRET).create(wea, "revoked")
        ApiKeyService(session, SECRET).revoke(wea, revoked.key.uuid)
    anonymous = TestClient(client.app)
    path = _path(pending.asset_url)
    for header in (own, f"Bearer {own}"):
        got = anonymous.get(path, headers={"Authorization": header})
        assert got.status_code == 200 and got.content == PNG
    assert anonymous.get(path, headers={"Authorization": other}).status_code == 404  # another team: not found
    for header in ("Bearer it_anything", revoked.plaintext, "it_" + "x" * 5000):
        assert anonymous.get(path, headers={"Authorization": header}).status_code == 401
    # A logged-in session is served with or without a (wrong) key: the key check never raises.
    assert client.get(path).status_code == 200
    assert client.get(path, headers={"Authorization": "it_wrong"}).status_code == 200


def test_asset_key_check_fails_closed_on_errors(env, monkeypatch):
    client = env[0]
    pending = _pending(env)
    assert _put(client, pending).status_code == 200

    def broken(*_args, **_kwargs):
        raise RuntimeError("database is down")

    monkeypatch.setattr(ApiKeyService, "authenticate", broken)
    anonymous = TestClient(client.app)
    assert anonymous.get(_path(pending.asset_url), headers={"Authorization": "it_x"}).status_code == 401


def test_request_log_never_records_the_signature(env):
    client = env[0]
    pending = _pending(env)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter(app="issue-tracker", service="app", source="app-log", environment="test"))
    logger = logging.getLogger("issue_tracker.web")
    old = (logger.handlers[:], logger.level, logger.propagate)
    try:
        logger.handlers, logger.propagate = [handler], False
        logger.setLevel(logging.INFO)
        assert _put(client, pending).status_code == 200
        assert _put(client, pending).status_code == 409
        client.get(_path(pending.asset_url))
    finally:
        logger.handlers, logger.propagate = old[0], old[2]
        logger.setLevel(old[1])
    text = stream.getvalue()
    sig = pending.upload_url.rsplit("sig=", 1)[1]
    assert sig not in text and "exp=" not in text and SECRET not in text
    routes = {json.loads(line)["route"] for line in text.splitlines() if '"http_request"' in line}
    assert routes == {"/uploads/{upload_uuid}", "/assets/{upload_uuid}/{filename}"}
