"""MCP 服务入口：6 个工具面（Batch-First）。

注册进 DSH（cordis.patch.yml 的 mcp-client 行）：
  command: uv --directory <repo>/linux run linux-desktop-mcp
"""

from fastmcp import FastMCP

from . import batch as batch_mod
from . import dstate, input, ocr
from .screen import shoot

mcp = FastMCP(
    "linux-desktop",
    instructions=(
        "Linux 桌面控制（Wayland/Hyprland）。优先用 batch 一次串多个动作，"
        "不要退化成单步点击。坐标一律是屏幕逻辑坐标（Hyprland/grim 体系），"
        "物理输入的缩放由服务端处理。自绘/无 a11y 的界面用 click_text（OCR 定位）"
        "或先 read_ocr 看屏幕文字再行动。"
    ),
)


@mcp.tool
def batch(actions: list[dict], screenshot: bool = False, continue_on_error: bool = False) -> dict:
    """批量执行桌面动作并回传增量状态。actions 每项 {op:..., ...}：
    click/click_text/move/type/key/scroll/wait_text/sleep/state。
    一次调用完成「找→点→验证」，替代多轮单步工具。"""
    return batch_mod.run(actions, screenshot_at_end=screenshot, continue_on_error=continue_on_error)


@mcp.tool
def click_text(text: str, min_score: float = 0.55) -> dict:
    """OCR 在屏幕上定位一段文字并点击其中心。返回命中详情与坐标。"""
    hit = ocr.find_text(text, min_score=min_score)
    if not hit:
        return {"ok": False, "error": f"屏幕上未找到文字: {text!r}", "screen_text": ocr.read_text()[:800]}
    input.click(hit.x, hit.y)
    return {"ok": True, "hit": {"text": hit.text, "x": hit.x, "y": hit.y, "score": hit.score}}


@mcp.tool
def wait_text(text: str, timeout: float = 10) -> dict:
    """轮询 OCR 直到屏幕出现指定文字（用于验证动作生效）。"""
    import time
    deadline = time.time() + timeout
    while time.time() < deadline:
        hit = ocr.find_text(text)
        if hit:
            return {"ok": True, "hit": {"text": hit.text, "x": hit.x, "y": hit.y, "score": hit.score}}
        time.sleep(0.8)
    return {"ok": False, "error": f"等待文字超时({timeout}s): {text!r}"}


@mcp.tool
def read_ocr(region: str | None = None) -> dict:
    """读屏幕文字（可指定区域 'x,y,w,h'）。返回行级文字与坐标。"""
    return {"ok": True, "lines": ocr.ocr_lines(region=region)[:40]}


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


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
