# Changelog

## Unreleased

### Added

- Git Graph draws local and GitHub branches as one tree, with the commits missing on each side, uncommitted files and branches open in other worktrees. **Refresh from GitHub** updates the GitHub side on demand.
- Expanding the uncommitted files in Git Graph lists each of them, and a new folder no longer counts as one file.
- `a2a-link add-project` adds any repository to the dashboard without a restart.
- `a2a-link wait-tests` ends together with started tests and prints their result, so an agent does not have to poll. `start_tests` returns the full command.
- **Always allow** a project on the **Test jobs** page, so agents run its test commands without asking each time. It can be turned off there.
- Background `pytest` runs use several processes when the project has `pytest-xdist`. `start_tests` takes `workers` to change or turn this off.
- Test jobs say where they run, such as `Windows` or `WSL · Ubuntu`, and in how many processes.
- A new test starts by itself after you approve it, on the code from the moment the agent asked. The agent gets its `request_id` right away.
- `start_tests` takes `include` for files that Git ignores but the tests need. They are part of the approval.
- `delegate_to_claude` and `delegate_to_codex` take `timeout_s` for a single task.
- `continue_delegation` goes on with a finished or interrupted delegation in the same agent session, directory and branch.
- The task details keep the chat ID of the agent and of the chat that delegated the task, with buttons that copy the command to resume them.
- `cancel_delegation` and `cancel_tests` let an agent stop its own work.
- `only_failed_from` in `start_tests` repeats only the tests that failed before.
- `parallel` in `start_tests` runs a test beside others instead of in the queue.
- Test commands that start `wsl.exe` directly run from the Linux disk.
- Optional Claude Code hook that sends whole `pytest` suites to the approved background tests.

### Changed

- The **Test jobs** page names the project and test of each request and shows its counts, time and failed tests.

### Fixed

- Interrupted delegations have a cost.
- Cost estimates without history no longer come out many times too low, and the details show a range.
- Delegated changes that Git could not save on the branch are reported instead of shown as "no changes".
- Test results show pytest's own counts when a wrapper script indents them or prints its own summary below.
- Worktrees and other clones of a project are no longer listed as **Unassigned**.
- The local test runner is no longer started twice when a file time is slightly ahead of the system clock.

## 2.4.0 — 2026-12-23

### Added

- `a2a-link start` runs the server in the background and prints its address. `a2a-link stop` ends it, also when it hangs. The dashboard has a stop control too.
- Background tests from any agent chat: `list_tests`, `start_tests` and `get_test_result`. You approve each test command once, in the chat, on the **Test jobs** page or in a terminal. A local runner starts on demand, and results hold only counts and failures.
- **Terminal** page and the `ask_user_to_run` tool for commands only you can run, such as interactive sign-ins. Typed text goes straight to the program and is never stored or returned to the agent.
- Dashboard console with a project picker, Git Graph, GitHub summary, analytics, API explorer and a command reference, also on small screens.
- Five-hour and weekly usage windows for Claude and Codex, with the age of each reading. Codex limits are read from its local session files only when enabled.
- Task profiles that choose the model and effort, with cost estimates and per-task usage.
- Stop requests for running delegations.
- The server appears as **A2A Link** in the Windows Task Manager.
- Shared settings in `$A2A_LINK_HOME/balancer.json`: `projects`, `read_codex_usage` and `database`.

### Changed

- Delegated Claude starts without user plugins, skills and hooks, which lowers its startup cost. Your own `deny` and `ask` permission rules still apply. Pass needed `SKILL.md` files in `skills`, or set `A2A_LINK_CLAUDE_LEAN=0` to load everything.

### Security

- Commands on the Terminal page are approved only in the dashboard. Shells and anything your policy denies, including `deny_args`, are refused. The page says whether the agent will see the output and lets you hide it.
- `a2a-link approve-test` requires an interactive terminal.

### Fixed

- Stopping a task whose agent session is gone now finishes after about a minute, with a note that the end of the agent was not confirmed.
- A ChatGPT review waits until a stop has finished.
- The dashboard accepts Tailscale Serve over HTTPS. Such requests were refused with 403.
- Delegated Codex can run commands on Windows when the Codex desktop app stored its own sandbox ports ([openai/codex#62397](https://github.com/openai/codex/issues/62397)). The sandbox stays on.
- Delegated Claude is told which commands it may run and to run them without a wrapper such as `rtk`. Before, a wrapper made the permission rules refuse its tests.
- A Codex task in which no command could start now ends as `failed`, not `done`.
- Background tests work on Linux: a finished process that was not yet reaped no longer counts as running, which left jobs `lost`.

### Compatibility

- New dependencies: `pyte`, and `pywinpty` on Windows or `ptyprocess` elsewhere. SQLite columns are added on the next start.

### Verification

- Windows full suite (Python 3.12), run through A2A-Link's own background tests: **942 passed, 8 skipped, 54 warnings**.
- Linux full suite (Ubuntu 24.04 in WSL 2, Python 3.12): **917 passed, 33 skipped, 62 warnings**.
- The dashboard was opened from an iPhone over Tailscale Serve with HTTPS. Approving a command from the phone has not been verified.
- macOS has not been tested.

## 2.3.0 — 2026-12-19

### Added

- ChatGPT integration through OpenAI Secure MCP Tunnel: a dedicated stdio MCP profile (`a2a-chatgpt`, `python -m mcp_server.chatgpt`) that the tunnel client starts locally. No inbound port is opened. See [docs/chatgpt.md](docs/chatgpt.md).
- Read-only ChatGPT tools for Link and agent status, usage limits, delegations with results and logs, issues, incidents, and background tests with their logs.
- An interactive MCP Apps panel in ChatGPT that renders live balancer data. The local `/dashboard` is unchanged.
- Optional delegation from ChatGPT. It is off until enabled in a local `chatgpt.json`, is limited to the Git projects named there, and every request needs a separate one-use approval in a terminal on the A2A-Link host (`a2a-chatgpt pending`, `a2a-chatgpt review <id>`).
- Balancer routes `GET /chatgpt/status`, `GET /chatgpt/requests/{id}` and `GET /issues`.

### Security

- The ChatGPT profile never exposes `run_command`, the updater, issue-changing tools or the approval itself.
- Approved work always runs in a separate Git worktree. Requests expire after ten minutes, consent is consumed before launch, and at most ten requests can wait at once.
- The A2A-Link installation, and any project that contains `chatgpt.json` or the balancer database, cannot be a delegation target.

### Fixed

- The weekly usage window uses the balancer's clock, so its tests no longer fail after the recorded reset date passes.

### Compatibility

- The existing `a2a-link` MCP server, its tools and its stdio transport are unchanged. One SQLite table (`chatgpt_requests`) is added on the next balancer start.

### Verification

- Windows full suite (Python 3.12): **789 passed, 7 skipped, 14 warnings**.
- Full suite in a Linux container (Python 3.13): **774 passed, 11 failed, 11 skipped**. The same 11 tests fail there on unmodified 2.2.0; they depend on `ps`, process groups or Windows paths that the container does not provide.
- The stdio profile, local approval in a real terminal, worktree isolation and the returned result were exercised end to end with a stand-in agent CLI. The panel was exercised in Chromium inside a sandboxed iframe with a minimal MCP Apps host.
- A live connection from ChatGPT through a real tunnel has not been verified; it needs an OpenAI account, a tunnel ID and a runtime API key.

## 2.2.0 — 2026-11-27

### Added

- Optional Tailscale Serve access for the dashboard, restricted to authenticated tailnet proxy requests; Tailscale Funnel remains unsupported.
- Claude seven-day usage reporting and display alongside the five-hour limit, using additive SQLite columns that preserve existing usage data.
- Dashboard controls to copy each managed participant's session ID or a shell-quoted resume command for the saved worktree.
- A documented agent MCP workflow for explicitly updating a clean official installation.

### Updated

- Installation and in-place upgrade instructions now cover fresh installs, the one-time 2.0.0 migration, and `a2a-link update` for later versions.
- The 2.1.0 issue workflow, remote test jobs, and CLI self-updater are included in this release.

### Verification

- Windows full suite: **747 passed, 5 skipped, 14 warnings**.
- Tailnet dashboard and `/usage` endpoint returned HTTP 200 on the configured Serve port.

## 2.1.0 — 2026-11-27

Update to the existing A2A-Link 2.0.0 GitHub repository. See [UPGRADING.md](UPGRADING.md) for in-place upgrade steps.

### Added

- Durable issue collaboration with separate managed Codex CLI and Claude Code sessions, isolated worktrees, proposal review, and verified integration rounds.
- A local operator dashboard for issue, runner, integration, and test-result delivery status.
- Background test jobs: an agent submits a trusted runner-profile name and ends its turn; Link resumes the same managed client session with results after the runner finishes.
- Local and tailnet runner APIs, runner-local platform-specific profiles, and automatic logical CPU count substitution for explicitly configured `pytest-xdist` profiles.
- User-scope MCP setup and in-place update instructions for Windows, macOS, and Linux.
- An explicit safe self-update command (`a2a-link update` / `agentctl update`) and matching MCP tool for agents.

### Compatibility and verification

- The v1 delegation MCP tools remain available.
- Existing `A2A_LINK_HOME` and `A2A_LINK_DB` paths remain in use. SQLite schema setup creates the new tables and applies additive column migrations.
- Final Windows verification, including the updater tests: **736 passed, 5 skipped, 14 warnings**. Live Codex CLI 0.171.0 and Claude Code 2.1.330 background-job acceptance passed across a balancer process restart; the runner applied `pytest -n 16` on the 16-logical-CPU host.
- Linux runner execution has not yet been verified on a real Linux host.
