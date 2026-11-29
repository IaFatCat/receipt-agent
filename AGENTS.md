# Instructions for coding agents (Claude / Codex / Copilot)

Project: receipt-agent — ДЗ 3 курсу AI Engineering. An agent that checks fiscal receipts for
expense reports: RAG over travel policy, MCP registry server, one side-effect tool.

## Commands
- Tests (no API key): `python -m pytest -q` — must pass before every commit.
- Evals (needs .env): `python main.py eval --runs 3 [--only id] [--tag faults]`.
- Chat: `python main.py`; MCP server alone: `python main.py mcp-server`.

## Hard rules
- Every guard lives in CODE (registry/loop/server), never only in a prompt. Side effects:
  provenance + human confirmation + idempotency key. Don't weaken any of them to make an eval pass.
- MCP server stays read-only, fixed parameterised queries, caller identity from env only.
  Never add a tool that takes raw SQL, a file path or a shell command.
- Tool descriptions live in `prompts/tools/*.yaml`, system prompt in `prompts/system.yaml`.
  Any change → bump `version` + add a line to `prompts/CHANGELOG.md` with the reason (task id).
- Every new failure mode → a task in `evals/tasks.yaml` with deterministic checks.
- No secrets in code or commits; only `.env.example`.
- Keep the agent loop on the native OpenAI-compatible SDK; no LangChain/LangGraph.
- Pin `mcp==2.3.0` (2.x API: `MCPServer`, `mcp.Client`) — FastMCP from 1.x does not exist here.

## Environment
- Target: Windows Server VPS (Hetzner), Python 3.10+, venv in the project folder.
  No Docker, no winget; executables from user-profile/temp folders are blocked by policy.
- Ollama runs on a separate CPU-only server — usable via `LLM_BASE_URL`, but too slow for full evals.
- Console is UTF-8 (main.py reconfigures stdout); all user-facing text is Ukrainian.

## Style
Python 3.10+, Pydantic v2 for every input/output, async I/O, small modules, tests for every guard.
