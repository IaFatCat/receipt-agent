import asyncio
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent.config import Limits, Settings  # noqa: E402
from agent.tools.base import ToolContext  # noqa: E402
from agent.trace import Trace  # noqa: E402

TODAY = date(2026, 11, 29)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path,
        mcp_db_path=tmp_path / "registry.db",
        traces_dir=tmp_path / "traces",
        limits=Limits(retry_base_delay_s=0.0, tool_timeout_s=2.0, request_timeout_s=20.0),
    )


@pytest.fixture
def ctx(settings: Settings) -> ToolContext:
    return ToolContext(settings=settings, trace=Trace())


def run(coro):
    return asyncio.run(coro)


def search_tool(settings, groups=("all",), today=TODAY, guard=True):
    from agent.tools.policy_search import SearchPolicyTool, make_backend

    backend = make_backend("builtin", settings.corpus_dir, settings.data_dir, today)
    return SearchPolicyTool(backend, list(groups), today=today, guard=guard)
