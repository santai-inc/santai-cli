import pytest

from santai_cli.core.chat import ChatMessage, ChatSession


@pytest.mark.parametrize("provider", ["anthropic", "openai"])
def test_multi_turn_tool_history_is_chronological(provider: str) -> None:
    session = ChatSession(system_prompt="Instructions")
    expected = [{"role": "system", "content": "Instructions"}]
    if provider == "anthropic":
        expected = []

    for number in (1, 2):
        prompt = f"Prompt {number}"
        reply = f"Reply {number}"
        call_id = f"call_{number}"
        call = {"id": call_id, "name": "read_file", "arguments": '{"filepath":"a.txt"}'}
        session.add_user_message(prompt)
        session.add_tool_turn([call], [("read_file", call, "file content")])
        session.add_assistant_message(reply)

        expected.append({"role": "user", "content": prompt})
        if provider == "anthropic":
            expected += [
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": call_id,
                            "name": "read_file",
                            "input": {"filepath": "a.txt"},
                        }
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": call_id,
                            "content": "file content",
                        }
                    ],
                },
            ]
        else:
            expected += [
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "arguments": call["arguments"],
                            },
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "name": "read_file",
                    "content": "file content",
                },
            ]
        expected.append({"role": "assistant", "content": reply})

    serialize = (
        session.to_anthropic_messages
        if provider == "anthropic"
        else session.to_openai_messages
    )
    assert serialize() == expected
    assert [message.content for message in session.messages] == [
        "Prompt 1",
        "Reply 1",
        "Prompt 2",
        "Reply 2",
    ]
    assert len(session.tool_turns) == 2


def test_direct_history_edits_and_clear() -> None:
    initial = ChatMessage("user", "Read a.txt")
    messages = [initial]
    tool_turns = []
    session = ChatSession(
        system_prompt="Instructions", messages=messages, tool_turns=tool_turns
    )
    session.to_openai_messages()

    call = {"id": "call_1", "name": "read_file"}
    tool_turns.append(
        {
            "calls": [call],
            "results": [
                {"tool_name": "read_file", "tool_use_id": "call_1", "content": "text"}
            ],
        }
    )
    session.add_assistant_message("Done")
    messages.append(initial)
    session.add_user_message("Failed prompt")
    messages.pop()  # CLI and TUI roll back the user message on error.

    assert [m["content"] for m in session.to_openai_messages()] == [
        "Instructions",
        "Read a.txt",
        None,
        "text",
        "Done",
        "Read a.txt",
    ]
    session.clear()
    assert messages == tool_turns == []
    assert session.to_anthropic_messages() == []
    assert session.to_openai_messages() == [
        {"role": "system", "content": "Instructions"}
    ]
