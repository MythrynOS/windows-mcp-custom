"""MCP 服务入口：6 个工具面（Batch-First）。

注册进 DSH（cordis.patch.yml 的 mcp-client 行）：
  command: uv --directory <repo>/linux run linux-desktop-mcp
"""

from fastmcp import FastMCP

from . import batch as batch_mod
from . import dstate, input, ocr, vision
from . import window_state as winstate
from . import a11y as a11y_mod
from .screen import shoot

mcp = FastMCP(
    "linux-desktop",
    instructions=(
        "Linux 桌面控制（Wayland/Hyprland）。坐标一律是屏幕逻辑坐标（Hyprland/grim 体系），"
        "物理输入的缩放由服务端处理。\n"
        "- 所有桌面操作统一通过 batch 批量执行：以不点错为前提，将同一界面内连续确定的多组步骤"
        "（如连续填表、连续点击同页多处、连续输入）尽量合并在单次调用中，仅在跨独立弹窗或切应用时"
        "自然断批；batch 已内置步间稳态节奏，常规步骤无需手写多余 sleep；用完未自动关闭的菜单/浮层"
        "须先 key esc 收起再继续。\n"
        "- 绑定目标窗口先用 desktop_state / window_state（增量）核对标题与位置；切页、弹窗或出错后"
        "先读最新状态再继续。\n"
        "- 文字目标用 click_text（OCR，±1px）；图标/画布/自绘界面用 visual_click（双帧一致性校验）；"
        "核验结果优先 read_ocr 或 screenshot，避免整屏大图刷屏。\n"
        "- batch 执行期间物理 Esc 即急停：返回 aborted=true 后立即停止，禁止重试或切窗。\n"
        "- 自绘/无 a11y 的界面优先 read_ocr 看屏幕文字再行动。\n"
        "- Electron/DSH 内置浏览器：文本输入优先用 batch 的 paste（ydotool type 在 Electron 输入框实测会丢字符/串字符）；"
        "导航可用 click 地址栏 + key ctrl+a + paste URL + key Return。\n"
        "- scroll 的 dy>0 向下、dy<0 向上；read_ocr/click_text/wait_text 可传 window + region('x,y,w,h') "
        "把范围裁到内置浏览器面板等子区域，更快也更准。\n"
        "- batch 的 key 动作用 {\"op\":\"key\",\"name\":\"ctrl+l\"}（兼容 \"key\" 字段）。"
    ),
)

# 已配置快视觉小脑时注入视觉优先策略（对齐上游 1.4.1 describe()）
vision.apply_vision_instructions(mcp)


@mcp.tool
def batch(actions: list[dict], screenshot: bool = False, continue_on_error: bool = False) -> dict:
    """批量执行桌面动作并回传增量状态。actions 每项 {op:..., ...}：
    click {x,y,button?,count?} / click_text {text,min_score?,window?,region?} / move {x,y}
    / type {text,delay_ms?} / paste {text,modifier?} / key {name|key}
    / scroll {dy,dx?,x?,y?,window?} / ensure_window {match}
    / wait_text {text,timeout?,interval?,window?,region?} / sleep {ms} / state {}
    / visual_click {target,window?,region?,verify?} / visual_drag {from,to,region?}。
    Electron/DSH 内置浏览器输入用 paste；key 的 name 与 key 字段等价。"""
    return batch_mod.run(actions, screenshot_at_end=screenshot, continue_on_error=continue_on_error)


@mcp.tool
def ensure_window(match: str) -> dict:
    """把目标窗口切到前台（跨工作区按 class/title 子串查找）。
    grim/OCR/视觉只能看到当前工作区——操作别处窗口前先调这个。"""
    return dstate.ensure_window(match)


@mcp.tool
def click_text(text: str, min_score: float = 0.55, window: str | None = None,
               region: str | None = None) -> dict:
    """定位一段文字并点击其中心。返回命中详情与坐标。
    window=窗口class/title子串：目标不在当前工作区时先切窗聚焦再找。
    region='x,y,w,h'：限定屏幕区域（可裁到 DSH 内置浏览器面板等子区域）。"""
    if window is not None:
        ens = dstate.ensure_window(window)
        if not ens.get("ok"):
            return {"ok": False, "error": ens.get("error"), "hint": dstate.visible_hint()}
    # a11y 优先：目标应用在 a11y 总线上（GTK/Qt/Electron-with-a11y）走控件树，
    # 实测 187-406ms 且带语义 role，比 OCR 快 3-9 倍；不在总线上回退 OCR。
    if window is not None:
        ah = a11y_mod.a11y_find(window, text, min_score=min_score, region=region)
        if ah.get("ok"):
            input.click(ah["x"], ah["y"])
            return {"ok": True, "source": "a11y", "hit": ah}
    # window 分支：识别范围裁到窗口区域（OCR 面积最小降 80%+，延迟主优化）
    c = dstate.find_window(window) if window is not None else None
    ocr_region = region or (dstate.window_region(c) if c else None)
    hit = ocr.find_text(text, region=ocr_region, min_score=min_score)
    if not hit:
        return {"ok": False, "error": f"屏幕上未找到文字: {text!r}",
                "screen_text": ocr.read_text()[:800], "hint": dstate.visible_hint()}
    input.click(hit.x, hit.y)
    return {"ok": True, "hit": {"text": hit.text, "x": hit.x, "y": hit.y, "score": hit.score}}


@mcp.tool
def wait_text(text: str, timeout: float = 10, window: str | None = None,
              region: str | None = None) -> dict:
    """轮询 OCR 直到屏幕出现指定文字（用于验证动作生效）。
    window/region 可选：把轮询范围裁到目标窗口或屏幕区域。"""
    import time
    if window is not None:
        ens = dstate.ensure_window(window)
        if not ens.get("ok"):
            return {"ok": False, "error": ens.get("error"), "hint": dstate.visible_hint()}
        if region is None:
            c = dstate.find_window(window)
            region = dstate.window_region(c) if c else None
    deadline = time.time() + timeout
    while time.time() < deadline:
        hit = ocr.find_text(text, region=region)
        if hit:
            return {"ok": True, "hit": {"text": hit.text, "x": hit.x, "y": hit.y, "score": hit.score}}
        time.sleep(0.8)
    return {"ok": False, "error": f"等待文字超时({timeout}s): {text!r}"}


@mcp.tool
def read_ocr(region: str | None = None, window: str | None = None, limit: int = 120) -> dict:
    """读屏幕文字（可指定区域 'x,y,w,h'）。返回行级文字与坐标。
    window=窗口class/title子串：先切到该窗口所在工作区并聚焦。
    同时传 window+region 时只读该子区域（a11y 按区域过滤，OCR 直接裁剪截图）。
    limit 控制最多返回多少行（默认 120，上限 300）。"""
    if window is not None:
        ens = dstate.ensure_window(window)
        if not ens.get("ok"):
            return {"ok": False, "error": ens.get("error"), "hint": dstate.visible_hint()}
    if window is not None and region is None:
        c = dstate.find_window(window)
        if c:
            region = dstate.window_region(c)
    max_lines = max(1, min(int(limit), 300))
    # a11y 优先：同 click_text 判据（按窗口/区域过滤离屏 DOM 节点）
    if window is not None:
        ar = a11y_mod.a11y_texts(window, region=region)
        if ar.get("ok") and ar.get("lines"):
            return {"ok": True, "source": "a11y", "app": ar["app"],
                    "elapsed_ms": ar["elapsed_ms"],
                    "lines": ar["lines"][:max_lines]}
    import time as _time
    t0 = _time.time()
    lines = ocr.ocr_lines(region=region)[:max_lines]
    return {"ok": True, "source": "ocr", "elapsed_ms": round((_time.time() - t0) * 1000, 1),
            "lines": lines}


@mcp.tool
def read_a11y(match: str, clickable: bool = False, region: str | None = None) -> dict:
    """读目标应用的 a11y 控件树文本（毫秒级，GTK/Qt/Electron-with-a11y 适用）。
    clickable=True 只列可交互节点（button/menu item/link/checkbox，含坐标）。
    region='x,y,w,h' 只保留该屏幕区域内的可见节点；目标不在 a11y 总线上时返回 ok=false。"""
    if clickable:
        return a11y_mod.a11y_clickable(match, region=region)
    return a11y_mod.a11y_texts(match, region=region)


@mcp.tool
def desktop_state(max_windows: int = 12) -> dict:
    """当前桌面状态：窗口清单（class/title/位置/焦点）与光标位置。"""
    s = dstate.state(max_windows)
    s["cursor"] = dstate.cursor()
    return s


@mcp.tool
def screenshot(region: str | None = None) -> dict:
    """截屏（全屏或区域），返回文件路径。供调用方 read_image 查看后自行清理。"""
    return {"ok": True, "path": shoot(region)}


@mcp.tool
def window_state(diff: bool = True) -> dict:
    """窗口状态（增量化）：首调返回全量，后续返回与上一帧的 diff
    （added/removed/changed），大幅节省回传体量。diff=False 强制全量。"""
    return winstate.state(diff=diff)


@mcp.tool
def visual_click(target: str, region: list[int] | None = None, do_click: bool = True,
                 verify: bool = False, window: str | None = None) -> dict:
    """快视觉小脑：用免费识图模型在屏幕上定位自绘/无 a11y 的目标并点击其中心。
    target 用自然语言描述（如「左下角的蓝色发送按钮」）。
    verify 默认 False（单帧定位，省一次远程识图调用）；verify=True 显式开启
    双帧一致性校验：两帧独立定位相距 ≤25px 才点击，不一致拒绝点击。
    window=窗口class/title子串：目标不在当前工作区时先切窗聚焦再找。"""
    if window is not None:
        ens = dstate.ensure_window(window)
        if not ens.get("ok"):
            return {"ok": False, "found": False, "error": ens.get("error"), "hint": dstate.visible_hint()}
    hit = (vision.locate_target_verified(target, region=region) if verify
           else vision.locate_target(target, region=region))
    if not hit.get("found"):
        return {"ok": False, "hint": dstate.visible_hint(), **hit}
    if do_click:
        input.click(hit["x"], hit["y"])
        hit["clicked"] = True
    return {"ok": True, **hit}


@mcp.tool
def visual_drag(from_target: str, to_target: str, region: list[int] | None = None,
                window: str | None = None) -> dict:
    """快视觉小脑：单次截屏同时定位拖拽起点与终点并执行拖拽。
    window=窗口class/title子串：先切到该窗口所在工作区并聚焦。"""
    if window is not None:
        ens = dstate.ensure_window(window)
        if not ens.get("ok"):
            return {"ok": False, "found": False, "error": ens.get("error"), "hint": dstate.visible_hint()}
    pair = vision.locate_pair(from_target, to_target, region=region)
    if not pair.get("found"):
        return {"ok": False, "hint": dstate.visible_hint(), **pair}
    fx, fy = pair["from_loc"]
    tx, ty = pair["to_loc"]
    input.move(fx, fy)
    _press_and_drag(fx, fy, tx, ty)
    return {"ok": True, "from": [fx, fy], "to": [tx, ty], "note": pair.get("note", ""), "elapsed": pair.get("elapsed")}


def _press_and_drag(fx: int, fy: int, tx: int, ty: int) -> None:
    """真实拖拽链：按下→分步移动→抬起（对齐上游补发 MOVE 事件的修复思路）。"""
    import subprocess
    from .config import YDOTOOL_SOCKET, INPUT_SCALE
    import os as _os
    env = dict(_os.environ, YDOTOOL_SOCKET=YDOTOOL_SOCKET)
    def _yd(args):
        subprocess.run(["ydotool", *args], capture_output=True, timeout=8, env=env, check=True)
    _yd(["mousemove", "--absolute", "-a", "-x", str(round(fx * INPUT_SCALE)), "-y", str(round(fy * INPUT_SCALE))])
    _yd(["click", "0xC0"])  # 按住不放：down
    steps = 8
    for i in range(1, steps + 1):
        mx = fx + (tx - fx) * i // steps
        my = fy + (ty - fy) * i // steps
        _yd(["mousemove", "--absolute", "-a", "-x", str(round(mx * INPUT_SCALE)), "-y", str(round(my * INPUT_SCALE))])
    _yd(["click", "0x80"])  # up


@mcp.tool
def visual_check(question: str, region: list[int] | None = None,
                 window: str | None = None) -> dict:
    """快视觉小脑：视觉验收/状态核对，返回 pass/fail 与画面事实描述。
    window=窗口class/title子串：先切到该窗口所在工作区并聚焦。"""
    if window is not None:
        ens = dstate.ensure_window(window)
        if not ens.get("ok"):
            return {"pass": False, "error": ens.get("error"), "hint": dstate.visible_hint()}
    return vision.check_visual(question, region=region)


@mcp.tool
def vision_status() -> dict:
    """查看快视觉小脑配置状态；已配置时发送 64x64 测试图验证连通性。"""
    cfg = vision.get_config()
    if cfg is None:
        return {"configured": False,
                "hint": "在 ~/.config/linux-mcp/vision.toml 写 [vision] base_url/api_key/model（免费推荐魔搭 ModelScope Qwen/Qwen3.8-Flash-Next），或设 LINUX_MCP_VISION_* 环境变量"}
    try:
        t = vision.test_connection()
        return {"configured": True, "model": cfg["model"], **t}
    except Exception as exc:  # noqa: BLE001
        return {"configured": True, "model": cfg["model"], "ok": False, "error": str(exc)[:200]}


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
