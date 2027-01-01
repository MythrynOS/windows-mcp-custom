"""快视觉小脑（移植自上游 windows-mcp/desktop/vision_cerebellum.py 1.4.1）。

可选、零侵入：未配置时 visual_* 工具返回明确的未配置提示，其余工具零改动。
配置优先级：环境变量 > ~/.config/linux-mcp/vision.toml > ~/.windows-mcp/vision.toml。
支持任意 OpenAI 兼容识图接口（免费魔搭 ModelScope Qwen、智谱、百炼、Ollama 等）。
"""

import base64
import io
import json
import os
import re
import time
import tomllib
from pathlib import Path
from typing import Any

import requests

_MAX_VISION_DIM = 1280  # 超过则等比缩小，控制轻量模型 token 与延迟
_DEFAULT_TIMEOUT = 15.0

_CONFIG_PATHS = [
    Path.home() / ".config" / "linux-mcp" / "vision.toml",
    Path.home() / ".windows-mcp" / "vision.toml",  # 与 Windows 版共用同一文件的兼容路径
]


class VisionNotConfigured(RuntimeError):
    pass


def _load_file_config() -> dict[str, Any]:
    for path in _CONFIG_PATHS:
        try:
            if path.exists():
                raw = tomllib.loads(path.read_text(encoding="utf-8-sig"))
                section = raw.get("vision", raw) if isinstance(raw, dict) else {}
                if any(section.get(k) for k in ("base_url", "api_key", "model")):
                    return dict(section)
        except Exception:  # noqa: BLE001 —— 配置损坏时静默跳过，不影响其余工具
            continue
    return {}


def get_config() -> dict[str, Any] | None:
    """环境变量优先，其次 vision.toml；base_url/api_key/model 任一缺失返回 None。"""
    fc = _load_file_config()
    base_url = (os.environ.get("LINUX_MCP_VISION_BASE_URL") or os.environ.get("WINDOWS_MCP_VISION_BASE_URL") or str(fc.get("base_url") or "")).strip().rstrip("/")
    api_key = (os.environ.get("LINUX_MCP_VISION_API_KEY") or os.environ.get("WINDOWS_MCP_VISION_API_KEY") or str(fc.get("api_key") or "")).strip()
    model = (os.environ.get("LINUX_MCP_VISION_MODEL") or os.environ.get("WINDOWS_MCP_VISION_MODEL") or str(fc.get("model") or "")).strip()
    if not (base_url and api_key and model):
        return None
    raw_timeout = os.environ.get("LINUX_MCP_VISION_TIMEOUT") or fc.get("timeout") or _DEFAULT_TIMEOUT
    try:
        timeout = float(raw_timeout)
    except (TypeError, ValueError):
        timeout = _DEFAULT_TIMEOUT
    raw_fb = os.environ.get("LINUX_MCP_VISION_FALLBACK_MODELS") or ""
    fallbacks = [m.strip() for m in raw_fb.split(",") if m.strip() and m.strip() != model]
    if not fallbacks:
        fb_raw = fc.get("fallback_models") or []
        if isinstance(fb_raw, str):
            fb_raw = [fb_raw]
        fallbacks = [str(m).strip() for m in fb_raw if str(m).strip() and str(m).strip() != model]
    endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    return {
        "base_url": base_url,
        "api_key": api_key,
        "model": model,
        "fallback_models": fallbacks,
        "endpoint": endpoint,
        "timeout": timeout,
    }


def is_configured() -> bool:
    return get_config() is not None


# 视觉优先策略注入文本（对齐上游 1.4.1 describe()）
_VISION_INSTRUCTION_ZH = (
    "- [快视觉已启用] 自绘图标、色盘、画布、小型工具栏按钮与视觉验收，优先用 "
    "visual_click(target) / visual_drag(from,to) / visual_check(question)（约 1.5s 零卸载）；"
    "标准控件继续用 a11y/OCR 定位；只在 miss 或最终复查时才用 screenshot 回主模型。"
)


def apply_vision_instructions(mcp) -> bool:
    """启动时若已配置快视觉小脑，向全局 instructions 注入视觉优先策略；未配置零改动。"""
    if not is_configured():
        return False
    cur = str(getattr(mcp, "instructions", "") or "")
    if _VISION_INSTRUCTION_ZH not in cur:
        mcp.instructions = f"{cur}\n{_VISION_INSTRUCTION_ZH}".strip()
    return True


def test_connection() -> dict[str, Any]:
    """64x64 纯色测试图验证连通性与多模态能力（对齐上游）。"""
    from PIL import Image as PILImage

    img = PILImage.new("RGB", (64, 64), (30, 120, 220))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    prompt = '这是一张连通性测试图。请仅回复 JSON：{"ok": true, "color": "图片主色中文名"}'
    reply, elapsed = _call_vision_api(prompt, buf.getvalue(), max_tokens=64)
    return {"ok": True, "elapsed": round(elapsed, 2), "reply": reply.strip()[:120]}


def _capture_for_vision(region: list[int] | tuple[int, int, int, int] | None = None):
    """grim 内存直截（PNG→PIL→JPEG），返回 (jpeg_bytes, (ox,oy,orig_w,orig_h), (img_w,img_h))。

    Linux 坐标系事实：grim 输出分辨率 = Hyprland 逻辑坐标（本机实测 1920x1080），
    所以这里换算出的屏幕点可直接喂给 input 层（缩放由 input 层统一处理）。
    """
    import subprocess

    from PIL import Image as PILImage

    from .config import ensure_cache

    tmp = ensure_cache() / "vision-capture.png"
    cmd = ["grim"]
    if region is not None:
        ox, oy, rx, ry = int(region[0]), int(region[1]), int(region[2]), int(region[3])
        if rx <= ox or ry <= oy:
            raise ValueError(f"无效视觉截取区域: {region!r}")
        # grim -g 用 'x,y w h' 格式
        cmd += ["-g", f"{ox},{oy} {rx - ox}x{ry - oy}"]
    cmd += [str(tmp)]
    # 宿主进程（如 MCP 客户端）未必带 Wayland 会话环境 —— 统一走 screen 层的环境自愈
    from .screen import wayland_env
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=15, env=wayland_env())
    if r.returncode != 0:
        raise RuntimeError(f"grim 失败: {(r.stderr or r.stdout).strip()[:200]}")
    img = PILImage.open(tmp)
    if region is not None:
        ox, oy = int(region[0]), int(region[1])
        orig_w, orig_h = int(region[2]) - ox, int(region[3]) - oy
    else:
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
    """三级容错解析（逐字移植上游）：代码块剥离 → 尾逗号/无引号键名修复 → 正则兜底。"""
    cleaned = (text or "").strip()
    if not cleaned:
        raise ValueError("视觉小脑返回空内容。")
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
    repaired = re.sub(r",\s*([}\]])", r"\1", cleaned)
    repaired = re.sub(r'([{,]\s*)([A-Za-z_][A-Za-z0-9_]*)(\s*:)', r'\1"\2"\3', repaired)
    try:
        obj = json.loads(repaired)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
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


def _to_screen_point(raw_x, raw_y, bbox, img_size) -> tuple[int, int]:
    """[0,1000] 归一化 → 屏幕逻辑坐标；>1000 的输出按图像像素比例兜底换算并钳制到区域内。"""
    ox, oy, orig_w, orig_h = bbox
    img_w, img_h = img_size
    fx, fy = float(raw_x), float(raw_y)
    if 0.0 <= fx <= 1000.0 and 0.0 <= fy <= 1000.0:
        sx = ox + round(fx * orig_w / 1000.0)
        sy = oy + round(fy * orig_h / 1000.0)
    else:
        sx = ox + round(fx * orig_w / max(1, img_w))
        sy = oy + round(fy * orig_h / max(1, img_h))
    return max(ox, min(ox + orig_w - 1, int(sx))), max(oy, min(oy + orig_h - 1, int(sy)))


def _extract_point_from_dict(data: dict, bbox, img_size) -> tuple[int, int] | None:
    """支持 {x,y} / {point:[x,y]} / {bbox:[x1,y1,x2,y2]} 三种常见格式（对齐上游）。"""
    if data.get("x") is not None and data.get("y") is not None:
        return _to_screen_point(data["x"], data["y"], bbox, img_size)
    pt = data.get("point") or data.get("center") or data.get("loc")
    if isinstance(pt, (list, tuple)) and len(pt) == 2:
        return _to_screen_point(pt[0], pt[1], bbox, img_size)
    box = data.get("bbox") or data.get("box") or data.get("bbox_2d")
    if isinstance(box, (list, tuple)) and len(box) == 4:
        return _to_screen_point((float(box[0]) + float(box[2])) / 2, (float(box[1]) + float(box[3])) / 2, bbox, img_size)
    return None


def _call_vision_api(prompt: str, jpeg_bytes: bytes, *, max_tokens: int = 256) -> tuple[str, float]:
    """OpenAI 兼容识图请求：热备模型切换 + 429/502 退避 + enable_thinking 400 自动剥离。"""
    cfg = get_config()
    if cfg is None:
        raise VisionNotConfigured(
            "未配置快视觉小脑：在 ~/.config/linux-mcp/vision.toml 写 [vision] base_url/api_key/model，"
            "或设 LINUX_MCP_VISION_* 环境变量（免费推荐魔搭 ModelScope Qwen/Qwen3.8-Flash-Next）。"
        )
    b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    base_payload: dict[str, Any] = {
        "temperature": 0.0,
        "max_tokens": max_tokens,
        # Qwen 系默认开思考链会耗尽 token 导致空回复，强制直出（后端不认时 400 自动剥离重试）
        "enable_thinking": False,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
            ],
        }],
    }
    headers = {"Authorization": f"Bearer {cfg['api_key']}", "Content-Type": "application/json"}
    models_to_try = [cfg["model"], *cfg.get("fallback_models", [])]
    t0 = time.perf_counter()
    resp = None
    last_err: Exception | None = None
    for m_idx, current_model in enumerate(models_to_try):
        payload = {**base_payload, "model": current_model}
        for attempt in range(2):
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
            if resp.status_code == 400 and "enable_thinking" in payload:
                payload = {k: v for k, v in payload.items() if k != "enable_thinking"}
                continue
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
        raise RuntimeError(f"视觉小脑请求失败 (HTTP {resp.status_code}): {(resp.text or '')[:240]}")
    data = resp.json()
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("视觉小脑响应缺少 choices。")
    msg = choices[0].get("message", {}) or {}
    content = msg.get("content", "")
    if isinstance(content, list):
        content = "".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
    text = str(content or "").strip()
    if not text and msg.get("reasoning_content"):
        text = str(msg.get("reasoning_content") or "").strip()
    return text, elapsed


def locate_target(target: str, *, region=None) -> dict[str, Any]:
    """视觉定位单个目标的精确屏幕坐标（found=false 防误点约束与上游逐字一致）。"""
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
        return {"found": False, "x": None, "y": None,
                "note": str(parsed.get("note") or "未在画面中找到目标"), "elapsed": round(elapsed, 2)}
    return {"found": True, "x": pt[0], "y": pt[1],
            "note": str(parsed.get("note") or ""), "elapsed": round(elapsed, 2)}


def locate_target_verified(target: str, *, region=None, frames: int = 2,
                           tol: int = 25) -> dict[str, Any]:
    """双帧一致性定位（小图标精度策略）：独立截两帧分别定位，
    两帧命中且相距 ≤tol px 才接受（取均值）；不一致则第三帧多数表决；
    仍不一致返回 found=false，绝不拿单帧结果硬点。"""
    import math
    total_ms = 0.0
    hits: list[tuple[int, int]] = []
    notes: list[str] = []
    for i in range(max(2, frames)):
        r = locate_target(target, region=region)
        total_ms += r.get("elapsed", 0) * 1000
        if r.get("found"):
            hits.append((int(r["x"]), int(r["y"])))
            if r.get("note"):
                notes.append(str(r["note"]))
        elif i >= 1 and hits:
            continue  # 首帧命中、次帧偶发未见 → 补一帧多数表决
        elif not r.get("found") and i >= 1:
            # 两帧都未见 → 采信未找到
            return {"found": False, "x": None, "y": None,
                    "note": r.get("note") or "两帧均未找到", "elapsed": round(total_ms / 1000, 2)}
    if len(hits) < 2:
        return {"found": False, "x": None, "y": None,
                "note": "定位帧不足", "elapsed": round(total_ms / 1000, 2)}
    # 一致性：任取两帧距离
    max_dist = max(math.dist(hits[i], hits[j]) for i in range(len(hits)) for j in range(i + 1, len(hits)))
    if max_dist <= tol:
        x = round(sum(h[0] for h in hits) / len(hits))
        y = round(sum(h[1] for h in hits) / len(hits))
        return {"found": True, "x": x, "y": y, "verified": True, "frames": len(hits),
                "max_dev": round(max_dist, 1),
                "note": " / ".join(notes[-1:]), "elapsed": round(total_ms / 1000, 2)}
    # 不一致 → 第三帧表决
    r3 = locate_target(target, region=region)
    total_ms += r3.get("elapsed", 0) * 1000
    if r3.get("found"):
        hits.append((int(r3["x"]), int(r3["y"])))
        # 多数表决：取与其他帧距离均 ≤tol*2 的点
        for p in set(hits):
            votes = sum(1 for q in hits if math.dist(p, q) <= tol * 2)
            if votes >= (len(hits) + 1) // 2 and votes >= 2:
                xs = [q[0] for q in hits if math.dist(p, q) <= tol * 2]
                ys = [q[1] for q in hits if math.dist(p, q) <= tol * 2]
                return {"found": True, "x": round(sum(xs) / len(xs)), "y": round(sum(ys) / len(ys)),
                        "verified": True, "frames": len(xs), "max_dev": round(max_dist, 1),
                        "note": "第三帧表决收敛", "elapsed": round(total_ms / 1000, 2)}
    return {"found": False, "x": None, "y": None,
            "note": f"双帧定位不一致（{max_dist:.0f}px），拒绝点击", "elapsed": round(total_ms / 1000, 2)}


def locate_pair(from_target: str, to_target: str, *, region=None) -> dict[str, Any]:
    """单次截屏同时定位拖拽起止点（省一半视觉往返，对齐上游）。"""
    jpeg_bytes, bbox, img_size = _capture_for_vision(region)
    prompt = (
        "你是高精度桌面 GUI 坐标定位助手。请在截图中同时找出拖拽操作的起点和终点中心坐标：\n"
        f"起点目标：{from_target}\n终点目标：{to_target}\n"
        "严格仅输出一个 JSON 对象，不要附加任何解释或 Markdown。\n"
        "坐标使用 0 到 1000 的归一化整数（左上角 0,0；右下角 1000,1000）。\n"
        '格式：{"found": true, "from": [x1, y1], "to": [x2, y2], "note": "简短确认"}\n'
        '任一未找到时输出：{"found": false, "note": "原因"}'
    )
    raw_text, elapsed = _call_vision_api(prompt, jpeg_bytes, max_tokens=200)
    parsed = _extract_json(raw_text)
    if not bool(parsed.get("found", True)):
        return {"found": False, "from_loc": None, "to_loc": None,
                "note": str(parsed.get("note") or "未找到拖拽起止目标"), "elapsed": round(elapsed, 2)}
    fr_raw = parsed.get("from") or parsed.get("start")
    to_raw = parsed.get("to") or parsed.get("end")
    fr_pt = _extract_point_from_dict({"point": fr_raw} if isinstance(fr_raw, list) else (fr_raw or {}), bbox, img_size)
    to_pt = _extract_point_from_dict({"point": to_raw} if isinstance(to_raw, list) else (to_raw or {}), bbox, img_size)
    if fr_pt is None or to_pt is None:
        return {"found": False, "from_loc": fr_pt, "to_loc": to_pt,
                "note": str(parsed.get("note") or "起止坐标解析失败"), "elapsed": round(elapsed, 2)}
    return {"found": True, "from_loc": list(fr_pt), "to_loc": list(to_pt),
            "note": str(parsed.get("note") or ""), "elapsed": round(elapsed, 2)}


def check_visual(question: str, *, region=None) -> dict[str, Any]:
    """视觉验收：让小脑如实回答画面检查项，返回 PASS/FAIL 与客观描述。"""
    jpeg_bytes, _bbox, _img = _capture_for_vision(region)
    prompt = (
        "你是客观严谨的桌面界面视觉检查员。请仅根据当前截图如实回答下方检查项，绝不臆造看不到的内容：\n"
        f"检查项：{question}\n"
        "严格仅输出一个 JSON 对象，不要附加任何 Markdown。\n"
        '格式：{"pass": true/false, "answer": "用1-2句中文简明描述你实际看到的画面事实"}'
    )
    raw_text, elapsed = _call_vision_api(prompt, jpeg_bytes, max_tokens=240)
    parsed = _extract_json(raw_text)
    return {"pass": bool(parsed.get("pass", False)),
            "answer": str(parsed.get("answer") or parsed.get("reason") or raw_text).strip(),
            "elapsed": round(elapsed, 2)}


def check_target_mismatch(target: str, x: int, y: int, window: str | None = None) -> str | None:
    """视觉点击前用 a11y 命中节点名做语义防混校验（对齐上游 1.5.0 UIA 名称校验）。"""
    try:
        from . import a11y
        hit = a11y.a11y_at_point(window, int(x), int(y))
    except Exception:
        return None
    if not hit.get("ok"):
        return None
    name = (hit.get("text") or "").strip()
    if not name:
        return None
    t = (target or "").lower()
    n = name.lower()
    pairs = (
        ("填充", "字体颜色"), ("字体颜色", "填充"),
        ("fill", "font color"), ("font color", "fill"),
        ("最大化", "还原"), ("maximize", "restore"),
    )
    for a, b in pairs:
        if a in t and b in n:
            return (f"[VISUAL_MISMATCH] visual_click 目标 {target!r} 命中的 a11y 节点名为 "
                    f"{name!r}（含 {b!r}），疑似点混相近图标，已取消点击。核对坐标或改用 click_text。")
    colors = {"蓝": "blue", "绿": "green", "橙": "orange", "黄": "yellow",
              "红": "red", "白": "white", "黑": "black", "紫": "purple",
              "粉": "pink", "灰": "gray", "棕": "brown", "青": "cyan"}
    want = {c for c in colors if c in t} | {c for c, e in colors.items() if e in t}
    got = {c for c in colors if c in n} | {c for c, e in colors.items() if e in n}
    if want and got and not (want & got):
        return (f"[VISUAL_MISMATCH] visual_click 目标 {target!r} 命中的 a11y 节点名为 "
                f"{name!r}，颜色不一致，已取消点击。核对坐标或改用 click_text。")
    return None
