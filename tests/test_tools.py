import json

from fakes import InMemoryStore
from proactive_agent.memory import Memory, MemoryScope
from proactive_agent.tool_schemas import TOOL_SCHEMAS
from proactive_agent.tools import TOOLS, execute
from proactive_agent.turns import ToolCall


def make_memory(files: dict[str, str] | None = None) -> Memory:
    return Memory(MemoryScope("contoso", "demo"), InMemoryStore(files))


def run(name: str, args: dict | str, memory: Memory) -> str:
    arguments = args if isinstance(args, str) else json.dumps(args)
    return execute(ToolCall("c1", name, arguments), memory)


def test_every_declared_schema_has_a_handler_and_the_other_way_round():
    """hosted agent に宣言するツールと、worker が実行できるツールが食い違わない。"""
    assert TOOLS.keys() == TOOL_SCHEMAS.keys()


def test_read_write_list_round_trip():
    memory = make_memory()
    assert (
        run("memory_write", {"path": "notes/a.md", "content": "x"}, memory) == "notes/a.md を書いた"
    )
    assert run("memory_read", {"path": "notes/a.md"}, memory) == "x"
    assert json.loads(run("memory_list", {}, memory)) == ["notes/a.md"]


def test_denied_write_returns_the_reason_to_the_model():
    memory = make_memory({"contoso/demo/charter.md": "原本"})
    result = run("memory_write", {"path": "charter.md", "content": "x"}, memory)
    assert result.startswith("Error:")
    assert memory.read("charter.md") == "原本"


def test_path_outside_scope_returns_an_error_instead_of_raising():
    assert run("memory_read", {"path": "../x.md"}, make_memory()).startswith("Error:")


def test_missing_file_returns_an_error():
    assert run("memory_read", {"path": "nope.md"}, make_memory()).startswith("Error:")


def test_bad_arguments_return_an_error():
    memory = make_memory()
    assert run("memory_read", "not json", memory).startswith("Error:")
    assert run("memory_read", "[1]", memory).startswith("Error:")
    assert run("memory_read", {"path": 3}, memory).startswith("Error:")
    assert run("memory_write", {"path": "a.md"}, memory).startswith("Error:")


def test_unknown_tool_returns_an_error():
    assert run("send_message", {}, make_memory()).startswith("Error:")
