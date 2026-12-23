"""OCR 层：tesseract TSV 输出 → 行分组 → 模糊定位文字中心坐标。

对齐上游 fork 的 click_text / wait_text / read_ocr 能力：
热识别走整屏 TSV（一次 tesseract 调用），比逐词裁剪快得多。
"""

import csv
import difflib
import io
import os
import subprocess
from dataclasses import dataclass

from .config import TESSDATA, OCR_LANGS, ensure_cache
from .screen import shoot

SYSTEM_TESSDATA = "/usr/share/tessdata"

_merged_once: dict = {}


def _merged_tessdata() -> str | None:
    """把项目自带(chi_sim)与系统(eng/osd)的 traineddata 合并进缓存目录，返回路径。

    tesseract 的 TESSDATA_PREFIX 是整目录替换，不能两边混用；tesseract 还有个坑：
    语言加载失败时退出码仍为 0，所以这里必须先把语言文件凑齐。
    """
    if "path" in _merged_once:
        return _merged_once["path"]
    sources = [TESSDATA, __import__("pathlib").Path(SYSTEM_TESSDATA)]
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
        if not link.exists():
            try:
                os.symlink(f, link)
            except OSError:
                import shutil
                shutil.copy2(f, link)
    # TESSDATA_PREFIX 换目录后，tsv 等输出配置也从 <dir>/configs/ 找 —— 必须一并链入
    cfg_link = dst / "configs"
    sys_cfg = __import__("pathlib").Path(SYSTEM_TESSDATA) / "configs"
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
    x: int  # 行文字包围盒中心（屏幕逻辑坐标）
    y: int
    left: int
    top: int
    width: int
    height: int
    score: float  # 0~1 模糊匹配得分


def _langs() -> str:
    if OCR_LANGS:
        return OCR_LANGS
    langs = []
    if (TESSDATA / "chi_sim.traineddata").exists() or (TESSDATA / "chi_sim.traineddata").is_file():
        langs.append("chi_sim")
    # eng 是 tesseract 基础包必装
    langs.append("eng")
    return "+".join(langs)


def ocr_lines(png_path: str | None = None, region: str | None = None) -> list[dict]:
    """对整屏（或区域）OCR，返回行级结果 [{text,left,top,w,h}]，坐标为屏幕逻辑坐标。"""
    path = png_path or shoot(region)
    cmd = ["tesseract", path, "-l", _langs(), "--psm", "11", "tsv"]
    env = None
    td = _merged_tessdata()
    if td:
        # 本机 tesseract（老版）不认 --tessdata-dir CLI 参数（read_params_file 报错），
        # 只认 TESSDATA_PREFIX 环境变量
        env = dict(os.environ, TESSDATA_PREFIX=td)
    # 老版 tesseract 在 outputbase=stdout 时加载不了 tsv 配置（read_params_file: Can't open tsv），
    # 必须写临时文件再读
    out_base = str(ensure_cache() / "ocr-tmp")
    cmd.insert(2, out_base)
    import pathlib as _pl
    tsv_path = _pl.Path(out_base + ".tsv")
    for stale in (tsv_path, _pl.Path(out_base + ".txt")):
        try:
            stale.unlink()
        except OSError:
            pass
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=30, env=env)
    err = (r.stderr or "").strip()
    # tesseract 语言加载失败时退出码也是 0 —— 必须查 stderr，不能只看 rc
    if "Error opening data file" in err or "Failed loading language" in err:
        raise RuntimeError(f"tesseract 语言数据缺失: {err[:300]}")
    if r.returncode != 0:
        raise RuntimeError(f"tesseract 失败: {err[:300]}")
    if not tsv_path.exists():
        raise RuntimeError(f"tesseract 未产出 TSV（stderr: {err[:200]}）")
    r.stdout = tsv_path.read_text(errors="replace")

    # TSV: level page block par line word left top width height conf text
    rows = list(csv.DictReader(io.StringIO(r.stdout), delimiter="\t", quoting=csv.QUOTE_NONE))
    # 解析词级（level 5）——psm 11 稀疏模式不保证输出行级记录，自行按行聚合才稳
    groups: dict[tuple, list[dict]] = {}
    for row in rows:
        if row.get("level") != "5":  # level 5 = 词
            continue
        try:
            conf = float(row["conf"])
        except ValueError:
            continue
        text = (row.get("text") or "").strip()
        if conf < 30 or not text:
            continue
        key = (int(row["page_num"]), int(row["block_num"]), int(row["par_num"]), int(row["line_num"]))
        groups.setdefault(key, []).append({
            "text": text,
            "left": int(row["left"]),
            "top": int(row["top"]),
            "w": int(row["width"]),
            "h": int(row["height"]),
        })
    out = []
    for words in groups.values():
        words.sort(key=lambda w: w["left"])
        left = min(w["left"] for w in words)
        top = min(w["top"] for w in words)
        right = max(w["left"] + w["w"] for w in words)
        bottom = max(w["top"] + w["h"] for w in words)
        out.append({
            "text": " ".join(w["text"] for w in words),
            "left": left, "top": top,
            "w": right - left, "h": bottom - top,
        })
    # 区域截图时坐标是区域内的，换算回屏幕
    if region and not png_path:
        try:
            x0, y0 = (int(v) for v in region.split(",")[:2])
            for item in out:
                item["left"] += x0
                item["top"] += y0
        except ValueError:
            pass
    return out


def find_text(query: str, png_path: str | None = None, region: str | None = None,
              min_score: float = 0.55) -> TextHit | None:
    """在屏幕上模糊定位一段文字，返回最像一行的中心坐标。"""
    best: TextHit | None = None
    q = query.strip().lower()
    for item in ocr_lines(png_path, region):
        t = item["text"].lower()
        score = difflib.SequenceMatcher(None, q, t).ratio()
        if q and q in t:
            score = max(score, 0.95)
        if score >= min_score and (best is None or score > best.score):
            best = TextHit(
                text=item["text"],
                x=item["left"] + item["w"] // 2,
                y=item["top"] + item["h"] // 2,
                left=item["left"], top=item["top"],
                width=item["w"], height=item["h"],
                score=round(score, 3),
            )
    return best


def read_text(png_path: str | None = None, region: str | None = None) -> str:
    return "\n".join(item["text"] for item in ocr_lines(png_path, region))
