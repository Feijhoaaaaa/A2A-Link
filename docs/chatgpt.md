# Connect ChatGPT to A2A-Link

ChatGPT reaches the local installation through OpenAI Secure MCP Tunnel:

```
ChatGPT -> OpenAI tunnel endpoint <- (outbound HTTPS) tunnel-client -> stdio -> a2a-chatgpt profile -> 127.0.0.1 balancer
```

`tunnel-client` and the profile run on your machine. A2A-Link listens only on loopback, as before.

## What ChatGPT can do

| Tools | Available |
|---|---|
| `dashboard`, `get_status`, `get_usage` | always |
| `list_delegations`, `get_delegation_result`, `get_delegation_log` | always |
| `list_issues`, `get_issue`, `list_incidents` | always |
| `list_tests`, `get_test`, `get_test_log` | always |
| `get_request_status` | always |
| `list_projects`, `request_delegation` | only after you enable delegation locally |

`run_command`, the updater, issue-changing tools and approval are not part of this profile.

**Data leaves your machine when ChatGPT calls a tool.** Task prompts, agent results and logs can contain source code and local paths. Connect the profile only to an account you trust with them.

## Before you start

1. A2A-Link 2.3.0 or newer installed, with the balancer restarted after the update.
2. A `tunnel_id` from [Platform tunnel settings](https://platform.openai.com/settings/organization/tunnels). Creating a tunnel needs the Tunnels **Read** and **Manage** permissions; running the client and selecting the tunnel need **Read** and **Use**. Associate the tunnel with the ChatGPT workspace you will use.
3. A runtime API key for `tunnel-client`. Keep it in the environment or a secret store, never in this repository or in `chatgpt.json`.
4. The [latest `tunnel-client`](https://github.com/openai/tunnel-client/releases/latest) for your system.
5. Access to custom MCP servers (developer mode) in ChatGPT on the web. OpenAI's pages differ on whether Plus and Pro may use tools that write. Reading and the panel do not depend on that; `request_delegation` is marked as a write tool and may be unavailable on your plan.

## 1. Start the balancer

Use the database your existing installation already uses. These examples use the path from the README registration. Keep the process running.

Windows (PowerShell), from the clone:

```powershell
$env:A2A_LINK_HOME = "$env:USERPROFILE\.a2a_link"
$env:A2A_LINK_DB = "$env:USERPROFILE\.a2a_link\balancer.sqlite3"
.\.venv\Scripts\python.exe -m balancer.app
```

Linux (bash), from the clone:

```bash
export A2A_LINK_HOME="$HOME/.a2a_link"
export A2A_LINK_DB="$HOME/.a2a_link/balancer.sqlite3"
.venv/bin/python -m balancer.app
```

If you set neither variable today, the balancer uses `a2a_link.db` in the directory it was started from. Keep it that way if you want the existing history, and use that file's path in step 4.

## 2. Create the tunnel profile

Replace the tunnel ID. Use forward slashes in the Windows path, and a clone path without spaces.

Windows (PowerShell), from the clone:

```powershell
$env:CONTROL_PLANE_API_KEY = Read-Host "Runtime API key"
$python = (Resolve-Path .\.venv\Scripts\python.exe).Path.Replace('\', '/')
.\path\to\tunnel-client.exe init --sample sample_mcp_stdio_local --profile a2a-link --tunnel-id tunnel_YOUR_ID --mcp-command "$python -m mcp_server.chatgpt"
.\path\to\tunnel-client.exe doctor --profile a2a-link --explain
.\path\to\tunnel-client.exe run --profile a2a-link
```

Linux (bash), from the clone:

```bash
read -rsp "Runtime API key: " CONTROL_PLANE_API_KEY && export CONTROL_PLANE_API_KEY
tunnel-client init --sample sample_mcp_stdio_local --profile a2a-link --tunnel-id tunnel_YOUR_ID --mcp-command "$(realpath -s .venv/bin/python) -m mcp_server.chatgpt"
tunnel-client doctor --profile a2a-link --explain
tunnel-client run --profile a2a-link
```

`doctor` must pass before you continue. Leave `run` open while you use the app. The client's health page and admin UI stay on loopback (`127.0.0.1:8080` by default).

If the balancer uses another port, set `A2A_LINK_BALANCER_URL` before `run`. The profile accepts loopback HTTP addresses only.

## 3. Add it in ChatGPT

1. Turn on developer mode in ChatGPT settings. In a managed workspace an admin may have to allow it.
2. Open <https://chatgpt.com/plugins>, select the plus button, then **Add custom MCP server**.
3. Under **Connection** choose **Tunnel** and select your tunnel or paste its ID.
4. Choose no authentication for the MCP server. The tunnel authenticates the connection.
5. Review the risk warning and create the plugin.
6. In a new chat, select it and ask: "Show the A2A-Link dashboard."

After changing which tools are available, restart `tunnel-client run` and refresh the app's tools in ChatGPT.

## 4. Optional: allow delegation requests

Create `chatgpt.json` in the A2A-Link home directory (`%USERPROFILE%\.a2a_link` on Windows, `~/.a2a_link` on Linux). Use the same file for the profile and for the review terminal.

```json
{
  "allow_delegation": true,
  "database": "C:/Users/YOU/.a2a_link/balancer.sqlite3",
  "projects": {
    "my-app": "C:/Code/my-app"
  }
}
```

- `database` is the absolute path of the running balancer's database. `A2A_LINK_DB` is used when it is absent.
- Each project must be the root of a Git repository. ChatGPT sees only the names, not these paths.
- The A2A-Link installation, and a project containing `chatgpt.json` or the database, are refused.

Restart `tunnel-client run`, then refresh the tools in ChatGPT.

When ChatGPT requests a task it receives a request ID and nothing runs. On the host:

```powershell
.\.venv\Scripts\a2a-chatgpt.exe pending
.\.venv\Scripts\a2a-chatgpt.exe review REQUEST_ID
```

```bash
.venv/bin/a2a-chatgpt pending
.venv/bin/a2a-chatgpt review REQUEST_ID
```

`review` shows the agent, project, directory and full task, then asks. **Keep that terminal open until the task finishes**, because the agent runs under it. The result appears there, in the local dashboard and in ChatGPT.

## Security model

- **Consent is for one request.** It is recorded before the agent starts and cannot be replayed, even if the launch fails. Requests expire after ten minutes, and ten can wait at most.
- **Consent is local.** No MCP tool or HTTP route can approve. `review` needs an interactive terminal, and shows control, ANSI and bidirectional characters escaped.
- **Isolation stays.** Work runs in a new Git worktree from the last commit, with the existing sandbox settings, timeout and delegation depth limit. Uncommitted changes are not included. Review and merge the `a2a/<task_id>` branch yourself.
- **Audit.** Each request, its decision, time and task ID stay in the `chatgpt_requests` table. Task logs stay in the A2A-Link home directory.
- **Returned text is untrusted.** Agent logs and results can contain instructions aimed at ChatGPT. Read each request before approving it.

To stop access, stop `tunnel-client`. To disable delegation, set `allow_delegation` to `false`; this also blocks requests that are still waiting.

## Troubleshooting

| Message | What to do |
|---|---|
| The balancer is not running or not responding | Start it (step 1) and check `A2A_LINK_BALANCER_URL`. |
| Not found in the balancer | Check the ID. If every call fails, restart the balancer after the update. |
| It probably uses a different database | Set `database` in `chatgpt.json` to the file the running balancer uses. |
| `request_delegation` is missing in ChatGPT | Set `allow_delegation` to `true`, restart `tunnel-client run`, refresh the tools, and check your plan. |
| `doctor` cannot start the command | Run the `--mcp-command` value in a terminal. It should wait silently for input; stop it with Ctrl+C. |
