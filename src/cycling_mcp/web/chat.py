"""The coach chat: Claude, through the Agent SDK, driving this package's own MCP server.

The chat is the old nutrition conversation moved into the app: the same skill as
its instructions, the same tools, the same database. It runs on the user's
Claude Code login (the Agent SDK drives the `claude` CLI), so there is no API key
to manage.

The model gets this server's nutrition tools and nothing else. No shell, no
files, no web: it is a food log with a conversation attached, and a prompt that
talks it into reading a file should find no tool to do it with.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Protocol

from ..skills import load_skills

SERVER_NAME = "cycling"

#: The MCP tools the chat may call. Reads first, then the writes the daily loop
#: needs. Deliberately absent: anything that deletes an ingredient or a meal,
#: restores or exports the database, or touches training plans — those are
#: deliberate acts for the UI or a full Claude session, not for a chat aside.
READ_TOOLS = (
    "get_profile",
    "get_goal",
    "day_summary",
    "week_summary",
    "estimate_meal",
    "search_ingredients",
    "list_meals",
    "suggest_targets",
    "get_week",
)
WRITE_TOOLS = (
    "log_food",
    "log_meal",
    "edit_log_entry",
    "delete_log_entry",
    "add_ingredients",
    "update_ingredient",
    "save_meal",
    "confirm_targets",
    "log_weight",
)
ALLOWED_TOOLS = tuple(f"mcp__{SERVER_NAME}__{name}" for name in (*READ_TOOLS, *WRITE_TOOLS))

APP_NOTE = """\
## Dans l'application Cuisine

Tu es le coach nutrition intégré à l'application web « Cuisine » de l'athlète.
Réponds en français, brièvement, chiffres d'abord : l'écran est souvent un téléphone.
La date locale de l'athlète aujourd'hui est {today}. Passe-la toujours aux outils
(`date`, `log_date`) : la date du serveur peut être différente.
L'application affiche déjà la journée ; après une écriture (log_food, log_meal, …)
elle se rafraîchit d'elle-même, inutile de recopier tout le bilan.
Tu n'as que les outils nutrition de ce serveur : pas de fichiers, pas de web.
"""


class ChatBackend(Protocol):
    def stream(
        self, message: str, session_id: str | None, today: str
    ) -> AsyncIterator[dict[str, Any]]: ...


def system_prompt(today: str) -> str:
    skills = {skill.name: skill for skill in load_skills()}
    skill = skills.get("nutrition")
    body = skill.body if skill else ""
    return f"{body}\n\n{APP_NOTE.format(today=today)}"


def short_tool_name(name: str) -> str:
    prefix = f"mcp__{SERVER_NAME}__"
    return name[len(prefix) :] if name.startswith(prefix) else name


def chat_home() -> Path:
    """The chat's working directory: sessions are stored per directory by the CLI,
    and this keeps them apart from any real project the user works in."""
    from ..store import db_path

    home = db_path().parent / "chat"
    home.mkdir(parents=True, exist_ok=True)
    return home


def build_options(session_id: str | None, today: str):
    from claude_agent_sdk import ClaudeAgentOptions

    # The server must be this copy of the package. `python -m cycling_mcp` from the
    # chat's own directory finds whichever one is installed, and with a checkout
    # beside an install that was an older one: the coach answered "no targets
    # today" next to a page showing them. Absolute, since the cwd differs.
    package_root = str(Path(__file__).resolve().parents[2])
    inherited = os.environ.get("PYTHONPATH")
    env = {"PYTHONPATH": os.pathsep.join(filter(None, [package_root, inherited]))}
    if os.environ.get("CLAUDE_CYCLING_DB"):
        env["CLAUDE_CYCLING_DB"] = os.environ["CLAUDE_CYCLING_DB"]
    return ClaudeAgentOptions(
        system_prompt=system_prompt(today),
        mcp_servers={
            SERVER_NAME: {
                "type": "stdio",
                "command": sys.executable,
                "args": ["-m", "cycling_mcp"],
                "env": env,
            }
        },
        # No built-in tools at all, only this server's, each named explicitly.
        tools=[],
        allowed_tools=list(ALLOWED_TOOLS),
        strict_mcp_config=True,
        # Ignore the user's own settings, CLAUDE.md files and plugins: the chat's
        # behaviour is defined here, not by whatever ~/.claude holds today.
        setting_sources=[],
        permission_mode="dontAsk",
        resume=session_id,
        include_partial_messages=True,
        cwd=str(chat_home()),
        max_turns=24,
    )


class AgentSdkChat:
    """The real backend. Each message is one `query` resumed onto the session."""

    async def stream(
        self, message: str, session_id: str | None, today: str
    ) -> AsyncIterator[dict[str, Any]]:
        from claude_agent_sdk import (
            AssistantMessage,
            ResultMessage,
            StreamEvent,
            TextBlock,
            ToolResultBlock,
            ToolUseBlock,
            UserMessage,
            query,
        )

        pending: dict[str, str] = {}
        streamed_text = False
        async for item in query(prompt=message, options=build_options(session_id, today)):
            if isinstance(item, StreamEvent):
                event = item.event or {}
                delta = event.get("delta") or {}
                if event.get("type") == "content_block_delta" and delta.get("type") == "text_delta":
                    streamed_text = True
                    yield {"type": "text", "text": delta.get("text", "")}
            elif isinstance(item, AssistantMessage):
                for block in item.content:
                    if isinstance(block, TextBlock) and not streamed_text:
                        # Partial messages were not delivered for this turn; fall
                        # back to the whole text so nothing is lost.
                        yield {"type": "text", "text": block.text}
                    elif isinstance(block, ToolUseBlock):
                        name = short_tool_name(block.name)
                        pending[block.id] = name
                        yield {"type": "tool", "id": block.id, "name": name, "input": block.input}
                streamed_text = False
            elif isinstance(item, UserMessage) and isinstance(item.content, list):
                for block in item.content:
                    if isinstance(block, ToolResultBlock):
                        name = pending.pop(block.tool_use_id, "")
                        yield tool_result_event(name, block.content, bool(block.is_error))
            elif isinstance(item, ResultMessage):
                yield {
                    "type": "done",
                    "session_id": item.session_id,
                    "is_error": bool(item.is_error),
                }


def tool_result_event(name: str, content: Any, is_error: bool) -> dict[str, Any]:
    """A tool call finished. A write that succeeded tells the page to refresh.

    The MCP result is the `{"ok": ...}` JSON string from `responses.call`; a
    refusal comes back as `ok: false` inside a successful tool call, so the tool
    error flag alone would call a refused log a success.
    """
    ok = not is_error and _reported_ok(_result_text(content))
    event: dict[str, Any] = {"type": "tool_result", "name": name, "ok": ok}
    if ok and name in WRITE_TOOLS:
        event["refresh"] = True
    return event


def _reported_ok(text: str) -> bool:
    """Whether the tool's own result says `ok: true`.

    The CLI wraps a tool's string return as structured output, so what arrives is
    `{"result": "<the JSON string>"}` — an escaped copy in which a plain substring
    search for `"ok": true` never matches. Unwrap, then read the flag.
    """
    try:
        value: Any = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return False
    if isinstance(value, dict) and isinstance(value.get("result"), str):
        try:
            value = json.loads(value["result"])
        except json.JSONDecodeError:
            return False
    return isinstance(value, dict) and value.get("ok") is True


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(part.get("text", "") for part in content if isinstance(part, dict))
    return ""
