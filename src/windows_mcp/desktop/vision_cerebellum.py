"""通用可插拔“快视觉小脑”模块（Vision Cerebellum）。

设计目标：
- 在 MCP 进程内存中直接截屏并调用轻量视觉 API（零落盘、绕过宿主强制读图轮次），
  将“定位图标/自绘元素”与“视觉验收检查”压缩至 ~1–2 秒。
- 完全厂商无关：标准 OpenAI 兼容 `/chat/completions` 接口，无缝支持魔搭 ModelScope
  （Qwen3-VL / Qwen2.5-VL）、智谱 GLM-4V-Flash、阿里云百炼、Gemini OpenAI 兼容端点及本地 Ollama。
- 零额外重依赖（直接复用项目已安装的 requests 与 Pillow）；未配置环境变量时静默关闭、零开销。

环境变量或配置文件（优先级：环境变量 > ~/.windows-mcp/vision.toml > ~/.windows-mcp/config.toml [vision]）：
- WINDOWS_MCP_VISION_BASE_URL : OpenAI 兼容基础地址，例如 https://api-inference.modelscope.cn/v1/
- WINDOWS_MCP_VISION_API_KEY  : 接口密钥 / Access Token（本地 Ollama 可填任意非空字符串）
- WINDOWS_MCP_VISION_MODEL    : 视觉模型 ID，例如 Qwen/Qwen4-35B-A3B
- WINDOWS_MCP_VISION_TIMEOUT  : 可选请求超时秒数（默认 15.0）
"""

from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path
import re
import time
import tomllib
from typing import Any

import requests
from PIL import Image as PILImage
from PIL import ImageGrab

from windows_mcp.desktop.text_finder import escape_guard

_DEFAULT_TIMEOUT = 15.0
_MAX_VISION_DIM = 1280


class VisionNotConfigured(RuntimeError):
    """未配置快视觉小脑环境变量时抛出，提示调用方优雅回退。"""


def _default_config_paths() -> list[Path]:
    """返回快视觉小脑本地配置文件搜索路径（按优先级排序）。"""
    override = (os.environ.get("WINDOWS_MCP_VISION_CONFIG") or "").strip()
    if override:
        return [Path(override)]
    base = Path.home() / ".windows-mcp"
    return [base / "vision.toml", base / "config.toml"]


def _load_file_config() -> dict[str, Any]:
    """从本机用户私密目录读取 [vision]（或 vision.toml 顶层）配置，失败静默忽略。"""
    for path in _default_config_paths():
        try:
            if not path.is_file():
                continue
            raw = tomllib.loads(path.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if not isinstance(raw, dict):
            continue
        section = raw.get("vision") if isinstance(raw.get("vision"), dict) else raw
        if not isinstance(section, dict):
            continue
        if section.get("enabled") is False:
            return {"enabled": False}
        if any(section.get(k) for k in ("base_url", "api_key", "model")):
            return dict(section)
    return {}


def get_config() -> dict[str, Any] | None:
    """读取快视觉小脑配置（环境变量优先，其次本机 ~/.windows-mcp/vision.toml 或 config.toml）；缺失核心项返回 None。"""
    file_cfg = _load_file_config()
    if file_cfg.get("enabled") is False and not (
        os.environ.get("WINDOWS_MCP_VISION_BASE_URL")
        and os.environ.get("WINDOWS_MCP_VISION_API_KEY")
        and os.environ.get("WINDOWS_MCP_VISION_MODEL")
    ):
        return None

    base_url = (os.environ.get("WINDOWS_MCP_VISION_BASE_URL") or str(file_cfg.get("base_url") or "")).strip().rstrip("/")
    api_key = (os.environ.get("WINDOWS_MCP_VISION_API_KEY") or str(file_cfg.get("api_key") or "")).strip()
    model = (os.environ.get("WINDOWS_MCP_VISION_MODEL") or str(file_cfg.get("model") or "")).strip()
    if not (base_url and api_key and model):
        return None
    raw_timeout = os.environ.get("WINDOWS_MCP_VISION_TIMEOUT") or file_cfg.get("timeout") or _DEFAULT_TIMEOUT
    try:
        timeout = max(3.0, min(60.0, float(raw_timeout)))
    except (TypeError, ValueError):
        timeout = _DEFAULT_TIMEOUT
    raw_fallbacks = os.environ.get("WINDOWS_MCP_VISION_FALLBACK_MODELS")
    if raw_fallbacks is not None:
        fallbacks = [m.strip() for m in raw_fallbacks.split(",") if m.strip() and m.strip() != model]
    else:
        fb_raw = file_cfg.get("fallback_models") or []
        if isinstance(fb_raw, str):
            fb_raw = [m.strip() for m in fb_raw.split(",")]
        fallbacks = [str(m).strip() for m in fb_raw if str(m).strip() and str(m).strip() != model]
    endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    return {
        "endpoint": endpoint,
        "api_key": api_key,
        "model": model,
        "fallback_models": fallbacks,
        "timeout": timeout,
    }


def is_configured() -> bool:
    return get_config() is not None


_VISION_INSTRUCTION_ZH = (
    "- [快视觉小脑已启用] 遇到自绘图标、色盘、画布、极小工具栏按钮及画面验收时，"
    "优先使用 Batch 的 visual_click(target) / visual_drag(from_target,to_target) / visual_check(question)（1–2s 零落盘直出），"
    "替代反复 screenshot_after 截图找坐标；标准 UI 控件仍走 UIA 语义定位，表格读写用 paste_grid/read_cells；"
    "仅在视觉小脑未命中或最终高清终审时再回退主模型截图。"
)
_VISION_INSTRUCTION_EN = (
    "- [Fast Vision ENABLED] For custom-drawn icons, color palettes, canvases, small toolbar buttons, and visual verification, "
    "prefer Batch visual_click(target) / visual_drag(from_target,to_target) / visual_check(question) (~1.5s zero-offload) "
    "over repeated screenshot_after round-trips; keep UIA semantic ops for standard controls and paste_grid/read_cells for spreadsheets; "
    "fall back to main-model screenshots only on miss or final review."
)
_VISION_BATCH_PREFIX_ZH = "[快视觉小脑已启用：自绘图标/色盘/画布与验收优先 visual_click / visual_drag / visual_check]\n"
_VISION_BATCH_PREFIX_EN = "[Fast Vision ENABLED: prefer visual_click / visual_drag / visual_check for icons, palettes, canvases & visual checks]\n"


async def describe(mcp: Any, *, language: str = "en") -> bool:
    """当本机已配置快视觉小脑时，动态向 MCP 全局指令与 Batch 描述注入“视觉优先”策略；未配置时零改动。"""
    if not is_configured():
        return False
    is_zh = (language or "").lower().startswith("zh")
    inst_note = _VISION_INSTRUCTION_ZH if is_zh else _VISION_INSTRUCTION_EN
    batch_prefix = _VISION_BATCH_PREFIX_ZH if is_zh else _VISION_BATCH_PREFIX_EN

    cur_inst = str(getattr(mcp, "instructions", "") or "")
    if inst_note not in cur_inst:
        mcp.instructions = f"{cur_inst}\n{inst_note}".strip()

    tool = await mcp.get_tool("Batch")
    if tool is not None:
        desc = str(getattr(tool, "description", "") or "")
        if not desc.startswith(batch_prefix):
            tool.description = batch_prefix + desc
    return True


def test_connection() -> dict[str, Any]:
    """发送一张极小 64x64 纯色测试图验证当前视觉配置是否连通且支持多模态识图。"""
    img = PILImage.new("RGB", (64, 64), (30, 120, 220))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    prompt = '这是一张连通性测试图。请仅回复 JSON：{"ok": true, "color": "图片主色中文名"}'
    reply, elapsed = _call_vision_api(prompt, buf.getvalue(), max_tokens=64)
    return {
        "ok": True,
        "elapsed": round(elapsed, 2),
        "reply": reply.strip()[:120],
    }


def _capture_for_vision(
    region: list[int] | tuple[int, int, int, int] | None = None,
) -> tuple[bytes, tuple[int, int, int, int], tuple[int, int]]:
    """内存直截并压缩为适合轻量视觉模型的清晰 JPEG，返回 (jpeg_bytes, (ox, oy, orig_w, orig_h), (img_w, img_h))。"""
    escape_guard.check()
    if region is not None:
        ox, oy, rx, ry = int(region[0]), int(region[1]), int(region[2]), int(region[3])
        if rx <= ox or ry <= oy:
            raise ValueError(f"无效视觉截取区域: {region!r}")
        img = ImageGrab.grab(bbox=(ox, oy, rx, ry))
        orig_w, orig_h = rx - ox, ry - oy
    else:
        img = ImageGrab.grab()
        ox, oy = 0, 0
        orig_w, orig_h = img.size

    rgb = img.convert("RGB") if img.mode != "RGB" else img
    w, h = rgb.size
    if max(w, h) > _MAX_VISION_DIM:
        scale = _MAX_VISION_DIM / max(w, h)
        rgb = rgb.resize((max(1, round(w * scale)), max(1, round(h * scale))), PILImage.Resampling.LANCZOS)
    img_w, img_h = rgb.size
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=82, optimize=True)
    return buf.getvalue(), (ox, oy, orig_w, orig_h), (img_w, img_h)


def _extract_json(text: str) -> dict[str, Any]:
    """容错提取视觉模型返回文本中的 JSON 对象（兼容代码块、尾逗号、缺引号键名与正则兜底）。"""
    cleaned = (text or "").strip()
    if not cleaned:
        raise ValueError("视觉小脑返回空内容。")
    # 优先剥离 markdown 代码块
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.DOTALL)
    if fenced:
        cleaned = fenced.group(1).strip()
    else:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end > start:
            cleaned = cleaned[start : end + 1]
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass

    # 二次轻量修复：去除尾逗号、补全无引号键名（如 {"found": true, "x": 123, y: 456}）
    repaired = re.sub(r",\s*([}\]])", r"\1", cleaned)
    repaired = re.sub(r'([{,]\s*)([A-Za-z_][A-Za-z0-9_]*)(\s*:)', r'\1"\2"\3', repaired)
    try:
        obj = json.loads(repaired)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass

    # 三次正则兜底提取关键字段，避免轻微标点笔误中断整批
    fallback: dict[str, Any] = {}
    m_found = re.search(r'"?found"?\s*:\s*(true|false)', cleaned, re.I)
    if m_found:
        fallback["found"] = m_found.group(1).lower() == "true"
    m_pass = re.search(r'"?pass"?\s*:\s*(true|false)', cleaned, re.I)
    if m_pass:
        fallback["pass"] = m_pass.group(1).lower() == "true"
    mx = re.search(r'"?x"?\s*:\s*(-?\d+(?:\.\d+)?)', cleaned)
    my = re.search(r'"?y"?\s*:\s*(-?\d+(?:\.\d+)?)', cleaned)
    if mx and my:
        fallback["x"] = float(mx.group(1))
        fallback["y"] = float(my.group(1))
    m_from = re.search(r'"?(?:from|start)"?\s*:\s*\[\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\]', cleaned)
    m_to = re.search(r'"?(?:to|end)"?\s*:\s*\[\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\]', cleaned)
    if m_from and m_to:
        fallback["from"] = [float(m_from.group(1)), float(m_from.group(2))]
        fallback["to"] = [float(m_to.group(1)), float(m_to.group(2))]
    m_ans = re.search(r'"?(?:answer|note|reason)"?\s*:\s*"([^"]*)"', cleaned)
    if m_ans:
        fallback["answer"] = m_ans.group(1)
        fallback["note"] = m_ans.group(1)
    if fallback:
        return fallback
    raise ValueError(f"视觉小脑返回内容无法解析为 JSON: {cleaned[:120]}")


def _to_screen_point(
    raw_x: Any,
    raw_y: Any,
    bbox: tuple[int, int, int, int],
    img_size: tuple[int, int],
) -> tuple[int, int]:
    """将模型输出的坐标稳健换算为物理屏幕坐标。

    默认遵循提示词约定的 [0, 1000] 归一化坐标系；
    若模型误输出超过 1000 的真实图像像素，则自动按 img_size 比例兜底换算并裁剪至区域内。
    """
    ox, oy, orig_w, orig_h = bbox
    img_w, img_h = img_size
    fx, fy = float(raw_x), float(raw_y)
    if 0.0 <= fx <= 1000.0 and 0.0 <= fy <= 1000.0:
        sx = ox + round(fx * orig_w / 1000.0)
        sy = oy + round(fy * orig_h / 1000.0)
    else:
        # 兼容个别模型直接输出发送图像像素坐标的情况
        sx = ox + round(fx * orig_w / max(1, img_w))
        sy = oy + round(fy * orig_h / max(1, img_h))
    sx = max(ox, min(ox + orig_w - 1, int(sx)))
    sy = max(oy, min(oy + orig_h - 1, int(sy)))
    return sx, sy


def _extract_point_from_dict(
    data: dict[str, Any],
    bbox: tuple[int, int, int, int],
    img_size: tuple[int, int],
) -> tuple[int, int] | None:
    """支持 {x, y}、{point: [x, y]} 或 {bbox: [x1, y1, x2, y2]} 三种常见视觉定位格式。"""
    if "x" in data and "y" in data and data["x"] is not None and data["y"] is not None:
        return _to_screen_point(data["x"], data["y"], bbox, img_size)
    pt = data.get("point") or data.get("center") or data.get("loc")
    if isinstance(pt, (list, tuple)) and len(pt) == 2:
        return _to_screen_point(pt[0], pt[1], bbox, img_size)
    box = data.get("bbox") or data.get("box") or data.get("bbox_2d")
    if isinstance(box, (list, tuple)) and len(box) == 4:
        cx = (float(box[0]) + float(box[2])) / 2.0
        cy = (float(box[1]) + float(box[3])) / 2.0
        return _to_screen_point(cx, cy, bbox, img_size)
    return None


def _call_vision_api(prompt: str, jpeg_bytes: bytes, *, max_tokens: int = 256) -> tuple[str, float]:
    """向配置好的 OpenAI 兼容轻量视觉 API 发起一次零落盘识图请求，返回 (reply_text, elapsed_s)。"""
    cfg = get_config()
    if cfg is None:
        raise VisionNotConfigured(
            "未配置快视觉小脑（请运行根目录 Setup-Vision.cmd 或设置 WINDOWS_MCP_VISION_* 环境变量），"
            "可改用 screenshot_after=True 或 UIA 定位。"
        )
    escape_guard.check()
    b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    base_payload: dict[str, Any] = {
        "model": cfg["model"],
        "temperature": 0.0,
        "max_tokens": max_tokens,
        # 对 Qwen4/Qwen3.8 等默认开启思考链的模型强制直出 JSON，避免 reasoning_content 耗尽 token 导致空回复与高延迟
        "enable_thinking": False,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                ],
            }
        ],
    }
    headers = {
        "Authorization": f"Bearer {cfg['api_key']}",
        "Content-Type": "application/json",
    }
    models_to_try = [cfg["model"], *cfg.get("fallback_models", [])]
    t0 = time.perf_counter()
    resp = None
    last_err: Exception | None = None
    for m_idx, current_model in enumerate(models_to_try):
        payload = {**base_payload, "model": current_model}
        for attempt in range(2):
            escape_guard.check()
            try:
                resp = requests.post(cfg["endpoint"], headers=headers, json=payload, timeout=cfg["timeout"])
            except requests.RequestException as exc:
                last_err = exc
                resp = None
                if m_idx + 1 < len(models_to_try):
                    break
                if attempt == 0:
                    time.sleep(0.8)
                    continue
                raise RuntimeError(f"视觉小脑网络请求失败: {exc}") from exc
            escape_guard.check()
            # 兼容不接受 enable_thinking 扩展字段的第三方 OpenAI 后端：首次 400 自动剥离并立即重试一次
            if resp.status_code == 400 and "enable_thinking" in payload:
                payload = {k: v for k, v in payload.items() if k != "enable_thinking"}
                continue
            # 遇到 429 限流或 502/503 抖动：若有热备模型直接无缝切换，否则短暂退避重试 1 次
            if resp.status_code in (429, 502, 503):
                if m_idx + 1 < len(models_to_try):
                    break
                if attempt == 0:
                    time.sleep(0.9)
                    continue
            break
        if resp is not None and resp.status_code < 400:
            break
    elapsed = time.perf_counter() - t0
    if resp is None:
        raise RuntimeError(f"视觉小脑请求失败: {last_err}")
    if resp.status_code >= 400:
        body = (resp.text or "")[:240]
        raise RuntimeError(f"视觉小脑请求失败 (HTTP {resp.status_code}): {body}")
    data = resp.json()
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("视觉小脑响应缺少 choices。")
    msg = choices[0].get("message", {}) or {}
    content = msg.get("content", "")
    if isinstance(content, list):
        content = "".join(
            str(part.get("text", "")) for part in content if isinstance(part, dict)
        )
    text = str(content or "").strip()
    if not text and msg.get("reasoning_content"):
        text = str(msg.get("reasoning_content") or "").strip()
    return text, elapsed


def locate_target(
    target: str,
    *,
    region: list[int] | tuple[int, int, int, int] | None = None,
) -> dict[str, Any]:
    """在当前屏幕或指定窗口区域内，使用快视觉小脑定位单个目标的精确物理屏幕坐标。"""
    jpeg_bytes, bbox, img_size = _capture_for_vision(region)
    prompt = (
        "你是高精度桌面 GUI 坐标定位助手。请在截图中找出以下目标的精确点击中心点：\n"
        f"目标：{target}\n"
        "重要规则：仅当画面中明确可见该目标时才返回 found=true；若对应菜单未展开或画面中不存在该目标，必须返回 found=false，严禁胡乱指向外观相似的其他图标。\n"
        "严格仅输出一个 JSON 对象，不要附加任何解释或 Markdown。\n"
        "坐标使用 0 到 1000 的归一化整数（左上角为 x=0,y=0；右下角为 x=1000,y=1000）。\n"
        '找到时输出：{"found": true, "x": 500, "y": 300, "note": "简短确认"}\n'
        '未找到时输出：{"found": false, "note": "原因"}'
    )
    raw_text, elapsed = _call_vision_api(prompt, jpeg_bytes, max_tokens=160)
    parsed = _extract_json(raw_text)
    found = bool(parsed.get("found", True))
    pt = _extract_point_from_dict(parsed, bbox, img_size) if found else None
    if not found or pt is None:
        return {
            "found": False,
            "x": None,
            "y": None,
            "note": str(parsed.get("note") or "未在画面中找到目标"),
            "elapsed": round(elapsed, 2),
        }
    return {
        "found": True,
        "x": pt[0],
        "y": pt[1],
        "note": str(parsed.get("note") or ""),
        "elapsed": round(elapsed, 2),
    }


def locate_pair(
    from_target: str,
    to_target: str,
    *,
    region: list[int] | tuple[int, int, int, int] | None = None,
) -> dict[str, Any]:
    """单次截屏同时定位拖拽的起点与终点，节省一半视觉往返耗时。"""
    jpeg_bytes, bbox, img_size = _capture_for_vision(region)
    prompt = (
        "你是高精度桌面 GUI 坐标定位助手。请在截图中同时找出拖拽操作的起点和终点中心坐标：\n"
        f"起点目标：{from_target}\n"
        f"终点目标：{to_target}\n"
        "严格仅输出一个 JSON 对象，不要附加任何解释或 Markdown。\n"
        "坐标使用 0 到 1000 的归一化整数（左上角 0,0；右下角 1000,1000）。\n"
        '格式：{"found": true, "from": [x1, y1], "to": [x2, y2], "note": "简短确认"}\n'
        '任一未找到时输出：{"found": false, "note": "原因"}'
    )
    raw_text, elapsed = _call_vision_api(prompt, jpeg_bytes, max_tokens=200)
    parsed = _extract_json(raw_text)
    if not bool(parsed.get("found", True)):
        return {
            "found": False,
            "from_loc": None,
            "to_loc": None,
            "note": str(parsed.get("note") or "未找到拖拽起止目标"),
            "elapsed": round(elapsed, 2),
        }
    fr_raw = parsed.get("from") or parsed.get("start")
    to_raw = parsed.get("to") or parsed.get("end")
    fr_pt = _extract_point_from_dict({"point": fr_raw} if isinstance(fr_raw, list) else (fr_raw or {}), bbox, img_size)
    to_pt = _extract_point_from_dict({"point": to_raw} if isinstance(to_raw, list) else (to_raw or {}), bbox, img_size)
    if fr_pt is None or to_pt is None:
        return {
            "found": False,
            "from_loc": fr_pt,
            "to_loc": to_pt,
            "note": str(parsed.get("note") or "起止坐标解析失败"),
            "elapsed": round(elapsed, 2),
        }
    return {
        "found": True,
        "from_loc": list(fr_pt),
        "to_loc": list(to_pt),
        "note": str(parsed.get("note") or ""),
        "elapsed": round(elapsed, 2),
    }


def check_visual(
    question: str,
    *,
    region: list[int] | tuple[int, int, int, int] | None = None,
) -> dict[str, Any]:
    """零落盘视觉验收/状态核对：让快视觉小脑回答指定画面检查问题并返回 PASS/FAIL 与简短客观描述。"""
    jpeg_bytes, _bbox, _img_size = _capture_for_vision(region)
    prompt = (
        "你是客观严谨的桌面界面视觉检查员。请仅根据当前截图如实回答下方检查项，绝不臆造看不到的内容：\n"
        f"检查项：{question}\n"
        "严格仅输出一个 JSON 对象，不要附加任何 Markdown。\n"
        '格式：{"pass": true/false, "answer": "用1-2句中文简明描述你实际看到的画面事实"}'
    )
    raw_text, elapsed = _call_vision_api(prompt, jpeg_bytes, max_tokens=240)
    parsed = _extract_json(raw_text)
    passed = bool(parsed.get("pass", False))
    answer = str(parsed.get("answer") or parsed.get("reason") or raw_text).strip()
    return {
        "pass": passed,
        "answer": answer,
        "elapsed": round(elapsed, 2),
    }
