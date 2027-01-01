"""OCR 层：tesseract TSV 输出 → 行分组 → 模糊定位文字中心坐标。

对齐上游 fork 的 click_text / wait_text / read_ocr 能力：
热识别走整屏 TSV（一次 tesseract 调用），比逐词裁剪快得多。
"""

import csv
import difflib
import io
import os
import re
import subprocess
import threading
import unicodedata
import pathlib
from dataclasses import dataclass

from .config import TESSDATA, OCR_LANGS, ensure_cache
from .screen import shoot

SYSTEM_TESSDATA = "/usr/share/tessdata"

_merged_once: dict = {}
_fast_once: dict = {}
_api_lock = threading.Lock()
_api_obj = None  # tesserocr.PyTessBaseAPI 常驻单例（延迟初始化）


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
    # TESSDATA_PREFIX 换目录后，tsv 等输出配置也从 <dir>/configs/ 找 —— 必须一并链入
    cfg_link = dst / "configs"
    sys_cfg = __import__("pathlib").Path(SYSTEM_TESSDATA) / "configs"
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


def _fast_tessdata() -> str | None:
    """组装 fast 模型目录：项目 chi_sim(fast) + eng(fast, assets/tessdata-fast) + configs。

    eng best(23MB) 换 fast(4MB) 实测区域识别提速 ~40%（582→346ms CLI）。
    """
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


def _api():
    """常驻 tesserocr API 单例：免掉 tesseract CLI 每次冷启动的进程+模型加载开销。

    实测（chi_sim+eng fast, 区域 700x120）：CLI 346ms → 常驻 API 245ms；
    单行区域 psm SINGLE_LINE 可到 56ms。不可用时返回 None，调用方走 CLI 兜底。
    """
    global _api_obj
    if _api_obj is not None:
        return _api_obj
    with _api_lock:
        if _api_obj is not None:
            return _api_obj
        try:
            import tesserocr
            from PIL import Image  # noqa: F401  tesserocr 需要 PIL 读 PNG
            td = _fast_tessdata() or _merged_tessdata()
            if not td:
                _api_obj = False
                return None
            _api_obj = tesserocr.PyTessBaseAPI(
                path=td, lang=_langs(), psm=tesserocr.PSM.SPARSE_TEXT)
        except Exception:
            _api_obj = False
        return _api_obj if _api_obj else None


def ocr_lines(png_path: str | None = None, region: str | None = None) -> list[dict]:
    """对整屏（或区域）OCR，返回行级结果 [{text,left,top,w,h}]，坐标为屏幕逻辑坐标。

    优先走 tesserocr 常驻 API（免 CLI 冷启动，实测区域识别 346→245ms、
    单行区域可到 56ms）；不可用时 CLI 兜底。
    """
    path = png_path or shoot(region)
    tsv_text: str | None = None
    api = _api()
    if api is not None:
        try:
            from PIL import Image
            with Image.open(path) as img:
                with _api_lock:
                    api.SetImage(img)
                    api.Recognize()
                    tsv_text = api.GetTSVText(0)
        except Exception:
            tsv_text = None  # API 路径失败降级 CLI
    if tsv_text is None:
        cmd = ["tesseract", path, "-l", _langs(), "--psm", "11", "tsv"]
        env = None
        td = _merged_tessdata()
        if td:
            # 本机 tesseract（老版）不认 --tessdata-dir CLI 参数（read_params_file 报错），
            # 只认 TESSDATA_PREFIX 环境变量
            env = dict(os.environ, TESSDATA_PREFIX=td)
    if tsv_text is None:
        # 老版 tesseract 在 outputbase=stdout 时加载不了 tsv 配置（read_params_file: Can't open tsv），
        # 必须写临时文件再读
        out_base = str(ensure_cache() / "ocr-tmp")
        cmd = ["tesseract", path, out_base, "-l", _langs(), "--psm", "11", "tsv"]
        env = None
        td = _merged_tessdata()
        if td:
            # 本机 tesseract（老版）不认 --tessdata-dir CLI 参数（read_params_file 报错），
            # 只认 TESSDATA_PREFIX 环境变量
            env = dict(os.environ, TESSDATA_PREFIX=td)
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
        tsv_text = tsv_path.read_text(errors="replace")

    # TSV: level page block par line word left top width height conf text
    # ★ GetTSVText 首行直接是数据行，没有 CLI 版的表头行 —— 缺表头就补一个
    first = tsv_text.split("\n", 1)[0].split("\t", 1)[0].strip()
    if first != "level":
        tsv_text = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n" + tsv_text
    rows = list(csv.DictReader(io.StringIO(tsv_text), delimiter="\t", quoting=csv.QUOTE_NONE))

    def _aggregate(min_conf: float) -> list[dict]:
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
            if conf < min_conf or not text:
                continue
            key = (int(row["page_num"]), int(row["block_num"]), int(row["par_num"]), int(row["line_num"]))
            groups.setdefault(key, []).append({
                "text": text,
                "left": int(row["left"]),
                "top": int(row["top"]),
                "w": int(row["width"]),
                "h": int(row["height"]),
            })
        res = []
        for words in groups.values():
            words.sort(key=lambda w: w["left"])
            left = min(w["left"] for w in words)
            top = min(w["top"] for w in words)
            right = max(w["left"] + w["w"] for w in words)
            bottom = max(w["top"] + w["h"] for w in words)
            res.append({
                "text": " ".join(w["text"] for w in words),
                "left": left, "top": top,
                "w": right - left, "h": bottom - top,
            })
        return res

    # 置信度 >=30 过滤噪声；若整张图一个词都没有（小字号英文/细体字实测 conf=0），
    # 降级接受低置信度结果，避免「画面明明有字却返回 0 行」。
    out = _aggregate(30.0)
    if not out:
        out = _aggregate(0.0)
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


def _norm_cmp(s: str) -> str:
    """匹配归一化：NFKC + 小写 + 去空白。

    tesseract 中文结果会在字间插空格（「打开 岗位 审阅」），不去空白
    时 `打开岗位审阅` 既不是子串、SequenceMatcher 分数也偏低（DSH 实测漏命中）。
    """
    s = unicodedata.normalize("NFKC", s or "").lower()
    return re.sub(r"\s+", "", s)


def find_text(query: str, png_path: str | None = None, region: str | None = None,
              min_score: float = 0.55) -> TextHit | None:
    """在屏幕上模糊定位一段文字，返回最像一行的中心坐标。"""
    best: TextHit | None = None
    q = _norm_cmp(query)
    for item in ocr_lines(png_path, region):
        t = _norm_cmp(item["text"])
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
