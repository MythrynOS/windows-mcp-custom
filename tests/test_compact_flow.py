"""Short steps and local risk boundaries use the existing Batch validators."""
import pytest

from windows_mcp.tools import batch
from windows_mcp.tools.compact import boundaries, expand


@pytest.mark.parametrize("line", ["", "key", "key alt+f,", "key ctrl+a enter", "key x\nkey y",
                                  "go Button", "go  Text ok", "see Text ", "type hello",
                                  "go Button label\x00", "resume ", "next "])
def test_invalid_short_line(line):
    with pytest.raises(ValueError):
        expand(line)


def test_exact_expansion():
    raw = ["key alt+f,a", "go TabItem General", "see Text A B,C", "next Button Done"]
    steps = batch._parse_steps([expand(line) for line in raw])
    batch._validate_input_steps(steps)
    assert steps == [
        dict(op="shortcut", shortcut=["alt+f", "a"]),
        dict(op="activate", role="TabItem", text="General"),
        dict(op="verify", role="Text", text="A B,C"),
        dict(op="prefetch", role="Button", text="Done"),
    ]
    assert expand("resume abcd") == dict(op="resume", ticket="abcd")


def test_validator_rejects_bad_tail_before_dispatch():
    for line in ("key " + ",".join(["a"] * 17), "go Fake Nope", "key invalid_key_name"):
        with pytest.raises(ValueError):
            batch._validate_input_steps([expand("key ctrl+tab"), expand(line)])


def test_risk_boundary_does_not_split_sequences():
    unit = expand("key down")
    assert list(boundaries([unit] * 17)) == [9, 17]
    steps = [expand("key ctrl+tab"), expand("go TabItem A"), expand("see Text Ready"),
             expand("key alt+f,a"), expand("key down")]
    assert list(boundaries(steps)) == [2, 3, 5]
    assert list(boundaries([unit, dict(unit, window="Dialog"), unit])) == [2, 3]
