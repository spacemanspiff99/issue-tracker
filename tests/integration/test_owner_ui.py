"""Owner web pages for Linear-mode projects (issue 0188)."""

from __future__ import annotations

import io
import logging
import re
from dataclasses import dataclass
from html import unescape

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from issue_tracker.config import get_settings
from issue_tracker.domain.models import ApiKey, Comment, Issue, IssueRelation, Label, Project, Team
from issue_tracker.logging import JsonFormatter
from issue_tracker.services.comments import CommentService
from issue_tracker.services.initiatives import InitiativeService
from issue_tracker.services.labels import LabelService
from issue_tracker.services.linear_issues import LinearIssueService
from issue_tracker.services.milestones import MilestoneService
from issue_tracker.services.relations import RelationService
from issue_tracker.services.teams import TeamService
from issue_tracker.services.tracker import IssueService, ProjectService
from issue_tracker.services.uploads import AttachmentService, UploadService
from tests.integration.conftest import BASE, SECRET, ApiEnv

KEY_RE = re.compile(r"it_[A-Za-z0-9_-]{40,}")


@dataclass
class Ui:
    env: ApiEnv
    client: TestClient
    project: int
    other_project: int

    def state(self, session, name: str, key: str = "WEA") -> int:
        team = TeamService(session).get_team_by_key(key)
        return TeamService(session).get_state(team.id, name).id

    def issue(self, title: str, **kwargs) -> int:
        with self.env.maker() as session:
            if "state" in kwargs:
                kwargs["state_id"] = self.state(session, kwargs.pop("state"))
            project = kwargs.pop("project", self.project)
            return LinearIssueService(session).create(project, title, actor="seed", **kwargs).id

    def get(self, path: str, status: int = 200) -> str:
        response = self.client.get(path)
        assert response.status_code == status, (path, response.status_code, response.text[:2000])
        return response.text

    def post(self, path: str, data: dict | None = None):
        return self.client.post(path, data=data or {}, follow_redirects=False)


@pytest.fixture
def ui(api_env: ApiEnv) -> Ui:
    client = api_env.client
    login = client.post("/setup", data={"username": "owner", "password": "pw"}, follow_redirects=False)
    assert login.status_code == 303
    with api_env.maker() as session:
        projects = {p.name: p.id for p in session.scalars(select(Project))}
    return Ui(api_env, client, projects["weather-app"], projects["other"])


def version_of(page: str) -> str:
    return re.search(r'name="version" value="([^"]*)"', page).group(1)


def edit_form(ui: Ui, issue_id: int, **changes) -> dict:
    """The edit form as the browser would post it back, with some fields changed."""
    with ui.env.maker() as session:
        issue = session.get(Issue, issue_id)
        data = {
            "version": version_of(ui.get(f"/issues/{issue_id}")),
            "title": issue.title,
            "description": (issue.description or "").replace("\n", "\r\n"),
            "state": issue.state.uuid,
            "priority": str({"none": 0, "urgent": 1, "high": 2, "normal": 3, "low": 4}[issue.priority]),
            "labels": [link.label.uuid for link in issue.label_links],
            "milestone": issue.milestone.uuid if issue.milestone else "",
            "parent": f"WEA-{issue.parent.number}" if issue.parent else "",
        }
    return data | changes


# -- AC8: login, unknown ids ----------------------------------------------------------------------

ROUTES = [
    ("get", "/linear"),
    ("post", "/linear/setup"),
    ("get", "/teams/WEA/api-keys"),
    ("post", "/teams/WEA/api-keys"),
    ("post", "/teams/WEA/api-keys/x/revoke"),
    ("get", "/teams/WEA/labels"),
    ("post", "/teams/WEA/labels"),
    ("post", "/teams/WEA/labels/x"),
    ("get", "/projects/1/issues"),
    ("get", "/projects/1/board"),
    ("get", "/issues/1"),
    ("post", "/linear/issues/1/edit"),
    ("post", "/linear/issues/1/state"),
    ("post", "/linear/issues/1/comments"),
    ("post", "/linear/issues/1/relations"),
    ("post", "/linear/issues/1/relations/x/delete"),
    ("get", "/initiatives/x"),
]


@pytest.mark.parametrize(("method", "path"), ROUTES)
def test_every_route_requires_login_and_changes_nothing_without_it(api_env: ApiEnv, method, path):
    with api_env.maker() as session:
        project = session.scalar(select(Project).where(Project.name == "weather-app"))
        issue = LinearIssueService(session).create(project.id, "private title")
        path = path.replace("/projects/1/", f"/projects/{project.id}/").replace("/issues/1", f"/issues/{issue.id}")
    before = _row_counts(api_env)

    response = api_env.client.request(method.upper(), path, follow_redirects=False)

    assert response.status_code == 303 and response.headers["location"] == "/login", (path, response.status_code)
    assert "private title" not in response.text
    assert _row_counts(api_env) == before


def _row_counts(env: ApiEnv) -> tuple:
    with env.maker() as session:
        models = (Team, Project, Label, ApiKey, Issue, Comment, IssueRelation)
        return tuple(session.scalar(select(func.count()).select_from(m)) for m in models)


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/issues/999999"),
        ("get", "/issues/99999999999999999999"),
        ("get", "/projects/999999/issues"),
        ("get", "/projects/999999/board"),
        ("get", "/projects/99999999999999999999/issues"),
        ("get", "/teams/NOPE/api-keys"),
        ("post", "/teams/NOPE/api-keys"),
        ("post", "/teams/WEA/api-keys/00000000-0000-0000-0000-000000000000/revoke"),
        ("get", "/teams/NOPE/labels"),
        ("post", "/teams/WEA/labels/00000000-0000-0000-0000-000000000000"),
        ("post", "/linear/issues/999999/edit"),
        ("post", "/linear/issues/999999/state"),
        ("post", "/linear/issues/999999/comments"),
        ("post", "/linear/issues/999999/relations"),
        ("get", "/initiatives/00000000-0000-0000-0000-000000000000"),
        ("get", "/initiatives/garbage%00"),
    ],
)
def test_unknown_ids_are_404(ui: Ui, method, path):
    data = {"name": "n", "color": "#000000", "title": "t", "body": "b", "type": "related", "other": "WEA-1",
            "state": "x", "version": "v", "priority": "0"}  # fmt: skip
    response = ui.client.request(method.upper(), path, data=data if method == "post" else None)
    assert response.status_code == 404, (path, response.status_code, response.text[:500])


def test_legacy_issues_and_projects_are_not_served_by_linear_routes(ui: Ui):
    with ui.env.maker() as session:
        legacy = ProjectService(session).create_project(name="Tracker")
        issue = IssueService(session).create_issue(legacy.id, "legacy one", "- [ ] ac")
    ui.get(f"/projects/{legacy.id}/issues", status=404)
    assert ui.post(f"/linear/issues/{issue.id}/comments", {"body": "b"}).status_code == 404
    assert ui.post(f"/linear/issues/{issue.id}/state", {"state": "x"}).status_code == 404

    # The legacy pages keep their own layout and navigation.
    for path in (f"/issues/{issue.id}", f"/projects/{legacy.id}", f"/projects/{legacy.id}/board",
                 f"/projects/{legacy.id}/backlog"):  # fmt: skip
        page = ui.get(path)
        assert "Sprint Board" in page and "/api-keys" not in page and 'class="linear-' not in page, path


# -- AC1: setup -----------------------------------------------------------------------------------


@pytest.fixture
def fresh(engine, monkeypatch):
    """A logged-in owner on an empty database."""
    from sqlalchemy.orm import sessionmaker

    from issue_tracker.db import get_session
    from issue_tracker.web.app import create_app

    monkeypatch.setenv("APP_SECRET_KEY", SECRET)
    get_settings.cache_clear()
    maker = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    app = create_app()

    def override_session():
        with maker() as session:
            yield session

    app.dependency_overrides[get_session] = override_session
    client = TestClient(app)
    client.post("/setup", data={"username": "owner", "password": "pw"})
    yield client, maker
    get_settings.cache_clear()


def test_owner_sets_up_the_workspace_from_the_ui_twice(fresh):
    client, maker = fresh
    assert 'href="/linear"' in client.get("/").text
    assert 'action="/linear/setup"' in client.get("/linear").text

    first = client.post("/linear/setup", follow_redirects=False)
    second = client.post("/linear/setup", follow_redirects=False)

    assert first.status_code == second.status_code == 303
    page = client.get("/linear").text
    for name in ("weather-app", "matterhub", "relay67", "/teams/WEA/api-keys", "/teams/WEA/labels", "9001"):
        assert name in page
    with maker() as session:
        assert session.scalar(select(func.count(Team.id))) == 1
        assert session.scalar(select(func.count(Project.id))) == 3
        assert session.scalar(select(Team)).next_number == 9001


def test_setup_reports_a_legacy_project_name_clash(fresh):
    client, maker = fresh
    client.post("/projects", data={"name": "relay67"})
    response = client.post("/linear/setup")
    assert response.status_code == 200
    assert "relay67" in unescape(response.text) and "already exists outside team WEA" in response.text


# -- AC2: API keys --------------------------------------------------------------------------------


@pytest.fixture
def log_capture():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter(app="issue-tracker", service="app", source="app-log", environment="test"))
    root = logging.getLogger()
    loggers = [root, logging.getLogger("issue_tracker"), logging.getLogger("issue_tracker.web")]
    saved = [(lg, lg.handlers[:], lg.level) for lg in loggers]
    for lg in loggers:
        lg.handlers = [handler]
        lg.setLevel(logging.DEBUG)
    yield stream
    for lg, handlers, level in saved:
        lg.handlers = handlers
        lg.setLevel(level)


def test_api_key_is_shown_once_and_never_again(ui: Ui, log_capture):
    created = ui.post("/teams/WEA/api-keys", {"name": "relay67-host"})

    assert created.status_code == 200  # rendered directly: no redirect could carry the key
    assert created.headers["cache-control"] == "no-store"
    assert "location" not in created.headers
    keys = set(KEY_RE.findall(created.text))
    assert len(keys) == 1
    key = keys.pop()
    assert created.text.count(key) == 1
    assert key not in str(created.headers) and key not in str(dict(ui.client.cookies))

    listed = ui.get("/teams/WEA/api-keys")
    assert not KEY_RE.findall(listed)
    assert "relay67-host" in listed and "Never" in listed

    used = ui.client.post("/graphql", json={"query": "{viewer{name}}"}, headers={"Authorization": key})
    assert used.json()["data"]["viewer"]["name"] == "relay67-host"
    after_use = ui.get("/teams/WEA/api-keys")
    assert "Never" not in _row_of(after_use, "relay67-host")
    with ui.env.maker() as session:
        row = session.scalar(select(ApiKey).where(ApiKey.name == "relay67-host"))
        uuid = row.uuid
        assert row.created_at.strftime("%Y-%m-%d") in _row_of(after_use, "relay67-host")
        assert row.key_hash not in after_use and key not in row.key_hash

    revoked = ui.post(f"/teams/WEA/api-keys/{uuid}/revoke")
    assert revoked.status_code == 303 and revoked.headers["location"] == "/teams/WEA/api-keys"
    assert "Revoked" in _row_of(ui.get("/teams/WEA/api-keys"), "relay67-host")
    denied = ui.client.post("/graphql", json={"query": "{viewer{name}}"}, headers={"Authorization": key})
    assert denied.status_code == 401

    logs = log_capture.getvalue()
    assert "http_request" in logs  # the capture works
    assert key not in logs


def _row_of(page: str, name: str) -> str:
    return next(row for row in page.split("<tr") if name in row)


def test_a_team_cannot_revoke_another_teams_key(ui: Ui):
    with ui.env.maker() as session:
        other = session.scalar(select(ApiKey).where(ApiKey.name == "other-team")).uuid
    assert ui.post(f"/teams/WEA/api-keys/{other}/revoke").status_code == 404
    assert "other-team" not in ui.get("/teams/WEA/api-keys")


def test_key_creation_is_refused_with_the_default_secret(ui: Ui, monkeypatch):
    monkeypatch.setattr(get_settings(), "app_secret_key", "local-dev-change-me")
    before = _row_counts(ui.env)
    response = ui.post("/teams/WEA/api-keys", {"name": "nope"})
    assert response.status_code == 400
    assert "Set a random APP_SECRET_KEY" in response.text
    assert not KEY_RE.findall(response.text)
    assert _row_counts(ui.env) == before


def test_key_and_label_errors_are_shown(ui: Ui):
    assert ui.post("/teams/WEA/api-keys", {"name": " "}).status_code == 400
    assert ui.post("/teams/WEA/labels", {"name": "a", "color": "red"}).status_code == 400


# -- AC1: labels ----------------------------------------------------------------------------------


def test_owner_creates_and_edits_labels(ui: Ui):
    made = ui.post("/teams/WEA/labels", {"name": "release-7.2", "color": "#336699", "description": "next"})
    assert made.status_code == 303
    with ui.env.maker() as session:
        uuid = session.scalar(select(Label.uuid).where(Label.name == "release-7.2"))
    assert "release-7.2" in ui.get("/teams/WEA/labels")

    edited = ui.post(f"/teams/WEA/labels/{uuid}", {"name": "release-7.3", "color": "#000000", "description": ""})

    assert edited.status_code == 303
    page = ui.get("/teams/WEA/labels")
    assert 'value="release-7.3"' in page and "release-7.2" not in page
    assert ui.post(f"/teams/OTH/labels/{uuid}", {"name": "x", "color": "#000000"}).status_code == 404


# -- AC3: issue detail ----------------------------------------------------------------------------


def _rich_issue(ui: Ui) -> dict:
    parent = ui.issue("Parent epic")
    main = ui.issue("Main issue", description="## Goal\n\nShip **offline** mode", parent_id=parent, priority=2)
    child = ui.issue("Child task", parent_id=main)
    blocker = ui.issue("Upstream work")
    blocked = ui.issue("Downstream work")
    with ui.env.maker() as session:
        issue = session.get(Issue, main)
        team_id = issue.team_id
        relations = RelationService(session)
        relations.create(main, blocked, "blocks")
        relations.create(blocker, main, "blocks")
        labels = LabelService(session)
        labels.set_issue_labels(main, [labels.create(team_id, "maps").id])
        milestone = MilestoneService(session).create(ui.project, "Release 7.1")
        MilestoneService(session).assign(main, milestone.uuid)
        comments = CommentService(session)
        comments.create(main, "first comment from a script", "api_key", "relay67-host")
        comments.create(main, "second comment from the bot", "bot", "github")
        uploads = UploadService(session, SECRET, ui.env.upload_dir, BASE)
        upload = uploads.create_pending(team_id, "shot.png", "image/png", 3).upload
        upload.status = "stored"
        session.commit()
        attachments = AttachmentService(session, BASE)
        attachments.create(main, "Screenshot", f"{BASE}/assets/{upload.uuid}/shot.png")
        attachments.create(main, "PR 12", "https://github.example/pr/12")
        return {"main": main, "parent": parent, "child": child, "blocker": blocker, "blocked": blocked,
                "asset": f"/assets/{upload.uuid}/shot.png"}  # fmt: skip


def test_issue_detail_shows_everything(ui: Ui):
    ids = _rich_issue(ui)
    page = ui.get(f"/issues/{ids['main']}")

    assert "<h2>Goal</h2>" in page and "<strong>offline</strong>" in page
    assert page.index("first comment from a script") < page.index("second comment from the bot")
    assert "relay67-host" in page and "github" in page
    assert f'<img src="{ids["asset"]}"' in page
    assert 'href="https://github.example/pr/12"' in page and "PR 12" in page
    text = unescape(page)
    for needle in ("Blocks", "Blocked by", "Upstream work", "Downstream work", "Parent epic", "Child task",
                   "maps", "Release 7.1", "High", "Pending", "History", "WEA-9002"):  # fmt: skip
        assert needle in text, needle
    for key in ("parent", "child", "blocker", "blocked"):
        assert f'href="/issues/{ids[key]}"' in page, key
    assert "Sprint Board" not in page and f'href="/projects/{ui.project}/issues"' in page
    with ui.env.maker() as session:
        comment = session.scalar(select(Comment).order_by(Comment.id))
        assert f'id="comment-{comment.uuid}"' in page
    assert ui.client.get("/i/WEA-9002", follow_redirects=False).headers["location"] == f"/issues/{ids['main']}"


def test_hostile_issue_text_is_inert(ui: Ui):
    issue = ui.issue('<script>alert("t")</script>', description="<img src=x onerror=alert(1)> [a](javascript:alert(2))")
    with ui.env.maker() as session:
        CommentService(session).create(issue, "<script>alert(3)</script>", "api_key", "<b>evil</b>")
    for path in (f"/issues/{issue}", f"/projects/{ui.project}/issues", f"/projects/{ui.project}/board"):
        page = ui.get(path)
        assert "<script>alert" not in page and "<img src=x" not in page, path
        assert 'href="javascript:' not in page and "<b>evil</b>" not in page, path


def test_owner_edits_every_field(ui: Ui):
    parent = ui.issue("Parent")
    issue = ui.issue("Old title", description="old")
    with ui.env.maker() as session:
        team_id = session.get(Issue, issue).team_id
        label = LabelService(session).create(team_id, "ios").uuid
        milestone = MilestoneService(session).create(ui.project, "M1").uuid
        progress = session.get(Issue, issue).team.states
        progress = next(s.uuid for s in progress if s.name == "In Progress")

    data = edit_form(ui, issue, title="New title", description="line one\r\nline two", state=progress,
                     priority="1", labels=[label], milestone=milestone, parent="WEA-9001")  # fmt: skip
    response = ui.post(f"/linear/issues/{issue}/edit", data)

    assert response.status_code == 303 and response.headers["location"] == f"/issues/{issue}"
    with ui.env.maker() as session:
        row = session.get(Issue, issue)
        assert (row.title, row.description, row.priority) == ("New title", "line one\nline two", "urgent")
        assert row.state.name == "In Progress" and row.status.value == "in-progress"
        assert row.parent_id == parent and row.milestone.name == "M1"
        assert [link.label.name for link in row.label_links] == ["ios"]

    cleared = edit_form(ui, issue, labels=[], milestone="", parent="", description="")
    assert ui.post(f"/linear/issues/{issue}/edit", cleared).status_code == 303
    with ui.env.maker() as session:
        row = session.get(Issue, issue)
        assert (row.parent_id, row.milestone_id, row.description, row.label_links) == (None, None, None, [])


def test_saving_the_unchanged_form_writes_nothing(ui: Ui):
    issue = ui.issue("Same", description="a\r\nb")
    with ui.env.maker() as session:
        before = session.get(Issue, issue).updated_at
    assert ui.post(f"/linear/issues/{issue}/edit", edit_form(ui, issue)).status_code == 303
    with ui.env.maker() as session:
        row = session.get(Issue, issue)
        assert (row.updated_at, row.description) == (before, "a\r\nb")


def test_a_stale_form_does_not_overwrite_a_newer_change(ui: Ui):
    issue = ui.issue("Original")
    data = edit_form(ui, issue, title="Owner title")
    with ui.env.maker() as session:
        LinearIssueService(session).update(issue, state_id=ui.state(session, "Done"), actor="agent")

    response = ui.post(f"/linear/issues/{issue}/edit", data)

    assert response.status_code == 409
    assert "changed since you opened it" in response.text and 'value="Owner title"' in response.text
    with ui.env.maker() as session:
        row = session.get(Issue, issue)
        assert (row.title, row.state.name) == ("Original", "Done")


def test_refused_edits_show_the_service_message_and_change_nothing(ui: Ui):
    issue = ui.issue("Keep")
    with ui.env.maker() as session:
        duplicate = next(s.uuid for s in session.get(Issue, issue).team.states if s.name == "Duplicate")
    for changes, message in (
        ({"state": duplicate}, "requires a duplicate relation"),
        ({"title": "  "}, "title is required"),
        ({"parent": "WEA-1"}, "was not found"),
        ({"parent": "WEA-9001"}, "own ancestor"),
    ):
        response = ui.post(f"/linear/issues/{issue}/edit", edit_form(ui, issue, **changes))
        assert response.status_code == 400 and message in unescape(response.text), (changes, message)
    with ui.env.maker() as session:
        assert session.get(Issue, issue).title == "Keep"


def test_owner_comments_and_manages_relations(ui: Ui):
    first, second = ui.issue("First"), ui.issue("Second")
    assert ui.post(f"/linear/issues/{first}/comments", {"body": "from the owner"}).status_code == 303
    assert ui.post(f"/linear/issues/{first}/comments", {"body": "  "}).status_code == 400
    page = ui.get(f"/issues/{first}")
    assert "from the owner" in page and "owner" in page

    assert ui.post(f"/linear/issues/{first}/relations", {"type": "blocked_by", "other": "WEA-9002"}).status_code == 303
    with ui.env.maker() as session:
        relation = session.scalar(select(IssueRelation))
        assert (relation.issue_id, relation.related_issue_id, relation.type) == (second, first, "blocks")
        uuid = relation.uuid
    assert f"/linear/issues/{first}/relations/{uuid}/delete" in ui.get(f"/issues/{first}")
    for bad in ({"type": "blocks", "other": "WEA-9002"}, {"type": "nope", "other": "WEA-9002"},
                {"type": "related", "other": "WEA-1"}, {"type": "related", "other": "WEA-9001"}):  # fmt: skip
        assert ui.post(f"/linear/issues/{first}/relations", bad).status_code == 400, bad

    third = ui.issue("Third")
    assert ui.post(f"/linear/issues/{third}/relations/{uuid}/delete").status_code == 404
    assert ui.post(f"/linear/issues/{first}/relations/{uuid}/delete").status_code == 303
    with ui.env.maker() as session:
        assert session.scalar(select(func.count(IssueRelation.id))) == 0


def test_issue_page_loads_images_only_from_this_apps_assets(ui: Ui):
    external = "https://evil.example/pixel.png"
    issue = ui.issue("Images", description=f"![tracking]({external}) ![local](/health)")
    with ui.env.maker() as session:
        CommentService(session).create(issue, f"![c]({external})", "api_key", "host")
        attachments = AttachmentService(session, BASE)
        attachments.create(issue, "Remote picture", external)
        attachments.create(issue, "Not an asset", f"{BASE}/health")

    page = ui.get(f"/issues/{issue}")

    assert "<img" not in page
    assert page.count(f'href="{external}"') == 3 and ">tracking</a>" in page and "Remote picture</a>" in page


def current_nav(page: str) -> list[str]:
    return [label.strip() for label in re.findall(r'class="active"><span class="nav-icon">.</span>([^<]*)</a>', page)]


def test_sidebar_highlights_the_section_even_after_a_refused_post(ui: Ui):
    issue = ui.issue("Where am I")
    with ui.env.maker() as session:
        states = {s.name: s.uuid for s in session.get(Issue, issue).team.states}
    assert current_nav(ui.get(f"/projects/{ui.project}/board")) == ["Board"]
    refused = ui.post(f"/linear/issues/{issue}/state", {"state": states["Duplicate"], "from": "board"})
    assert current_nav(refused.text) == ["Board"]
    assert current_nav(ui.get(f"/projects/{ui.project}/issues")) == ["Issues"]
    assert current_nav(ui.get(f"/issues/{issue}")) == ["Issues"]
    assert current_nav(ui.post(f"/linear/issues/{issue}/comments", {"body": " "}).text) == ["Issues"]
    assert current_nav(ui.get("/teams/WEA/api-keys")) == ["API keys"]
    assert current_nav(ui.post("/teams/WEA/api-keys", {"name": " "}).text) == ["API keys"]
    assert current_nav(ui.get("/teams/WEA/labels")) == ["Labels"]
    assert current_nav(ui.get("/linear")) == ["Workspace"]


# -- AC4: board -----------------------------------------------------------------------------------


def columns_of(page: str) -> dict[str, str]:
    parts = re.split(r'<section class="board-column linear-column" data-state-name="', page)[1:]
    return {unescape(part.split('"', 1)[0]): part.split("</section>")[0] for part in parts}


def test_board_has_one_column_per_state_and_moves_cards(ui: Ui):
    issue = ui.issue("Movable")
    columns = columns_of(ui.get(f"/projects/{ui.project}/board"))
    assert list(columns) == ["Pending", "Planned", "In Progress", "In Review", "Merged", "UAT", "Done", "Canceled",
                             "Duplicate"]  # fmt: skip
    assert "Movable" in columns["Pending"]
    with ui.env.maker() as session:
        states = {s.name: s.uuid for s in session.get(Issue, issue).team.states}

    moved = ui.post(f"/linear/issues/{issue}/state", {"state": states["Done"], "from": "board"})

    assert moved.status_code == 303 and moved.headers["location"] == f"/projects/{ui.project}/board"
    assert "Movable" in columns_of(ui.get(f"/projects/{ui.project}/board"))["Done"]
    with ui.env.maker() as session:
        row = session.get(Issue, issue)
        assert row.status.value == "done" and row.closed_by == "owner"

    refused = ui.post(f"/linear/issues/{issue}/state", {"state": states["Duplicate"], "from": "board"})
    assert refused.status_code == 400 and "requires a duplicate relation" in refused.text
    assert "Movable" in columns_of(refused.text)["Done"]
    with ui.env.maker() as session:
        other = session.scalar(select(Team).where(Team.key == "OTH")).default_state.uuid
    assert ui.post(f"/linear/issues/{issue}/state", {"state": other, "from": "board"}).status_code == 400


def test_large_board_columns_are_capped_with_the_full_count(ui: Ui):
    for n in range(30):
        ui.issue(f"card {n:02d}")
    column = columns_of(ui.get(f"/projects/{ui.project}/board"))["Pending"]
    assert column.count("data-issue-id=") == 25
    assert '<span class="count-pill">30</span>' in column
    assert "state=Pending" in column and "View all 30" in column


# -- AC5: list ------------------------------------------------------------------------------------


def rows_of(page: str) -> list[str]:
    return re.findall(r'data-identifier="([^"]+)"', page)


def test_list_filters_on_the_server_and_keeps_them_in_the_url(ui: Ui):
    plain = ui.issue("Plain")
    urgent = ui.issue("Urgent one", priority=1, state="Planned")
    labelled = ui.issue("Labelled", state="Planned")
    ui.issue("Other project", project=_second_project(ui))
    with ui.env.maker() as session:
        team_id = session.get(Issue, plain).team_id
        labels = LabelService(session)
        labels.set_issue_labels(labelled, [labels.create(team_id, "a&b label").id])
        milestone = MilestoneService(session).create(ui.project, "M 1").uuid
        MilestoneService(session).assign(urgent, milestone)
    base = f"/projects/{ui.project}/issues"

    assert rows_of(ui.get(base)) == ["WEA-9003", "WEA-9002", "WEA-9001"]
    assert rows_of(ui.get(base + "?state=Planned")) == ["WEA-9003", "WEA-9002"]
    assert rows_of(ui.get(base + "?label=a%26b+label")) == ["WEA-9003"]
    assert rows_of(ui.get(base + "?priority=1")) == ["WEA-9002"]
    assert rows_of(ui.get(base + "?milestone=M+1")) == ["WEA-9002"]
    assert rows_of(ui.get(base + "?state=Planned&priority=1&milestone=M+1&label=")) == ["WEA-9002"]
    assert rows_of(ui.get(base + "?state=Done")) == []
    selected = ui.get(base + "?state=Planned&priority=1")
    assert '<option value="Planned" selected>' in selected and '<option value="1" selected>' in selected
    for bad in ("?priority=9", "?priority=x", "?after=garbage", "?state=%00"):
        ui.get(base + bad, status=400)
    assert ui.client.get(f"/projects/{ui.project}", follow_redirects=False).headers["location"] == base
    backlog = ui.client.get(f"/projects/{ui.project}/backlog", follow_redirects=False)
    assert backlog.headers["location"] == base


def _second_project(ui: Ui) -> int:
    with ui.env.maker() as session:
        return session.scalar(select(Project.id).where(Project.name == "Relay67"))


def test_list_pages_at_50_and_next_keeps_the_filters(ui: Ui):
    for n in range(53):
        ui.issue(f"issue {n}", priority=3)
    ui.issue("not matching", priority=1)

    page = ui.get(f"/projects/{ui.project}/issues?priority=3")

    first = rows_of(page)
    assert len(first) == 50 and '<span class="count-pill">53</span>' in page
    next_url = unescape(re.search(r'href="([^"]*after=[^"]*)"', page).group(1))
    assert next_url.startswith(f"/projects/{ui.project}/issues?priority=3&after=")
    second = rows_of(ui.get(next_url))
    assert len(second) == 3 and not set(first) & set(second)
    assert "after=" not in ui.get(next_url)


# -- AC6: initiatives -----------------------------------------------------------------------------


def test_initiative_url_leads_to_a_read_only_page(ui: Ui):
    with ui.env.maker() as session:
        team_id = session.scalar(select(Team.id).where(Team.key == "WEA"))
        service = InitiativeService(session)
        initiative = service.create(team_id, "HIL rig", "short", "## Plan\n\n<script>x</script>", "Active")
        service.link_project(initiative.uuid, ui.project)
        uuid = initiative.uuid
    url = ui.env.gql("query($id:String!){initiative(id:$id){url}}", {"id": uuid})["initiative"]["url"]
    assert url == f"{BASE}/initiatives/{uuid}"

    page = ui.get(url.removeprefix(BASE))

    assert "HIL rig" in page and "<h2>Plan</h2>" in page and "Active" in page and "weather-app" in page
    assert "<script>x" not in page and 'method="post" action="/initiatives' not in page
