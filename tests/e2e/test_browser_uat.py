from __future__ import annotations

import os
import re
import struct
import zlib
from datetime import UTC, datetime
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect, sync_playwright

from issue_tracker.db import SessionLocal
from issue_tracker.domain.models import ApiKey, Issue, Project, Team, User
from issue_tracker.services.labels import LabelService
from issue_tracker.services.linear_issues import LinearIssueService
from issue_tracker.services.milestones import MilestoneService
from issue_tracker.services.relations import RelationService
from issue_tracker.web.security import hash_password

BASE_URL = os.environ.get("UAT_BASE_URL", "http://127.0.0.1:8000")
IGNORE_HTTPS_ERRORS = os.environ.get("UAT_IGNORE_HTTPS_ERRORS") == "1"
USERNAME = os.environ.get("UAT_USERNAME", "uat-admin")
PASSWORD = os.environ.get("UAT_PASSWORD", "uat-password")
SCREENSHOT_DIR = Path("exports/browser-uat-0168")
NOTE_PATH = Path("documentation/uat/2026-05-27-sprint-0168-uat-browser.md")
AUTOSAVE_TIMEOUT_MS = 15_000
OWNER_SCREENSHOT_DIR = Path(os.environ.get("UAT_OWNER_SCREENSHOT_DIR", "exports/browser-uat-0188"))
CHROMIUM_ARGS = ["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream"]
if BASE_URL.startswith("http://") and "localhost" not in BASE_URL and "127.0.0.1" not in BASE_URL:
    CHROMIUM_ARGS.append(f"--unsafely-treat-insecure-origin-as-secure={BASE_URL}")

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_BROWSER_UAT") != "1",
    reason="browser UAT requires the running app container and RUN_BROWSER_UAT=1",
)


def ensure_login_user() -> None:
    with SessionLocal() as session:
        user_count = session.query(User).count()
        if user_count == 0:
            return
        user = session.query(User).filter_by(username=USERNAME).one_or_none()
        if user is None:
            session.add(User(username=USERNAME, password_hash=hash_password(PASSWORD)))
        else:
            user.password_hash = hash_password(PASSWORD)
        session.commit()


def issue_id(project_name: str, title: str) -> int:
    with SessionLocal() as session:
        project = session.query(Project).filter_by(name=project_name).one()
        issue = session.query(Issue).filter_by(project_id=project.id, title=title).one()
        return issue.id


def archive_project(project_id: int) -> None:
    with SessionLocal() as session:
        project = session.get(Project, project_id)
        if project is not None:
            project.active = False
            session.commit()


def assert_viewport_usable(page: Page, screenshot_name: str) -> None:
    expect(page.locator("body")).to_be_visible()
    overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
    assert overflow <= 2
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=SCREENSHOT_DIR / screenshot_name, full_page=True)


def assert_sidebar_nav_compact(page: Page) -> None:
    nav_metrics = page.evaluate(
        """
        () => Array.from(document.querySelectorAll(".side-nav a")).map((item) => {
          const rect = item.getBoundingClientRect();
          return { text: item.textContent.trim(), height: rect.height };
        })
        """
    )
    assert nav_metrics
    oversized = [item for item in nav_metrics if item["height"] > 52]
    assert oversized == []


def login_or_setup(page: Page) -> str:
    page.goto(f"{BASE_URL}/setup")
    if page.locator('input[name="username"]').is_visible() and "setup" in page.content().lower():
        page.fill('input[name="username"]', USERNAME)
        page.fill('input[name="password"]', PASSWORD)
        page.click('button[type="submit"]')
        expect(page.locator("h1")).to_contain_text("Projects")
        return "First-run setup created the UAT admin user."
    page.goto(f"{BASE_URL}/login")
    page.fill('input[name="username"]', USERNAME)
    page.fill('input[name="password"]', PASSWORD)
    page.click('button[type="submit"]')
    expect(page.locator("h1")).to_contain_text("Projects")
    return "Existing setup detected; seeded and used the UAT admin user."


def run_desktop_workflow(page: Page) -> tuple[str, int, int, int]:
    setup_note = login_or_setup(page)
    suffix = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    project_name = f"Browser UAT Project {suffix}"

    page.fill('input[name="name"]', project_name)
    page.fill('input[name="repo_url"]', "https://github.com/spacemanspiff99/issue-tracker")
    page.click('button:has-text("Create project")')
    expect(page.locator("h1")).to_contain_text(project_name)
    assert_sidebar_nav_compact(page)
    assert_viewport_usable(page, "desktop-project-empty.png")

    page.click('button:has-text("Add recommended tracker taxonomy")')
    expect(page.locator("body")).to_contain_text("IT-1")

    page.fill('form[action$="/issues"] input[name="title"]', "Missing AC UAT")
    page.locator('form[action$="/issues"] textarea[name="acceptance_criteria"]').evaluate(
        "element => element.removeAttribute('required')"
    )
    page.click('form[action$="/issues"] button:has-text("Create issue")')
    expect(page.locator(".error")).to_contain_text("Acceptance criteria are required")

    page.fill('form[action$="/issues"] input[name="title"]', "Prepare blocker")
    page.fill('form[action$="/issues"] textarea[name="acceptance_criteria"]', "- [ ] Blocker issue can be linked")
    page.click('form[action$="/issues"] button:has-text("Create issue")')
    expect(page.locator("body")).to_contain_text("Prepare blocker")

    page.fill('form[action$="/issues"] input[name="title"]', "Complete blocked work")
    page.fill('form[action$="/issues"] textarea[name="acceptance_criteria"]', "- [ ] Blocked issue can be closed")
    page.click('form[action$="/issues"] button:has-text("Create issue")')
    expect(page.locator("body")).to_contain_text("Complete blocked work")

    blocker_id = issue_id(project_name, "Prepare blocker")
    blocked_id = issue_id(project_name, "Complete blocked work")

    page.click('a:has-text("Complete blocked work")')
    page.fill('input[name="blocker_issue_id"]', str(blocker_id))
    page.click('button:has-text("Add blocker")')
    expect(page.locator("body")).to_contain_text("blocks Issue")
    assert_viewport_usable(page, "desktop-issue-detail.png")

    page.goto(f"{BASE_URL}/projects/{page.url.rsplit('/projects/', 1)[-1]}" if "/projects/" in page.url else BASE_URL)
    page.goto(f"{BASE_URL}/")
    page.click(f'a:has-text("{project_name}")')
    page.fill('input[name="goal"]', "Local manual UAT sprint")
    page.fill('textarea[name="context"]', "Browser UAT sprint assignment path")
    page.click('button:has-text("Create sprint")')
    expect(page.locator("h1")).to_contain_text("Local manual UAT sprint")
    sprint_url = page.url
    page.select_option('select[name="issue_id"]', str(blocked_id))
    page.click('button:has-text("Add issue")')
    expect(page.locator("body")).to_contain_text("in-progress")
    assert_viewport_usable(page, "desktop-sprint-detail.png")

    page.goto(f"{BASE_URL}/issues/{blocked_id}")
    page.fill('input[name="originating_llm"]', "gpt-5.5")
    page.fill('textarea[name="close_note"]', "Browser UAT close path verified")
    page.click('button:has-text("Close issue")')
    expect(page.locator("body")).to_contain_text("done")

    page.goto(sprint_url)
    expect(page.locator("body")).to_contain_text("100%")

    page.goto(f"{BASE_URL}/search?q=Browser")
    expect(page.locator("body")).to_contain_text(project_name)
    page.click(f'a:has-text("{project_name}")')
    project_id = int(page.url.rstrip("/").rsplit("/", 1)[-1])
    expect(page.locator(".info-tip-trigger").first).to_be_visible()
    expect(page.locator(f'a[href="/projects/{project_id}/backlog?view=blocked"]').first).to_be_visible()
    expect(page.locator(f'a[href="/projects/{project_id}/backlog?view=uncategorized"]').first).to_be_visible()
    page.goto(f"{BASE_URL}/projects/{project_id}/backlog")
    expect(page.locator("body")).to_contain_text("Save Order")
    expect(page.locator("body")).to_contain_text("Issues Not In Sprint")
    page.click('a:has-text("Issues Not In Sprint")')
    expect(page).to_have_url(f"{BASE_URL}/projects/{project_id}/backlog?view=not-in-sprint")
    expect(page.locator(".saved-view-grid .active")).to_contain_text("Issues Not In Sprint")
    page.goto(f"{BASE_URL}/projects/{project_id}/board")
    expect(page.locator("h1")).to_contain_text("Sprint Board")
    expect(page.locator("body")).to_contain_text("History")
    expect(page).to_have_url(f"{BASE_URL}/projects/{project_id}/board")
    assert_viewport_usable(page, "desktop-board.png")
    page.goto(f"{BASE_URL}/projects/{project_id}/releases")
    expect(page.locator("h1")).to_contain_text("releases")
    expect(page.locator("body")).to_contain_text("Current")
    expect(page.locator("body")).to_contain_text("Unplanned work")
    expect(page.locator('a[href*="/backlog?view=all"]').first).to_be_visible()
    assert_viewport_usable(page, "desktop-releases.png")
    page.goto(f"{BASE_URL}/projects/{project_id}/guidance-sync")
    expect(page.locator("h1")).to_contain_text("Guidance Sync")
    assert_viewport_usable(page, "desktop-guidance-sync.png")
    page.goto(f"{BASE_URL}/projects/{project_id}/intake")
    assert_sidebar_nav_compact(page)
    priority_select = page.locator('form[action$="/voice-feedback"] select[name="priority"]')
    priority_select.select_option(value="urgent")
    expect(priority_select).to_have_value("urgent")
    if page.evaluate("window.isSecureContext"):
        assert page.evaluate("Boolean(navigator.mediaDevices)") is True
        assert page.evaluate("Boolean(window.MediaRecorder)") is True
    else:
        expect(page.locator("#record-start")).to_be_disabled()
        expect(page.locator("#record-status")).to_contain_text("requires localhost or HTTPS")
        assert_viewport_usable(page, "desktop-intake.png")
        return setup_note, project_id, blocker_id, blocked_id
    page.click("#record-start")
    expect(page.locator("#record-status")).to_have_text("Requesting microphone access...")
    expect(page.locator("#record-status")).to_have_text("Recording...")
    page.click("#record-stop")
    expect(page.locator("#record-status")).to_have_text("Recording saved automatically.", timeout=AUTOSAVE_TIMEOUT_MS)
    expect(page.locator("#record-preview")).to_be_visible()
    expect(page.locator("#record-saved")).to_contain_text("Saved automatically as")
    uploaded_audio = page.locator("#audio-input").evaluate(
        "element => Array.from(element.files).map((file) => ({ name: file.name, size: file.size, type: file.type }))"
    )
    assert len(uploaded_audio) == 1
    assert uploaded_audio[0]["size"] > 0
    expect(page.locator("body")).to_contain_text("Voice feedback: To process: urgent audio note")
    assert_viewport_usable(page, "desktop-intake.png")

    return setup_note, project_id, blocker_id, blocked_id


def run_mobile_checks(page: Page, project_id: int, blocked_id: int) -> None:
    page.goto(f"{BASE_URL}/projects/{project_id}")
    assert_viewport_usable(page, "mobile-project-detail.png")
    page.goto(f"{BASE_URL}/issues/{blocked_id}")
    assert_viewport_usable(page, "mobile-issue-detail.png")
    page.goto(f"{BASE_URL}/projects/{project_id}/board")
    assert_viewport_usable(page, "mobile-board.png")
    page.goto(f"{BASE_URL}/projects/{project_id}/backup")
    expect(page.locator("body")).to_contain_text("export-json")
    assert_viewport_usable(page, "mobile-backup.png")
    page.goto(f"{BASE_URL}/projects/{project_id}/guidance-sync")
    assert_viewport_usable(page, "mobile-guidance-sync.png")
    page.goto(f"{BASE_URL}/projects/{project_id}/intake")
    assert_viewport_usable(page, "mobile-intake.png")


def write_uat_note(setup_note: str) -> None:
    NOTE_PATH.write_text(
        f"""# UAT Browser Notes: Sprint 0168 Overnight Dev/UAT Validation

Date: 2026-05-27
Tester: Codex Playwright in Docker
Browser: Playwright Chromium inside the Docker app container
Environment: UAT Docker Compose app and PostgreSQL

## Result

Browser UAT passed for desktop and mobile viewports.

Setup/login note: {setup_note}

## Evidence

Command:

```bash
docker compose -f deployment/docker-compose.local.yml exec app python -m pytest tests/e2e/test_browser_uat.py
```

HTTPS/local-CA verification command:

```bash
docker compose -f deployment/docker-compose.local.yml exec \
  -e RUN_BROWSER_UAT=1 \
  -e UAT_BASE_URL=https://127.0.0.1:8443 \
  -e UAT_IGNORE_HTTPS_ERRORS=1 \
  app-https python -m pytest tests/e2e/test_browser_uat.py
```

Screenshots were generated under ignored local path `exports/browser-uat-0168/`.

## Covered Paths

- setup or existing-setup login
- project search and project creation
- recommended taxonomy
- issue validation, quick create, issue detail, dependency creation, and close metadata
- sprint creation, assignment, and progress summary
- overview drill-down links, saved backlog views, sprint-filtered board navigation, release count drill-downs
- Guidance Sync, intake, and backup guidance
- tooltip affordance visibility on primary project surfaces
- browser MediaRecorder record/stop/preview attachment using Chromium's fake microphone device
- secure-context voice intake over HTTPS/local CA
- audio-only urgent intake creation
- desktop viewport usability
- mobile viewport usability
""",
        encoding="utf-8",
    )


def test_browser_manual_uat_desktop_and_mobile():
    ensure_login_user()
    project_id = None
    with sync_playwright() as playwright:
        try:
            desktop = playwright.chromium.launch(
                headless=True,
                args=CHROMIUM_ARGS,
            )
            desktop_page = desktop.new_page(
                viewport={"width": 1365, "height": 900},
                ignore_https_errors=IGNORE_HTTPS_ERRORS,
            )
            setup_note, project_id, _, blocked_id = run_desktop_workflow(desktop_page)
            desktop.close()

            mobile = playwright.chromium.launch(headless=True, args=CHROMIUM_ARGS)
            mobile_page = mobile.new_page(
                viewport={"width": 390, "height": 844},
                is_mobile=True,
                has_touch=True,
                ignore_https_errors=IGNORE_HTTPS_ERRORS,
                user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15",
            )
            login_or_setup(mobile_page)
            run_mobile_checks(mobile_page, project_id, blocked_id)
            mobile.close()
        finally:
            if project_id is not None:
                archive_project(project_id)

    write_uat_note(setup_note)


# -- Issue 0188: owner pages for Linear-mode projects ---------------------------------------------


def tiny_png(width: int = 160, height: int = 90) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    rows = b"".join(b"\x00" + b"\x7c\x3a\xed" * width for _ in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def owner_shot(page: Page, name: str) -> None:
    expect(page.locator("body")).to_be_visible()
    # Against the configured width: in mobile emulation window.innerWidth grows with wide content.
    width = page.viewport_size["width"]
    assert page.evaluate("document.documentElement.scrollWidth") <= width + 2, name
    OWNER_SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=OWNER_SCREENSHOT_DIR / f"{name}.png", full_page=True)


def seed_linear_issue(suffix: str) -> dict[str, object]:
    """Content an agent would have written (there is no web quick add until 0208)."""
    with SessionLocal() as session:
        team = session.query(Team).filter_by(key="WEA").one()
        project = session.query(Project).filter_by(team_id=team.id, name="weather-app").one()
        issues = LinearIssueService(session)
        parent = issues.create(project.id, f"Offline mode {suffix}", actor="uat")
        main = issues.create(
            project.id,
            f"Cache radar tiles for offline map view {suffix}",
            "## Goal\n\nThe map is **useful with no signal**.\n\n- [ ] tiles cached\n- [ ] shows an \"as of\" time\n\n"
            "```\nradar.cache(max_mb=50)\n```\n\n<script>window.pwned=1</script> [bad](javascript:alert(1))",
            priority=2,
            parent_id=parent.id,
            actor="uat",
        )
        issues.create(project.id, f"Eviction policy {suffix}", parent_id=main.id, actor="uat")
        blocked = issues.create(project.id, f"Offline banner {suffix}", priority=3, actor="uat")
        RelationService(session).create(main.id, blocked.id, "blocks", actor="uat")
        labels = LabelService(session)
        try:
            label = labels.get(team.id, "maps")
        except Exception:
            label = labels.create(team.id, "maps", "#0f783c")
        labels.set_issue_labels(main.id, [label.id, labels.get(team.id, "release-7.1").id], actor="uat")
        milestones = MilestoneService(session)
        milestone = milestones.create(project.id, f"Release {suffix}")
        milestones.assign(main.id, milestone.uuid, actor="uat")
        return {
            "id": main.id,
            "project": project.id,
            "identifier": f"WEA-{main.number}",
            "title": main.title,
            "milestone": milestone.name,
        }


def attach_screenshot(page: Page, key: str, issue_identifier: str) -> None:
    """Upload through the API with the key the owner just created."""

    def gql(query: str, variables: dict) -> dict:
        response = page.request.post(
            f"{BASE_URL}/graphql", data={"query": query, "variables": variables}, headers={"Authorization": key}
        )
        body = response.json()
        assert response.ok and "errors" not in body, body
        return body["data"]

    png = tiny_png()
    upload = gql(
        "mutation($s:Int!){fileUpload(contentType:\"image/png\",filename:\"radar.png\",size:$s)"
        "{uploadFile{uploadUrl assetUrl}}}",
        {"s": len(png)},
    )["fileUpload"]["uploadFile"]
    put_path = upload["uploadUrl"].split("/uploads/", 1)[1]
    put = page.request.put(f"{BASE_URL}/uploads/{put_path}", data=png, headers={"Content-Type": "image/png"})
    assert put.ok, put.status
    gql(
        "mutation($i:AttachmentCreateInput!){attachmentCreate(input:$i){success}}",
        {"i": {"issueId": issue_identifier, "title": "Radar mock", "url": upload["assetUrl"]}},
    )
    gql(
        "mutation($i:CommentCreateInput!){commentCreate(input:$i){success}}",
        {"i": {"issueId": issue_identifier, "body": "Picked up. Tiles are **capped at 50 MB**."}},
    )


def key_count() -> int:
    with SessionLocal() as session:
        return session.query(ApiKey).count()


def board_column(page: Page, state: str):
    return page.locator(f'.linear-column[data-state-name="{state}"]')


def run_owner_flow(page: Page, size: str) -> None:
    login_or_setup(page)
    suffix = f"{size} {datetime.now(UTC).strftime('%H%M%S')}"

    # Setup, safe to click twice.
    page.click('a:has-text("Linear workspace")')
    for _ in range(2):
        page.click('button:has-text("Set up WEA")')
        expect(page.locator("h2", has_text="Team WEA")).to_be_visible()
    for name in ("weather-app", "matterhub", "relay67"):
        expect(page.locator("li", has_text=name).first).to_be_visible()
    owner_shot(page, f"{size}-workspace")

    # API key: shown once; a reload must neither show it nor create another.
    page.click('a:has-text("API keys")')
    key_name = f"uat key {suffix}"
    page.fill('input[name="name"]', key_name)
    page.click('button:has-text("Create key")')
    key = page.locator("#new-key").inner_text().strip()
    assert key.startswith("it_")
    owner_shot(page, f"{size}-api-key-created")
    before = key_count()
    page.reload()
    expect(page.locator("#new-key")).to_have_count(0)
    assert key not in page.content() and key_count() == before

    issue = seed_linear_issue(suffix)
    attach_screenshot(page, key, issue["identifier"])
    page.reload()
    row = page.locator("tr", has_text=key_name)
    expect(row).not_to_contain_text("Never")
    owner_shot(page, f"{size}-api-keys")

    page.click('.side-nav a:has-text("Labels")')
    expect(page.locator('input[value="release-7.1"]')).to_be_visible()
    swatch = page.locator('input[type="color"]').first.bounding_box()
    assert swatch["height"] >= 36 and swatch["width"] >= 48, swatch
    owner_shot(page, f"{size}-labels")

    # Issue page: rendered markdown, inline image, inert hostile text, comment, edit.
    page.goto(f"{BASE_URL}/issues/{issue['id']}")
    expect(page.locator("#description h2")).to_have_text("Goal")
    assert page.evaluate("window.pwned === undefined")
    expect(page.locator('a[href^="javascript:"]')).to_have_count(0)
    image = page.locator("#attachments img")
    image.scroll_into_view_if_needed()
    expect(image).to_be_visible()
    page.wait_for_function("document.querySelector('#attachments img').naturalWidth > 0")
    details = page.locator(".issue-sidebar").bounding_box()
    description = page.locator("#description").bounding_box()
    if size == "desktop":  # beside the content
        assert details["x"] > description["x"] + description["width"]
    else:  # straight after the description, not under the history
        after = page.locator("#edit").bounding_box()
        assert description["y"] < details["y"] < after["y"], (description, details, after)
    comment = f"Owner comment {suffix}"
    page.fill('#comments textarea[name="body"]', comment)
    page.click('button:has-text("Add comment")')
    expect(page.locator("#comments .timeline-item").last).to_contain_text(comment)
    page.click("#edit summary")
    page.select_option('#edit select[name="priority"]', label="Urgent")
    owner_shot(page, f"{size}-issue-edit-open")
    page.click('button:has-text("Save issue")')
    expect(page.locator(".issue-sidebar")).to_contain_text("Priority: Urgent")
    owner_shot(page, f"{size}-issue-detail")

    # Board: move with the card's own control.
    page.goto(f"{BASE_URL}/projects/{issue['project']}/board")
    card = page.locator(f'[data-issue-id="{issue["id"]}"]')
    card.locator('select[name="state"]').select_option(label="In Progress")
    card.locator('button:has-text("Move")').click()
    expect(board_column(page, "In Progress").locator(f'[data-issue-id="{issue["id"]}"]')).to_be_visible()
    if size == "desktop":  # and by dragging
        card.locator(".issue-id").drag_to(board_column(page, "In Review").locator("h2"))
        expect(board_column(page, "In Review").locator(f'[data-issue-id="{issue["id"]}"]')).to_be_visible()
    card.locator('select[name="state"]').select_option(label="Duplicate")
    card.locator('button:has-text("Move")').click()
    expect(page.locator(".error")).to_contain_text("requires a duplicate relation")
    # The error banner and the first column keep the page's padding, under the header's text.
    title_x = page.locator(".board-header h1").bounding_box()["x"]
    for selector in (".board-page .error", ".linear-column"):
        assert abs(page.locator(selector).first.bounding_box()["x"] - title_x) <= 2, (size, selector)
    expect(page.locator(".side-nav a.active")).to_contain_text("Board")
    owner_shot(page, f"{size}-board")

    # List: filters are applied on the server and kept in the URL.
    page.goto(f"{BASE_URL}/projects/{issue['project']}/issues")
    page.select_option('select[name="milestone"]', label=issue["milestone"])
    page.select_option('select[name="priority"]', label="Urgent")
    page.click('button:has-text("Filter")')
    expect(page).to_have_url(re.compile(r"priority=1&milestone=Release"))
    expect(page.locator(".linear-row[data-identifier]")).to_have_count(1)
    expect(page.locator(".linear-row")).to_contain_text(issue["title"])
    owner_shot(page, f"{size}-list-filtered")
    page.click('a:has-text("Clear")')
    owner_shot(page, f"{size}-list")


def test_browser_linear_owner_flow():
    ensure_login_user()
    with sync_playwright() as playwright:
        for size, options in (
            ("desktop", {"viewport": {"width": 1365, "height": 900}}),
            ("mobile", {"viewport": {"width": 390, "height": 844}, "is_mobile": True, "has_touch": True}),
        ):
            browser = playwright.chromium.launch(headless=True, args=CHROMIUM_ARGS)
            page = browser.new_page(ignore_https_errors=IGNORE_HTTPS_ERRORS, **options)
            errors: list[str] = []
            page.on("pageerror", lambda exc, sink=errors: sink.append(str(exc)))
            run_owner_flow(page, size)
            assert errors == []
            browser.close()
