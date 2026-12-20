"""Shared chat engine for Santai CLI.

Provides a provider-agnostic chat interface with streaming support
for both Anthropic and OpenAI models. Used by the CLI, TUI, and
Web interfaces.
"""

import asyncio
import json
import logging
import re
from collections import Counter
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anthropic
import openai

from santai_cli.core.config import ProviderConfig

logger = logging.getLogger(__name__)

# Models with output-token limits below the default
_MAX_TOKENS_BY_MODEL: dict[str, int] = {
    "claude-3-5-haiku-20241022": 8192,
    "claude-3-5-sonnet-20241022": 8192,
}
_DEFAULT_MAX_TOKENS = 8192

# These Bedrock-backed models reject a leading system-role message.
# We merge the system prompt into the first user message instead.
_NO_SYSTEM_ROLE_MODELS: set[str] = {
    "novapro-bedrock",
    "us.amazon.nova-pro-v1:0",
}

# These models output interleaved reasoning/thinking in delta.content by default.
# Disable it so users only see the final answer.
# NOTE: currently the same entries as _NO_SYSTEM_ROLE_MODELS — if you add a model
# to one set, consider whether it also belongs in the other.
_DISABLE_THINKING_MODELS: set[str] = {
    "novapro-bedrock",
    "us.amazon.nova-pro-v1:0",
}


def _max_tokens_for_model(model: str) -> int:
    return _MAX_TOKENS_BY_MODEL.get(model, _DEFAULT_MAX_TOKENS)


# OpenAI models that reject `max_tokens` and require `max_completion_tokens`:
# - o-series reasoning models (o1, o3, o4, ...) and any -mini/-pro variants
# - GPT-5 family (gpt-5, gpt-5-mini, gpt-5-nano, ...)
_OPENAI_MAX_COMPLETION_TOKENS_RE = re.compile(r"^(o[1-9](?:-|$)|gpt-5(?:-|$))")


def _is_openai_reasoning_model(model: str) -> bool:
    return bool(_OPENAI_MAX_COMPLETION_TOKENS_RE.match(model))


TOOLS = [
    {
        "name": "write_file",
        "description": "Write content to a file. Creates directories as needed.",
        "input_schema": {
            "type": "object",
            "properties": {
                "filepath": {
                    "type": "string",
                    "description": (
                        "The file path to write to (relative to project root)"
                    ),
                },
                "content": {
                    "type": "string",
                    "description": "The content to write to the file",
                },
            },
            "required": ["filepath", "content"],
        },
    },
    {
        "name": "read_file",
        "description": "Read the contents of a file.",
        "input_schema": {
            "type": "object",
            "properties": {
                "filepath": {
                    "type": "string",
                    "description": "The file path to read (relative to project root)",
                },
            },
            "required": ["filepath"],
        },
    },
    {
        "name": "list_dir",
        "description": "List files in a directory.",
        "input_schema": {
            "type": "object",
            "properties": {
                "directory": {
                    "type": "string",
                    "description": "The directory to list (relative to project root). "
                    "Defaults to project root.",
                },
            },
            "required": [],
        },
    },
    {
        "name": "mkdir",
        "description": "Create a directory. Creates parent directories as needed.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": (
                        "The directory path to create (relative to project root)"
                    ),
                },
            },
            "required": ["path"],
        },
    },
    {
        "name": "remove_file",
        "description": "Remove a file.",
        "input_schema": {
            "type": "object",
            "properties": {
                "filepath": {
                    "type": "string",
                    "description": "The file path to remove (relative to project root)",
                },
            },
            "required": ["filepath"],
        },
    },
    {
        "name": "remove_dir",
        "description": (
            "Remove a directory. If the directory is empty, it is deleted "
            "immediately. If it has contents, the tool returns a warning — relay "
            "the warning to the user and ask for confirmation. Once the user "
            "confirms, call again with confirmed=true."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": (
                        "The directory path to remove (relative to project root)"
                    ),
                },
                "confirmed": {
                    "type": "boolean",
                    "description": (
                        "Set to true after the user has confirmed deletion of a "
                        "non-empty directory."
                    ),
                },
            },
            "required": ["path"],
        },
    },
    {
        "name": "move",
        "description": (
            "Move a file or directory to a new location. Prefer this over "
            "manually copying and deleting."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": "The source path (relative to project root)",
                },
                "destination": {
                    "type": "string",
                    "description": "The destination path (relative to project root)",
                },
            },
            "required": ["source", "destination"],
        },
    },
    {
        "name": "answer",
        "description": (
            "Send a final response to the user. "
            "Call this ONLY after ALL requested operations "
            "(file writes, moves, deletes) are fully complete. "
            "Do not call it mid-task."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "The response to send to the user",
                },
            },
            "required": ["content"],
        },
    },
]

TOOLS_OPENAI = [
    {
        "type": "function",
        "function": {
            "name": t["name"],
            "description": t["description"],
            "parameters": t["input_schema"],
        },
    }
    for t in TOOLS
]


@dataclass
class ChatMessage:
    """A single message in a chat conversation."""

    role: str  # "system", "user", or "assistant"
    content: str


@dataclass
class ChatSession:
    """Manages conversation history for a chat session."""

    system_prompt: str | None = None
    messages: list[ChatMessage] = field(default_factory=list)
    # Each entry pairs the assistant's tool_calls with their results for one turn.
    tool_turns: list[dict[str, Any]] = field(default_factory=list)
    project_root: Path | None = None
    _timeline: list[ChatMessage | dict[str, Any]] = field(
        default_factory=list, init=False, repr=False, compare=False
    )

    def _sync_timeline(self) -> list[ChatMessage | dict[str, Any]]:
        """Reconcile direct list edits, keeping known entries in order."""
        entries = [*self.messages, *self.tool_turns]
        remaining = Counter(map(id, entries))
        timeline = []
        for entry in self._timeline:
            if remaining[id(entry)]:
                timeline.append(entry)
                remaining[id(entry)] -= 1
        # Without recorded ordering, keep the legacy messages-before-tools order.
        for entry in entries:
            if remaining[id(entry)]:
                timeline.append(entry)
                remaining[id(entry)] -= 1
        self._timeline = timeline
        return timeline

    def add_user_message(self, content: str) -> None:
        """Add a user message to the conversation."""
        self._add_message(ChatMessage(role="user", content=content))

    def add_assistant_message(self, content: str) -> None:
        """Add an assistant response to the conversation."""
        self._add_message(ChatMessage(role="assistant", content=content))

    def _add_message(self, message: ChatMessage) -> None:
        self._sync_timeline().append(message)
        self.messages.append(message)

    def add_tool_turn(
        self,
        tool_calls: list[dict[str, Any]],
        results: list[tuple[str, dict[str, Any], str]],
    ) -> None:
        """Record one round of tool calls and their results."""
        turn = {
            "calls": tool_calls,
            "results": [
                {
                    "tool_name": name,
                    "tool_use_id": inp.get("id", "unknown"),
                    "content": content,
                }
                for name, inp, content in results
            ],
        }
        self._sync_timeline().append(turn)
        self.tool_turns.append(turn)

    def clear(self) -> None:
        """Clear conversation history (keeps system prompt)."""
        self.messages.clear()
        self.tool_turns.clear()
        self._timeline.clear()

    def to_anthropic_messages(self) -> list[dict[str, Any]]:
        """Convert messages to Anthropic API format."""
        msgs: list[dict[str, Any]] = []
        for turn in self._sync_timeline():
            if isinstance(turn, ChatMessage):
                if turn.role in ("user", "assistant"):
                    msgs.append({"role": turn.role, "content": turn.content})
                continue
            # Assistant message containing the tool_use blocks
            msgs.append(
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": tc["id"],
                            "name": tc["name"],
                            "input": json.loads(tc.get("arguments", "{}") or "{}"),
                        }
                        for tc in turn["calls"]
                    ],
                }
            )
            # User message containing the tool_result blocks
            msgs.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": r["tool_use_id"],
                            "content": r["content"],
                        }
                        for r in turn["results"]
                    ],
                }
            )
        return msgs

    def to_openai_messages(self) -> list[dict[str, Any]]:
        """Convert messages to OpenAI API format."""
        msgs: list[dict[str, Any]] = []
        if self.system_prompt:
            msgs.append({"role": "system", "content": self.system_prompt})
        for turn in self._sync_timeline():
            if isinstance(turn, ChatMessage):
                if turn.role in ("user", "assistant"):
                    msgs.append({"role": turn.role, "content": turn.content})
                continue
            # Assistant message with tool_calls array
            msgs.append(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": tc["id"],
                            "type": "function",
                            "function": {
                                "name": tc["name"],
                                "arguments": tc.get("arguments", "{}") or "{}",
                            },
                        }
                        for tc in turn["calls"]
                    ],
                }
            )
            # One tool message per result
            for r in turn["results"]:
                msgs.append(
                    {
                        "role": "tool",
                        "tool_call_id": r["tool_use_id"],
                        "name": r["tool_name"],
                        "content": r["content"],
                    }
                )
        return msgs


async def stream_response(
    session: ChatSession,
    provider: str,
    provider_config: ProviderConfig,
    model: str | None = None,
) -> AsyncGenerator[str | dict, None]:
    """Stream a response from the specified provider with tool support.

    Handles the full conversation loop: if the model calls tools,
    executes them and continues streaming the response.

    Args:
        session: The current chat session with message history.
        provider: Provider name ('anthropic' or 'openai').
        provider_config: Configuration for the provider (API key, etc.).
        model: Model to use. Falls back to provider_config.model if None.

    Yields:
        Text chunks (str) or file event dicts like
        {"event": "file_written", "path": "..."}.
    """
    target_model = model or provider_config.model
    max_tool_turns = 20

    for iteration in range(max_tool_turns):
        is_last = iteration == max_tool_turns - 1
        # First turn: force any tool to prevent plain-text-only responses.
        # Last turn: force answer() so the loop always terminates with a reply.
        if is_last:
            force_tool: bool | str = "answer"
        elif iteration == 0:
            force_tool = True
        else:
            force_tool = False

        if provider == "anthropic":
            text, tool_calls = await _stream_anthropic_with_tools(
                session, provider_config.api_key, target_model, force_tool=force_tool
            )
        else:
            text, tool_calls = await _stream_openai_with_tools(
                session,
                provider_config.api_key,
                target_model,
                provider_config.base_url,
                force_tool=force_tool,
            )

        # Fallback: provider ignored forced tool_choice and returned plain text.
        if not tool_calls:
            if text:
                yield text
            break

        results = []
        answer_content: str | None = None

        for tool_call in tool_calls:
            tool_name = tool_call.get("name", "")
            if tool_name == "answer":
                try:
                    args = json.loads(tool_call.get("arguments", "{}") or "{}")
                except json.JSONDecodeError:
                    args = {}
                answer_content = args.get("content", "")
                results.append((tool_name, tool_call, json.dumps({"success": True})))
            else:
                yield {"event": "tool_call", "name": tool_name}
                result = execute_tool(tool_call, session.project_root)
                results.append((tool_name, tool_call, result))
                if tool_name in ("write_file", "move"):
                    try:
                        args = json.loads(tool_call.get("arguments", "{}"))
                    except json.JSONDecodeError:
                        args = {}
                    path = (
                        args.get("destination")
                        if tool_name == "move"
                        else args.get("filepath")
                    )
                    if path:
                        yield {"event": "file_written", "path": path}

        session.add_tool_turn(tool_calls, results)

        if answer_content is not None:
            yield answer_content
            break


async def _stream_anthropic_with_tools(
    session: ChatSession,
    api_key: str,
    model: str,
    force_tool: bool | str = False,
) -> tuple[str, list[dict[str, Any]]]:
    """Stream from Anthropic API with tool support.

    Returns (text, tool_calls) tuple.
    """
    tool_calls: list[dict[str, Any]] = []
    full_text = ""

    kwargs: dict = {
        "model": model,
        "max_tokens": _max_tokens_for_model(model),
        "messages": session.to_anthropic_messages(),
        "tools": TOOLS,
    }
    if session.system_prompt:
        kwargs["system"] = session.system_prompt
    if force_tool is True:
        kwargs["tool_choice"] = {"type": "any"}
    elif isinstance(force_tool, str):
        kwargs["tool_choice"] = {"type": "tool", "name": force_tool}

    pending_tool: dict[str, Any] | None = None

    # Nested with: inner stream context depends on the outer client.
    async with anthropic.AsyncAnthropic(api_key=api_key) as client:  # noqa: SIM117
        async with client.messages.stream(**kwargs) as stream:
            async for event in stream:
                if event.type == "content_block_delta":
                    delta = getattr(event, "delta", None)
                    delta_type = getattr(delta, "type", None)
                    if delta_type == "text_delta":
                        full_text += getattr(delta, "text", "")
                    elif delta_type == "input_json_delta" and pending_tool is not None:
                        args_text = getattr(delta, "partial_json", "")
                        pending_tool["arguments"] = (
                            pending_tool.get("arguments", "") + args_text
                        )
                elif event.type == "content_block_start":
                    block = getattr(event, "content_block", None)
                    block_type = getattr(block, "type", None)
                    if block_type == "tool_use":
                        pending_tool = {
                            "id": getattr(block, "id", ""),
                            "name": getattr(block, "name", ""),
                            "arguments": "",
                        }
                elif event.type == "content_block_stop":
                    if pending_tool is not None:
                        tool_calls.append(pending_tool)
                        pending_tool = None
    return full_text, tool_calls


async def _stream_openai_with_tools(
    session: ChatSession,
    api_key: str,
    model: str,
    base_url: str | None = None,
    force_tool: bool | str = False,
) -> tuple[str, list[dict[str, Any]]]:
    """Stream from OpenAI API with tool support.

    Returns (text, tool_calls) tuple.
    """
    client_kwargs: dict = {"api_key": api_key}
    if base_url:
        client_kwargs["base_url"] = base_url
    pending_tools: dict[int, dict[str, Any]] = {}
    full_text = ""

    messages = session.to_openai_messages()
    if model in _NO_SYSTEM_ROLE_MODELS:
        # Merge system prompt into first user message
        if messages and messages[0]["role"] == "system":
            system_content = messages.pop(0)["content"]
            for msg in messages:
                if msg["role"] == "user":
                    msg["content"] = f"{system_content}\n\n{msg['content']}"
                    break
        # Strip any leading non-user messages (e.g. assistant greeting)
        while messages and messages[0]["role"] != "user":
            messages.pop(0)

    create_kwargs: dict = {
        "model": model,
        "messages": messages,
        "stream": True,
        "tools": TOOLS_OPENAI,
    }
    # Don't impose a max_tokens cap for proxy providers — they enforce their own limits.
    if not base_url:
        cap = _max_tokens_for_model(model)
        if _is_openai_reasoning_model(model):
            create_kwargs["max_completion_tokens"] = cap
        else:
            create_kwargs["max_tokens"] = cap
    if model in _DISABLE_THINKING_MODELS:
        create_kwargs["extra_body"] = {"thinking": {"type": "disabled"}}
    # Force tool use when requested (skip for models known to not support it).
    if model not in _NO_SYSTEM_ROLE_MODELS:
        if force_tool is True:
            create_kwargs["tool_choice"] = "required"
        elif isinstance(force_tool, str):
            create_kwargs["tool_choice"] = {
                "type": "function",
                "function": {"name": force_tool},
            }

    async with openai.AsyncOpenAI(**client_kwargs) as client:
        try:
            stream = await client.chat.completions.create(**create_kwargs)  # type: ignore[arg-type]
        except Exception:
            # Some providers reject forced tool_choice — retry without it.
            dropped = create_kwargs.pop("tool_choice", None)
            if dropped:
                logger.warning(
                    "Provider rejected tool_choice=%r for model %s; "
                    "retrying without constraint",
                    dropped,
                    model,
                )
            stream = await client.chat.completions.create(**create_kwargs)  # type: ignore[arg-type]

        async for chunk in stream:
            if chunk.choices and chunk.choices[0].delta:
                delta = chunk.choices[0].delta
                if delta.content:
                    full_text += delta.content
                if delta.tool_calls:
                    for tc in delta.tool_calls:
                        idx = tc.index
                        if idx not in pending_tools:
                            pending_tools[idx] = {"id": "", "name": "", "arguments": ""}
                        if tc.id:
                            pending_tools[idx]["id"] = tc.id
                        if tc.function and tc.function.name:
                            pending_tools[idx]["name"] = tc.function.name
                        if tc.function and tc.function.arguments:
                            pending_tools[idx]["arguments"] += tc.function.arguments

    return full_text, list(pending_tools.values())


def execute_tool(tool_call: dict[str, Any], project_root: Path | None) -> str:
    """Execute a tool call and return the result as a string."""
    tool_name = tool_call.get("name", "")
    if tool_name == "write_file":
        return _tool_write_file(tool_call, project_root)
    elif tool_name == "read_file":
        return _tool_read_file(tool_call, project_root)
    elif tool_name == "list_dir":
        return _tool_list_dir(tool_call, project_root)
    elif tool_name == "mkdir":
        return _tool_mkdir(tool_call, project_root)
    elif tool_name == "remove_file":
        return _tool_remove_file(tool_call, project_root)
    elif tool_name == "remove_dir":
        return _tool_remove_dir(tool_call, project_root)
    elif tool_name == "move":
        return _tool_move(tool_call, project_root)
    return f"Error: Unknown tool '{tool_name}'"


class PathTraversalError(Exception):
    """Raised when a resolved path escapes the project root."""


def _resolve_path(filepath: str, project_root: Path | None) -> Path:
    """Resolve a filepath relative to project root.

    Raises PathTraversalError if the resolved path escapes the project root,
    preventing directory-traversal attacks via AI tool calls.
    """
    if project_root is None:
        project_root = Path.cwd()
    resolved = (project_root / filepath).resolve()
    try:
        resolved.relative_to(project_root.resolve())
    except ValueError as exc:
        raise PathTraversalError(
            f"Access denied: path '{filepath}' resolves outside the project root"
        ) from exc
    return resolved


def _tool_write_file(tool_call: dict[str, Any], project_root: Path | None) -> str:
    """Execute write_file tool."""
    try:
        args = json.loads(tool_call.get("arguments", "{}"))
    except json.JSONDecodeError:
        args = {}

    filepath = args.get("filepath", "")
    content = args.get("content", "")
    if not filepath:
        return "Error: filepath is required"

    try:
        path = _resolve_path(filepath, project_root)
    except PathTraversalError as e:
        return f"Error: {e}"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return f"OK: wrote {len(content)} bytes to {filepath}"
    except Exception as e:
        return f"Error: {e}"


def _tool_read_file(tool_call: dict[str, Any], project_root: Path | None) -> str:
    """Execute read_file tool."""
    try:
        args = json.loads(tool_call.get("arguments", "{}"))
    except json.JSONDecodeError:
        args = {}

    filepath = args.get("filepath", "")
    if not filepath:
        return "Error: filepath is required"

    try:
        path = _resolve_path(filepath, project_root)
    except PathTraversalError as e:
        return f"Error: {e}"
    try:
        content = path.read_text(encoding="utf-8")
        max_len = 100000
        if len(content) > max_len:
            content = content[:max_len] + (
                f"\n... (truncated: true, showed {max_len} of {len(content)} "
                "total bytes — use read_file with start_line/end_line to read "
                "a specific range)"
            )
        return content
    except Exception as e:
        return f"Error: {e}"


def _tool_list_dir(tool_call: dict[str, Any], project_root: Path | None) -> str:
    """Execute list_dir tool."""
    try:
        args = json.loads(tool_call.get("arguments", "{}"))
    except json.JSONDecodeError:
        args = {}

    directory = args.get("directory", "")
    if not directory:
        directory = "."

    try:
        path = _resolve_path(directory, project_root)
    except PathTraversalError as e:
        return f"Error: {e}"
    try:
        if not path.is_dir():
            return f"Error: {directory} is not a directory"
        entries = sorted(path.iterdir(), key=lambda p: (not p.is_dir(), p.name))
        lines = [f"{'d' if p.is_dir() else 'f'} {p.name}" for p in entries]
        return "\n".join(lines)
    except Exception as e:
        return f"Error: {e}"


def _tool_mkdir(tool_call: dict[str, Any], project_root: Path | None) -> str:
    """Execute mkdir tool."""
    try:
        args = json.loads(tool_call.get("arguments", "{}"))
    except json.JSONDecodeError:
        args = {}

    dir_path = args.get("path", "")
    if not dir_path:
        return "Error: path is required"

    try:
        path = _resolve_path(dir_path, project_root)
    except PathTraversalError as e:
        return f"Error: {e}"
    try:
        path.mkdir(parents=True, exist_ok=True)
        return f"OK: created directory {dir_path}"
    except Exception as e:
        return f"Error: {e}"


def _tool_remove_file(tool_call: dict[str, Any], project_root: Path | None) -> str:
    """Execute remove_file tool."""
    try:
        args = json.loads(tool_call.get("arguments", "{}"))
    except json.JSONDecodeError:
        args = {}

    filepath = args.get("filepath", "")
    if not filepath:
        return "Error: filepath is required"

    try:
        path = _resolve_path(filepath, project_root)
    except PathTraversalError as e:
        return f"Error: {e}"
    try:
        path.unlink()
        return f"OK: removed {filepath}"
    except Exception as e:
        return f"Error: {e}"


def _tool_remove_dir(tool_call: dict[str, Any], project_root: Path | None) -> str:
    """Execute remove_dir tool."""
    import shutil

    try:
        args = json.loads(tool_call.get("arguments", "{}"))
    except json.JSONDecodeError:
        args = {}

    dir_path = args.get("path", "")
    confirmed = args.get("confirmed", False)
    if not dir_path:
        return "Error: path is required"

    try:
        path = _resolve_path(dir_path, project_root)
    except PathTraversalError as e:
        return f"Error: {e}"
    if not path.is_dir():
        return f"Error: {dir_path} is not a directory"

    contents = list(path.iterdir())
    if contents and not confirmed:
        count = len(contents)
        item_str = "1 item" if count == 1 else f"{count} items"
        return (
            f"CONFIRM_REQUIRED: The '{dir_path}' folder contains {item_str}. "
            "Are you sure you want to delete this folder and all its contents? "
            "(If yes, call remove_dir again with confirmed=true.)"
        )

    try:
        shutil.rmtree(path)
        return f"OK: removed directory {dir_path}"
    except Exception as e:
        return f"Error: {e}"


def _tool_move(tool_call: dict[str, Any], project_root: Path | None) -> str:
    """Execute move tool."""
    import shutil

    try:
        args = json.loads(tool_call.get("arguments", "{}"))
    except json.JSONDecodeError:
        args = {}

    source = args.get("source", "")
    destination = args.get("destination", "")
    if not source or not destination:
        return "Error: source and destination are required"

    try:
        src_path = _resolve_path(source, project_root)
        dst_path = _resolve_path(destination, project_root)
    except PathTraversalError as e:
        return f"Error: {e}"
    try:
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src_path), str(dst_path))
        return f"OK: moved {source} to {destination}"
    except Exception as e:
        return f"Error: {e}"


async def get_response(
    session: ChatSession,
    provider: str,
    provider_config: ProviderConfig,
    model: str | None = None,
) -> str:
    """Get a complete (non-streaming) response from the specified provider.

    Args:
        session: The current chat session with message history.
        provider: Provider name ('anthropic' or 'openai').
        provider_config: Configuration for the provider.
        model: Model to use. Falls back to provider_config.model if None.

    Returns:
        The full response text.
    """
    chunks: list[str] = []
    async for chunk in stream_response(session, provider, provider_config, model):
        if isinstance(chunk, str):
            chunks.append(chunk)
    return "".join(chunks)


def get_response_sync(
    session: ChatSession,
    provider: str,
    provider_config: ProviderConfig,
    model: str | None = None,
) -> str:
    """Synchronous wrapper around get_response for non-async contexts."""
    return asyncio.run(get_response(session, provider, provider_config, model))
