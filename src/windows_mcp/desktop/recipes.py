"""通用可覆盖的 Batch 配方存储（零新依赖，本机独立目录，绝不锁死）。

设计原则：
- 默认保存在 `%LOCALAPPDATA%\\windows-mcp\\recipes`（可通过环境变量
  `WINDOWS_MCP_RECIPE_DIR` 覆盖），避免个人软件流程或隐私字段误提交到 Git。
- 配方支持 `{{var}}` 简单参数占位符替换，方便同一流程复用不同输入。
- 软件更新/界面改版时，同名保存默认直接覆盖并自动递增 `version`；
  也支持随时 `list` / `get` / `delete`；执行失败会递增 `fail_count`，
  提醒模型接管修复后用同名 `save_recipe` 原地更新。
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# 允许中文、字母、数字、下划线、连字符和点（禁止路径分隔符与 ..）
_SAFE_NAME_RE = re.compile(r"^[\w\u4e00-\u9fff.-]{1,64}$")
_VAR_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")


def get_recipe_dir() -> Path:
    custom = os.environ.get("WINDOWS_MCP_RECIPE_DIR", "").strip()
    if custom:
        return Path(custom)
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    base = Path(local_app) if local_app else Path.home()
    return base / "windows-mcp" / "recipes"


def validate_recipe_name(name: str) -> str:
    cleaned = (name or "").strip()
    if not cleaned or ".." in cleaned or not _SAFE_NAME_RE.match(cleaned):
        raise ValueError(
            f"配方名 {name!r} 无效：仅支持 1~64 位中文、字母、数字、`_`、`-`、`.`，且不能包含 `..`。"
        )
    return cleaned


def _recipe_path(name: str) -> Path:
    safe = validate_recipe_name(name)
    return get_recipe_dir() / f"{safe}.json"


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def save_recipe(
    name: str,
    steps: list[dict[str, Any]],
    *,
    window: str | None = None,
    description: str | None = None,
    overwrite: bool = True,
) -> dict[str, Any]:
    """保存或覆盖一份 Batch 配方；同名覆盖时 version 自动 +1。"""
    path = _recipe_path(name)
    safe_name = path.stem
    path.parent.mkdir(parents=True, exist_ok=True)

    prev: dict[str, Any] | None = None
    if path.exists():
        if not overwrite:
            raise FileExistsError(f"配方 {safe_name!r} 已存在（如需覆盖请设 overwrite=True）。")
        try:
            prev = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            prev = None

    version = int(prev.get("version", 0)) + 1 if prev else 1
    record: dict[str, Any] = {
        "name": safe_name,
        "version": version,
        "description": (description if description is not None else (prev or {}).get("description", "")) or "",
        "window": window if window is not None else (prev or {}).get("window"),
        "updated_at": _now_iso(),
        "success_count": int((prev or {}).get("success_count", 0)) if not overwrite else 0,
        "fail_count": 0,
        "steps": steps,
    }
    # 覆写更新后重置失败计数（说明已按新版软件修正），保留版本号递增便于追踪
    if prev and overwrite:
        record["success_count"] = 0
        record["fail_count"] = 0

    tmp = path.with_suffix(f".json.{os.getpid()}.{time.time_ns()}.tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return record


def load_recipe(name: str) -> dict[str, Any]:
    path = _recipe_path(name)
    if not path.exists():
        raise FileNotFoundError(f"未找到配方 {path.stem!r}（目录: {get_recipe_dir()}）。")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("steps"), list):
        raise ValueError(f"配方 {path.stem!r} 文件格式损坏，请重新保存覆盖。")
    return data


def record_recipe_outcome(name: str, *, succeeded: bool) -> None:
    """更新配方成功/失败计数（不影响主流程）。"""
    try:
        path = _recipe_path(name)
        if not path.exists():
            return
        data = json.loads(path.read_text(encoding="utf-8"))
        if succeeded:
            data["success_count"] = int(data.get("success_count", 0)) + 1
            data["last_ok_at"] = _now_iso()
        else:
            data["fail_count"] = int(data.get("fail_count", 0)) + 1
            data["last_fail_at"] = _now_iso()
        tmp = path.with_suffix(f".json.{os.getpid()}.{time.time_ns()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        pass


def delete_recipe(name: str) -> bool:
    path = _recipe_path(name)
    if not path.exists():
        return False
    path.unlink()
    return True


def list_recipes() -> list[dict[str, Any]]:
    rdir = get_recipe_dir()
    if not rdir.exists():
        return []
    items: list[dict[str, Any]] = []
    for p in sorted(rdir.glob("*.json")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            items.append(
                {
                    "name": d.get("name", p.stem),
                    "version": d.get("version", 1),
                    "window": d.get("window"),
                    "steps": len(d.get("steps") or []),
                    "success_count": d.get("success_count", 0),
                    "fail_count": d.get("fail_count", 0),
                    "updated_at": d.get("updated_at", ""),
                    "description": d.get("description", ""),
                }
            )
        except Exception:
            continue
    return items


def apply_recipe_vars(obj: Any, variables: dict[str, Any] | None) -> Any:
    """递归替换步骤中的 `{{var}}` 占位符；未传入变量时原样返回。"""
    if not variables:
        return obj
    if isinstance(obj, str):
        def _rep(match: re.Match[str]) -> str:
            key = match.group(1)
            if key in variables:
                return "" if variables[key] is None else str(variables[key])
            return match.group(0)
        return _VAR_PLACEHOLDER_RE.sub(_rep, obj)
    if isinstance(obj, list):
        return [apply_recipe_vars(x, variables) for x in obj]
    if isinstance(obj, dict):
        return {k: apply_recipe_vars(v, variables) for k, v in obj.items()}
    return obj
