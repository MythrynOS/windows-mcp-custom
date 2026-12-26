from types import SimpleNamespace as NS
from unittest.mock import Mock,AsyncMock
import pytest
from windows_mcp.desktop import independent_pointer as pt
from windows_mcp.desktop.control import ControlCoordinator
from windows_mcp.tools.control_notifications import ControlToolGate

@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["Batch","WindowState","Screenshot"])
async def test_after_esc(name):
 o=ControlCoordinator()
 o.enabled=o.cooperative=o.esc_paused=True
 o._state="ready"
 o._last_physical_event=o._last_user=0
 gate=ControlToolGate(o,Mock())
 ctx=NS(message=NS(name=name,arguments={"steps":[{"op":"click"}]}))
 nxt=AsyncMock()
 with pytest.raises(Exception,match="ESC_ABORT"):
    await gate.on_call_tool(ctx,nxt)
 o.after_cancel_input=True
 o._pressed.add(27)
 o.new_task_after_cancel(0,None)
 assert o.esc_paused
 o._pressed.clear()
 o.enabled=False # isolate gate from real hooks
 await gate.on_call_tool(ctx,nxt)
 assert not o.esc_paused and nxt.await_count==1

def test_console(monkeypatch):
 for fn,val in [("foreground",42),("console_at",65),("_guest_focus",True),("guard",None),("transient_click",None),("_sleep_guard",None)]:
    monkeypatch.setattr(pt,fn,Mock(return_value=val))
 d=Mock()
 def send(text):return pt.console_text(d,Mock(),42,65,10,10,text,0)
 assert "UNVERIFIED" in send("Hi 7+!")
 assert [c.args[0] for c in d.shortcut.call_args_list]==["shift+h","i","space","7","shift+=","shift+1"]
 pt._guest_focus.return_value=False
 with pytest.raises(pt.PointerStop):send("abc")
 with pytest.raises(pt.PointerStop):send("a\\nb")
 assert d.shortcut.call_count==6

def test_hover(monkeypatch):
    for fn in ("_assert_transient_safe","_sleep_guard"):
        monkeypatch.setattr(pt,fn,Mock())
    for fn in ("AbsoluteMouseEvent","Click","SetCursorPos","GetCursorPos"):
        monkeypatch.setattr(pt.uia,fn,Mock(return_value=(25,26)))
    pt.transient_click(Mock(),3,5,6,clicks=0)
    pt.uia.Click.assert_not_called()
    pt.uia.SetCursorPos.assert_called_with(25,26)

def test_console_identity(monkeypatch):
    import psutil
    monkeypatch.setattr(pt.win32gui,"WindowFromPoint",lambda xy:10)
    monkeypatch.setattr(pt.win32gui,"GetAncestor",lambda h,n:1)
    monkeypatch.setattr(pt.win32gui,"GetClassName",lambda h:"MKSEmbedded")
    monkeypatch.setattr(pt,"_hwnd_pid",lambda h:123)
    monkeypatch.setattr(psutil,"Process",lambda pid:NS(name=lambda:"vmware.exe"))
    assert pt.console_at(1,12,24)==10
    assert not pt.console_at(2,12,24)
    monkeypatch.setattr(psutil,"Process",lambda pid:NS(name=lambda:"other.exe"))
    assert not pt.console_at(1,12,24)


def test_child_access(monkeypatch):
    monkeypatch.setattr(pt, "input_warning", lambda h: "[UIPI] targetIL=16384" if h == 12 else "")
    pt.check_child_access(11)
    with pytest.raises(pt.PointerStop, match="CHILD_ACCESS.*16384"):
        pt.check_child_access(12)
