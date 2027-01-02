"""MCP 服务入口：Batch-First 工具面（Linux 版）。

注册进 DSH（cordis.patch.yml 的 mcp-client 行）：
  command: <repo>/linux/.venv/bin/linux-desktop-mcp
"""

import asyncio
import json

from fastmcp import FastMCP
from fastmcp.server.middleware import Middleware
from fastmcp.tools.base import ToolResult
from mcp.types import TextContent

from . import batch as batch_mod
from . import apps, calc, clipboard, dstate, input, ocr, session, user_activity, vision, x11socket
from . import window_state as winstate
from . import a11y as a11y_mod
from .screen import shoot

class _TextOnlyMiddleware(Middleware):
    """只回 text content，不重复发 structuredContent。

    FastMCP 4 对 dict 返回值同时发 TextContent 和 structuredContent；Capy 的
    MCP 适配层会把两者拼在一起，导致同一个 JSON 出现两遍（结果翻倍、难解析）。
    output_schema=None + 这里清空 structured_content，保证各客户端都只看到一份 JSON。
    """

    async def on_call_tool(self, context, call_next):
        result = await call_next(context)
        if getattr(result, "structured_content", None) is not None:
            try:
                result.structured_content = None
            except Exception:
                result = result.model_copy(update={"structured_content": None})
        return result


class _DefaultIsolationMiddleware(Middleware):
    """默认隔离桌面门控：除会话管理与视觉配置查询外，桌面工具调用前若没有活动隔离会话
    且用户未显式选择宿主桌面，则自动启动隔离会话；启动失败时拒绝执行，绝不回退宿主桌面。"""

    _EXEMPT = frozenset({"desktop_session", "vision_status"})

    async def on_call_tool(self, context, call_next):
        name = getattr(getattr(context, "message", None), "name", None)
        if (name not in self._EXEMPT and session.auto_isolate_enabled()
                and not session.is_active() and not session.host_opt_in()):
            try:
                res = await asyncio.to_thread(session.start)
            except Exception as exc:  # noqa: BLE001
                res = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            if not res.get("ok"):
                payload = {
                    "ok": False,
                    "error": f"[ISOLATION_REQUIRED] 默认隔离桌面未能启动，未执行 {name}（避免触碰宿主桌面）："
                             f"{res.get('error') or '未知错误'}",
                    "isolation": "required",
                    "auto_start": res,
                    "hint": "用户正在使用电脑时不会抢焦点；请稍后重试。"
                            "仅当用户明确要求操作宿主桌面时才调用 desktop_session(action='host')。",
                }
                if res.get("user_interrupted"):
                    payload["aborted"] = True
                    payload["abort_reason"] = "user_interrupted"
                    payload["user_interrupted"] = True
                return ToolResult(content=[TextContent(
                    type="text", text=json.dumps(payload, ensure_ascii=False))])
        return await call_next(context)


mcp = FastMCP(
    "linux-desktop",
    middleware=[_TextOnlyMiddleware(), _DefaultIsolationMiddleware()],
    instructions=(
        "Linux 桌面控制（Wayland/Hyprland）。坐标一律是屏幕逻辑坐标（Hyprland/grim 体系），"
        "物理输入的缩放由服务端处理。\n"
        "- 所有桌面操作统一通过 batch 批量执行：同一界面内连续确定的多步尽量合并在一次调用里"
        "（batch 已内置 120ms 步间稳态节奏，常规步骤无需手写 sleep）；跨弹窗/切应用时自然断批。"
        "batch 可传顶层 window=... 绑定目标窗口（自动 ensure_window + 焦点守卫）；"
        "盲输入步遇到焦点切到别的窗口/模态对话框会返回 [MODAL_DIALOG]/[FOCUS_CHANGED]，"
        "具名步（click_text/visual_click）可直接处理对话框，或给该步标 allow_dialog=true。\n"
        "- 绑定窗口先用 desktop_state / window_state（增量）核对标题与位置；切页、弹窗或出错后"
        "先读最新状态再继续。\n"
        "- 读屏优先走 AT-SPI 控件树（read_ocr/click_text 对活动窗口或有 window= 时自动 a11y 优先，"
        "毫秒级）；不在总线上或树里只有顶层 frame（Capy/Electron 未启用 --force-renderer-accessibility）时"
        "自动回退 OCR。文字目标用 click_text（a11y/OCR 词盒精确子串定位）；"
        "图标/画布/自绘界面用 visual_click（默认 refine 裁剪复核，verify=true 可加双帧校验）；"
        "核验结果优先 read_ocr 或 screenshot。\n"
        "- batch 常用动作：click / click_text / invoke_text / set_text / move / type / paste / key / "
        "scroll / drag / hover / ensure_window / maximize_window / wait_text / sleep / state / "
        "visual_click / visual_drag / capture_template / wait_template / click_template。\n"
        "- batch 高级流程控制：if_text{text,then,else} / while_not_text{text,steps,max_iters,optional} "
        "（嵌套≤2 层、每层≤30 步、循环≤20 轮）、expect{text|absent}、await_window{name}、"
        "read{window,region,limit}、yield{reason}（暂停整批，返回 yielded=true）、switch（=ensure_window）；"
        "全部受 Esc 急停与协作守卫保护。\n"
        "- 表格（LibreOffice Calc）：select_cell{cell,sheet?,window?} 用 Name Box 选区；"
        "paste_grid{start,rows,sheet?,pad_rows?,verify?} 粘贴矩形数据并读回校验（不匹配返回 "
        "[GRID_UNVERIFIED]，不要自动重贴）；read_cells{cells|range,sheet?,window?} 读取显示值；"
        "batch 也支持同名动作。仅支持 LibreOffice Calc 主窗口，操作前需关闭阻塞对话框；"
        "首次操作某 Calc 窗口会做一次无害 Ctrl+H 就绪探测（自动关闭查找框/Tip of the Day）。\n"
        "控件有 AT-SPI Action/EditableText 时可优先用 a11y_invoke / a11y_set_text（或 batch 的 "
        "invoke_text / set_text），比坐标点击更稳；clipboard_get / clipboard_set 读写系统剪贴板；"
        "launch_app 可按命令或 .desktop 启动应用并等待窗口。"
        "文本输入 type 默认 method='auto'：Electron/DSH 内置浏览器与终端自动走剪贴板粘贴"
        "（foot/kitty 等终端用 Ctrl+Shift+V，xterm/rxvt 用 Shift+Insert，其余 Ctrl+V；"
        "也可显式 modifier='ctrl'|'ctrl_shift'|'shift_insert'，终端里显式 ctrl 会报错避免 quoted-insert），"
        "method='type' 强制 wtype 逐字输入；"
        "key 动作用 {\"op\":\"key\",\"name\":\"ctrl+l\"}（兼容 \"key\" 字段）；"
        "点击可用 verify_effect=true 验证点击后区域有可见变化。\n"
        "- batch 执行期间物理 Esc 即急停：返回 aborted=true 后立即停止，禁止重试或切窗。\n"
        "- 协作模式（默认开启，用户优先）：检测到用户物理键鼠活动时，会立即停止 AI 输入/切窗并返回 "
        "[USER_INTERRUPTED]（aborted=true, abort_reason=user_interrupted）；此时立刻停手，"
        "不要重试/重放/抢焦点，先让用户操作；用户活动后需连续安静约 1.2s（LINUX_MCP_USER_RESUME_MS）"
        "才恢复 AI 操作。长文本逐字输入按约 0.5s 分块，每块前检查用户活动，可中途让出。"
        "用户正在用电脑时不要 ensure_window。\n"
        "- 隔离 AI 桌面（默认启用）：直接调用桌面工具即可，MCP 会在首个桌面工具调用前自动启动"
        "嵌套 Hyprland 会话（独立 seat/焦点/Wayland socket/剪贴板；宿主创建按进程唯一的离屏 "
        "headless 输出 LMCP-AI-<pid> 承载嵌套窗口并恢复原显示器与焦点；用户正在操作时遵守协作"
        "守卫，不抢焦点，返回 [ISOLATION_REQUIRED]/[USER_INTERRUPTED] 且不执行工具，绝不回退宿主桌面）。"
        "之后所有工具自动在隔离桌面内工作，用户可继续使用自己的桌面不受影响；"
        "同一进程可保留多个命名隔离会话：start(name='work') 启动并切换，switch/use(name=...) 切换，"
        "stop(name=...) 停止单个、all=true 停止全部，status/list 查看 sessions；命名会话共享离屏输出、"
        "各自独立 runtime/工作区/应用；任务结束可调用 desktop_session(action='stop')，之后下一次桌面工具"
        "调用仍会自动启动隔离会话。仅当用户明确要求操作宿主桌面时才调用 desktop_session(action='host')"
        "（显式 host 后不再自动隔离，直到 start/新进程）；调试可用环境变量 LINUX_MCP_AUTO_ISOLATE=0 关闭默认隔离。\n"
        "- scroll 的 dy>0 向下、dy<0 向上；read_ocr/click_text/wait_text 可传 window + region('x,y,w,h') "
        "把范围裁到内置浏览器面板等子区域，更快也更准。read_ocr 可传 lang：纯英文/ASCII 界面用 "
        "lang='eng'（密集终端约 0.3s，默认 chi_sim+eng 约 0.9s），纯中文界面可试 lang='chi_sim'；"
        "服务启动后台预热默认语言与 eng。\n"
        "- 返回体默认增量（batch 的 state 首调全量、后续只回变化），可用 state_mode='none' 进一步省 token。"
    ),
)

# 已配置快视觉小脑时注入视觉优先策略（对齐上游 1.4.1 describe()）
vision.apply_vision_instructions(mcp)


@mcp.tool(output_schema=None)
def batch(actions: list[dict], screenshot: bool = False, continue_on_error: bool = False,
          window: str | None = None, state_mode: str = "auto") -> dict:
    """批量执行桌面动作并回传增量状态。actions 每项 {op:..., ...}：
    click {x,y|loc,button?,count?,verify_effect?} / click_text {text,min_score?,window?,region?}
    / invoke_text {text,window?,match?,action?,min_score?,exact?} / set_text {text,value,window?,match?}
    / move {x,y} / type {text,delay_ms?,method?:type|paste,modifier?} / paste {text,modifier?}
    / key {name|key} / scroll {dy,dx?,x?,y?,window?} / drag {from,to,button?,duration_ms?}
    / hover {x,y|loc|name,duration_ms?} / ensure_window {match}
    / maximize_window {name|window} / wait_text {text,timeout?,interval?,window?,region?}
    / sleep {ms|duration} / state {}
    / switch {name|window} / await_window {name,timeout?,interval?,focus?}
    / expect {text?,absent?,timeout?,window?,region?,exact?} / read {window?,region?,limit?,source?,as?}
    / yield {reason?,ms?} / if_text {text,then:[...],else:[...]} / while_not_text {text,steps:[...],max_iters?}
    / select_cell {cell,sheet?,window?} / paste_grid {start,rows,sheet?,pad_rows?,verify?,window?} / read_cells {cells|range,sheet?,window?}
    / visual_click {target,window?,region?,verify?,refine?} / visual_drag {from_target,to_target,region?}
    / capture_template {name,region:[l,t,r,b]} / wait_template {name,region?,threshold?,timeout?}
    / click_template {name,region?,threshold?,timeout?,offset?,button?,count?,verify_effect?}。
    任意步可带 on_error:"skip"|"abort"、allow_dialog:true、pause_ms。
    window=... 绑定目标窗口；state_mode: auto(首调全量后增量)/diff/full/none。
    协作模式默认开启：用户键鼠有活动时返回 [USER_INTERRUPTED]，立即停手等用户空闲；
    用户活动后需连续安静 LINUX_MCP_USER_RESUME_MS（默认 1200ms）才恢复；逐字输入分块
    执行，每块前检查用户活动，可中途中断。"""
    return batch_mod.run(actions, screenshot_at_end=screenshot,
                         continue_on_error=continue_on_error, window=window,
                         state_mode=state_mode)


@mcp.tool(output_schema=None)
def ensure_window(match: str) -> dict:
    """把目标窗口切到前台（跨工作区按 class/title 子串查找）。
    grim/OCR/视觉只能看到当前工作区——操作别处窗口前先调这个。
    窗口完全落在显示器外时会自动浮动并移回屏幕内。"""
    return dstate.ensure_window(match)


def _active_region() -> tuple[str | None, str | None, dict | None]:
    aw = dstate.active_window()
    if not aw:
        return None, None, None
    region = dstate.window_region(aw) if aw.get("at") and aw.get("size") else None
    return aw.get("class") or aw.get("title"), region, aw


def _coop_error() -> dict | None:
    if user_activity.watcher.should_yield():
        return {"ok": False,
                "error": "[USER_INTERRUPTED] 检测到用户正在使用物理键鼠，已停止 AI 操作并让出控制权；"
                         "不要重试/重放，等用户空闲后再继续。"}
    return None


@mcp.tool(output_schema=None)
def click_text(text: str, min_score: float = 0.55, window: str | None = None,
               region: str | None = None, exact: bool = False,
               verify_effect: bool = False) -> dict:
    """定位一段文字并点击匹配字词并集的中心（不是整行中心）。返回命中详情与坐标。
    window=窗口class/title子串：目标不在当前工作区时先切窗聚焦再找。
    region='x,y,w,h'：限定屏幕区域（可裁到 Capy/DSH 内置浏览器面板等子区域，更快更准）。
    exact=True 要求整行精确匹配；verify_effect=True 点击后做区域像素差分，
    无可见变化返回 [CLICK_NO_EFFECT]（不要盲目重放）。
    自动优先 AT-SPI 控件树；只有顶层 frame 时自动回退 OCR。"""
    blocked = _coop_error()
    if blocked:
        return blocked

    def _click(x: int, y: int, hit: dict, source: str) -> dict:
        if verify_effect:
            from .batch import _click_effect_check
            try:
                _, eff = _click_effect_check({"verify_effect": True}, x, y,
                                             lambda: input.click(x, y))
                return {"ok": True, "source": source, "hit": hit, "effect_diff": eff}
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "source": source, "hit": hit,
                        "error": str(exc)}
        input.click(x, y)
        return {"ok": True, "source": source, "hit": hit}
    if window is not None:
        ens = dstate.ensure_window(window)
        if not ens.get("ok"):
            return {"ok": False, "error": ens.get("error"), "hint": dstate.visible_hint()}
        match, pid = window, None
    else:
        match, pid = None, None
    ah = a11y_mod.a11y_find(match, text, min_score=min_score, region=region, pid=pid,
                            exact=exact)
    if ah.get("ok"):
        return _click(ah["x"], ah["y"], ah, "a11y")
    # OCR 路径：识别范围裁到目标窗口（或活动窗口）区域
    c = dstate.find_window(window) if window is not None else None
    if c is None and window is None:
        aw = dstate.active_window()
        c = aw if aw.get("at") and aw.get("size") else None
    ocr_region = region or (dstate.window_region(c) if c else None)
    hit = ocr.find_text(text, region=ocr_region, min_score=min_score, exact=exact)
    if not hit:
        return {"ok": False, "error": f"屏幕上未找到文字: {text!r}",
                "a11y_note": ah.get("hint") or ah.get("error"),
                "screen_text": ocr.read_text(region=ocr_region)[:800],
                "hint": dstate.visible_hint()}
    hit_dict = {"text": hit.text, "matched": hit.matched, "x": hit.x, "y": hit.y,
                "score": hit.score,
                "rect": [hit.left, hit.top, hit.left + hit.width, hit.top + hit.height]}
    return _click(hit.x, hit.y, hit_dict, "ocr")


@mcp.tool(output_schema=None)
def wait_text(text: str, timeout: float = 10, window: str | None = None,
              region: str | None = None, exact: bool = False) -> dict:
    """轮询直到屏幕出现指定文字（a11y 优先，只有顶层 frame 时自动回退 OCR）。
    window/region 可选：把轮询范围裁到目标窗口或屏幕区域；exact=True 整行精确匹配。"""
    import time
    match = window
    if window is not None:
        ens = dstate.ensure_window(window)
        if not ens.get("ok"):
            return {"ok": False, "error": ens.get("error"), "hint": dstate.visible_hint()}
        if region is None:
            c = dstate.find_window(window)
            region = dstate.window_region(c) if c else None
    deadline = time.time() + timeout
    while time.time() < deadline:
        t_iter = time.monotonic()
        ah = a11y_mod.a11y_find(match, text, region=region, exact=exact)
        if ah.get("ok"):
            return {"ok": True, "source": "a11y",
                    "hit": {"text": ah.get("text"), "x": ah["x"], "y": ah["y"],
                            "score": ah.get("score"), "role": ah.get("role")}}
        hit = ocr.find_text(text, region=region, exact=exact)
        if hit:
            return {"ok": True, "source": "ocr",
                    "hit": {"text": hit.text, "matched": hit.matched,
                            "x": hit.x, "y": hit.y, "score": hit.score}}
        # OCR 本身可能耗时 >0.5s：按整轮耗时补齐，避免额外固定 sleep 拖慢发现
        remain = 0.5 - (time.monotonic() - t_iter)
        if remain > 0:
            time.sleep(min(remain, max(0.0, deadline - time.time())))
    return {"ok": False, "error": f"等待文字超时({timeout}s): {text!r}"}


@mcp.tool(output_schema=None)
def read_ocr(region: str | None = None, window: str | None = None, limit: int = 120,
             source: str = "auto", lang: str | None = None) -> dict:
    """读屏幕文字（可指定区域 'x,y,w,h'）。返回行级文字与坐标。
    window=窗口class/title子串：先切到该窗口所在工作区并聚焦。
    source: auto(默认，a11y 可用时优先，只有顶层 frame 时自动回退 OCR；终端/自绘界面
    直接跳过 a11y 探测走 OCR) / ocr(强制 OCR) / a11y(强制 a11y，即使树浅也返回诊断)。
    a11y 树只有 frame 的应用（如未开 --force-renderer-accessibility 的 Electron）不再
    返回只有窗口标题的假结果；同时传 window+region 时只读该子区域。
    lang: 可选 OCR 语言，默认 chi_sim+eng；纯英文/ASCII 界面传 lang='eng' 走快路径
    （密集终端约 0.3s，默认约 0.9s），纯中文界面可传 lang='chi_sim'；非法/缺失语言返回错误。
    OCR 同图结果短缓存（cache_hit=true 表示命中，约 20ms）；服务启动后台预热默认语言与 eng。"""
    lang_norm = None
    if lang is not None:
        try:
            lang_norm = ocr.normalize_lang(lang)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
    if window is not None:
        ens = dstate.ensure_window(window)
        if not ens.get("ok"):
            return {"ok": False, "error": ens.get("error"), "hint": dstate.visible_hint()}
    if window is not None and region is None:
        c = dstate.find_window(window)
        if c:
            region = dstate.window_region(c)
    max_lines = max(1, min(int(limit), 300))
    source = (source or "auto").strip().lower()
    if source not in ("auto", "ocr", "a11y"):
        source = "auto"
    if source != "ocr":
        ar = a11y_mod.a11y_texts(window, region=region)
        if ar.get("ok") and ar.get("usable"):
            content = [ln for ln in ar.get("lines", []) if a11y_mod._is_content_line(ln)]
            return {"ok": True, "source": "a11y", "app": ar["app"],
                    "tree": ar.get("tree"), "usable": True,
                    "elapsed_ms": ar["elapsed_ms"],
                    "lines": content[:max_lines]}
        if source == "a11y":
            return {"ok": bool(ar.get("ok")), "source": "a11y",
                    "app": ar.get("app"), "tree": ar.get("tree"),
                    "usable": False, "elapsed_ms": ar.get("elapsed_ms"),
                    "hint": ar.get("hint") or ar.get("error"),
                    "lines": (ar.get("lines") or [])[:max_lines]}
    import time as _time
    t0 = _time.time()
    meta: dict = {}
    try:
        lines = ocr.ocr_lines(region=region, lang=lang_norm, meta=meta)[:max_lines]
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"OCR 失败: {type(exc).__name__}: {exc}"[:400]}
    return {"ok": True, "source": "ocr", "elapsed_ms": round((_time.time() - t0) * 1000, 1),
            "cache_hit": bool(meta.get("cache_hit", False)),
            "lang": meta.get("lang") or ocr._langs(),
            "lines": lines}


@mcp.tool(output_schema=None)
def select_cell(cell: str, sheet: str | None = None,
                window: str | None = None) -> dict:
    """在 LibreOffice Calc 中选中单元格或连续区域（如 A1、A1:D4；可带 sheet）。
    通过 Name Box（Ctrl+Shift+F5）定位；sheet 名含空格时自动使用 'Sheet Name'.A1 语法。
    仅支持 LibreOffice Calc 主窗口；有阻塞对话框时返回 [CALC_DIALOG]。"""
    return calc.select_cell(cell, sheet=sheet, window=window)


@mcp.tool(output_schema=None)
def paste_grid(start: str, rows: list[list[object]], sheet: str | None = None,
               pad_rows: bool = False, window: str | None = None,
               verify: bool = True) -> dict:
    """把二维数组 rows 从 Calc 的 start 单元格开始粘贴（TSV，自动处理 Text Import 对话框）。
    最多 1000 行、256 列、10000 格；默认要求各行等宽（pad_rows=true 用空白补齐）。
    verify=true 时读回显示值核对（>500 格抽样 16 格）；不一致返回 [GRID_UNVERIFIED]，
    不会自动重贴。公式仅核对结果非空且非错误显示，不校验公式原文。
    会保存并尽量恢复原文本剪贴板。"""
    return calc.paste_grid(start, rows, sheet=sheet, pad_rows=pad_rows,
                           window=window, verify=verify)


@mcp.tool(output_schema=None)
def read_cells(cells: list[str] | str | None = None, range: str | None = None,
               sheet: str | None = None, window: str | None = None) -> dict:
    """读取 LibreOffice Calc 单元格/区域的显示值。
    cells 可为地址列表（最多 64 个，如 ['A1','C3']）或地址/区域字符串；
    range='A1:D4' 为区域别名（与 cells 二选一）。返回 rows 二维数组；地址列表额外
    返回 cells 映射。通过 Name Box 选中并 Ctrl+C 读取，会改变当前选区/活动工作表，
    并尽量恢复原文本剪贴板；公式返回显示结果而非公式原文。"""
    return calc.read_cells(cells=cells, range=range, sheet=sheet, window=window)


@mcp.tool(output_schema=None)
def read_a11y(match: str | None = None, clickable: bool = False,
              region: str | None = None) -> dict:
    """读目标应用的 a11y 控件树文本（毫秒级，GTK/Qt/Electron-with-a11y 适用）。
    match 省略时读当前活动窗口；clickable=True 只列可交互节点（button/menu item/link 等）。
    region='x,y,w,h' 只保留该屏幕区域内的可见节点；GTK4/zenity 等 extents 全 0 的节点
    会带 no_extent:true 返回文本（不能用于坐标点击，click_text 自动回退 OCR）；
    目标不在 a11y 总线上时返回 ok=false。"""
    if clickable:
        return a11y_mod.a11y_clickable(match, region=region)
    return a11y_mod.a11y_texts(match, region=region)


@mcp.tool(output_schema=None)
def desktop_state(max_windows: int = 12) -> dict:
    """当前桌面状态：窗口清单（class/title/位置/焦点）、活动窗口与光标位置；
    同时检查 rootless Xwayland 的 X11 socket 链接并在缺失时自动补齐。
    cooperative 含 enabled/isolated/active/yielding/takeover/idle_ms/threshold_ms/resume_ms/last_device；
    session 含 name/sessions（同进程多命名会话列表，各含 active/workspace/runtime_dir 等）。"""
    s = dstate.state(max_windows)
    s["cursor"] = dstate.cursor()
    s["x11_socket"] = x11socket.ensure_display_socket()
    s["session"] = session.status()
    s["cooperative"] = user_activity.watcher.status()
    return s


@mcp.tool(output_schema=None)
def desktop_session(action: str = "status", width: int = 1280, height: int = 720,
                    name: str | None = None, all: bool = False) -> dict:
    """管理隔离 AI 桌面会话（嵌套 Hyprland，宿主离屏 headless 输出 LMCP-AI-<pid>）。
    默认启用自动隔离：桌面工具首次调用会自动启动隔离会话（start 无需手动调用）；
    status 返回 auto_isolate/host_opt_in。
    action:
    - start：启动隔离桌面并切换到该会话（name 可选，默认 default；同进程可保留多个
      命名会话，共享离屏输出、各占独立工作区；用户正在使用物理键鼠时返回
      [USER_INTERRUPTED]，不抢焦点；自动清理已死会话残留）；
    - stop：停止指定 name 会话；省略 name 停止当前活动会话（宿主模式下清理全部存活会话）；
      all=true 停止全部；下一次桌面工具调用仍会自动启动隔离会话；
    - switch / use：切换活动会话（name='host' 显式 opt-in 宿主桌面，不再自动隔离，直到 start/新进程）；
    - host：等价于 switch(name='host')，仅用户明确要求操作宿主桌面时使用；
    - list：查看全部会话与当前活动会话；status：查看当前模式/会话信息。
    隔离会话与宿主共享同一用户/AT-SPI 总线，但拥有独立 Wayland socket、Hyprland 焦点、
    剪贴板与输入 seat；每个进程使用唯一离屏输出与工作区，支持多进程并发；
    启动瞬间宿主窗口会短暂闪现约 0.3s 后移走并恢复原焦点。"""
    act = (action or "status").strip().lower()
    if act in ("start", "open", "on"):
        return session.start(width=int(width), height=int(height), name=name)
    if act in ("stop", "close", "off"):
        return session.stop(name=name, all=bool(all))
    if act in ("switch", "use", "select"):
        return session.switch(name)
    if act == "host":
        return session.switch("host")
    if act in ("status", "state", "list"):
        return session.status()
    return {"ok": False, "error": f"未知 action: {action!r}（支持 start/stop/switch/list/status/host）"}


@mcp.tool(output_schema=None)
def a11y_invoke(text: str, match: str | None = None, action: str | None = None,
                min_score: float = 0.55, region: str | None = None,
                exact: bool = False) -> dict:
    """通过 AT-SPI Action 接口触发控件默认动作（press/click/activate/select 等）。
    适用 GTK/Qt/Electron-with-a11y（QQ、DSH 按钮实测有 press/click/activate）；
    action 省略时自动选最合适的动作（跳过 showContextMenu）。"""
    blocked = _coop_error()
    if blocked:
        return blocked
    return a11y_mod.a11y_invoke(match, text, action=action, min_score=min_score,
                                 region=region, exact=exact)


@mcp.tool(output_schema=None)
def a11y_set_text(text: str, value: str, match: str | None = None,
                  min_score: float = 0.55, region: str | None = None,
                  exact: bool = False) -> dict:
    """通过 AT-SPI EditableText 接口直接设置文本控件内容（GTK/Qt 等支持的应用）。
    不支持 EditableText 的控件（如 Electron 输入框）会返回错误，可改用 click_text + type/paste。"""
    blocked = _coop_error()
    if blocked:
        return blocked
    return a11y_mod.a11y_set_text(match, text, value, min_score=min_score,
                                   region=region, exact=exact)


@mcp.tool(output_schema=None)
def launch_app(command: str | list[str], wait_window: str | None = None,
               timeout: float = 5.0) -> dict:
    """启动应用/命令（不经 shell；字符串按 shlex 拆分；单个 .desktop 走 gtk-launch）。
    可选 wait_window=class/title 子串：轮询等待窗口出现（最多 30s），返回 pid/窗口信息。"""
    blocked = _coop_error()
    if blocked:
        return blocked
    return apps.launch(command, wait_window=wait_window, timeout=timeout)


@mcp.tool(output_schema=None)
def clipboard_get(max_chars: int = 4000) -> dict:
    """读取系统剪贴板文本（wl-paste）；剪贴板里只有图片/文件等非文本类型时返回 types。"""
    return clipboard.get_text(max_chars=max(1, min(int(max_chars), 20000)))


@mcp.tool(output_schema=None)
def clipboard_set(text: str) -> dict:
    """写入系统剪贴板文本（wl-copy），并确认剪贴板已持有内容。"""
    blocked = _coop_error()
    if blocked:
        return blocked
    return clipboard.set_text(text)


@mcp.tool(output_schema=None)
def screenshot(region: str | None = None) -> dict:
    """截屏（全屏或区域），返回文件路径。供调用方 read_image 查看后自行清理。"""
    return {"ok": True, "path": shoot(region)}


@mcp.tool(output_schema=None)
def window_state(diff: bool = True) -> dict:
    """窗口状态（增量化）：首调返回全量，后续返回与上一帧的 diff
    （added/removed/changed），大幅节省回传体量。diff=False 强制全量。"""
    return winstate.state(diff=diff)


@mcp.tool(output_schema=None)
def visual_click(target: str, region: list[int] | None = None, do_click: bool = True,
                 verify: bool = False, window: str | None = None,
                 refine: bool = True) -> dict:
    """快视觉小脑：用免费识图模型在屏幕上定位自绘/无 a11y 的目标并点击其中心。
    target 用自然语言描述（如「左下角的蓝色发送按钮」）。
    refine 默认 True：全屏定位后裁 360x360 小图复核坐标（对齐上游 1.5.0 精确点击）。
    verify=True：额外双帧一致性校验（两帧独立定位相距 ≤25px 才点击，多一次远程调用）。
    window=窗口class/title子串：目标不在当前工作区时先切窗聚焦再找。"""
    blocked = _coop_error()
    if blocked:
        return {**blocked, "found": False}
    if window is not None:
        ens = dstate.ensure_window(window)
        if not ens.get("ok"):
            return {"ok": False, "found": False, "error": ens.get("error"), "hint": dstate.visible_hint()}
    hit = (vision.locate_target_verified(target, region=region) if verify
           else vision.locate_target(target, region=region))
    if not hit.get("found"):
        return {"ok": False, "hint": dstate.visible_hint(), **hit}
    if refine and region is None:
        cx, cy = int(hit["x"]), int(hit["y"])
        crop = [max(0, cx - 180), max(0, cy - 180), cx + 180, cy + 180]
        try:
            r2 = vision.locate_target(target, region=crop)
            if r2.get("found") and abs(int(r2["x"]) - cx) <= 180 and abs(int(r2["y"]) - cy) <= 180:
                hit = dict(hit, x=int(r2["x"]), y=int(r2["y"]), refined_from=[cx, cy])
        except Exception:
            pass
    if do_click:
        mismatch = vision.check_target_mismatch(target, int(hit["x"]), int(hit["y"]),
                                                window=window)
        if mismatch:
            return {"ok": False, "found": True, "error": mismatch, **hit}
        input.click(hit["x"], hit["y"])
        hit["clicked"] = True
    return {"ok": True, **hit}


@mcp.tool(output_schema=None)
def visual_drag(from_target: str, to_target: str, region: list[int] | None = None,
                window: str | None = None) -> dict:
    """快视觉小脑：单次截屏同时定位拖拽起点与终点并执行拖拽。
    window=窗口class/title子串：先切到该窗口所在工作区并聚焦。"""
    blocked = _coop_error()
    if blocked:
        return {**blocked, "found": False}
    if window is not None:
        ens = dstate.ensure_window(window)
        if not ens.get("ok"):
            return {"ok": False, "found": False, "error": ens.get("error"), "hint": dstate.visible_hint()}
    pair = vision.locate_pair(from_target, to_target, region=region)
    if not pair.get("found"):
        return {"ok": False, "hint": dstate.visible_hint(), **pair}
    fx, fy = pair["from_loc"]
    tx, ty = pair["to_loc"]
    input.drag(int(fx), int(fy), int(tx), int(ty))
    return {"ok": True, "from": [fx, fy], "to": [tx, ty], "note": pair.get("note", ""),
            "elapsed": pair.get("elapsed")}


@mcp.tool(output_schema=None)
def visual_check(question: str, region: list[int] | None = None,
                 window: str | None = None) -> dict:
    """快视觉小脑：视觉验收/状态核对，返回 pass/fail 与画面事实描述。
    window=窗口class/title子串：先切到该窗口所在工作区并聚焦。"""
    if window is not None:
        ens = dstate.ensure_window(window)
        if not ens.get("ok"):
            return {"pass": False, "error": ens.get("error"), "hint": dstate.visible_hint()}
    return vision.check_visual(question, region=region)


@mcp.tool(output_schema=None)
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
    ocr.prewarm_async()
    mcp.run()


if __name__ == "__main__":
    main()
