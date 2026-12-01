# Security Policy

## Supported versions

The latest code on the default branch is the supported version. The repository currently has no published GitHub releases.

## Reporting a vulnerability

Please do not report vulnerabilities in a public issue or pull request.

If private vulnerability reporting is enabled for this repository, use **Security → Advisories → Report a vulnerability** on GitHub. Otherwise, contact the repository owner through the private contact method on the [owner's GitHub profile](https://github.com/Feijhoaaaaa). Include the affected commit or version, impact, and steps to reproduce. Avoid sending real credentials, private prompts, or unrelated user data.

The maintainer will review the report, work with you on a fix and coordinated disclosure, and let you know whether more information is needed. There is no guaranteed response time.

## Security boundaries

The MCP terminal policy restricts only commands invoked through A2A_Link's `run_command` tool. It is not an operating-system sandbox and does not constrain an agent's own shell or built-in tools. Review the [README security notes](README.md#local-terminal-executor) and configure the CLI's own sandbox and permissions separately.
