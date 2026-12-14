"""demo/eval/script.yaml が、利用者が確定したラベルの表（demo/eval/labels.md）と食い違わない。

ラベルは実行のあとで変えない。表と機械可読の写しが別々に動くと、測った結果の意味が変わってしまう。
"""

from pathlib import Path

import yaml

from fakes import REPO_ROOT

LABELS = REPO_ROOT / "demo" / "eval" / "labels.md"
SCRIPT = REPO_ROOT / "demo" / "eval" / "script.yaml"

HOW = {"本物": "real", "合成": "synthetic", "チャット": "chat"}


def table_rows(path: Path) -> list[list[str]]:
    """表の行。列は、番号、起こし方、イベント、Triage の正解、投稿すべきか、事実 / 備考。"""
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if line.startswith("|") and cells[0].isdigit():
            rows.append(cells)
    return rows


def script_items() -> list[dict]:
    return yaml.safe_load(SCRIPT.read_text(encoding="utf-8"))["items"]


def test_the_table_has_26_items_in_order():
    assert [int(r[0]) for r in table_rows(LABELS)] == list(range(1, 27))


def test_script_yaml_matches_every_cell_of_the_table():
    items = script_items()
    rows = table_rows(LABELS)
    assert len(items) == len(rows)
    for item, (number, how, event, triage, post, facts) in zip(items, rows, strict=True):
        label = f"項目 {number}"
        assert item["id"] == int(number), label
        assert item["how"] == HOW[how], label
        assert item["event"] == event, label
        assert item["facts"] == facts, label
        assert item["should_post"] is (post == "する"), label
        starred = triage.endswith("*")
        assert item.get("triage_star", False) is starred, label
        expected = "none" if triage.startswith("（") else triage.rstrip("*")
        assert item["triage"] == expected, label


def test_every_item_names_an_action_and_no_other_field_is_added():
    allowed = {"id", "how", "action", "event", "triage", "triage_star", "should_post", "facts"}
    for item in script_items():
        assert item["action"], item["id"]
        assert set(item) <= allowed, item["id"]
