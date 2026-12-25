# MCP Action Gateway

> A Python Model Context Protocol (MCP) gateway that turns typed tool calls into controlled operational actions through policy, approval, and audit boundaries.

[![Python CI](https://github.com/pranay-eligeti/mcp-action-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/pranay-eligeti/mcp-action-gateway/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.10%2B-blue?logo=python)
![Tests](https://img.shields.io/badge/tests-pytest-orange)

## Why this project

I have worked with MCP-based automation where an LLM moves beyond chat and invokes operational workflows.

This repository turns that concept into a public, sanitized implementation: an MCP server exposes typed actions, an allowlist decides what can run, approval gates protect sensitive actions, and an audit log records outcomes.

It contains no employer credentials, PHI, private workflow definitions, or private endpoints.

## Architecture

```mermaid
flowchart TD
    A[MCP host and model] --> B[Typed tools and read-only resources]
    B --> C[Action allowlist]
    C --> D{Sensitive action?}
    D -- no --> F[Action registry]
    D -- yes --> E[Pending request, nothing runs]
    P[Person: python -m src.approve] -- signed decision --> E
    E -- approved, unchanged, unexpired, unused --> F
    F --> G[Local event]
    F --> H{GATEWAY_MODE}
    H -- simulate, default --> I[Dry run]
    H -- live --> J[n8n webhook]
    F --> K[Audit log]
```

## Exposed MCP primitives

### Tools

`get_system_status`  
Returns a small operational status object.

`run_action(action, message, request_id)`  
Runs an allowlisted action. The tool has no "approved" argument: whoever calls it cannot authorise it. A sensitive action returns a request id and runs only after a person approves that id.

### Resources

`gateway://policy`  
Read-only view of the active allowlist and approval requirements.

`gateway://audit`  
Read-only view of the local audit trail.

## Quick start

Requires Python 3.10+; CI runs on Python 3.12. The project pins `mcp>=2,<3` and uses `MCPServer` and the in-memory `Client` API.

```bash
git clone https://github.com/pranay-eligeti/mcp-action-gateway.git
cd mcp-action-gateway
python -m venv .venv

# Windows
.venv\Scripts\activate

# macOS/Linux
source .venv/bin/activate

pip install -e ".[dev]"
pytest -q
ruff check src tests
ruff format --check src tests
```

Run the server over Streamable HTTP (it listens on `127.0.0.1`):

```bash
python -m src.server
```

## Approving a sensitive action

`notify_n8n` is disabled until the server has somewhere to keep requests and a key to verify decisions. Both settings come from the process environment:

```bash
export GATEWAY_STATE_DIR="$HOME/.mcp-action-gateway"
export GATEWAY_APPROVAL_KEY="$(python -c 'import secrets; print(secrets.token_hex(32))')"
python -m src.server
```

PowerShell:

```powershell
$env:GATEWAY_STATE_DIR = "$HOME\.mcp-action-gateway"
$env:GATEWAY_APPROVAL_KEY = python -c "import secrets; print(secrets.token_hex(32))"
python -m src.server
```

1. The model calls `run_action("notify_n8n", message="...")` and gets `Approval required: request <id>`. Nothing has run.
2. In a second terminal with the same two settings, a person reviews and decides:

   ```bash
   python -m src.approve list
   python -m src.approve approve <id>   # shows the payload, then asks for "yes"
   python -m src.approve reject <id>
   ```

3. The model calls `run_action` again with that `request_id` and the same message.

An approval works once, expires 10 minutes after the request, and only for the exact action, message, mode and webhook destination shown. A request approved as a simulation cannot run live. At most 20 requests can wait at a time, and messages over 2,000 characters are refused.

For development, the MCP SDK also provides an Inspector workflow.

## Engineering decisions

**Typed contracts**  
Python type hints define tool input/output contracts instead of hand-written protocol parsing.

**Policy boundary**  
The server does not execute arbitrary tool names. Every action must be allowlisted. Actions that reach outside the process always require approval, even if the policy configuration omits them.

**Approval outside the model**  
A boolean the model fills in is not authorisation. The decision is made in a separate command and signed with a key the model is not given. If the approval backend is missing, the action is refused.

**Auditability**  
Requests, approvals, rejections, refusals, successes, dry runs, and failures are recorded as structured events. With `GATEWAY_STATE_DIR` set they are appended to `audit.jsonl`; otherwise they stay in memory.

**Safe defaults**  
`GATEWAY_MODE` is `simulate` unless set to `live`, so configuring a webhook URL alone sends nothing. The test suite never performs network calls.

**In-memory testing**  
The official MCP SDK supports testing a server through an in-memory `Client(mcp)` connection, so tests avoid a running port or subprocess.

## Try a controlled action

From the repository root, this credential-free example invokes the real MCP protocol in memory:

```python
import asyncio
from mcp import Client
from src.server import mcp

async def main():
    async with Client(mcp) as client:
        result = await client.call_tool(
            "run_action", {"action": "log_event", "message": "portfolio demo"}
        )
        print(result.structured_content)

asyncio.run(main())
```

The result contains `{"status": "ok", "action": "log_event"}`. The test suite covers tool discovery and auditing, self-approval attempts through the MCP protocol, replayed, expired, rejected, altered and forged approvals, simulation versus live delivery, and unknown actions.

## Integration boundaries

| Setting | Effect |
|---|---|
| `GATEWAY_MODE` | `simulate` (default) records a dry run. `live` posts to the webhook. Any other value stops startup. |
| `N8N_WEBHOOK_URL` | Destination in live mode. Live mode without it refuses the action before asking anyone to approve it. |
| `GATEWAY_STATE_DIR` | Holds `approvals.db` and `audit.jsonl`. |
| `GATEWAY_APPROVAL_KEY` | At least 32 characters. Signs approvals. |

Live delivery posts JSON with a 10-second timeout. Transport failures expose a generic error instead of the private URL or response body. An approval is spent before delivery is attempted, so a failed delivery needs a new approval (at most once, no automatic retry). Tests mock both delivery and failures.

### What this does not protect against

- **A model with shell access.** If the calling agent can run commands as the same user and can read the approval key, it can approve its own requests. Keep the key out of the MCP host's environment.
- **Someone who can write to the state directory.** Signatures stop made-up approvals, and a running server refuses a request it has already spent. A spent row restored across a server restart, within its 10 minutes, would be accepted again. Keep the directory private.
- **Who approved.** Possession of the key is the only identity check; there are no user accounts, and the HTTP endpoint has no authentication. Do not expose it beyond localhost.
- **Data at rest.** Pending and past payloads stay in `approvals.db`, unencrypted.

## Security / privacy

Never commit:

- API keys or tokens
- n8n webhook URLs from private systems
- healthcare records or PHI
- employer-only workflow definitions
- session files or private channel identifiers

This repository intentionally demonstrates the architecture without publishing private operational systems.

## Author

**Pranay Eligeti**  
[LinkedIn](https://www.linkedin.com/in/pranay-eligeti) · [GitHub](https://github.com/pranay-eligeti)
