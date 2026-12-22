import random
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from windows_mcp.desktop import placement as layout
from windows_mcp.desktop import independent_pointer as ptr
from windows_mcp.tools.review import Review


def test_nearest_matches_exhaustive_search():
    rng = random.Random(212)
    for _ in range(180):
        view = (-4, -3, 9, 8)
        w, h = rng.randrange(1, 15), rng.randrange(1, 13)
        x, y = rng.randrange(-9, 15), rng.randrange(-8, 15)
        avoid = [(a, b, a+3, b+4) for a, b in
                 [(rng.randrange(-5, 9), rng.randrange(-4, 8)) for _ in range(4)]]
        possible = [(i,j) for i in range(-4,9) for j in range(-3,8)
                    if layout.clear((i,j,i+w,j+h), view, avoid)]
        actual = layout.nearest(view, (0,0,w,h), (x,y), avoid)
        distance = lambda p: (p[0]-x)**2 + (p[1]-y)**2
        if possible:
            assert actual in possible and distance(actual) == min(map(distance, possible))
        else:
            assert actual is None


@pytest.mark.parametrize("avoid", [None, [], [[2,1,2,3]], [[0,False,1,2]], [[0,0,1,2]]*17])
def test_invalid_avoid(avoid):
    with pytest.raises(ValueError):
        layout.validate(dict(mode="place", fit=True, avoid=avoid))


def test_review(monkeypatch):
    r = Review()
    assert not r.note()
    r.update(dict(items=["layout","path"], seconds=50, batches=3))
    r.update(dict(checked=["path"]))
    assert "layout" in r.note() and "path" not in r.note() and "余1批" in r.note()
    with pytest.raises(ValueError):
        r.update(dict(checked=["missing"]))
    assert "layout" in r.note(release=True)
    assert not r.note()
    assert not r.advice("click_idx", "[STALE_INDEX] first")
    assert "CHANGE_METHOD" in r.advice("click_idx", "[STALE_INDEX] second")
    assert not r.advice("click_idx", None)


@pytest.mark.parametrize("mode", ["fit","exact","impossible","drift"])
def test_native_fit(monkeypatch, mode):
    obj = SimpleNamespace(IsEnabled=True, IsOffscreen=False, GetParentControl=lambda: None)
    rect = [20, 20, 100, 80]
    def shift(x,y,waitTime):
        if mode == "drift":
            x -= 1
        rect[:] = [x,y,x+80,y+60]
    move = SimpleNamespace(Move=Mock(side_effect=shift))
    monkeypatch.setattr(ptr,"_graphics",lambda *a: {"token":obj})
    monkeypatch.setattr(ptr,"_graphic_patterns",lambda obj: (move,None,None))
    monkeypatch.setattr(ptr,"_box",lambda obj: tuple(rect))
    monkeypatch.setattr(ptr,"guard",lambda *a: None)
    monkeypatch.setattr(ptr.uia,"ControlsAreSame",lambda *a: True)
    monkeypatch.setattr(ptr.win32gui,"GetWindowRect",lambda h: (0,0,200,100))
    avoid = [[0,0,121 if mode=="impossible" else 120,100]]
    def run():
        return ptr.graphic(Mock(),12,(25,25),"place","token",(180,20),lambda _:None,
                           fit=mode!="exact",avoid=avoid)
    if mode=="fit":
        result=run()
        assert result["clear"] and result["bounds"]==(120,20,200,80)
    else:
        reason = dict(impossible="NO_SPACE", exact="nearest", drift="RECHECK_TARGET")[mode]
        with pytest.raises(ptr.PointerStop, match=reason):
            run()
    assert move.Move.call_count == int(mode in ("fit","drift"))
