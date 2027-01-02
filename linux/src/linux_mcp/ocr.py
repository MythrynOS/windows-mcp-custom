"""OCR 层：tesserocr / tesseract TSV → 行 + 词盒 → 精确子串定位。

对齐上游 Windows 1.5.0 text_finder 的精度设计：
- 词级词盒保留：一行里同时有「删除 取消」时，只取匹配字词并集的中心点，
  不会误点整行中央空白（旧版只返回行中心，长行点偏是实测准确度主因之一）。
- 查询语言自适应：含中文用 chi_sim、纯英文用 eng，纯英文点击从 ~3s 降到 ~0.8s。
- 暗色主题自动反相：Capy/DSH 深色界面反相后识别更快更准（实测 3.1s → 1.4s）。
- 常驻 tesserocr API 按语言缓存 + 同图 OCR 短缓存，避免 wait_text/重复查询重算。
- 精确子串优先，找不到再做词窗模糊兜底；短查询不做模糊以免误命中。
"""

from __future__ import annotations

import csv
import difflib
import hashlib
import io
import os
import re
import subprocess
import threading
import time
import unicodedata
import pathlib
from collections import OrderedDict
from dataclasses import dataclass

from .config import TESSDATA, OCR_LANGS, ensure_cache
from .screen import shoot

SYSTEM_TESSDATA = "/usr/share/tessdata"

_merged_once: dict = {}
_fast_once: dict = {}
_api_lock = threading.Lock()
_api_cache: dict[str, object] = {}  # lang -> PyTessBaseAPI | False
_cache_lock = threading.Lock()
_ocr_cache: OrderedDict[str, tuple[float, list[dict]]] = OrderedDict()
_OCR_CACHE_TTL = 30.0
_OCR_CACHE_MAX = 16
_prewarm_lock = threading.Lock()
_prewarm_state: dict = {"started": False, "result": None}
_counter = {"n": 0}

# Windows.Media.Ocr / tesseract 中文偶发偏旁拆字修正（对齐上游）
_OCR_SPLIT_FIXES = (
    ("氵肖", "消"),
    ("讠吾", "语"),
    ("亻子", "仔"),
    ("亻尔", "你"),
    ("亻门", "们"),
    ("氵吉", "洁"),
    ("扌安", "按"),
)


def _merged_tessdata() -> str | None:
    """把项目自带(chi_sim)与系统(eng/osd)的 traineddata 合并进缓存目录，返回路径。"""
    if "path" in _merged_once:
        return _merged_once["path"]
    sources = [TESSDATA, pathlib.Path(SYSTEM_TESSDATA)]
    files = {}
    for src in sources:
        if src.is_dir():
            for f in src.glob("*.traineddata"):
                files.setdefault(f.name, f)
    if not files:
        _merged_once["path"] = None
        return None
    dst = ensure_cache() / "tessdata"
    dst.mkdir(exist_ok=True)
    for name, f in files.items():
        link = dst / name
        if link.is_symlink() and not link.exists():
            try:
                link.unlink()
            except OSError:
                pass
        if not link.exists():
            try:
                os.symlink(f, link)
            except OSError:
                import shutil
                shutil.copy2(f, link)
    cfg_link = dst / "configs"
    sys_cfg = pathlib.Path(SYSTEM_TESSDATA) / "configs"
    if cfg_link.is_symlink() and not cfg_link.exists():
        try:
            cfg_link.unlink()
        except OSError:
            pass
    if sys_cfg.is_dir() and not cfg_link.exists():
        try:
            os.symlink(sys_cfg, cfg_link)
        except OSError:
            import shutil
            shutil.copytree(sys_cfg, cfg_link)
    _merged_once["path"] = str(dst)
    return _merged_once["path"]


@dataclass
class TextHit:
    text: str
    x: int  # 匹配字词并集中心（屏幕逻辑坐标）
    y: int
    left: int
    top: int
    width: int
    height: int
    score: float  # 0~1 匹配得分
    matched: str = ""  # 实际匹配到的字词（保留原大小写）


_LANG_RE = re.compile(r"^[a-z0-9_]+(?:\+[a-z0-9_]+)*$")


def available_langs() -> list[str]:
    """返回 fast/merged tessdata 目录中实际可用的语言名（不含扩展名）。"""
    names: set[str] = set()
    for raw in (_fast_tessdata(), _merged_tessdata()):
        if not raw:
            continue
        d = pathlib.Path(raw)
        if d.is_dir():
            for f in d.glob("*.traineddata"):
                names.add(f.name[:-len(".traineddata")])
    return sorted(names)


def normalize_lang(lang: str | None) -> str | None:
    """校验并归一化 OCR 语言参数；None/空/auto 返回 None（使用默认语言）。"""
    if lang is None:
        return None
    s = str(lang).strip().lower()
    if not s or s == "auto":
        return None
    if not _LANG_RE.match(s):
        raise ValueError(f"非法 OCR 语言参数: {lang!r}（示例: eng / chi_sim / chi_sim+eng）")
    avail = available_langs()
    missing = [part for part in s.split("+") if part not in avail]
    if missing:
        raise ValueError(
            f"OCR 语言数据不可用: {', '.join(missing)}；可用: {', '.join(avail) or '无'}")
    return s


def _langs() -> str:
    if OCR_LANGS:
        return normalize_lang(OCR_LANGS) or OCR_LANGS
    langs = []
    if (TESSDATA / "chi_sim.traineddata").exists():
        langs.append("chi_sim")
    langs.append("eng")
    return "+".join(langs)


def _has_cjk(s: str) -> bool:
    for ch in s or "":
        if "\u3400" <= ch <= "\u9fff" or "\uf900" <= ch <= "\ufaff":
            return True
    return False


def _lang_for_query(query: str) -> str:
    """查询级语言选择：中文用 chi_sim（含拉丁也基本可读），纯英文用 eng 更快。"""
    if OCR_LANGS:
        return _langs()
    wanted = "chi_sim" if _has_cjk(query) else "eng"
    try:
        return normalize_lang(wanted) or _langs()
    except ValueError:
        return _langs()


def _fast_tessdata() -> str | None:
    """组装 fast 模型目录：项目 chi_sim(fast) + eng(fast, assets/tessdata-fast) + configs。"""
    if "path" in _fast_once:
        return _fast_once["path"]
    eng_fast = pathlib.Path(__file__).resolve().parent.parent.parent / "assets" / "tessdata-fast" / "eng.traineddata"
    dst = ensure_cache() / "tessdata-fast"
    dst.mkdir(exist_ok=True)
    for name, src in (("chi_sim.traineddata", TESSDATA / "chi_sim.traineddata"),
                      ("eng.traineddata", eng_fast)):
        link = dst / name
        if link.is_symlink() and not link.exists():
            try:
                link.unlink()
            except OSError:
                pass
        if not link.exists() and src.exists():
            try:
                os.symlink(src, link)
            except OSError:
                import shutil
                shutil.copy2(src, link)
    cfg = dst / "configs"
    sys_cfg = pathlib.Path(SYSTEM_TESSDATA) / "configs"
    if cfg.is_symlink() and not cfg.exists():
        try:
            cfg.unlink()
        except OSError:
            pass
    if not cfg.exists() and sys_cfg.is_dir():
        try:
            os.symlink(sys_cfg, cfg)
        except OSError:
            import shutil
            shutil.copytree(sys_cfg, cfg)
    ok = (dst / "chi_sim.traineddata").exists() and (dst / "eng.traineddata").exists()
    _fast_once["path"] = str(dst) if ok else None
    return _fast_once["path"]


def _api_for(lang: str):
    """按语言缓存常驻 tesserocr API（免每次加载模型）。"""
    if lang in _api_cache:
        val = _api_cache[lang]
        return val if val else None
    with _api_lock:
        if lang in _api_cache:
            val = _api_cache[lang]
            return val if val else None
        try:
            import tesserocr
            from PIL import Image  # noqa: F401
            td = _fast_tessdata() or _merged_tessdata()
            if not td:
                _api_cache[lang] = False
                return None
            _api_cache[lang] = tesserocr.PyTessBaseAPI(
                path=td, lang=lang, psm=tesserocr.PSM.SPARSE_TEXT)
        except Exception:
            _api_cache[lang] = False
        val = _api_cache[lang]
        return val if val else None


def prewarm_langs() -> list[str]:
    """启动预热语言列表：默认主语言 + eng（纯英文查询/read_ocr(lang='eng') 快路径）。"""
    base = _langs()
    langs = [base]
    if not OCR_LANGS and base != "eng" and "eng" in available_langs():
        langs.append("eng")
    return langs


def prewarm(lang: str | None = None) -> dict:
    """预热 PIL/tesserocr 模型并做一次极小识别，避免首次 read_ocr 冷启动。"""
    t0 = time.monotonic()
    try:
        from PIL import Image, ImageDraw
        target_lang = normalize_lang(lang) or _langs()
        api = _api_for(target_lang)
        if api is None:
            return {"ok": False, "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                    "error": "tesserocr API 不可用"}
        img = Image.new("L", (180, 48), 255)
        ImageDraw.Draw(img).text((6, 12), "OCR READY 123", fill=0)
        with _api_lock:
            api.SetImage(img)
            api.Recognize()
            api.GetTSVText(0)
        return {"ok": True, "lang": target_lang,
                "elapsed_ms": round((time.monotonic() - t0) * 1000, 1)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                "error": f"{type(exc).__name__}: {exc}"[:200]}


def prewarm_many(langs: list[str] | None = None) -> dict:
    """顺序预热多个语言模型；单个失败不阻止其余语言。"""
    t0 = time.monotonic()
    targets = list(langs) if langs is not None else prewarm_langs()
    results = [prewarm(lang) for lang in targets]
    return {"ok": bool(results) and all(r.get("ok") for r in results),
            "langs": targets, "results": results,
            "elapsed_ms": round((time.monotonic() - t0) * 1000, 1)}


def prewarm_async() -> None:
    """后台预热 OCR（由 MCP 服务入口调用；失败不影响正常按需加载）。"""
    from .config import OCR_PREWARM
    if not OCR_PREWARM:
        return
    with _prewarm_lock:
        if _prewarm_state["started"]:
            return
        _prewarm_state["started"] = True

    def _run() -> None:
        res = prewarm_many()
        with _prewarm_lock:
            _prewarm_state["result"] = res

    threading.Thread(target=_run, daemon=True, name="ocr-prewarm").start()


def _otsu_threshold(gray) -> int:
    hist = gray.histogram()
    total = sum(hist)
    if not total:
        return 128
    sum_all = sum(i * h for i, h in enumerate(hist))
    w_b = 0
    sum_b = 0.0
    best_var, best_t = -1.0, 128
    for t in range(256):
        w_b += hist[t]
        if w_b == 0:
            continue
        w_f = total - w_b
        if w_f == 0:
            break
        sum_b += t * hist[t]
        m_b = sum_b / w_b
        m_f = (sum_all - sum_b) / w_f
        var = w_b * w_f * (m_b - m_f) ** 2
        if var > best_var:
            best_var, best_t = var, t
    return best_t


def _preprocess(path: str, mode: str = "full"):
    """按场景预处理截图，返回 (PIL 图, 坐标缩放比例)。

    - full/ascii：暗色主题反相（tesseract 在深色 UI 上更快更准）；浅色保持原图。
    - cjk：暗色主题走 Otsu 阈值去背景/按钮边框 + 1.5x 放大（中文按钮/标签识别率
      实测显著提升：删除/取消/发送消息等从漏识别到全中）；坐标随后按 scale 还原。
    """
    from PIL import Image, ImageOps, ImageStat
    img = Image.open(path)
    img.load()
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    gray = img.convert("L")
    mean = ImageStat.Stat(gray).mean[0] if gray.size[0] and gray.size[1] else 255.0
    dark = mean < 115
    if mode == "cjk":
        if dark:
            thr = max(80, min(125, _otsu_threshold(gray) + 6))
            bw = gray.point(lambda v: 255 if v > thr else 0)
            inv = ImageOps.invert(bw)
            scale = 1.5
            out = inv.resize((max(1, round(inv.width * scale)), max(1, round(inv.height * scale))),
                             Image.Resampling.LANCZOS)
            return out, scale
        return gray, 1.0
    # v1.5.2：统一转灰度再反相。Tesseract 对带彩色背景的 RGB 图（典型场景：
    # Ctrl+A 全选后蓝底白字、暗色反相后变成橙底黑字）会整图返回空文本；
    # 灰度 L 图实测可完整识别选中文本，普通暗色/浅色页面也不受影响。
    if dark:
        return ImageOps.invert(gray), 1.0
    return gray, 1.0


def _join_words(words: list[dict]) -> str:
    """按中英文边界拼行文本：中文词间不加空格，拉丁词间加空格。"""
    parts: list[str] = []
    prev = ""
    for w in words:
        wt = str(w.get("t") or "")
        if not wt:
            continue
        if parts and not (_is_cjk(prev[-1]) or _is_cjk(wt[0])):
            parts.append(" ")
        parts.append(wt)
        prev = wt
    return "".join(parts)


def _is_cjk(ch: str) -> bool:
    return bool(ch) and unicodedata.east_asian_width(ch) in ("W", "F")


def _parse_tsv(tsv_text: str, scale: float = 1.0) -> list[dict]:
    """TSV 词级 → 行级（带 words 词盒与平均置信度），坐标还原到原图本地坐标。"""
    first = tsv_text.split("\n", 1)[0].split("\t", 1)[0].strip()
    if first != "level":
        tsv_text = ("level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\t"
                    "left\ttop\twidth\theight\tconf\ttext\n" + tsv_text)
    rows = list(csv.DictReader(io.StringIO(tsv_text), delimiter="\t", quoting=csv.QUOTE_NONE))
    groups: dict[tuple, list[dict]] = {}
    for row in rows:
        if row.get("level") != "5":
            continue
        text = (row.get("text") or "").strip()
        if not text:
            continue
        try:
            conf = float(row.get("conf"))
            left, top = int(row["left"]), int(row["top"])
            width, height = int(row["width"]), int(row["height"])
        except (TypeError, ValueError):
            continue
        if conf < 0:
            continue
        if scale != 1.0:
            left = round(left / scale)
            top = round(top / scale)
            width = max(1, round(width / scale))
            height = max(1, round(height / scale))
        key = (int(row["page_num"]), int(row["block_num"]),
               int(row["par_num"]), int(row["line_num"]))
        groups.setdefault(key, []).append({
            "t": text, "x": left, "y": top, "w": width, "h": height, "conf": conf,
        })
    lines: list[dict] = []
    for words in groups.values():
        words.sort(key=lambda w: w["x"])
        left = min(w["x"] for w in words)
        top = min(w["y"] for w in words)
        right = max(w["x"] + w["w"] for w in words)
        bottom = max(w["y"] + w["h"] for w in words)
        total_len = sum(len(w["t"]) for w in words) or 1
        conf = sum(w["conf"] * len(w["t"]) for w in words) / total_len
        lines.append({
            "text": _join_words(words),
            "left": left, "top": top, "w": right - left, "h": bottom - top,
            "conf": conf, "words": words,
        })
    lines.sort(key=lambda ln: (ln["top"], ln["left"]))
    return lines


def _recognize_data(png_path: str, lang: str, mode: str = "full",
                    meta: dict | None = None) -> list[dict]:
    """对图片做 OCR（带同图短缓存），返回行+词盒列表（原图本地坐标）。"""
    try:
        raw = pathlib.Path(png_path).read_bytes()
    except OSError:
        raw = b""
    key = hashlib.sha256(raw).hexdigest() + "|" + lang + "|" + mode
    now = time.monotonic()
    with _cache_lock:
        cached = _ocr_cache.get(key)
        if cached and now - cached[0] < _OCR_CACHE_TTL:
            _ocr_cache.move_to_end(key)
            if meta is not None:
                meta.update(cache_hit=True, lang=lang, mode=mode,
                            preprocess_ms=0.0, recognize_ms=0.0, parse_ms=0.0)
            return [dict(ln, words=[dict(w) for w in ln["words"]]) for ln in cached[1]]
    if meta is not None:
        meta.update(cache_hit=False, lang=lang, mode=mode)
    t_pre = time.monotonic()
    img, scale = _preprocess(png_path, mode)
    t_rec = time.monotonic()
    tsv_text: str | None = None
    api = _api_for(lang)
    if api is not None:
        try:
            with _api_lock:
                api.SetImage(img)
                api.Recognize()
                tsv_text = api.GetTSVText(0)
        except Exception:
            tsv_text = None
    if tsv_text is None:
        _counter["n"] += 1
        tmp = ensure_cache() / f"ocr-pre-{os.getpid()}-{_counter['n']}.png"
        try:
            img.save(tmp)
            out_base = str(ensure_cache() / f"ocr-tmp-{os.getpid()}-{_counter['n']}")
            tsv_path = pathlib.Path(out_base + ".tsv")
            for stale in (tsv_path, pathlib.Path(out_base + ".txt")):
                try:
                    stale.unlink()
                except OSError:
                    pass
            cmd = ["tesseract", str(tmp), out_base, "-l", lang, "--psm", "11", "tsv"]
            env = None
            td = _fast_tessdata() or _merged_tessdata()
            if td:
                env = dict(os.environ, TESSDATA_PREFIX=td)
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=30, env=env)
            err = (r.stderr or "").strip()
            if "Error opening data file" in err or "Failed loading language" in err:
                raise RuntimeError(f"tesseract 语言数据缺失: {err[:300]}")
            if r.returncode != 0:
                raise RuntimeError(f"tesseract 失败: {err[:300]}")
            if not tsv_path.exists():
                raise RuntimeError(f"tesseract 未产出 TSV（stderr: {err[:200]}）")
            tsv_text = tsv_path.read_text(errors="replace")
            try:
                tsv_path.unlink()
            except OSError:
                pass
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
    t_parse = time.monotonic()
    lines = _parse_tsv(tsv_text, scale=scale)
    if meta is not None:
        meta["preprocess_ms"] = round((t_rec - t_pre) * 1000, 1)
        meta["recognize_ms"] = round((t_parse - t_rec) * 1000, 1)
        meta["parse_ms"] = round((time.monotonic() - t_parse) * 1000, 1)
    with _cache_lock:
        _ocr_cache[key] = (time.monotonic(), lines)
        _ocr_cache.move_to_end(key)
        while len(_ocr_cache) > _OCR_CACHE_MAX:
            _ocr_cache.popitem(last=False)
    return [dict(ln, words=[dict(w) for w in ln["words"]]) for ln in lines]


def _offset_line(line: dict, ox: int, oy: int) -> dict:
    if not ox and not oy:
        return line
    out = dict(line)
    out["left"] = line["left"] + ox
    out["top"] = line["top"] + oy
    out["words"] = [dict(w, x=w["x"] + ox, y=w["y"] + oy) for w in line.get("words", [])]
    return out


def ocr_lines(png_path: str | None = None, region: str | None = None,
              lang: str | None = None, meta: dict | None = None) -> list[dict]:
    """对整屏/区域 OCR，返回行级结果 [{text,left,top,w,h}]（屏幕逻辑坐标）。"""
    t_shot = time.monotonic()
    path = png_path or shoot(region)
    if meta is not None:
        meta["screenshot_ms"] = 0.0 if png_path else round(
            (time.monotonic() - t_shot) * 1000, 1)
    target_lang = normalize_lang(lang) or _langs()
    lines = _recognize_data(path, target_lang, mode="full", meta=meta)
    filtered = [ln for ln in lines if ln.get("conf", 0) >= 30.0]
    chosen = filtered if filtered else lines
    ox = oy = 0
    if region and not png_path:
        try:
            ox, oy = (int(v) for v in region.split(",")[:2])
        except ValueError:
            pass
    out = []
    for ln in chosen:
        item = _offset_line(ln, ox, oy)
        out.append({"text": item["text"], "left": item["left"], "top": item["top"],
                    "w": item["w"], "h": item["h"]})
    return out


def _normalize_text(text: str) -> str:
    s = unicodedata.normalize("NFKC", text or "").lower()
    s = re.sub(r"\s+", "", s)
    for bad, good in _OCR_SPLIT_FIXES:
        if bad in s:
            s = s.replace(bad, good)
    return s


def _norm_cmp(s: str) -> str:
    return _normalize_text(s)


def _line_chars(line: dict) -> tuple[list[str], list[str], list[frozenset[int]], str]:
    """构建归一化字符序列、原字符序列、每字符所属词索引集合、显示文本。"""
    words = line.get("words") or []
    if not words:
        words = [{"t": line.get("text", ""), "x": line.get("left", 0),
                  "y": line.get("top", 0), "w": line.get("w", 0), "h": line.get("h", 0)}]
    chars: list[str] = []
    orig: list[str] = []
    sets: list[frozenset[int]] = []
    for wi, w in enumerate(words):
        wt = str(w.get("t") or "")
        wset = frozenset((wi,))
        for ch in wt:
            if ch.isspace():
                continue
            chars.append(unicodedata.normalize("NFKC", ch).lower())
            orig.append(ch)
            sets.append(wset)
    # 偏旁拆字修正：合并字符并同步词盒索引集合
    norm_chars = list(chars)
    norm_sets = list(sets)
    norm_orig = list(orig)
    for bad, good in _OCR_SPLIT_FIXES:
        pos = 0
        while True:
            joined = "".join(norm_chars)
            found = joined.find(bad, pos)
            if found == -1:
                break
            merged: set[int] = set()
            for s_item in norm_sets[found:found + len(bad)]:
                merged.update(s_item)
            frozen = frozenset(merged)
            norm_chars[found:found + len(bad)] = list(good)
            norm_sets[found:found + len(bad)] = [frozen] * len(good)
            norm_orig[found:found + len(bad)] = list(good)
            pos = found + len(good)
    return norm_chars, norm_orig, norm_sets, line.get("text", "")


def _candidate_from_span(line: dict, start: int, end: int, norm_sets: list[frozenset[int]],
                         norm_orig: list[str], score: float, matched: str) -> dict | None:
    words = line.get("words") or []
    if not words:
        return {
            "x": line["left"] + line["w"] // 2, "y": line["top"] + line["h"] // 2,
            "left": line["left"], "top": line["top"], "w": line["w"], "h": line["h"],
            "score": score, "matched": matched, "text": line.get("text", ""),
        }
    hit_indices: set[int] = set()
    for item in norm_sets[start:end]:
        hit_indices.update(item)
    if not hit_indices:
        return None
    hit_words = [words[i] for i in hit_indices if 0 <= i < len(words)]
    if not hit_words:
        return None
    x1 = min(int(w["x"]) for w in hit_words)
    y1 = min(int(w["y"]) for w in hit_words)
    x2 = max(int(w["x"]) + int(w["w"]) for w in hit_words)
    y2 = max(int(w["y"]) + int(w["h"]) for w in hit_words)
    return {
        "x": (x1 + x2) // 2, "y": (y1 + y2) // 2,
        "left": x1, "top": y1, "w": x2 - x1, "h": y2 - y1,
        "score": score, "matched": matched, "text": line.get("text", ""),
    }


# 代码/编号类查询的 OCR 常见形近混淆（1:1 字符映射，长度不变）：0↔o、1↔l/i、5↔s 等。
# 仅用于含数字的查询（订单号/单元格编号/版本号），避免把普通英文单词也折叠。
_CODE_FOLD = str.maketrans({"o": "0", "l": "1", "i": "1", "s": "5", "b": "8", "z": "2", "g": "6"})


def _fold_code(s: str) -> str:
    return s.translate(_CODE_FOLD)


def _match_line(line: dict, target: str, min_score: float, exact: bool) -> list[dict]:
    if not line.get("text") and not line.get("words"):
        return []
    norm_chars, norm_orig, norm_sets, _ = _line_chars(line)
    norm_line = "".join(norm_chars)
    if not norm_line:
        return []
    candidates: list[dict] = []
    if exact:
        if norm_line == target:
            c = _candidate_from_span(line, 0, len(norm_line), norm_sets, norm_orig, 1.0,
                                     "".join(norm_orig))
            if c:
                candidates.append(c)
        return candidates
    # 1) 精确子串：优先，且只取匹配字词并集的中心点
    start = 0
    found_any = False
    while True:
        pos = norm_line.find(target, start)
        if pos == -1:
            break
        found_any = True
        score = 1.0 if (pos == 0 and len(target) == len(norm_line)) else 0.95
        c = _candidate_from_span(line, pos, pos + len(target), norm_sets, norm_orig,
                                 score, "".join(norm_orig[pos:pos + len(target)]))
        if c:
            candidates.append(c)
        start = pos + 1
    if found_any:
        return candidates
    # 1b) 含数字的编号查询：做形近字符折叠后的精确子串（oRD-1oo5 → ORD-1005），
    #     仍要求与查询等长，防止把 ORD-1001 误配到 ORD-1015 / JORD-1015。
    has_digit = any(ch.isdigit() for ch in target)
    if has_digit and len(target) >= 4:
        ftarget = _fold_code(target)
        fline = _fold_code(norm_line)
        start = 0
        folded_found = False
        while True:
            pos = fline.find(ftarget, start)
            if pos == -1:
                break
            folded_found = True
            score = 1.0 if (pos == 0 and len(target) == len(norm_line)) else 0.95
            c = _candidate_from_span(line, pos, pos + len(target), norm_sets, norm_orig,
                                     score, "".join(norm_orig[pos:pos + len(target)]))
            if c:
                candidates.append(c)
            start = pos + 1
        if folded_found:
            return candidates
    # 2) 模糊兜底：滑窗对齐到字词盒；短查询不做模糊，避免单字误命中
    if len(target) < 3:
        return candidates
    best = None
    for delta in (0, -1, 1, -2, 2):
        wlen = len(target) + delta
        if wlen < 1 or wlen > len(norm_line):
            continue
        # 含数字的编号不允许短窗/宽松模糊：少一位数字也可能是另一条记录，宁可未命中也不误点
        if has_digit and len(target) >= 4 and wlen < len(target):
            continue
        for pos in range(0, len(norm_line) - wlen + 1):
            window = norm_line[pos:pos + wlen]
            ratio = difflib.SequenceMatcher(None, target, window).ratio()
            need = max(min_score, 0.9) if (has_digit and len(target) >= 4) else min_score
            if ratio < need:
                continue
            if best is None or ratio > best[0]:
                best = (ratio, pos, pos + wlen)
    if best is not None:
        ratio, s, e = best
        c = _candidate_from_span(line, s, e, norm_sets, norm_orig,
                                 min(0.94, round(ratio, 3)), "".join(norm_orig[s:e]))
        if c:
            candidates.append(c)
    return candidates


def find_text(query: str, png_path: str | None = None, region: str | None = None,
              min_score: float = 0.55, exact: bool = False) -> TextHit | None:
    """在屏幕上定位一段文字，返回匹配字词并集的中心坐标（非整行中心）。"""
    target = _normalize_text(query)
    if not target:
        return None
    path = png_path or shoot(region)
    mode = "cjk" if _has_cjk(query) else "ascii"
    lines = _recognize_data(path, _lang_for_query(query), mode=mode)
    ox = oy = 0
    if region and not png_path:
        try:
            ox, oy = (int(v) for v in region.split(",")[:2])
        except ValueError:
            pass
    # 先高置信度行，再低置信度兜底（细体/小字号英文 conf 常为 0）
    tiers = [
        [ln for ln in lines if ln.get("conf", 0) >= 30.0],
        [ln for ln in lines if ln.get("conf", 0) < 30.0],
    ]
    for tier in tiers:
        if not tier:
            continue
        cands: list[dict] = []
        for ln in tier:
            cands.extend(_match_line(ln, target, min_score, exact))
        if not cands:
            continue
        cands.sort(key=lambda c: (-c["score"], c["top"], c["left"]))
        c = cands[0]
        return TextHit(
            text=c["text"],
            x=c["x"] + ox, y=c["y"] + oy,
            left=c["left"] + ox, top=c["top"] + oy,
            width=c["w"], height=c["h"],
            score=round(float(c["score"]), 3),
            matched=c.get("matched", ""),
        )
    return None


def read_text(png_path: str | None = None, region: str | None = None) -> str:
    return "\n".join(item["text"] for item in ocr_lines(png_path, region))
