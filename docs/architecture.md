# Architecture

```text
LLM / MCP host                         Person
      |                                    |
      v                                    v
  MCP Server (typed tool call)     python -m src.approve
      |                                    |
      v                                    | signed decision
 Policy / allowlist                        |
      |                                    |
      +--> sensitive? --> ApprovalStore <--+
      |                   (request bound to action + payload)
      v
 Action Registry
   |          |
   |          +--> n8n adapter: simulate (default) or live
   |
   +--> local event action
      |
      v
 Audit Log (memory, or audit.jsonl)
```

## Design goals

- Make tool schemas explicit through typed Python functions.
- Keep dangerous or high-impact actions behind an allowlist and an approval the caller cannot grant itself.
- Fail closed: no approval backend, no sensitive action.
- Record action outcomes in an audit trail.
- Keep external integrations optional and simulated unless live mode is chosen.
- Make the project testable in-memory without network calls.

The implementation is deliberately a portfolio project. It does not contain
production credentials, employer data, PHI, or private n8n endpoints.
