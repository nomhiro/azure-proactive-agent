import pytest

from fakes import InMemoryStore
from proactive_agent.memory import Memory, MemoryAccessError, MemoryScope


def make_memory(files: dict[str, str] | None = None, project: str = "demo") -> Memory:
    return Memory(MemoryScope("contoso", project), InMemoryStore(files))


def test_read_returns_file_inside_project_scope():
    memory = make_memory({"contoso/demo/charter.md": "目的", "contoso/other/charter.md": "別"})
    assert memory.read("charter.md") == "目的"


def test_read_missing_file_returns_none():
    assert make_memory().read("notes/x.md") is None


@pytest.mark.parametrize(
    "path",
    [
        "/etc/passwd",
        "../other/charter.md",
        "notes/../../other/charter.md",
        "notes/./a.md",
        "notes//a.md",
        "notes\\a.md",
        "C:/Windows/x.md",
        "C:\\Windows\\x.md",
        "",
        "a\x00b.md",
        "x" * 300,
    ],
)
def test_paths_leaving_the_scope_are_rejected_for_read_and_write(path: str):
    """絶対パス、.. 、バックスラッシュ、ドライブ指定などは読めも書けもしない。"""
    memory = make_memory()
    with pytest.raises(MemoryAccessError):
        memory.read(path)
    with pytest.raises(MemoryAccessError):
        memory.write(path, "x")


@pytest.mark.parametrize("path", ["charter.md", "Charter.md", "CHARTER.MD"])
def test_charter_cannot_be_written(path: str):
    memory = make_memory({"contoso/demo/charter.md": "原本"})
    with pytest.raises(MemoryAccessError):
        memory.write(path, "改ざん")
    assert memory.read("charter.md") == "原本"


def test_other_files_can_be_written_and_read_back():
    memory = make_memory()
    memory.write("notes/a.md", "決めたこと")
    assert memory.read("notes/a.md") == "決めたこと"


def test_a_project_cannot_read_what_another_project_wrote():
    store = InMemoryStore()
    Memory(MemoryScope("contoso", "a"), store).write("notes/n.md", "A のメモ")
    assert Memory(MemoryScope("contoso", "a"), store).read("notes/n.md") == "A のメモ"
    assert Memory(MemoryScope("contoso", "b"), store).read("notes/n.md") is None


def test_oversized_content_is_rejected():
    with pytest.raises(MemoryAccessError):
        make_memory().write("notes/big.md", "x" * (64 * 1024 + 1))


def test_list_returns_relative_paths_inside_scope_only():
    memory = make_memory(
        {
            "contoso/demo/charter.md": "",
            "contoso/demo/notes/b.md": "",
            "contoso/demo/notes/a.md": "",
            "contoso/other/notes/z.md": "",
        }
    )
    assert memory.list() == ["charter.md", "notes/a.md", "notes/b.md"]
    assert memory.list("notes/") == ["notes/a.md", "notes/b.md"]


def test_list_cannot_name_a_directory_outside_scope():
    with pytest.raises(MemoryAccessError):
        make_memory().list("../other")


@pytest.mark.parametrize("bad", ["a/b", "..", "", ".x", "x y", "a\\b"])
def test_tenant_and_project_ids_cannot_carry_separators(bad: str):
    with pytest.raises(MemoryAccessError):
        MemoryScope(bad, "demo")
    with pytest.raises(MemoryAccessError):
        MemoryScope("contoso", bad)
