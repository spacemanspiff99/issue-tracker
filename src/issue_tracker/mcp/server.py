from __future__ import annotations

import argparse
import inspect
import json
import typing

from issue_tracker.config import get_settings
from issue_tracker.db import SessionLocal
from issue_tracker.logging import configure_logging
from issue_tracker.mcp import linear_compat, tools

configure_logging(get_settings(), service="mcp")


def smoke() -> dict[str, object]:
    return {
        "ok": True,
        "tools": [
            "project.list",
            "issue.create",
            "issue.get",
            "issue.search",
            "issue.update_status",
            "issue.add_dependency",
            "sprint.create",
            "sprint.add_issue",
            "sprint.get",
            "category.list",
            "next_action",
            "guidance_sync.health",
            "guidance_sync.drift_list",
            "guidance_sync.create_proposal",
            "backup.health",
            "backup.vibecoding_plan",
            "backup.artifact_check",
            "rule.resolve",
            "prompt.lint",
            "sync.next_actions",
            *linear_compat.TOOLS,
        ],
    }


def _session_tool(factory, fn):
    """Wrap ``fn(session, **kwargs)`` as an MCP tool that opens its own session.

    The wrapper publishes ``fn``'s resolved type hints (minus ``session``) so FastMCP
    validates and coerces arguments (for example ``"1"`` -> ``1`` for integer IDs).
    Untyped wrappers made every argument a string, which PostgreSQL rejects when
    compared with integer columns. No return annotation is published, so the
    tool output contract stays unchanged.
    """
    hints = typing.get_type_hints(fn, include_extras=True)  # keeps Field bounds in the schema
    params = [
        param.replace(annotation=hints.get(param.name, inspect.Parameter.empty))
        for param in inspect.signature(fn).parameters.values()
        if param.name != "session"
    ]

    def tool(**kwargs):
        with factory() as session:
            return fn(session, **kwargs)

    tool.__name__ = fn.__name__
    tool.__doc__ = fn.__doc__
    tool.__signature__ = inspect.Signature(params)
    return tool


def _compact_json(factory, fn):
    """A Linear compat tool: one compact JSON text block, also for list results."""
    tool = _session_tool(factory, fn)

    def compact(**kwargs):
        return json.dumps(tool(**kwargs), separators=(",", ":"), ensure_ascii=False)

    compact.__name__, compact.__doc__, compact.__signature__ = tool.__name__, tool.__doc__, tool.__signature__
    return compact


def build_server(session_factory=None):
    """Register every stdio tool. Arguments are always forwarded to ``tools`` by keyword."""
    try:
        from mcp.server.fastmcp import FastMCP
        from mcp.server.fastmcp.exceptions import ToolError
    except ImportError as exc:
        raise SystemExit("mcp package is required to run the stdio server") from exc

    class Server(FastMCP):
        async def call_tool(self, name, arguments):
            # FastMCP drops unknown arguments silently. A dropped write (save_issue.patch) or
            # filter would look like it worked, so the compat tools refuse them.
            if name in linear_compat.TOOLS:
                unknown = sorted(set(arguments) - set(inspect.signature(linear_compat.TOOLS[name]).parameters))
                if "session" in arguments or unknown:
                    listed = ", ".join(unknown or ["session"])[:200]
                    raise ToolError(f"Unsupported argument for {name}: {listed}")
            return await super().call_tool(name, arguments)

    factory = session_factory or SessionLocal
    mcp = Server("issue-tracker")

    for name in smoke()["tools"]:
        if name in linear_compat.TOOLS:
            mcp.tool(name=name)(_compact_json(factory, linear_compat.TOOLS[name]))
        else:
            mcp.tool(name=name)(_session_tool(factory, getattr(tools, name.replace(".", "_"))))
    return mcp


def run_stdio() -> None:
    build_server().run()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    if args.smoke:
        print(json.dumps(smoke(), sort_keys=True))
        return
    run_stdio()


if __name__ == "__main__":
    main()
