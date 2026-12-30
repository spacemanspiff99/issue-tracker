"""File uploads and issue attachments (ADR 0204 §3, §4 "Uploads", §7; issue 0196; IT-5, IT-6).

Flow, as in Linear: ``create_pending`` (GraphQL ``fileUpload``) records a pending upload for the
caller's team and returns a signed ``uploadUrl``; the client PUTs the bytes there once; the
``assetUrl`` then serves them to a web session or an API key of the same team.

* The signature is HMAC-SHA256 over ``uuid|exp|content_type|size`` with a key derived from
  APP_SECRET_KEY under the purpose label ``upload-url-v1``. The secret itself never signs.
* Nothing is signed or accepted while APP_SECRET_KEY is a committed placeholder.
* Files are stored as ``UPLOAD_DIR/<uuid>``. Client filenames are sanitised for URLs and
  headers only and never become a filesystem path.
* A PUT is accepted once: the pending -> stored transition is a compare-and-set in the database,
  so a replayed or concurrent PUT of the same URL is refused.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import time
from collections.abc import AsyncIterable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from issue_tracker.config import get_settings, secret_is_default
from issue_tracker.domain.models import Attachment, Issue, Team, Upload, new_uuid
from issue_tracker.repositories.store import record_event
from issue_tracker.services.tracker import DomainError
from issue_tracker.services.validation import MAX_INT32, canonical_uuid, cap_actor

MAX_UPLOAD_BYTES = 25 * 1024 * 1024
# SVG is excluded on purpose: it can carry script (ADR 0204 §4).
INLINE_CONTENT_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
ALLOWED_CONTENT_TYPES = INLINE_CONTENT_TYPES | {"application/pdf"}
URL_TTL_SECONDS = 15 * 60
SIGNING_PURPOSE = b"upload-url-v1"
MAX_FILENAME = 160  # Upload.filename is VARCHAR(160)
MAX_TITLE = 250  # Attachment.title is VARCHAR(250)
MAX_URL = 2048
_ASSET_PATH = re.compile(r"/assets/([^/]+)/([^/]+)")
_UNSAFE_FILENAME_CHARS = re.compile(r"[^A-Za-z0-9._-]+")


class UploadRejected(Exception):
    """A PUT to an upload URL was refused. ``status_code`` is the HTTP status to return."""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


# Same response for every "this URL is not valid" reason, so the PUT is not an oracle for
# which uploads exist or which part of the signature was wrong.
_INVALID_URL = (403, "Upload URL is invalid or expired")


def signing_key(app_secret_key: str) -> bytes:
    """The upload signing key: derived from APP_SECRET_KEY, never the secret itself (ADR 0204 §7)."""
    return hmac.new(app_secret_key.encode("utf-8"), SIGNING_PURPOSE, hashlib.sha256).digest()


def sign(app_secret_key: str, upload_uuid: str, exp: int, content_type: str, size: int) -> str:
    message = f"{upload_uuid}|{exp}|{content_type}|{size}".encode()
    return hmac.new(signing_key(app_secret_key), message, hashlib.sha256).hexdigest()


def safe_filename(name: str | None) -> str:
    """A filename that is safe in a URL path segment and a Content-Disposition header.

    Keeps only the last path component, drops control characters (including NUL), replaces
    anything outside ``[A-Za-z0-9._-]`` with ``_``, strips leading dots, and caps the length while
    keeping the extension. It is never used as a filesystem path.
    """
    base = re.split(r"[\\/]", name if isinstance(name, str) else "")[-1]
    base = "".join(ch for ch in base if ch.isprintable())
    base = _UNSAFE_FILENAME_CHARS.sub("_", base).lstrip(".")
    if len(base) > MAX_FILENAME:
        stem, dot, ext = base.rpartition(".")
        if dot and 0 < len(ext) <= 16:
            base = stem[: MAX_FILENAME - len(ext) - 1] + "." + ext
        else:
            base = base[:MAX_FILENAME]
    return base if base.strip("._") else "file"


def _base(base_url: str | None) -> str:
    return (base_url if base_url is not None else get_settings().app_base_url).rstrip("/")


def asset_url(upload: Upload, base_url: str | None = None) -> str:
    """{APP_BASE_URL}/assets/{uuid}/{filename}, built at render time and never stored."""
    return f"{_base(base_url)}/assets/{upload.uuid}/{quote(upload.filename)}"


@dataclass(frozen=True)
class PendingUpload:
    upload: Upload
    upload_url: str
    asset_url: str
    expires_at: int
    headers: list[dict[str, str]] = field(default_factory=list)


class UploadService:
    def __init__(
        self,
        session: Session,
        app_secret_key: str | None,
        upload_dir: str | Path,
        base_url: str | None = None,
    ):
        self.session = session
        self.app_secret_key = app_secret_key
        self.upload_dir = Path(upload_dir)
        self.base_url = base_url

    # fileUpload -------------------------------------------------------------------------------

    def create_pending(
        self, team_id: int, filename: str, content_type: str, size: int, now: float | None = None
    ) -> PendingUpload:
        if secret_is_default(self.app_secret_key):
            raise DomainError("Set a random APP_SECRET_KEY before creating upload URLs")
        if self.session.get(Team, team_id) is None:
            raise DomainError("Team was not found")
        content_type = content_type.strip().lower() if isinstance(content_type, str) else ""
        if content_type not in ALLOWED_CONTENT_TYPES:
            raise DomainError(
                f"Content type is not allowed; use one of {', '.join(sorted(ALLOWED_CONTENT_TYPES))}"
            )
        if isinstance(size, bool) or not isinstance(size, int) or size < 1:
            raise DomainError("Upload size must be a positive number of bytes")
        if size > MAX_UPLOAD_BYTES:
            raise DomainError("Uploads are limited to 25 MB")
        upload_uuid = new_uuid()
        upload = Upload(
            uuid=upload_uuid,
            team_id=team_id,
            filename=safe_filename(filename),
            content_type=content_type,
            size=size,
            status="pending",
            storage_path=upload_uuid,
        )
        try:
            self.session.add(upload)
            self.session.commit()
        except SQLAlchemyError:
            self.session.rollback()
            raise
        exp = int(time.time() if now is None else now) + URL_TTL_SECONDS
        return PendingUpload(
            upload=upload,
            upload_url=self.upload_url(upload, exp),
            asset_url=asset_url(upload, self.base_url),
            expires_at=exp,
            headers=[{"key": "Content-Type", "value": upload.content_type}],
        )

    def upload_url(self, upload: Upload, exp: int) -> str:
        sig = sign(self.app_secret_key or "", upload.uuid, exp, upload.content_type, upload.size)
        return f"{_base(self.base_url)}/uploads/{upload.uuid}?exp={exp}&sig={sig}"

    # PUT /uploads/{uuid} -----------------------------------------------------------------------

    def verify_put(
        self,
        upload_uuid: str,
        exp: str | None,
        sig: str | None,
        content_type: str | None,
        content_length: str | None = None,
        now: float | None = None,
    ) -> Upload:
        """Check a PUT before any byte is written. Raises UploadRejected."""
        if secret_is_default(self.app_secret_key):
            raise UploadRejected(*_INVALID_URL)
        key = canonical_uuid(upload_uuid)
        if key is None or not exp or not sig or not (exp.isascii() and exp.isdigit()) or len(exp) > 12:
            raise UploadRejected(*_INVALID_URL)
        upload = self.session.scalar(select(Upload).where(Upload.uuid == key))
        if upload is None:
            raise UploadRejected(*_INVALID_URL)
        expected = sign(self.app_secret_key or "", upload.uuid, int(exp), upload.content_type, upload.size)
        if not hmac.compare_digest(expected, sig if sig.isascii() else ""):
            raise UploadRejected(*_INVALID_URL)
        if int(exp) < int(time.time() if now is None else now):
            raise UploadRejected(*_INVALID_URL)
        if upload.status != "pending":
            raise UploadRejected(409, "Upload URL has already been used")
        if (content_type or "").strip().lower() != upload.content_type:
            raise UploadRejected(400, "Content-Type must match the signed upload")
        if content_length is not None:
            if not (content_length.isascii() and content_length.strip().isdigit()):
                raise UploadRejected(400, "Content-Length is not valid")
            if int(content_length) != upload.size:
                raise UploadRejected(400, "Content-Length must match the signed size")
        return upload

    def temp_path(self, upload: Upload) -> Path:
        return self._root() / f".{upload.uuid}.{secrets.token_hex(8)}.partial"

    def finalize(self, upload: Upload, temp: Path) -> Upload:
        """Mark the upload stored (once) and move the received file into place."""
        final = self.path_for(upload)
        try:
            claimed = self.session.execute(
                update(Upload)
                .where(Upload.id == upload.id, Upload.status == "pending")
                .values(status="stored")
                .execution_options(synchronize_session=False)
            ).rowcount
            if claimed != 1:  # another PUT stored it first
                self.session.rollback()
                raise UploadRejected(409, "Upload URL has already been used")
            os.replace(temp, final)
            try:
                self.session.commit()
            except SQLAlchemyError:
                final.unlink(missing_ok=True)
                raise
        except BaseException:
            self.session.rollback()
            temp.unlink(missing_ok=True)
            raise
        self.session.refresh(upload)
        return upload

    # GET /assets/{uuid}/{filename} -------------------------------------------------------------

    def get(self, upload_uuid: str, team_id: int | None = None) -> Upload:
        """An upload by uuid; with team_id, only that team's (other teams' uploads are not found)."""
        key = canonical_uuid(upload_uuid)
        upload = None if key is None else self.session.scalar(select(Upload).where(Upload.uuid == key))
        if upload is None or (team_id is not None and upload.team_id != team_id):
            raise DomainError("Upload was not found")
        return upload

    def stored_asset(self, upload_uuid: str, filename: str) -> tuple[Upload, Path]:
        """The stored upload and its file for an asset URL. The filename must match exactly."""
        upload = self.get(upload_uuid)
        path = self.path_for(upload)
        if upload.status != "stored" or filename != upload.filename or not path.is_file():
            raise DomainError("Upload was not found")
        return upload, path

    def path_for(self, upload: Upload) -> Path:
        root = self._root()
        path = (root / upload.storage_path).resolve()
        if path.parent != root:  # storage_path is a uuid; refuse anything else outright
            raise DomainError("Upload storage path is not valid")
        return path

    def _root(self) -> Path:
        root = self.upload_dir.resolve()
        root.mkdir(parents=True, exist_ok=True)
        return root


async def write_limited(chunks: AsyncIterable[bytes], path: Path, size: int) -> None:
    """Stream chunks to a new file, refusing more or fewer bytes than the signed size."""
    written = 0
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        with os.fdopen(fd, "wb") as handle:
            async for chunk in chunks:
                written += len(chunk)
                if written > size:
                    raise UploadRejected(413, "Upload is larger than the signed size")
                handle.write(chunk)
        if written != size:
            raise UploadRejected(400, "Upload does not match the signed size")
    except BaseException:
        path.unlink(missing_ok=True)
        raise


# attachmentCreate ------------------------------------------------------------------------------


def attachment_url(attachment: Attachment, base_url: str | None = None) -> str:
    """The URL to render: our asset URL for an upload, otherwise the external URL as given."""
    if attachment.upload is not None:
        return asset_url(attachment.upload, base_url)
    return attachment.url or ""


class AttachmentService:
    def __init__(self, session: Session, base_url: str | None = None):
        self.session = session
        self.base_url = base_url

    def create(
        self, issue_id: int, title: str, url: str, actor: str | None = None, team_id: int | None = None
    ) -> Attachment:
        """Attach a URL to a Linear issue.

        One of this tracker's asset URLs must name a stored upload of the issue's team; it is
        stored by upload uuid. Any other http(s) URL is stored as given. ``team_id`` is the
        caller's team scope (an API key's team); issues of other teams are not found.
        """
        issue = self.session.get(Issue, issue_id) if 0 < issue_id <= MAX_INT32 else None
        if issue is None or (team_id is not None and issue.team_id != team_id):
            raise DomainError("Issue was not found")
        if issue.team_id is None:
            raise DomainError("Issue is not in a Linear team; attachments are Linear-only")
        title = _text(title, "Attachment title", MAX_TITLE)
        url = _text(url, "Attachment URL", MAX_URL)
        try:
            parts = urlsplit(url)
        except ValueError as exc:  # for example an unterminated IPv6 host
            raise DomainError("Attachment URL is not valid") from exc
        if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
            raise DomainError("Attachment URL must be an absolute http or https URL")
        upload = self._own_upload(parts, issue, scoped=team_id is not None)
        attachment = Attachment(
            issue_id=issue.id,
            title=title,
            upload_uuid=upload.uuid if upload is not None else None,
            url=None if upload is not None else url,
        )
        try:
            self.session.add(attachment)
            self.session.flush()
            record_event(
                self.session, issue.id, "attachment", f"Attachment {attachment.uuid} added", cap_actor(actor)
            )
            self.session.commit()
        except SQLAlchemyError:
            self.session.rollback()
            raise
        return attachment

    def list(self, issue_id: int, *, team_id: int | None = None) -> list[Attachment]:
        stmt = select(Attachment).where(Attachment.issue_id == issue_id)
        if team_id is not None:
            stmt = stmt.join(Issue, Attachment.issue_id == Issue.id).where(Issue.team_id == team_id)
        return list(self.session.scalars(stmt.order_by(Attachment.created_at, Attachment.id)))

    def for_issues(self, issue_ids: list[int], *, team_id: int) -> dict[int, list[Attachment]]:
        """Each issue's attachments (batch load for GraphQL), within the team only."""
        result: dict[int, list[Attachment]] = {issue_id: [] for issue_id in issue_ids}
        if not issue_ids:
            return result
        rows = self.session.scalars(
            select(Attachment)
            .join(Issue, Attachment.issue_id == Issue.id)
            .where(Attachment.issue_id.in_(issue_ids), Issue.team_id == team_id)
            .order_by(Attachment.created_at, Attachment.id)
        )
        for row in rows:
            result[row.issue_id].append(row)
        return result

    def _own_upload(self, parts, issue: Issue, scoped: bool = False) -> Upload | None:
        base = urlsplit(_base(self.base_url))
        same_origin = (parts.scheme.lower(), parts.netloc.lower()) == (base.scheme.lower(), base.netloc.lower())
        match = _ASSET_PATH.fullmatch(parts.path)
        if match is None:
            if same_origin and parts.path.startswith("/assets/"):
                raise DomainError("Asset URL is not valid")
            return None
        key = canonical_uuid(match.group(1))
        upload = None if key is None else self.session.scalar(select(Upload).where(Upload.uuid == key))
        if upload is None:
            if same_origin:
                raise DomainError("Upload was not found")
            return None  # an external URL that only looks like ours
        if upload.team_id != issue.team_id:
            # An API caller must not learn that another team's upload exists (ADR 0204 §4).
            raise DomainError("Upload was not found" if scoped else "Upload belongs to another team")
        if upload.status != "stored":
            raise DomainError("Upload has not been stored yet")
        if unquote(match.group(2)) != upload.filename:
            raise DomainError("Asset URL does not match the upload")
        return upload


def _text(value: str, label: str, limit: int) -> str:
    cleaned = value.strip() if isinstance(value, str) else ""
    if not cleaned:
        raise DomainError(f"{label} is required")
    if "\x00" in cleaned:  # PostgreSQL would raise a driver DataError
        raise DomainError(f"{label} must not contain NUL bytes")
    if len(cleaned) > limit:
        raise DomainError(f"{label} must be {limit} characters or fewer")
    return cleaned
