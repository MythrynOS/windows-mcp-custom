#!/usr/bin/env python3
"""linux-desktop-mcp 自测：只读链路全过（截图/OCR/状态/模板/急停/签名自愈）。
不点击、不敲键 —— 物理输入的真机验证单独做，避免打扰当前桌面。
用法: uv run python selftest.py
"""

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "src"))
from linux_mcp import a11y, batch, calc, clipboard, dstate, estop, input as inp, ocr, session, template, user_activity, x11socket  # noqa: E402
from linux_mcp.screen import shoot  # noqa: E402

results = []


def check(name: str, fn):
    try:
        detail = fn()
        results.append((name, True, detail))
    except Exception as exc:  # noqa: BLE001
        results.append((name, False, f"{type(exc).__name__}: {exc}"))


check("Wayland 虚拟输入就绪（vptr + wtype）", lambda: inp.socket_ok() and inp._wayland_display())
check("Hyprland 状态可读", lambda: f"{dstate.state(max_windows=3)['count']} 个映射窗口")


def _stale_sig_selfheal():
    old = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    try:
        os.environ["HYPRLAND_INSTANCE_SIGNATURE"] = "stale-signature-for-selftest"
        live = dstate.hyprland_sig()
        assert live and live != "stale-signature-for-selftest", "未回退到存活实例"
        s = dstate.state(max_windows=2)
        assert s.get("count", 0) > 0, f"状态读取失败: {s}"
        return f"旧签名自动回退到 {live[:12]}…，窗口 {s['count']}"
    finally:
        if old is None:
            os.environ.pop("HYPRLAND_INSTANCE_SIGNATURE", None)
        else:
            os.environ["HYPRLAND_INSTANCE_SIGNATURE"] = old


check("Hyprland 旧签名自愈", _stale_sig_selfheal)
check("grim 截屏", lambda: shoot())
shot = None


def _ocr_all():
    global shot
    shot = shoot()
    lines = ocr.ocr_lines(shot)
    return f"{len(lines)} 行文字, langs={ocr._langs()}"


check("tesseract OCR（整屏）", _ocr_all)


def _find():
    lines = ocr.ocr_lines(shot)
    if not lines:
        return "整屏无文字可定位（空桌面也算通过）"
    # 从长到短尝试：当前屏幕上最长行常是混合中英文且 OCR 本身有噪声，回查分数可能 <0.9；
    # 取第一条能稳定回查（score>=0.9）的行，仍然验证整屏 OCR→定位闭环。
    for cand in sorted(lines, key=lambda d: -len(d["text"])):
        hit = ocr.find_text(cand["text"], png_path=shot)
        if hit and hit.score >= 0.9:
            return f"定位 {hit.text[:30]!r} @ ({hit.x},{hit.y}) score={hit.score}"
    raise AssertionError(f"回查失败（最高分不足 0.9）: {lines[0]['text'][:40]!r}")


check("文字定位回查（OCR→定位闭环）", _find)


def _template_roundtrip():
    # 固定截取主显示器一块区域，动态选有文字纹理的子区域（多显示器/离屏输出存在时也稳定）
    from PIL import Image
    probe_shot = shoot("0,0,1280,720")
    W, H = Image.open(probe_shot).size
    lines = ocr.ocr_lines(probe_shot)
    region = [300, 300, 480, 380]
    for ln in sorted(lines, key=lambda d: -len(d["text"])):
        l, t = int(ln["left"]), int(ln["top"])
        w, h = int(ln["w"]), int(ln["h"])
        if 60 <= w <= 460 and 10 <= h <= 80:
            region = [max(0, l - 12), max(0, t - 8),
                      min(W, l + w + 12), min(H, t + h + 8)]
            if region[2] > region[0] and region[3] > region[1]:
                break
    info = template.capture("selftest", region)
    m = template.wait_match({"name": "selftest", "region": region,
                             "threshold": 0.9, "timeout": 2})
    assert m["score"] >= 0.9, m
    return f"{info['width']}x{info['height']} score={m['score']} {m['elapsed_ms']}ms"


check("模板匹配（内存模板）", _template_roundtrip)


def _estop_overhead():
    estop.watcher.arm()
    t = time.perf_counter()
    estop.watcher.disarm()
    ms = (time.perf_counter() - t) * 1000
    assert ms < 100, f"disarm 过慢: {ms:.1f}ms"
    return f"arm/disarm {ms:.1f}ms"


check("Esc 急停守望开销", _estop_overhead)


def _batch_pacing():
    t = time.perf_counter()
    r = batch.run([{"op": "sleep", "ms": 30}, {"op": "sleep", "ms": 30}], state_mode="none")
    ms = (time.perf_counter() - t) * 1000
    assert r.get("ok"), r
    assert ms >= 30 + 30 + 80, f"步间节拍缺失: {ms:.1f}ms"
    return f"两步 sleep 实测 {ms:.1f}ms（含步间节奏）"


check("Batch 步间节拍", _batch_pacing)


def _ocr_wordbox_precision():
    line = {
        "text": "删除 取消", "left": 100, "top": 200, "w": 560, "h": 30, "conf": 99,
        "words": [
            {"t": "删除", "x": 100, "y": 200, "w": 40, "h": 30, "conf": 99},
            {"t": "取消", "x": 560, "y": 200, "w": 40, "h": 30, "conf": 99},
        ],
    }
    hits = ocr._match_line(line, ocr._normalize_text("删除"), 0.55, False)
    assert hits, "未命中 删除"
    c = hits[0]
    assert abs(c["x"] - 120) <= 2, f"词盒中心错误: {c}"
    assert abs(c["x"] - 380) > 100, f"仍点整行中心: {c}"
    line2 = {
        "text": "ALPHA BETA GAMMA", "left": 100, "top": 300, "w": 700, "h": 30, "conf": 99,
        "words": [
            {"t": "ALPHA", "x": 100, "y": 300, "w": 60, "h": 30, "conf": 99},
            {"t": "BETA", "x": 500, "y": 300, "w": 50, "h": 30, "conf": 99},
            {"t": "GAMMA", "x": 700, "y": 300, "w": 60, "h": 30, "conf": 99},
        ],
    }
    h2 = ocr._match_line(line2, ocr._normalize_text("BETA"), 0.55, False)
    assert h2 and abs(h2[0]["x"] - 525) <= 2, f"英文词盒中心错误: {h2}"
    return f"删除中心 x={c['x']}（整行中心 380），BETA 中心 x={h2[0]['x']}"


check("OCR 词盒精确子串（非整行中心）", _ocr_wordbox_precision)


def _a11y_frame_only_quality():
    shallow = a11y._quality({"ok": True, "lines": [
        {"role": "frame", "text": "窗口标题", "left": 0, "top": 0, "w": 1000, "h": 800},
    ]})
    assert shallow["usable"] is False and shallow["tree"] == "frame-only", shallow
    rich = a11y._quality({"ok": True, "lines": [
        {"role": "frame", "text": "窗口标题", "left": 0, "top": 0, "w": 1000, "h": 800},
        {"role": "push button", "text": "发送", "left": 10, "top": 10, "w": 60, "h": 30},
    ]})
    assert rich["usable"] is True and rich["tree"] == "content", rich
    return "frame-only 判不可用（自动回退 OCR），内容节点判可用"


check("a11y frame-only 判据", _a11y_frame_only_quality)


def _batch_normalize_v151():
    sc = batch._normalize({"op": "shortcut", "keys": "ctrl+l, enter"})
    assert sc["op"] == "shortcut" and sc["keys"] == ["ctrl+l", "enter"], sc
    tp = batch._normalize({"op": "type", "text": "hi"})
    assert tp["method"] == "auto", tp
    vc = batch._normalize({"op": "visual_click", "target": "发送"})
    assert vc["refine"] is True and vc["verify"] is False, vc
    dc = batch._normalize({"op": "double_click", "loc": [1, 2]})
    assert dc["op"] == "click" and dc["count"] == 2, dc
    return "shortcut keys / type auto / visual refine=True / double_click"


check("Batch 1.5.1 归一化", _batch_normalize_v151)

def _key_sequences_v152():
    assert inp._key_sequence("ctrl+shift+k") == [
        "29:1", "42:1", "37:1", "37:0", "42:0", "29:0"], inp._key_sequence("ctrl+shift+k")
    assert inp._key_sequence("ctrl+plus") == [
        "29:1", "42:1", "13:1", "13:0", "42:0", "29:0"], inp._key_sequence("ctrl+plus")
    assert inp._key_sequence("ctrl++") == inp._key_sequence("ctrl+plus")
    assert inp._key_sequence("f5") == ["63:1", "63:0"], inp._key_sequence("f5")
    assert inp._key_sequence("shift+tab") == ["42:1", "15:1", "15:0", "42:0"]
    return "ctrl+shift+k / ctrl+plus(ctrl++) / f5 / shift+tab 序列与逆序松键正确"


check("键盘序列（移位符号/F键/逆序松键）", _key_sequences_v152)


def _wtype_modifier_release_v156():
    assert inp._wtype_args("ctrl+shift+k") == [
        "-M", "ctrl", "-M", "shift", "-k", "k", "-m", "shift", "-m", "ctrl"
    ], inp._wtype_args("ctrl+shift+k")
    assert inp._wtype_args("Return") == ["-k", "Return"], inp._wtype_args("Return")
    assert inp.PASTE_MODIFIERS["ctrl"] == ["-M", "ctrl", "-k", "v", "-m", "ctrl"]
    assert inp.PASTE_MODIFIERS["ctrl_shift"] == [
        "-M", "ctrl", "-M", "shift", "-k", "v", "-m", "shift", "-m", "ctrl"
    ]
    assert inp.PASTE_MODIFIERS["shift_insert"] == [
        "-M", "shift", "-k", "Insert", "-m", "shift"
    ]
    tp = batch._normalize({"op": "type", "text": "hi"})
    assert "modifier" not in tp, tp
    pp = batch._normalize({"op": "paste", "text": "hi"})
    assert "modifier" not in pp, pp
    orig = inp._active_window_class
    try:
        inp._active_window_class = lambda: "foot"
        assert inp._default_paste_modifier() == "ctrl_shift"
        inp._active_window_class = lambda: "xterm"
        assert inp._default_paste_modifier() == "shift_insert"
        inp._active_window_class = lambda: "capy"
        assert inp._default_paste_modifier() == "ctrl"
        assert inp._resolve_paste_modifier("ctrl") == "ctrl"
        inp._active_window_class = lambda: "foot"
        assert inp._resolve_paste_modifier("shift_insert") == "shift_insert"
        try:
            inp._resolve_paste_modifier("ctrl")
            raise AssertionError("终端显式 ctrl 应报错")
        except ValueError as exc:
            assert "Ctrl+Shift+V" in str(exc)
        return "wtype 组合键显式 -m 逆序释放；终端自动 ctrl_shift/shift_insert，终端显式 ctrl 报错"
    finally:
        inp._active_window_class = orig


check("wtype 修饰键释放与终端粘贴自动键位", _wtype_modifier_release_v156)


def _session_guard_v157():
    orig = user_activity.watcher.should_yield
    try:
        user_activity.watcher.should_yield = lambda *a, **k: True
        r = session.start()
        assert r.get("ok") is False and r.get("user_interrupted") is True, r
        assert r.get("abort_reason") == "user_interrupted", r
        assert session.is_active() is False
        assert session._is_virtual_output("LMCP-AI-123")
        assert session._is_virtual_output("HEADLESS-1")
        assert not session._is_virtual_output("HDMI-A-1")
        assert "unix:path=" in session.host_dbus_address()
        assert session._pid_alive(os.getpid())
        assert not session._pid_alive(99999999)
        return "用户活动时 start 返回 USER_INTERRUPTED 且不建会话；host DBUS/pid 判定正常"
    finally:
        user_activity.watcher.should_yield = orig


check("隔离会话协作守卫与 host 环境辅助", _session_guard_v157)


def _a11y_no_extent_v157():
    r = a11y._quality({"ok": True, "lines": [
        {"text": "Name?", "role": "text", "left": 0, "top": 0, "w": 0, "h": 0, "no_extent": True},
        {"text": "OK", "role": "push button", "left": 0, "top": 0, "w": 0, "h": 0, "no_extent": True},
    ]}, bounds=[0, 0, 300, 252])
    assert r["usable"] is True and r["content_count"] == 2, r
    assert r["tree"] == "content", r
    return "extents 全 0 的 a11y 节点仍可读文本（usable=true），坐标点击由 a11y_find 回退 OCR"


check("a11y 零 extents 文本回退", _a11y_no_extent_v157)


def _ocr_selection_preprocess_v152():
    import tempfile
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new("RGB", (900, 140), (17, 19, 24))
    d = ImageDraw.Draw(img)
    d.rectangle([40, 40, 760, 95], fill=(26, 79, 214))
    font = None
    for fp in ("/usr/share/fonts/noto/NotoSans-Regular.ttf",
               "/usr/share/fonts/TTF/DejaVuSans.ttf",
               "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        if os.path.exists(fp):
            font = ImageFont.truetype(fp, 36)
            break
    if font:
        d.text((50, 45), "SELECTION-ALPHA SELECTION-BETA", font=font, fill=(255, 255, 255))
    tmp = tempfile.mktemp(suffix=".png")
    img.save(tmp)
    try:
        prep, _ = ocr._preprocess(tmp, "full")
        assert prep.mode == "L", f"暗色预处理仍返回 {prep.mode}（彩色选中高亮会让 OCR 空读）"
        txt = ""
        if font:
            txt = ocr.read_text(png_path=tmp).strip()
            assert "SELECTION" in txt.upper(), f"选中高亮 OCR 失败: {txt[:100]!r}"
        return f"preprocess={prep.mode} OCR={txt[:40] or 'font-skip'}"
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


check("OCR 选中高亮灰度预处理", _ocr_selection_preprocess_v152)


def _estop_filters_v152():
    import glob
    assert estop._is_synthetic_name("ydotoold virtual device"), "ydotool 合成设备名未被过滤"
    assert estop._is_synthetic_name("lmcp-wheel"), "lmcp 合成设备名未被过滤"
    devs = sorted(glob.glob("/dev/input/event*"))
    synth = [d for d in devs if estop._is_synthetic(d)]
    phys = [d for d in devs if estop._has_esc_capability(d) and not estop._is_synthetic(d)]
    assert phys, "未发现保留的物理 ESC 键盘设备"
    return f"跳过合成设备 {len(synth)} 个，保留物理 ESC 设备 {len(phys)} 个"


check("Esc 急停过滤合成设备", _estop_filters_v152)

def _ocr_code_fold_v153():
    line = {"text": "JORD-1015", "left": 50, "top": 450, "w": 80, "h": 14, "conf": 90,
            "words": [{"t": "JORD-1015", "x": 50, "y": 450, "w": 80, "h": 14, "conf": 90}]}
    assert ocr._match_line(line, ocr._normalize_text("ORD-1001"), 0.55, False) == [], "错行误配 ORD-1001→JORD-1015"
    line2 = {"text": "oRD-1oo5", "left": 50, "top": 250, "w": 80, "h": 14, "conf": 90,
             "words": [{"t": "oRD-1oo5", "x": 50, "y": 250, "w": 80, "h": 14, "conf": 90}]}
    c2 = ocr._match_line(line2, ocr._normalize_text("ORD-1005"), 0.55, False)
    assert c2 and c2[0]["score"] >= 0.95 and abs(c2[0]["x"] - 90) <= 2, c2
    line3 = {"text": "oORD-1002", "left": 50, "top": 200, "w": 80, "h": 14, "conf": 90,
             "words": [{"t": "oORD-1002", "x": 50, "y": 200, "w": 80, "h": 14, "conf": 90}]}
    c3 = ocr._match_line(line3, ocr._normalize_text("ORD-1002"), 0.55, False)
    assert c3 and c3[0]["score"] >= 0.95 and "ord-1002" in c3[0]["matched"].lower(), c3
    return "JORD-1015 不再误配 ORD-1001；oRD-1oo5/oORD-1002 形近字折叠精确命中"


check("OCR 编号折叠匹配（防错行）", _ocr_code_fold_v153)


def _a11y_heavy_skip_v153():
    orig_fw = a11y.find_window
    orig_breaker = dict(a11y._A11Y_BREAKER)
    try:
        a11y._A11Y_BREAKER.clear()
        a11y.find_window = lambda m: {"class": "libreoffice-calc", "pid": 424242}
        r = a11y._a11y_skip_reason("calc", 424242, False)
        assert r and r.get("skipped"), r
        a11y.find_window = lambda m: {"class": "soffice", "pid": 424242}
        r2 = a11y._a11y_skip_reason("Save Document?", 424242, False)
        assert r2 and (r2.get("skipped") or r2.get("circuit_open")), r2
        assert a11y._a11y_skip_reason("Save Document?", 424242, True) is None
        return "LibreOffice Calc 大表跳过 + 同 pid 对话框熔断，force 可强制尝试"
    finally:
        a11y.find_window = orig_fw
        a11y._A11Y_BREAKER.clear()
        a11y._A11Y_BREAKER.update(orig_breaker)


check("a11y 大表跳过与熔断", _a11y_heavy_skip_v153)

def _x11_socket_guard_v154():
    assert x11socket.display_number(":3") == 3, x11socket.display_number(":3")
    assert x11socket.display_number("unix:12.0") == 12
    st = x11socket.ensure_display_socket()
    assert st.get("ok"), st
    return f"display={st.get('display')} ok={st.get('ok')} repaired={st.get('repaired', False)}"


check("X11 socket 自愈守护", _x11_socket_guard_v154)


def _batch_normalize_v154():
    inv = batch._normalize({"op": "a11y_invoke", "target": "OK", "action": "click"})
    assert inv["op"] == "invoke_text" and inv["text"] == "OK" and inv["action"] == "click", inv
    st = batch._normalize({"op": "set_value", "text": "hello", "value": "x"})
    assert st["op"] == "set_text" and st["value"] == "x", st
    return "a11y_invoke→invoke_text / set_value→set_text 归一化正确"


check("Batch 1.5.4 语义动作归一化", _batch_normalize_v154)


def _clipboard_readonly_v154():
    r = clipboard.get_text(max_chars=50)
    assert isinstance(r, dict) and "ok" in r, r
    return f"clipboard_get ok={r.get('ok')} types={r.get('types', [])}"


check("剪贴板读取接口", _clipboard_readonly_v154)


def _a11y_bounds_v154():
    orig_fw, orig_aw = a11y.find_window, a11y.active_window
    try:
        a11y.find_window = lambda m: None
        a11y.active_window = lambda: {"at": [10, 20], "size": [300, 200]}
        assert a11y._target_bounds("missing-app", None) is None, "指定应用找不到窗口时不应回退活动窗口"
        assert a11y._target_bounds(None, None) == [10, 20, 300, 200]
        return "match 找不到窗口不误裁；match 省略才回退活动窗口"
    finally:
        a11y.find_window, a11y.active_window = orig_fw, orig_aw


check("a11y 目标窗口 bounds 判定", _a11y_bounds_v154)


def _user_activity_filter_v156():
    assert user_activity._is_ignored_name("ydotoold virtual device")
    assert user_activity._is_ignored_name("lmcp-wheel")
    assert user_activity._is_ignored_name("uu-remote-linux keyboard")
    assert not user_activity._is_ignored_name("Telink Wireless Gaming Keyboard")
    assert user_activity._is_user_event(0x01, 30, 1)
    assert not user_activity._is_user_event(0x01, 30, 0)
    assert user_activity._is_user_event(0x02, 0, 1)
    assert not user_activity._is_user_event(0x04, 0, 1)
    return "合成/远程设备过滤 + 物理键鼠活动判定正确"


check("协作模式用户活动判定", _user_activity_filter_v156)


def _cooperative_guard_v156():
    orig_should = user_activity.watcher.should_yield
    orig_click = inp.click
    called = {"n": 0}

    def fake_click(*_a, **_k):
        called["n"] += 1

    try:
        user_activity.watcher.should_yield = lambda *a, **k: True
        inp.click = fake_click
        r = batch.run([{"op": "click", "x": 10, "y": 10}], state_mode="none")
        assert r.get("aborted") and r.get("abort_reason") == "user_interrupted", r
        assert r.get("user_interrupted") is True, r
        assert called["n"] == 0, "用户活动时不应派发 input.click"
        r2 = batch.run([{"op": "sleep", "ms": 20}], state_mode="none")
        assert r2.get("ok"), r2
        return "用户活动时 batch 立即中止且不派发点击；只读 sleep 不受影响"
    finally:
        user_activity.watcher.should_yield = orig_should
        inp.click = orig_click


check("协作模式用户优先拦截", _cooperative_guard_v156)


def _cooperative_latch_v158():
    from linux_mcp import config
    w = user_activity.UserActivityWatcher()

    class _Alive:
        def is_alive(self):
            return True

    w._thread = _Alive()
    w.start = lambda: None
    assert config.USER_RESUME_MS >= 800, config.USER_RESUME_MS
    w._takeover = True
    w.idle_ms = lambda: 500.0
    assert w.should_yield() is True, "接管 latch 应在安静 500ms 时仍让出"
    w.idle_ms = lambda: float(config.USER_RESUME_MS + 100)
    assert w.should_yield() is False and w._takeover is False
    w._takeover = False
    w.idle_ms = lambda: 100.0
    assert w.should_yield() is True and w._takeover is True
    w.idle_ms = lambda: 500.0
    assert w.should_yield() is True, "首次检测到活动后应保持 latch"
    w.idle_ms = lambda: float(config.USER_RESUME_MS + 100)
    assert w.should_yield() is False and w._takeover is False
    st = w.status()
    assert "resume_ms" in st and "takeover" in st and "yielding" in st, st
    return (f"latch: 500ms 仍让出，安静 {config.USER_RESUME_MS}ms 后恢复；"
            f"status 暴露 resume_ms/takeover/yielding")


check("协作模式接管 latch", _cooperative_latch_v158)


def _type_chunks_v158():
    long_text = "".join(chr(65 + i % 26) for i in range(170))
    chunks = inp._type_chunks(long_text, 12)
    assert len(chunks) > 1 and "".join(chunks) == long_text, chunks
    assert all(len(c) <= 42 for c in chunks), [len(c) for c in chunks]
    orig = (inp._wtype, inp._guard_user, inp._active_prefers_paste, inp._active_is_terminal)
    calls, guards = [], []
    try:
        inp._active_prefers_paste = lambda: False
        inp._active_is_terminal = lambda: False
        inp._wtype = lambda args, timeout=8.0: calls.append(args)
        inp._guard_user = lambda: guards.append(1)
        inp.type_text(long_text, 12, method="type")
        assert len(calls) == len(chunks), (len(calls), len(chunks))
        assert "".join(c[3] for c in calls) == long_text
        assert len(guards) >= len(chunks), (len(guards), len(chunks))
        calls.clear()
        n = {"g": 0}

        def guard():
            n["g"] += 1
            if n["g"] >= 2:
                raise user_activity.UserActive("[USER_INTERRUPTED] mock user takeover")

        inp._guard_user = guard
        try:
            inp.type_text(long_text, 12, method="type")
            raise AssertionError("长输入应被用户接管中断")
        except user_activity.UserActive as exc:
            assert "[USER_INTERRUPTED]" in str(exc)
        assert len(calls) == 1, f"中断后不应继续打后续块: {len(calls)}"
        return (f"{len(long_text)} 字符 → {len(chunks)} 块（每块≤42），每块前守卫；"
                "中途接管只打首块即抛 UserActive")
    finally:
        (inp._wtype, inp._guard_user, inp._active_prefers_paste, inp._active_is_terminal) = orig


check("长文本分块可中断", _type_chunks_v158)


def _batch_type_interrupt_v158():
    orig = (inp._wtype, inp._guard_user, inp._active_prefers_paste,
            inp._active_is_terminal, user_activity.watcher.should_yield)
    calls, n = [], {"g": 0}
    try:
        user_activity.watcher.should_yield = lambda *a, **k: False
        inp._active_prefers_paste = lambda: False
        inp._active_is_terminal = lambda: False
        inp._wtype = lambda args, timeout=8.0: calls.append(args[3])

        def guard():
            n["g"] += 1
            if n["g"] >= 2:
                raise user_activity.UserActive("[USER_INTERRUPTED] mock user takeover")

        inp._guard_user = guard
        r = batch.run([{"op": "type", "text": "B" * 120, "method": "type"}], state_mode="none")
        assert r.get("aborted") and r.get("abort_reason") == "user_interrupted", r
        assert r.get("user_interrupted") is True, r
        steps = r.get("steps") or []
        assert steps and "[USER_INTERRUPTED]" in str(steps[0].get("error")), steps
        assert len(calls) == 1, f"中断后不应继续后续块: {calls}"
        return "batch 长文本逐字输入中途用户接管 → aborted/user_interrupted，只输入首块"
    finally:
        (inp._wtype, inp._guard_user, inp._active_prefers_paste,
         inp._active_is_terminal, user_activity.watcher.should_yield) = orig


check("batch 长输入中途让出", _batch_type_interrupt_v158)


def _ocr_terminal_skip_v158():
    orig_fw, orig_aw, orig_worker = a11y.find_window, a11y.active_window, a11y._worker_call
    try:
        a11y.find_window = lambda m: {"class": "foot", "pid": 4242}
        r = a11y._a11y_skip_reason("foot", 4242, False)
        assert r and r.get("skipped") and "终端" in r.get("error", ""), r
        assert a11y._a11y_skip_reason("foot", 4242, True) is None
        assert not a11y._is_self_drawn_terminal("capy")
        assert a11y._is_self_drawn_terminal("Alacritty")
        called = {"worker": 0}

        def fake_worker(*_a, **_k):
            called["worker"] += 1
            return {"ok": False, "error": "should not be called"}

        a11y._worker_call = fake_worker
        r2 = a11y.a11y_texts("foot")
        assert r2.get("ok") is False and r2.get("skipped") is True, r2
        assert called["worker"] == 0, called
        return "终端 foot 自动跳过 a11y 探测（0 次 worker 调用），force 可强制；Capy 不误跳过"
    finally:
        a11y.find_window, a11y.active_window, a11y._worker_call = orig_fw, orig_aw, orig_worker


check("终端 OCR 快路径跳过 a11y", _ocr_terminal_skip_v158)


def _ocr_cache_meta_v158():
    import tempfile
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new("RGB", (640, 100), (255, 255, 255))
    d = ImageDraw.Draw(img)
    font = None
    for fp in ("/usr/share/fonts/noto/NotoSans-Regular.ttf",
               "/usr/share/fonts/TTF/DejaVuSans.ttf",
               "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        if os.path.exists(fp):
            font = ImageFont.truetype(fp, 32)
            break
    if font:
        d.text((20, 25), "CACHE-META-158", font=font, fill=(0, 0, 0))
    tmp = tempfile.mktemp(suffix=".png")
    img.save(tmp)
    try:
        m1, m2 = {}, {}
        l1 = ocr.ocr_lines(tmp, meta=m1)
        l2 = ocr.ocr_lines(tmp, meta=m2)
        assert m1.get("cache_hit") is False and m2.get("cache_hit") is True, (m1, m2)
        assert "recognize_ms" in m1 and "screenshot_ms" in m1, m1
        assert len(l1) == len(l2), (len(l1), len(l2))
        pr = ocr.prewarm()
        assert pr.get("ok"), pr
        return f"首调 cache_hit=false ({m1.get('recognize_ms')}ms 识别)，同图复调 cache_hit=true；prewarm ok={pr.get('elapsed_ms')}ms"
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


check("OCR 缓存元数据与预热", _ocr_cache_meta_v158)


def _ocr_lang_fast_v161():
    import tempfile
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new("RGB", (640, 100), (255, 255, 255))
    d = ImageDraw.Draw(img)
    font = None
    for fp in ("/usr/share/fonts/noto/NotoSans-Regular.ttf",
               "/usr/share/fonts/TTF/DejaVuSans.ttf",
               "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        if os.path.exists(fp):
            font = ImageFont.truetype(fp, 32)
            break
    if font:
        d.text((20, 25), "FAST-ENG-161", font=font, fill=(0, 0, 0))
    tmp = tempfile.mktemp(suffix=".png")
    img.save(tmp)
    try:
        m1, m2, m3 = {}, {}, {}
        l1 = ocr.ocr_lines(tmp, lang="eng", meta=m1)
        l2 = ocr.ocr_lines(tmp, lang="eng", meta=m2)
        l3 = ocr.ocr_lines(tmp, meta=m3)
        assert m1.get("lang") == "eng" and m1.get("cache_hit") is False, m1
        assert m2.get("cache_hit") is True, m2
        assert len(l1) == len(l2), (len(l1), len(l2))
        assert m3.get("lang") == ocr._langs(), m3
        if ocr._langs() != "eng":
            assert m3.get("cache_hit") is False, m3
        if font:
            txt = " ".join(x["text"] for x in l1).upper()
            assert "FAST-ENG" in txt, txt[:120]
        assert ocr.normalize_lang(" ENG ") == "eng"
        assert ocr.normalize_lang("auto") is None
        for bad in ("eng;rm", "../eng", "nope_lang"):
            try:
                ocr.normalize_lang(bad)
                raise AssertionError(f"非法语言应报错: {bad!r}")
            except ValueError:
                pass
        langs = ocr.prewarm_langs()
        assert ocr._langs() in langs, langs
        if not ocr.OCR_LANGS and ocr._langs() != "eng":
            assert "eng" in langs, langs
        pr = ocr.prewarm_many(["eng"])
        assert pr.get("ok") and pr.get("results") and pr["results"][0].get("lang") == "eng", pr
        return (f"lang=eng 首调 {m1.get('recognize_ms')}ms / 复调缓存；默认 {m3.get('lang')}；"
                f"预热 {langs} ({pr.get('elapsed_ms')}ms)")
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


check("OCR 语言快路径与多语言预热（v1.6.1）", _ocr_lang_fast_v161)


def _batch_control_v160():
    sw = batch._normalize({"op": "switch", "name": "foot"})
    assert sw["op"] == "ensure_window" and sw["match"] == "foot", sw
    n = batch._normalize({"op": "if_text", "target": "READY",
                          "then": [{"op": "sleep", "ms": 1}]})
    assert n["op"] == "if_text" and n["text"] == "READY", n
    nested = batch._nested_actions('[{"op":"sleep","ms":1}]', "then")
    assert nested[0]["op"] == "sleep", nested
    try:
        batch._nested_actions([{"op": "sleep"}] * 31, "then")
        raise AssertionError("超过 30 步应报错")
    except ValueError as exc:
        assert "最多 30 步" in str(exc), exc
    orig_find = batch._find_text_once
    orig_ocr_lines = ocr.ocr_lines
    orig_resolve = dstate.resolve_window
    try:
        hit = ("ocr", {"text": "READY", "matched": "READY", "x": 1, "y": 1, "score": 0.95})
        batch._find_text_once = lambda *a, **k: hit
        r = batch.run([{"op": "if_text", "text": "READY",
                        "then": [{"op": "sleep", "ms": 1}],
                        "else": [{"op": "sleep", "ms": 1}]}], state_mode="none")
        assert r.get("ok") and r["steps"][0]["branch"] == "then" and len(r["steps"]) == 2, r
        batch._find_text_once = lambda *a, **k: None
        r = batch.run([{"op": "if_text", "text": "MISSING",
                        "then": [{"op": "sleep", "ms": 1}],
                        "else": [{"op": "sleep", "ms": 1}]}], state_mode="none")
        assert r.get("ok") and r["steps"][0]["branch"] == "else" and len(r["steps"]) == 2, r
        seq = [None, hit]

        def fake_find(*_a, **_k):
            return seq.pop(0) if seq else hit

        batch._find_text_once = fake_find
        r = batch.run([{"op": "while_not_text", "text": "READY", "max_iters": 3,
                        "wait_between": 0, "steps": [{"op": "sleep", "ms": 1}]}],
                      state_mode="none")
        st0 = r["steps"][0]
        assert r.get("ok") and st0["iterations"] == 1 and st0["found"] is True and st0["done"] is True, r
        batch._find_text_once = lambda *a, **k: None
        r = batch.run([{"op": "expect", "text": "NOPE", "timeout": 0.05}], state_mode="none")
        assert not r.get("ok") and "[EXPECT_TIMEOUT]" in str(r["steps"][0].get("error")), r
        r = batch.run([{"op": "sleep", "ms": 1}, {"op": "yield", "reason": "checkpoint"},
                       {"op": "sleep", "ms": 1}], state_mode="none")
        assert (r.get("ok") is False and r.get("yielded") is True
                and r.get("abort_reason") == "yield"
                and r.get("yield_reason") == "checkpoint" and len(r["steps"]) == 2), r
        batch._find_text_once = lambda *a, **k: hit
        r = batch.run([{"op": "if_text", "text": "x", "then": [
            {"op": "if_text", "text": "x", "then": [
                {"op": "if_text", "text": "x", "then": []}]}]}], state_mode="none")
        assert not r.get("ok") and any("嵌套深度超过上限 2" in str(s.get("error", ""))
                                       for s in r["steps"]), r
        ocr.ocr_lines = lambda **k: [{"text": "READ-LINE", "left": 1, "top": 1, "w": 10, "h": 10}]
        r = batch.run([{"op": "read", "source": "ocr", "limit": 5}], state_mode="none")
        assert r.get("ok") and "READ-LINE" in r["steps"][0]["text"], r
        dstate.resolve_window = lambda name: ({"address": "0x1", "class": "foot", "title": "T",
                                               "pid": 1, "at": [0, 0], "size": [100, 100]}, None)
        r = batch.run([{"op": "await_window", "name": "foot", "timeout": 0.1}], state_mode="none")
        assert r.get("ok") and r["steps"][0]["window"]["class"] == "foot", r
        return "if_text/while_not_text/expect/yield/read/await_window/switch 与嵌套深度上限通过"
    finally:
        batch._find_text_once = orig_find
        ocr.ocr_lines = orig_ocr_lines
        dstate.resolve_window = orig_resolve


check("高级 batch 控制流（v1.6.0）", _batch_control_v160)


def _multisession_v160():
    assert session._norm_session_name("Work-2") == "work-2"
    assert session._norm_session_name(None) == "default"
    for bad in ("bad name", "-x", "a" * 25, "中文"):
        try:
            session._norm_session_name(bad)
            raise AssertionError(f"非法会话名应报错: {bad!r}")
        except ValueError:
            pass
    assert session._workspace_for(0) != session._workspace_for(1)
    assert session._runtime_dir(0) != session._runtime_dir(1)
    st = session.status()
    assert "sessions" in st and isinstance(st["sessions"], list), st
    assert session.switch("missing-session").get("ok") is False
    assert session.stop(name="missing-session").get("ok") is False
    assert session.status().get("active") is False
    return "命名会话校验/独立 runtime+workspace/status.sessions/缺失会话报错通过"


check("同进程多会话接口（v1.6.0）", _multisession_v160)


def _session_failover_v161():
    orig_sessions = session._SESSIONS
    orig_active = session._ACTIVE_NAME
    orig_state = session._STATE
    orig_silent = session._set_headless_workspace_silent
    orig_hypr = session._host_hyprctl
    try:
        old = {"headless_output": "LMCP-AI-999", "workspace": "123"}
        bad = {"headless_output": "LMCP-AI-999", "workspace": "456"}
        calls = []
        session._SESSIONS = {"old": old, "bad": bad}
        session._ACTIVE_NAME = "old"
        session._STATE = old
        session._host_hyprctl = lambda *a, **k: "{}"
        session._set_headless_workspace_silent = (
            lambda env, sig, out, ws: calls.append((out, ws)) or False)
        r = session._switch_impl("bad")
        assert r.get("ok") is False and calls == [("LMCP-AI-999", "456")], r
        assert session._ACTIVE_NAME == "old" and session._STATE is old, (session._ACTIVE_NAME, session._STATE)
        return "静默切换 helper 失败时返回错误、不改变活动会话/状态（全程不触碰宿主焦点）"
    finally:
        session._SESSIONS = orig_sessions
        session._ACTIVE_NAME = orig_active
        session._STATE = orig_state
        session._set_headless_workspace_silent = orig_silent
        session._host_hyprctl = orig_hypr


check("会话失败回切故障注入（v1.6.1）", _session_failover_v161)


def _calc_grid_parsing_v162():
    assert calc.normalize_cell("a1")["full"] == "A1"
    assert calc.normalize_cell("$B$3")["cell"] == "B3"
    assert calc.normalize_ref("A1:D4")["range"] == "A1:D4"
    assert calc.normalize_ref("D4:A1")["range"] == "A1:D4"
    assert calc.normalize_ref("'My Sheet'.A1:B2")["full"] == "'My Sheet'.A1:B2"
    assert calc.normalize_ref("Sheet2!A1")["full"] == "Sheet2.A1"
    assert calc.normalize_ref("A1", sheet="My Sheet")["full"] == "'My Sheet'.A1"
    for bad in ("", "A0", "1A", "A1:B2,C3:D4", "A1:B2:C3", "Sheet1."):
        try:
            calc.normalize_ref(bad)
            raise AssertionError(f"非法引用应报错: {bad!r}")
        except ValueError:
            pass
    grid, nr, nc = calc._validate_rows([["A", "B"], ["1", 2]], pad_rows=False)
    assert nr == 2 and nc == 2 and grid[1][1] == "2", (grid, nr, nc)
    try:
        calc._validate_rows([["A"], ["1", "2"]])
        raise AssertionError("不等宽行应报错")
    except ValueError:
        pass
    grid, nr, nc = calc._validate_rows([["A"], ["1", "2"]], pad_rows=True)
    assert grid[0] == ["A", ""] and nr == 2 and nc == 2, grid
    try:
        calc._validate_rows([["a\tb"]])
        raise AssertionError("含制表符单元格应报错")
    except ValueError:
        pass
    try:
        calc._validate_rows([["x"]] * 1001)
        raise AssertionError("超过 1000 行应报错")
    except ValueError:
        pass
    rows = [["Name", "Qty"], ["ITEM-001", "20"], ["=1+2", "Hello"]]
    parsed = calc._parse_tsv(calc._build_tsv(rows) + "\n")
    assert parsed == rows, (parsed, rows)
    cmp_ok = calc.compare_grid(rows, [["Name", "Qty"], ["ITEM-001", "20"], ["3", "Hello"]])
    assert cmp_ok["ok"] and cmp_ok["mode"] == "display" and cmp_ok["formula_cells"] == 1, cmp_ok
    bad = calc.compare_grid(rows, [["Name", "Qty"], ["ITEM-002", "20"], ["#VALUE!", "Hello"]])
    assert not bad["ok"] and len(bad["mismatches"]) == 2, bad
    big = [[str(i), str(i + 1)] for i in range(300)]
    cmp_big = calc.compare_grid(big, [r[:] for r in big])
    assert cmp_big["ok"] and cmp_big["mode"] == "sample" and cmp_big["checked"] == 16, cmp_big
    assert calc._fit_grid([["Name"]], 3, 2) == [["Name", ""], ["", ""], ["", ""]]
    assert calc._fit_grid([[""]], 2, 2) == [["", ""], ["", ""]]
    assert calc._fit_grid([["A", "B", "C"]], 1, 2) == [["A", "B"]]
    return "地址/区域/工作表引用、rows 校验、TSV 往返、读回形状补齐、全量/抽样比较与公式容错通过"


check("Calc 表格解析/TSV/校验（v1.6.2）", _calc_grid_parsing_v162)


def _auto_isolate_v163():
    orig_env = os.environ.get("LINUX_MCP_AUTO_ISOLATE")
    orig_opt = session._HOST_OPT_IN
    try:
        os.environ.pop("LINUX_MCP_AUTO_ISOLATE", None)
        assert session.auto_isolate_enabled() is True
        for val in ("0", "false", "no", "off", "FALSE"):
            os.environ["LINUX_MCP_AUTO_ISOLATE"] = val
            assert session.auto_isolate_enabled() is False, val
        os.environ["LINUX_MCP_AUTO_ISOLATE"] = "1"
        assert session.auto_isolate_enabled() is True
        session._HOST_OPT_IN = False
        assert session.host_opt_in() is False
        st = session.status()
        assert st["auto_isolate"] is True and st["host_opt_in"] is False, st
        st_host = session._switch_impl("host")
        assert st_host["mode"] == "host" and st_host["host_opt_in"] is True and session.host_opt_in() is True, st_host
        return "默认自动隔离开启；LINUX_MCP_AUTO_ISOLATE=0/false 可关闭；显式 host 才 opt-in；status 暴露 auto_isolate/host_opt_in"
    finally:
        if orig_env is None:
            os.environ.pop("LINUX_MCP_AUTO_ISOLATE", None)
        else:
            os.environ["LINUX_MCP_AUTO_ISOLATE"] = orig_env
        session._HOST_OPT_IN = orig_opt


check("默认隔离桌面门控（v1.6.3）", _auto_isolate_v163)


def _silent_placement_v164():
    orig_hypr = session._host_hyprctl
    orig_monitors = session._host_monitors
    try:
        calls = []
        mons = [{"name": "LMCP-AI-1", "focused": False,
                 "activeWorkspace": {"id": 12345, "name": "12345"}}]

        def fake_hypr(env, sig, *args):
            calls.append(args)
            cmd = args[0] if args else ""
            if cmd == "repl" and len(args) > 1:
                code = args[1]
                if "set_enabled(false)" in code:
                    return "removed"
                return "ok"
            if cmd == "eval":
                return "ok"
            return "ok"

        session._host_monitors = lambda env, sig: mons
        session._host_hyprctl = fake_hypr
        assert session._set_headless_workspace_silent({}, "sig", "LMCP-AI-1", "12345") is True
        assert session._add_nested_window_rule({}, "sig", "k", "HDMI-A-1", "999") is True
        assert session._remove_nested_window_rule({}, "sig", "k") is True
        flat = " ".join(" ".join(str(x) for x in a) for a in calls)
        assert not any(a and a[0] == "dispatch" for a in calls), calls
        assert "hl.dsp.focus" not in flat and "focus({" not in flat, flat
        session._host_hyprctl = lambda env, sig, *a: "error: boom" if a and a[0] == "repl" else "ok"
        assert session._set_headless_workspace_silent({}, "sig", "LMCP-AI-1", "12345") is False
        assert session._hidden_workspace_for(0) != session._workspace_for(0)
        assert session._hidden_workspace_for(0) != session._hidden_workspace_for(1)
        assert session._lua_str('a"b\\c') == '"a\\"b\\\\c"'
        orig_sessions = session._SESSIONS
        orig_active = session._ACTIVE_NAME
        orig_silent = session._set_headless_workspace_silent
        try:
            session._SESSIONS = {"old": {"workspace": "777"}}
            session._ACTIVE_NAME = "old"
            rcalls = []
            session._set_headless_workspace_silent = (
                lambda env, sig, out, ws: rcalls.append((out, ws)) or True)
            session._restore_active_output_workspace({}, "sig", "LMCP-AI-1")
            assert rcalls == [("LMCP-AI-1", "777")], rcalls
            session._set_headless_workspace_silent = (
                lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
            session._restore_active_output_workspace({}, "sig", "LMCP-AI-1")
        finally:
            session._SESSIONS = orig_sessions
            session._ACTIVE_NAME = orig_active
            session._set_headless_workspace_silent = orig_silent
        return "静默工作区切换/隐藏窗口规则均不调用 focus；错误返回 False；失败回切活动会话工作区静默且异常被吞；隐藏/隔离工作区不冲突"
    finally:
        session._host_hyprctl = orig_hypr
        session._host_monitors = orig_monitors


check("静默放置与隐藏窗口规则（v1.6.4）", _silent_placement_v164)

print(json.dumps({n: {"ok": ok, "detail": str(d)[:120]} for n, ok, d in results}, ensure_ascii=False, indent=2))
failed = [n for n, ok, _ in results if not ok]
print(f"\n{'PASS' if not failed else 'FAIL'}: {len(results) - len(failed)}/{len(results)}" + (f"  失败: {failed}" if failed else ""))
sys.exit(1 if failed else 0)
