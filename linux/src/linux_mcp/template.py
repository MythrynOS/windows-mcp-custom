"""本地模板匹配（移植上游 1.5.0 的 capture_template / wait_template / click_template）。

模板只存进程内存（最多 TEMPLATE_MAX 个、每个 ≤512x512、TTL 600s），绝不落盘。
匹配算法：灰度归一化互相关（FFT），大图先半分辨率粗搜再全分辨率细化，
本地 numpy 即可，不调用任何视觉模型。
"""

from __future__ import annotations

import base64
import io
import threading
import time
from typing import Any

from .config import TEMPLATE_MAX, TEMPLATE_TTL

_STORE: dict[str, tuple[Any, float]] = {}
_LOCK = threading.Lock()


def _np():
    try:
        import numpy as np
        return np
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError(
            "模板匹配需要 numpy：请在 linux 目录执行 uv sync（依赖已写入 pyproject.toml）"
        ) from exc


def purge() -> None:
    now = time.monotonic()
    with _LOCK:
        for k in [k for k, (_, exp) in _STORE.items() if exp <= now]:
            _STORE.pop(k, None)
        while len(_STORE) > TEMPLATE_MAX:
            _STORE.pop(next(iter(_STORE)), None)


def parse_region4(value: Any, name: str = "region") -> tuple[int, int, int, int]:
    """解析 [left, top, right, bottom]（兼容 'x,y,w,h' / 'x,y wxh' 字符串）。"""
    if isinstance(value, str):
        s = value.strip()
        if " " in s and "x" in s:
            left, rest = s.split(None, 1)
            x, y = (int(v) for v in left.split(","))
            w, h = (int(v) for v in rest.replace("X", "x").split("x"))
            value = [x, y, x + w, y + h]
        else:
            parts = [p.strip() for p in s.split(",")]
            if len(parts) != 4:
                raise ValueError(f"{name} 需要 [left, top, right, bottom] 或 'x,y,w,h'")
            x, y, w, h = (int(p) for p in parts)
            value = [x, y, x + w, y + h]
    if (not isinstance(value, (list, tuple)) or len(value) != 4
            or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in value)):
        raise ValueError(f"{name} 必须是 [left, top, right, bottom] 整数。")
    l, t, r, b = (int(v) for v in value)
    if r <= l or b <= t:
        raise ValueError(f"{name} 右下角必须大于左上角。")
    return l, t, r, b


def _grab_gray(region: tuple[int, int, int, int] | None):
    from .screen import grab_gray
    return grab_gray(region)


def _half(a):
    np = _np()
    h, w = a.shape[0] // 2 * 2, a.shape[1] // 2 * 2
    if h < 2 or w < 2:
        return a
    return a[:h, :w].reshape(h // 2, 2, w // 2, 2).mean(axis=(1, 3)).astype(np.float32)


def _match_template(img, tpl) -> tuple[float, int, int]:
    """归一化互相关；返回 (score, x, y) 左上角坐标。"""
    np = _np()
    ih, iw = img.shape
    th, tw = tpl.shape
    if th > ih or tw > iw:
        raise ValueError(f"模板 {tw}x{th} 大于搜索区域 {iw}x{ih}。")
    if iw * ih > 600_000 and th >= 16 and tw >= 16:
        small_img = _half(img)
        small_tpl = _half(tpl)
        if small_tpl.shape[0] >= 4 and small_tpl.shape[1] >= 4:
            coarse_score, sx, sy = _match_template(small_img, small_tpl)
            if coarse_score >= 0.7:
                t = tpl - tpl.mean()
                t_norm = float(np.sqrt((t * t).sum())) or 1.0
                best = (-1.0, min(iw - tw, sx * 2), min(ih - th, sy * 2))
                for yy in range(max(0, sy * 2 - 4), min(ih - th, sy * 2 + 4) + 1):
                    for xx in range(max(0, sx * 2 - 4), min(iw - tw, sx * 2 + 4) + 1):
                        patch = img[yy:yy + th, xx:xx + tw]
                        pc = patch - patch.mean()
                        denom = float(np.sqrt((pc * pc).sum())) * t_norm
                        score = float((pc * t).sum() / denom) if denom > 1e-6 else 0.0
                        if score > best[0]:
                            best = (score, xx, yy)
                return best
    t = tpl - tpl.mean()
    t_norm = float(np.sqrt((t * t).sum()))
    if t_norm < 1.0:
        raise ValueError("模板近乎纯色，无法可靠匹配；请框选带纹理/文字的区域。")
    fh, fw = ih + th, iw + tw
    corr = np.fft.irfft2(
        np.fft.rfft2(img, (fh, fw)) * np.fft.rfft2(t[::-1, ::-1], (fh, fw)), (fh, fw)
    )[th - 1:ih, tw - 1:iw]
    integ = np.zeros((ih + 1, iw + 1), dtype=np.float64)
    integ[1:, 1:] = np.cumsum(np.cumsum(img, 0, dtype=np.float64), 1, dtype=np.float64)
    integ2 = np.zeros((ih + 1, iw + 1), dtype=np.float64)
    integ2[1:, 1:] = np.cumsum(np.cumsum(img.astype(np.float64) ** 2, 0), 1)

    def _win(ii):
        return ii[th:, tw:] - ii[:-th, tw:] - ii[th:, :-tw] + ii[:-th, :-tw]

    n = float(th * tw)
    local_var = _win(integ2) - _win(integ) ** 2 / n
    np.maximum(local_var, 0.0, out=local_var)
    denom = np.sqrt(local_var) * t_norm
    score = np.divide(corr, denom, out=np.zeros_like(corr, dtype=np.float64),
                      where=denom > 1e-6)
    idx = int(np.argmax(score))
    y, x = divmod(idx, score.shape[1])
    return float(score[y, x]), int(x), int(y)


def capture(name: str, region) -> dict:
    """截取区域存入内存模板库（不落盘）。"""
    np = _np()
    l, t, r, b = parse_region4(region, "capture_template.region")
    if r - l > 512 or b - t > 512 or r - l < 4 or b - t < 4:
        raise ValueError("capture_template.region 宽高需在 4–512px（模板只存内存）。")
    nm = str(name or "template").strip()
    if not nm:
        raise ValueError("capture_template.name 不能为空。")
    img, ox, oy = _grab_gray((l, t, r, b))
    arr = np.asarray(img, dtype=np.float32)
    if float(arr.std()) < 1.0:
        raise ValueError("capture_template 框选区域近乎纯色，无法可靠匹配；请框带纹理/文字处。")
    purge()
    with _LOCK:
        _STORE[nm] = (arr, time.monotonic() + TEMPLATE_TTL)
    return {"name": nm, "width": int(arr.shape[1]), "height": int(arr.shape[0]),
            "memory_kb": int(arr.nbytes // 1024), "ttl": int(TEMPLATE_TTL),
            "origin": [ox, oy], "disk": 0}


def _resolve(step: dict) -> Any:
    np = _np()
    b64 = step.get("template_b64")
    if b64:
        raw = base64.b64decode(b64, validate=True)
        if len(raw) > 262_144:
            raise ValueError("template_b64 解码后超过 256KB。")
        from PIL import Image
        img = Image.open(io.BytesIO(raw))
        img.load()
        if img.width > 512 or img.height > 512 or img.width < 4 or img.height < 4:
            raise ValueError("模板图片宽高需在 4–512px。")
        return np.asarray(img.convert("L"), dtype=np.float32)
    purge()
    name = str(step.get("name") or "template")
    with _LOCK:
        hit = _STORE.get(name)
    if hit is None:
        raise RuntimeError(
            f"[TEMPLATE_MISSING] 内存中没有模板 {name!r}（未 capture 或已过期清理）。"
            "先 capture_template(name, region=[l,t,r,b]) 再匹配；模板不落盘。")
    return hit[0]


def wait_match(step: dict) -> dict:
    """轮询匹配直到阈值/超时（默认阈值 0.9、超时 3s，上限 10s）。"""
    tpl = _resolve(step)
    th, tw = tpl.shape
    region = parse_region4(step["region"], "region") if step.get("region") is not None else None
    threshold = float(step.get("threshold", 0.9))
    if not 0.5 <= threshold <= 1.0:
        raise ValueError("threshold 需在 0.5–1.0。")
    timeout = min(10.0, float(step.get("timeout", 3.0)))
    if timeout < 0:
        raise ValueError("timeout 需在 0–10 秒。")
    start = time.monotonic()
    deadline = start + timeout
    best = -1.0
    while True:
        img, ox, oy = _grab_gray(region)
        arr = _np().asarray(img, dtype=_np().float32)
        score, x, y = _match_template(arr, tpl)
        best = max(best, score)
        if score >= threshold:
            return {"score": round(score, 3),
                    "x": int(ox + x + tw // 2), "y": int(oy + y + th // 2),
                    "left": int(ox + x), "top": int(oy + y),
                    "w": int(tw), "h": int(th),
                    "elapsed_ms": round((time.monotonic() - start) * 1000.0, 1)}
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"[TEMPLATE_NOT_FOUND] {timeout:.1f}s 内未匹配到模板"
                f"（最佳分数 {best:.3f} < 阈值 {threshold}）。"
                "目标可能未出现/已变化；可 hover 触发菜单后重试、缩小 region、"
                "或重新 capture_template。低分不点击。")
        time.sleep(0.08)


def names() -> list[str]:
    purge()
    with _LOCK:
        return list(_STORE.keys())
