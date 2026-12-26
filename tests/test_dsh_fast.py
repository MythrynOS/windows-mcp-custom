from unittest.mock import Mock
import pytest
from windows_mcp.tools import window_state as ws


@pytest.mark.parametrize("gap", ["none", "missing", "renamed", "pid", "duplicate", "expired"])
def test_continuous_identity(monkeypatch, gap):
    monkeypatch.setattr(ws, "_LAST_SURFACE", {7: 7})
    monkeypatch.setattr(ws, "_LAST_REVS", {7: 4})
    monkeypatch.setattr(ws, "_ACTION_HISTORY", ())
    monkeypatch.setattr(ws, "_CURRENT_ACTIONS", None)
    live = Mock(return_value=object())
    monkeypatch.setattr(ws, "named_action_target", live)
    for rev in range(-2 if gap == "expired" else 1, 5):
        middle = rev == 2
        pid = 9 if middle and gap == "pid" else 8
        monkeypatch.setattr(ws, "_get_window_pid", lambda h: pid)
        item = dict(type="Button", name="Save", enabled=True, key="rid:123")
        if middle and gap == "renamed":
            item["name"] = "Send"
        items = {rev + 10: item}
        if middle and gap == "missing":
            items.clear()
        if middle and gap == "duplicate":
            items[55] = dict(item, key="rid:234")
        ws._remember_actions(7, "app", rev, items, True)
    hit = ws.refreshed_button(7, "app", 11 if gap != "expired" else 8, 1 if gap != "expired" else -2)
    if gap == "none":
        assert hit == ("Save", live.return_value, 4)
        live.assert_called_once_with(7, "Button", "Save")
    else:
        assert hit is None
        live.assert_not_called()


def test_compact_switch(monkeypatch):
    for key in ("_LAST_SURFACE", "_LAST_REVS", "_LAST_SNAPSHOTS", "_LAST_LABELS", "_LAST_ELEMENTS"):
        monkeypatch.setattr(ws, key, {})
    for key in ("_LAST_HWND", "_REV_SEQ", "_ACTION_HISTORY", "_CURRENT_ACTIONS"):
        monkeypatch.setattr(ws, key, getattr(ws, key))
    monkeypatch.setattr(ws, "resolve_window_hwnd", lambda w: (7, "app", None))
    monkeypatch.setattr(ws, "get_window_capture_region", lambda w: None)
    monkeypatch.setattr(ws, "input_warning", lambda h: "[TEST_WARNING]")
    monkeypatch.setattr(ws.ctypes.windll.user32, "GetForegroundWindow", lambda: 7)
    monkeypatch.setattr(ws.ctypes.windll.user32, "IsIconic", lambda h: False)
    items = {i: dict(type="Edit" if i == 99 else "Text", name=str(i), key=str(i),
                     desc=f"item-{i}") for i in range(100)}
    monkeypatch.setattr(ws, "_extract_settled_tree", lambda *a, **k: (items, {}, None, True))
    small = ws.capture_window_state_text(diff=False, compact=True)[0]
    full = ws.capture_window_state_text(diff=False)[0]
    assert small.count("item-") == 16 and full.count("item-") == 100
    assert all(tag in small for tag in ("item-99", "[PARTIAL_SCAN]", "[TEST_WARNING]", "[COMPACT]"))
    assert len(ws._LAST_ELEMENTS[7]) == 100


def test_zh_startup_examples_parse():
    import json
    from pathlib import Path
    from windows_mcp.tools import batch
    zh = Path(batch.__file__).parents[1] / "language" / "zh.json"
    variant = json.loads(zh.read_text("utf8"))["variants"][0]
    assert "new_workbook" in variant["instructions"]
    lines = variant["tools"]["Batch"]["description"].splitlines()
    examples = [json.JSONDecoder().raw_decode(line[line.index('{"'):])[0]
                for line in lines if '{"steps"' in line or '{"window"' in line]
    assert len(examples) >= 4
    for example in examples:
        if "steps" in example:
            batch._validate_input_steps(batch._parse_steps(example["steps"]))


def test_click_alias_conflicts():
    from windows_mcp.tools import batch
    assert batch._parse_steps([dict(op="click_text", target="save")])[0]["text"] == "save"
    with pytest.raises(ValueError):
        batch._parse_steps([dict(op="click_text", target="save", text="cancel")])


def test_new_workbook_rejects_late_launch():
    from windows_mcp.tools import batch
    with pytest.raises(ValueError):
        batch._validate_input_steps([dict(op="wait"), dict(op="new_workbook")])
