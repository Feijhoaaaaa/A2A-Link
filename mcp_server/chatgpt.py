"""Dedicated Secure MCP Tunnel stdio entry point."""
import json
import os
import sqlite3
import sys
import uuid
from pathlib import Path
from typing import Annotated, Any, Literal

import click
import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

import balancer
from mcp_server import chatgpt_review as approval

URI = "ui://a2a-link/dashboard-v2.html"
Ident = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_:-]{1,128}$")]
Result = dict[str, Any]  # a plain `dict` would be sent as text only, without structuredContent
Limit = Annotated[int, Field(ge=1, le=50)]


def balancer_url():
    url = httpx.URL(os.environ.get("A2A_LINK_BALANCER_URL", "http://127.0.0.1:8000"))
    if (url.scheme != "http" or url.host not in ("127.0.0.1", "::1", "localhost")
            or url.userinfo or url.raw_path != b"/" or url.fragment):
        raise ValueError("The ChatGPT profile requires a loopback HTTP balancer address")
    return str(url)


def fetch(path, *, plain=False, **params):
    try:
        with httpx.Client(base_url=balancer_url(), trust_env=False, timeout=10) as client:
            response = client.get(path, params=params).raise_for_status()
            return response.text if plain else response.json()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            raise ToolError("Not found in the balancer. An outdated balancer process also answers "
                            "this way; restart it after updating A2A-Link.") from exc
        raise ToolError(f"The balancer refused the request: HTTP {exc.response.status_code} "
                        f"{exc.response.text[:300]}") from exc
    except httpx.HTTPError as exc:
        raise ToolError("The A2A-Link balancer is not running or not responding. Start it on the "
                        f"host: python -m balancer.app ({type(exc).__name__})") from exc


def build_server():
    server = MCPServer("A2A-Link for ChatGPT")
    read = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)

    @server.tool(annotations=read)
    def get_status() -> Result:
        """Show balancer reachability, agent CLI availability and active task counts."""
        return fetch("/chatgpt/status")

    @server.tool(annotations=read)
    def get_usage() -> Result:
        """Read the latest reported Claude and Codex usage windows and reset times."""
        return {"windows": fetch("/usage")}

    @server.tool(annotations=read)
    def list_delegations(limit: Limit = 20) -> Result:
        """List recent delegated tasks, newest first."""
        return {"tasks": fetch("/tasks")[-limit:][::-1]}

    @server.tool(annotations=read)
    def get_delegation_result(task_id: Ident) -> Result:
        """Read a task's current status, result or error."""
        return fetch(f"/tasks/{task_id}")

    @server.tool(annotations=read)
    def get_delegation_log(task_id: Ident, lines: Annotated[int, Field(ge=1, le=200)] = 40) -> Result:
        """Read the last lines from the balancer's task log."""
        return {"log": fetch(f"/tasks/{task_id}/log", plain=True, lines=lines)}

    @server.tool(annotations=read)
    def list_issues() -> Result:
        """Read the fifty most recently updated issues."""
        return {"issues": fetch("/issues")}

    @server.tool(annotations=read)
    def get_issue(issue_id: Ident) -> Result:
        """Read the tracked issue, round, and participant progress."""
        data = fetch(f"/issues/{issue_id}")
        return {"issue": {key: data["issue"][key] for key in ("id", "title", "goal", "state")},
                "round": data["round"], "participants": {
                    name: {"generation": value["generation"], "blocked": value["blocked"]}
                    for name, value in data["participants"].items()}}

    @server.tool(annotations=read)
    def list_incidents(limit: Limit = 20) -> Result:
        """Read recent balancer incidents."""
        return {"incidents": fetch("/incidents")[-limit:][::-1]}

    @server.tool(annotations=read)
    def list_tests(limit: Limit = 20) -> Result:
        """List recent background test requests and jobs."""
        return fetch("/test-requests", limit=limit)

    @server.tool(annotations=read)
    def get_test(request_id: Ident) -> Result:
        """Read an individual background test request and its results."""
        return fetch(f"/test-requests/{request_id}")

    @server.tool(annotations=read)
    def get_test_log(request_id: Ident, job_id: Ident | None = None,
                     offset: Annotated[int, Field(ge=0)] = 0,
                     limit: Annotated[int, Field(ge=1, le=65536)] = 16384) -> Result:
        """Read part of a background test log. Requests with several jobs need a job_id."""
        params = {"offset": offset, "limit": limit, **({"job_id": job_id} if job_id else {})}
        return fetch(f"/test-requests/{request_id}/log", **params)

    @server.tool(annotations=read)
    def get_request_status(request_id: Ident) -> Result:
        """Read the local approval state and resulting delegation task ID."""
        return fetch(f"/chatgpt/requests/{request_id}")

    @server.tool(annotations=read, meta={"ui": {"resourceUri": URI}, "openai/outputTemplate": URI})
    def dashboard() -> Result:
        """Open the interactive A2A-Link dashboard with current balancer observations."""
        return {**get_status(), **get_usage(), **list_delegations(10), **list_issues(),
                **list_incidents(10), "tests": [
                    {k: item[k] for k in ("request_id", "state")}
                    for item in list_tests(10)["requests"]]}

    @server.resource(URI, mime_type="text/html;profile=mcp-app",
                     meta={"ui": {"csp": {"connectDomains": [], "resourceDomains": []}}})
    def dashboard_html() -> str:
        return (Path(balancer.__file__).parent / "static/chatgpt.html").read_text(encoding="utf-8")

    if approval.policy():
        @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                                idempotentHint=False, openWorldHint=False))
        def request_delegation(agent: Literal["claude", "codex"], project: str,
                               prompt: Annotated[str, Field(min_length=1, max_length=16000)]) -> Result:
            """Ask for a delegation. Nothing runs until a person approves it on the A2A-Link host.

            Use a name from list_projects. The agent cannot see this chat, so put everything it
            needs in the prompt. Tell the user to run the returned review command on the host,
            then poll get_request_status for the task_id.
            """
            try:
                return approval.submit(agent, project, prompt, fetch)
            except (OSError, ValueError, sqlite3.Error) as exc:
                raise ToolError(str(exc)) from exc

        @server.tool(annotations=read)
        def list_projects() -> Result:
            """List the configured project names available for delegation requests."""
            return {"projects": sorted(approval.policy())}
    return server


@click.group(invoke_without_command=True)
@click.pass_context
def main(ctx):
    """Serve the dedicated MCP profile over stdio, or review a request locally."""
    if ctx.invoked_subcommand is None:
        build_server().run("stdio")


@main.command()
def pending():
    """List requests waiting for review on this host."""
    try:
        waiting = approval.pending()
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise click.ClickException(str(exc)) from exc
    for row in waiting:
        click.echo(f"{row['id']}  {row['agent']}  {row['project']}")
    if not waiting:
        click.echo("No requests are waiting for review.")


@main.command()
@click.argument("request_id")
def review(request_id):
    """Inspect, approve or deny one delegation on the A2A-Link host."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise click.ClickException("Review requires an interactive local terminal")
    try:
        # Assert this balancer has the pending request before launching the manager.
        request_id = uuid.UUID(request_id).hex
        fetch(f"/chatgpt/requests/{request_id}")

        def confirm(details):
            click.echo(details)
            return click.confirm("Run this exact delegation?", default=False)
        result = approval.review(request_id, balancer_url(), confirm)
        click.echo(approval.visible(json.dumps(result, ensure_ascii=False)))
    except (OSError, ValueError, sqlite3.Error, ToolError) as exc:
        raise click.ClickException(str(exc)) from exc


if __name__ == "__main__":
    main()
