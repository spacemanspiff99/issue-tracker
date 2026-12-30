from __future__ import annotations

from issue_tracker.mcp import linear_compat, server, tools
from issue_tracker.services.guidance_sync import GuidanceSyncService
from issue_tracker.services.recovery_bundle import RecoveryBundleService
from issue_tracker.services.tracker import CategoryService, IssueService, ProjectService


def test_mcp_compact_outputs_do_not_dump_acceptance_criteria_by_default(session):
    project = ProjectService(session).create_project("Tracker")
    issue = IssueService(session).create_issue(project.id, "Compact", "- [ ] hidden by default")

    search = tools.issue_search(session, project_id=project.id)
    compact = tools.issue_get(session, issue.id)
    full = tools.issue_get(session, issue.id, include_full=True)

    assert "acceptance_criteria" not in search["issues"][0]
    assert "acceptance_criteria" not in compact["issue"]
    assert full["issue"]["acceptance_criteria"] == "- [ ] hidden by default"


def test_mcp_mutating_path_uses_services(session):
    project = ProjectService(session).create_project("Tracker")
    created = tools.issue_create(session, project.id, "From MCP", "- [ ] created")
    updated = tools.issue_update_status(
        session,
        created["issue"]["id"],
        "done",
        originating_llm="gpt-5.5",
        closed_by="mcp-smoke",
        close_note="verified",
    )
    full = tools.issue_get(session, created["issue"]["id"], include_full=True)

    assert created["issue"]["sequence"] == "0001"
    assert "next" in created
    assert updated["issue"]["status"] == "done"
    assert updated["closed_at"] is not None
    assert "next" in updated
    assert full["issue"]["closed_by"] == "mcp-smoke"
    assert full["issue"]["close_note"] == "verified"


def test_mcp_cancelled_status_is_compact_and_separate(session):
    project = ProjectService(session).create_project("Tracker")
    created = tools.issue_create(session, project.id, "Skip this", "- [ ] skip")
    updated = tools.issue_update_status(
        session,
        created["issue"]["id"],
        "cancelled",
        originating_llm="gpt-5.5",
        closed_by="mcp-smoke",
        close_note="won't do",
    )
    search = tools.issue_search(session, project_id=project.id, status="cancelled")

    assert updated["issue"]["status"] == "cancelled"
    assert search["issues"] == [updated["issue"]]
    assert "acceptance_criteria" not in search["issues"][0]


def test_mcp_dependency_sprint_category_and_next_action_paths_are_compact(session):
    project = ProjectService(session).create_project("Tracker")
    CategoryService(session).create_category(project.id, "IT-1", "Tracker State", "Verify tracker state")
    blocker = IssueService(session).create_issue(project.id, "Blocker", "- [ ] blocker")
    blocked = IssueService(session).create_issue(project.id, "Blocked", "- [ ] blocked")

    categories = tools.category_list(session, project.id)
    dependency = tools.issue_add_dependency(session, blocker.id, blocked.id)
    sprint = tools.sprint_create(session, project.id, "MCP sprint", "compact test")
    membership = tools.sprint_add_issue(session, sprint["sprint"]["id"], blocked.id)
    fetched = tools.sprint_get(session, sprint["sprint"]["id"])
    action = tools.next_action(session, project.id)

    assert categories["categories"] == [{"id": 1, "key": "IT-1", "name": "Tracker State"}]
    assert dependency["dependency"]["status"] == "created"
    assert "next" in dependency
    assert sprint["sprint"]["status"] == "active"
    assert "next" in sprint
    assert membership["sprint_issue"]["status"] == "todo"
    assert "next" in membership
    assert fetched["issues"][0]["title"] == "Blocked"
    assert "acceptance_criteria" not in fetched["issues"][0]
    assert action["active_sprint_id"] == sprint["sprint"]["id"]


def test_mcp_issue_search_uses_shared_saved_views(session):
    project = ProjectService(session).create_project("Tracker")
    blocker = IssueService(session).create_issue(project.id, "Blocker", "- [ ] blocker")
    blocked = IssueService(session).create_issue(project.id, "Blocked", "- [ ] blocked")
    IssueService(session).add_dependency(blocker.id, blocked.id)

    result = tools.issue_search(session, project_id=project.id, view="blocked")
    not_sprinted = tools.issue_search(session, project_id=project.id, view="not-in-sprint")

    assert result["issues"] == [
        {
            "id": blocked.id,
            "sequence": "0002",
            "title": "Blocked",
            "status": "backlog",
            "workflow_state": "ready-for-codex",
            "priority": "normal",
        }
    ]
    assert [issue["title"] for issue in not_sprinted["issues"]] == ["Blocker", "Blocked"]


def test_mcp_guidance_sync_tools_are_compact(session):
    project = ProjectService(session).create_project("Tracker")
    issue = IssueService(session).create_issue(project.id, "Repair guidance", "- [ ] verified")
    guidance = GuidanceSyncService(session)
    source = guidance.configure_source(project.id, "Tracker", "local", ["AGENTS.md"])
    drift = guidance.classify_drift(project.id, "AGENTS.md", source_id=source.id, left_hash="a", right_hash="b")

    health = tools.guidance_sync_health(session, project.id)
    drifts = tools.guidance_sync_drift_list(session, project.id)
    proposal = tools.guidance_sync_create_proposal(
        session,
        project.id,
        drift.id,
        "merge-needed",
        issue.id,
        "codex",
        "python -m pytest tests/integration/test_mcp_tools.py",
    )

    assert health["open_drift"] == 1
    assert "next" in health
    assert drifts["drifts"] == [
        {
            "id": drift.id,
            "path": "AGENTS.md",
            "type": "stale",
            "severity": "normal",
            "recommended_action": "merge-needed",
        }
    ]
    assert proposal["proposal"]["status"] == "draft"


def test_mcp_backup_health_is_compact(session, tmp_path):
    project = ProjectService(session).create_project("Tracker")
    IssueService(session).create_issue(project.id, "Backed up", "- [ ] backed up")
    RecoveryBundleService(session).export_bundle(project.id, tmp_path / "tracker" / "latest")

    missing = tools.backup_health(session, project.id)
    explicit = RecoveryBundleService(session).backup_health(project.id, tmp_path)

    assert missing["status"] == "missing"
    assert "next" in missing
    assert explicit["status"] == "verified"
    assert explicit["counts"]["issues"] == 1


def test_mcp_backup_rule_and_prompt_contracts_are_compact(session):
    project = ProjectService(session).create_project("Issue Tracker")

    backup_plan = tools.backup_vibecoding_plan(session, project.id)
    artifact = tools.backup_artifact_check(session, ["exports/voice-feedback/raw.webm"])
    rules = tools.rule_resolve(
        session,
        ["fastapi-jinja-postgres", "mcp-server"],
        changed_paths=["src/issue_tracker/mcp/tools.py"],
        risk_labels=["mcp", "backup"],
    )
    lint = tools.prompt_lint(
        session,
        "# Prompt\n\nRecommended model/reasoning: GPT-5.5 high\n\n## Acceptance Criteria\n- [ ] done\n",
        ["fastapi-jinja-postgres"],
        changed_paths=["migrations/versions/0004.py"],
        risk_labels=["schema"],
    )
    next_actions = tools.sync_next_actions(session, ["fastapi-jinja-postgres"])

    assert backup_plan["latest"] == "projects/issue-tracker/tracker-backups/latest"
    assert artifact["status"] in {"blocked", "ready"}
    assert "backup-safety" in [rule["rule_id"] for rule in rules["rules"]]
    assert lint["status"] == "block"
    assert "next" in next_actions


def test_every_registered_tool_runs_through_fastmcp_with_string_ids(engine, session):
    """Issue 0195 (0181 follow-up): call every read and mutation tool through FastMCP.

    IDs and flags are sent as strings, as some MCP clients do, so PostgreSQL runs
    (TEST_DATABASE_URL on postgres-test) catch integer = varchar coercion bugs. The final
    assertion fails when a new tool is registered without being exercised here.
    """
    project = ProjectService(session).create_project("Tracker")
    guidance = GuidanceSyncService(session)
    source = guidance.configure_source(project.id, "Tracker", "local", ["AGENTS.md"])
    drift = guidance.classify_drift(project.id, "AGENTS.md", source_id=source.id, left_hash="a", right_hash="b")
    session.commit()
    pid = str(project.id)
    mcp = _registered_server(engine)
    called: set[str] = set()

    def call(name, arguments):
        called.add(name)
        return _call(mcp, name, arguments)

    assert [p["name"] for p in call("project.list", {})["projects"]] == ["Tracker"]
    blocker = call("issue.create", {"project_id": pid, "title": "Blocker", "acceptance_criteria": "- [ ] a"})
    blocked = call("issue.create", {"project_id": pid, "title": "Blocked", "acceptance_criteria": "- [ ] b"})
    blocker_id, blocked_id = str(blocker["issue"]["id"]), str(blocked["issue"]["id"])
    full = call("issue.get", {"issue_id": blocker_id, "include_full": "true"})
    assert "acceptance_criteria" in full["issue"]
    assert len(call("issue.search", {"project_id": pid, "limit": "5"})["issues"]) == 2
    dependency = call("issue.add_dependency", {"blocker_issue_id": blocker_id, "blocked_issue_id": blocked_id})
    assert dependency["dependency"]["status"] == "created"
    sprint = call("sprint.create", {"project_id": pid, "goal": "Ship"})
    sprint_id = str(sprint["sprint"]["id"])
    assert call("sprint.add_issue", {"sprint_id": sprint_id, "issue_id": blocker_id})["sprint_issue"]["issue_id"]
    assert [i["id"] for i in call("sprint.get", {"sprint_id": sprint_id})["issues"]] == [int(blocker_id)]
    assert "categories" in call("category.list", {"project_id": pid})
    assert "project_id" in call("next_action", {"project_id": pid})
    closed = call(
        "issue.update_status",
        {"issue_id": blocker_id, "status": "done", "originating_llm": "test", "closed_by": "pytest"},
    )
    assert closed["closed_at"]
    assert call("guidance_sync.health", {"project_id": pid})["open_drift"] == 1
    assert len(call("guidance_sync.drift_list", {"project_id": pid, "limit": "5"})["drifts"]) == 1
    proposal = call(
        "guidance_sync.create_proposal",
        {
            "project_id": pid,
            "drift_id": str(drift.id),
            "action": "merge-needed",
            "issue_id": blocked_id,
            "owner": "pytest",
            "verification_command": "python -m pytest",
        },
    )
    assert proposal["proposal"]["status"] == "draft"
    assert call("backup.health", {"project_id": pid})["status"] in {"missing", "verified", "invalid"}
    assert call("backup.vibecoding_plan", {"project_id": pid})["latest"]
    assert call("backup.artifact_check", {"artifact_names": ["exports/x.json"]})["status"] in {"blocked", "ready"}
    assert "rules" in call("rule.resolve", {"project_types": ["fastapi-jinja-postgres"]})
    assert "status" in call("prompt.lint", {"prompt_text": "# P\n", "project_types": ["fastapi-jinja-postgres"]})
    assert "next" in call("sync.next_actions", {"project_types": ["fastapi-jinja-postgres"]})

    # The Linear compat tools are exercised in test_mcp_linear_compat.py.
    assert called == set(server.smoke()["tools"]) - set(linear_compat.TOOLS)


def test_mcp_smoke_lists_expected_tools():
    result = server.smoke()

    assert result["ok"] is True
    assert "issue.create" in result["tools"]
    assert "next_action" in result["tools"]
    assert "guidance_sync.health" in result["tools"]
    assert "backup.health" in result["tools"]
    assert "backup.vibecoding_plan" in result["tools"]
    assert "backup.artifact_check" in result["tools"]
    assert "rule.resolve" in result["tools"]
    assert "prompt.lint" in result["tools"]
    assert "sync.next_actions" in result["tools"]


def _registered_server(engine):
    from sqlalchemy.orm import sessionmaker

    return server.build_server(sessionmaker(bind=engine, autoflush=False, expire_on_commit=False))


def _call(mcp, name, arguments):
    import asyncio
    import json

    content = asyncio.run(mcp.call_tool(name, arguments))
    if isinstance(content, tuple):  # newer mcp versions return (content, structured)
        content = content[0]
    return json.loads(content[0].text)


def test_registered_issue_search_forwards_arguments_by_keyword(engine, session):
    project = ProjectService(session).create_project("Tracker")
    IssueService(session).create_issue(project.id, "Wired search", "- [ ] hidden by default")
    mcp = _registered_server(engine)

    default = _call(mcp, "issue.search", {"project_id": project.id})
    queried = _call(mcp, "issue.search", {"project_id": project.id, "query": "Wired", "limit": 5})

    assert [issue["title"] for issue in default["issues"]] == ["Wired search"]
    assert "acceptance_criteria" not in default["issues"][0]
    assert default["limit"] == 20
    assert [issue["title"] for issue in queried["issues"]] == ["Wired search"]
    assert queried["limit"] == 5


def test_registered_tools_match_smoke_list_and_tool_signatures(engine):
    import asyncio
    import inspect

    mcp = _registered_server(engine)
    registered = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}

    assert set(registered) == set(server.smoke()["tools"])
    for name, tool in registered.items():
        fn = linear_compat.TOOLS.get(name) or getattr(tools, name.replace(".", "_"))
        expected = set(inspect.signature(fn).parameters) - {"session"}
        assert set(tool.inputSchema.get("properties", {})) == expected, name


def test_registered_tools_publish_typed_schemas_and_coerce_string_ids(engine, session):
    """Regression: untyped wrappers sent IDs as strings, which PostgreSQL rejects."""
    import asyncio

    mcp = _registered_server(engine)
    registered = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
    for name in ("issue.get", "sprint.get", "next_action", "category.list", "sprint.add_issue"):
        props = registered[name].inputSchema["properties"]
        id_props = {key: value for key, value in props.items() if key.endswith("_id")}
        assert id_props, name
        assert all(value.get("type") == "integer" for value in id_props.values()), (name, id_props)
    assert registered["issue.get"].inputSchema["properties"]["include_full"]["type"] == "boolean"

    project = ProjectService(session).create_project("Typed")
    issue = IssueService(session).create_issue(project.id, "Coerced", "- [ ] ok")
    session.commit()

    found = _call(mcp, "issue.search", {"project_id": str(project.id), "limit": "5"})
    got = _call(mcp, "issue.get", {"issue_id": str(issue.id)})
    nxt = _call(mcp, "next_action", {"project_id": str(project.id)})

    assert [row["title"] for row in found["issues"]] == ["Coerced"]
    assert found["limit"] == 5
    assert got["issue"]["title"] == "Coerced"
    assert isinstance(nxt, dict)
