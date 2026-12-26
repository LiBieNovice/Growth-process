"""Controlled local-directory renaming with explicit column mapping.

This module is deliberately separate from the uploaded-batch engine. Local
tasks address image files on the host running Asset Hub, never return or edit
an image's contents, require an explicit preview, and only change files when
the task is applied. Copy mode publishes new files exclusively; in-place mode
keeps an undo path in the task report.
"""
from __future__ import annotations

import csv
import filecmp
import io
import json
import os
import re
import secrets
import shutil
import threading
import time
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from .assets import (
    FIELD_HEADERS, SN_CANDIDATES, csv_safe, get_meta, normalize_cell,
)
from .audit import record_event
from .db import now_text
from .rename_engine import (
    IMAGE_EXTENSIONS, MAX_IMAGE_BYTES, MAX_QR_TEXT, _INVALID_CHARS,
    _WINDOWS_RESERVED, _norm_key, decode_qr,
)

ITEM_STATUS = {
    "ready": "待改名",
    "already_named": "已是目标名",
    "unmatched": "未匹配表格",
    "no_qr": "未识别二维码",
    "conflict": "命名冲突",
    "invalid_sn": "命名值无效",
    "error": "读取异常",
    "copied": "已复制并改名",
    "renamed": "已就地改名",
    "apply_error": "执行失败",
    "restored": "已恢复原名",
}
TASK_STATUS = {
    "preview": "待确认",
    "applied": "已执行",
    "partial": "部分完成",
    "blocked": "已阻止",
    "failed": "执行失败",
    "undone": "已撤销",
}
MODE_LABELS = {"copy": "复制到新目录并改名", "inplace": "原地改名"}
MAX_TEMPLATE_LENGTH = 120
MAX_DIRECTORY_FILES = 10000

_directory_lock = threading.Lock()
_task_id_re = re.compile(r"^[a-f0-9]{16}$")
_staging_token_re = re.compile(r"^[a-f0-9]{24}$")
_placeholder_re = re.compile(r"\{([^{}]+)\}")
_ALLOWED_PLACEHOLDERS = {"设备序列号", "资产编码"}


class DirectoryBlocked(ValueError):
    """A policy/preflight refusal that changed no image files."""


def _text(value: Any) -> str:
    return normalize_cell(value).strip() if value is not None else ""


def _norm_header(value: Any) -> str:
    return "" if value is None else str(value).replace("\ufeff", "").strip()


def normalize_name_template(template: str | None) -> str:
    text = (template or "").strip()
    if not text:
        return "{设备序列号}"
    if len(text) > MAX_TEMPLATE_LENGTH:
        raise ValueError(f"命名模板过长（最多 {MAX_TEMPLATE_LENGTH} 个字符）。")
    names: list[str] = []

    def take(match):
        name = match.group(1)
        if name not in _ALLOWED_PLACEHOLDERS:
            raise ValueError(f"命名模板不支持占位符「{{{name}}}」，仅支持 {{设备序列号}} 与 {{资产编码}}。")
        names.append(name)
        return ""

    leftover = _placeholder_re.sub(take, text)
    if "{" in leftover or "}" in leftover:
        raise ValueError("命名模板的花括号不成对或含有空占位符。")
    if not names:
        raise ValueError("命名模板至少需要包含一个占位符：{设备序列号} 或 {资产编码}。")
    return text


def render_name_template(template: str | None, sn: str, code: str) -> str:
    normalized = normalize_name_template(template)
    return normalized.replace("{设备序列号}", sn).replace("{资产编码}", code)


def validate_generated_stem(stem: str) -> tuple[bool, str]:
    if not isinstance(stem, str) or not stem.strip():
        return False, "生成的命名为空"
    if stem != stem.strip():
        return False, "生成的命名首尾含空白"
    if stem in (".", "..") or stem.endswith("."):
        return False, "生成的命名不能以点号结尾"
    if any(ch in _INVALID_CHARS for ch in stem):
        return False, "生成的命名含有文件名非法字符（<>:\"/\\|?*）"
    if stem.split(".")[0].upper() in _WINDOWS_RESERVED:
        return False, "生成的命名是系统保留文件名"
    if len(stem) > 200 or len(stem.encode("utf-8")) > 240:
        return False, "生成的命名过长"
    return True, ""


def _within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _resolved_source(value: str) -> Path:
    text = (value or "").strip()
    if not text:
        raise ValueError("请填写源目录。")
    try:
        source = Path(text).expanduser().resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"源目录不存在或无法访问：{text}") from exc
    if not source.is_dir():
        raise ValueError(f"源路径不是文件夹：{source}")
    return source


def _resolved_output(value: str, source: Path) -> Path:
    text = (value or "").strip()
    if not text:
        raise ValueError("请填写复制目标目录。")
    try:
        destination = Path(text).expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"复制目标目录无效：{text}") from exc
    if destination.exists():
        if not destination.is_dir():
            raise ValueError(f"复制目标路径已存在但不是文件夹：{destination}")
    elif not destination.parent.is_dir():
        raise ValueError("复制目标目录的上级目录不存在；请先选择已有位置，再填写新文件夹名。")
    src_key, dst_key = _norm_key(str(source)), _norm_key(str(destination))
    if (
        src_key == dst_key or _within(destination, source) or _within(source, destination)
    ):
        raise ValueError("复制模式的源目录与目标目录不能相同，也不能互相包含。")
    return destination


def validate_directory_settings(
    source_dir: str, output_dir: str, mode: str, recursive: bool, preserve_structure: bool,
) -> dict:
    if mode not in MODE_LABELS:
        raise ValueError("操作模式无效，请选择复制到新目录或原地改名。")
    source = _resolved_source(source_dir)
    if mode == "copy":
        destination = _resolved_output(output_dir, source)
    else:
        destination = source
    return {
        "source_dir": str(source), "output_dir": str(destination), "mode": mode,
        "recursive": bool(recursive), "preserve_structure": bool(preserve_structure) if mode == "copy" else True,
    }


def _safe_rel_join(root: Path, rel: str) -> Path:
    posix = PurePosixPath(rel or "")
    if not rel or posix.is_absolute() or any(part in ("..", "") for part in posix.parts):
        raise ValueError("任务中的相对路径无效。")
    candidate = root.joinpath(*posix.parts)
    if not _within(candidate.resolve(strict=False), root.resolve()):
        raise ValueError("任务路径超出允许的目录。")
    return candidate


def _asset_column_value(row, column: str, sn_column: str) -> str:
    if column == "资产编码":
        return _text(row["asset_code"])
    if column == sn_column:
        return _text(row["sn"])
    try:
        attrs = json.loads(row["attributes"] or "{}")
    except (ValueError, TypeError):
        attrs = {}
    if isinstance(attrs, dict) and column in attrs:
        return _text(attrs.get(column))
    reverse = {header: field for field, header in FIELD_HEADERS.items()}
    field = reverse.get(column)
    if field and field not in ("asset_code", "sn"):
        return _text(row[field])
    return ""


def ledger_columns(conn) -> dict:
    sn_column = get_meta(conn, "sn_column", "设备序列号") or "设备序列号"
    try:
        headers = json.loads(get_meta(conn, "excel_headers", "[]") or "[]")
    except (ValueError, TypeError):
        headers = []
    rows = conn.execute("SELECT * FROM assets ORDER BY id ASC").fetchall()
    names: list[str] = []
    for candidate in ["资产编码", sn_column, *headers]:
        if isinstance(candidate, str) and candidate.strip() and candidate not in names:
            names.append(candidate)
    for row in rows:
        try:
            attrs = json.loads(row["attributes"] or "{}")
        except (ValueError, TypeError):
            attrs = {}
        if isinstance(attrs, dict):
            for key in attrs:
                if isinstance(key, str) and key.strip() and key not in names:
                    names.append(key)
    columns = []
    for name in names:
        values = [_asset_column_value(row, name, sn_column) for row in rows]
        non_empty = [value for value in values if value]
        samples: list[str] = []
        for value in non_empty:
            if value not in samples:
                samples.append(value[:40])
            if len(samples) >= 3:
                break
        columns.append({
            "name": name, "non_empty": len(non_empty), "total": len(rows), "samples": samples,
        })
    return {"columns": columns, "rows": len(rows), "sn_column": sn_column}


def _mapping_from_rows(
    headers: list[str], data_rows: list[tuple], match_col: str, name_col: str,
    getter: Callable[[Any, str], str] | None = None,
) -> tuple[dict[str, str | None], dict]:
    columns = {name: i for i, name in enumerate(headers)}
    if match_col not in columns:
        raise ValueError(f"匹配列「{match_col}」不在可用列中。")
    if name_col not in columns:
        raise ValueError(f"命名取值列「{name_col}」不在可用列中。")
    mi, ni = columns[match_col], columns[name_col]
    counts = {match_col: 0, name_col: 0}
    total = 0
    mapping: dict[str, str | None] = {}
    for row in data_rows:
        def value(index: int) -> str:
            raw = row[index] if index < len(row) else None
            return getter(raw, headers[index]) if getter else _text(raw)
        match_value, name_value = value(mi), value(ni)
        if not match_value and not name_value:
            continue
        total += 1
        if match_value:
            counts[match_col] += 1
        if name_value:
            counts[name_col] += 1
        if not match_value:
            continue
        if match_value not in mapping:
            mapping[match_value] = name_value
        elif mapping[match_value] != name_value:
            # A repeated key with contradicting names must not pick one silently.
            mapping[match_value] = None
    if counts[match_col] == 0:
        raise ValueError(f"匹配列「{match_col}」没有非空值，不能用于匹配二维码。")
    if counts[name_col] == 0:
        raise ValueError(f"命名取值列「{name_col}」整列为空，请选择有内容的列。")
    return mapping, {
        "rows": total, "match_non_empty": counts[match_col], "name_non_empty": counts[name_col],
        "conflicting_keys": sum(1 for value in mapping.values() if value is None),
    }


def build_ledger_mapping(conn, match_col: str, name_col: str) -> tuple[dict[str, str | None], dict]:
    match_col, name_col = (match_col or "").strip(), (name_col or "").strip()
    if not match_col or not name_col:
        raise ValueError("请选择匹配列和命名取值列。")
    info = ledger_columns(conn)
    if info["rows"] == 0:
        raise ValueError("当前台账为空，请先导入资产台账，或上传一张临时匹配表格。")
    names = [item["name"] for item in info["columns"]]
    if match_col not in names:
        raise ValueError(f"当前台账没有匹配列「{match_col}」。")
    if name_col not in names:
        raise ValueError(f"当前台账没有命名取值列「{name_col}」。")
    sn_column = info["sn_column"]
    rows = conn.execute("SELECT * FROM assets ORDER BY id ASC").fetchall()

    def getter(raw, header):
        return _text(raw)

    # Reuse the same duplicate-key rule as an uploaded workbook.
    wrapped = []
    for row in rows:
        wrapped.append(tuple(_asset_column_value(row, col, sn_column) for col in names))
    mapping, stats = _mapping_from_rows(names, wrapped, match_col, name_col, getter)
    stats["conflicting_keys"] = sum(1 for value in mapping.values() if value is None)
    return mapping, stats


def _parse_sheet_for_mapping(ws) -> tuple[int | None, list[str], list[tuple]]:
    rows = list(ws.iter_rows(values_only=True))
    header_idx = None
    for idx, row in enumerate(rows[:40]):
        names = [_norm_header(cell) for cell in row]
        if "资产编码" in names or any(candidate in names for candidate in SN_CANDIDATES):
            header_idx = idx
            break
    if header_idx is None:
        for idx, row in enumerate(rows[:40]):
            if sum(1 for cell in row if _norm_header(cell)) >= 2:
                header_idx = idx
                break
    if header_idx is None:
        return None, [], []
    raw_headers = list(rows[header_idx])
    headers: list[str] = []
    seen: dict[str, int] = {}
    for i, raw in enumerate(raw_headers):
        name = _norm_header(raw) or f"未命名列{i + 1}"
        seen[name] = seen.get(name, 0) + 1
        headers.append(name if seen[name] == 1 else f"{name}（{seen[name]}）")
    data_rows = []
    for row in rows[header_idx + 1:]:
        # Pad short rows so mappings can index every header safely.
        padded = tuple(row) + (None,) * max(0, len(headers) - len(row))
        if any(_norm_header(cell) for cell in padded):
            data_rows.append(padded[:len(headers)])
    return header_idx, headers, data_rows


def _read_mapping_workbook(path: Path) -> dict:
    from openpyxl import load_workbook

    try:
        wb = load_workbook(filename=str(path), read_only=True, data_only=True)
    except Exception as exc:
        raise ValueError("无法读取匹配表格，请确认它是有效的 .xlsx 工作簿。") from exc
    try:
        for ws in wb.worksheets:
            if getattr(ws, "sheet_state", "visible") != "visible":
                continue
            idx, headers, rows = _parse_sheet_for_mapping(ws)
            if idx is not None:
                return {"sheet": ws.title, "headers": headers, "rows": rows, "header_row": idx + 1}
        raise ValueError("工作簿中没有找到可用的表头（已检查各可见工作表前 40 行）。")
    finally:
        wb.close()


def inspect_workbook(path: str | Path) -> dict:
    parsed = _read_mapping_workbook(Path(path))
    headers, rows = parsed["headers"], parsed["rows"]
    columns = []
    for index, header in enumerate(headers):
        values = [_text(row[index]) if index < len(row) else "" for row in rows]
        non_empty = [value for value in values if value]
        samples: list[str] = []
        for value in non_empty:
            if value not in samples:
                samples.append(value[:40])
            if len(samples) >= 3:
                break
        columns.append({
            "name": header, "non_empty": len(non_empty), "total": len(rows), "samples": samples,
        })
    defaults = [item["name"] for item in columns if item["non_empty"] > 0]
    default_match = "资产编码" if "资产编码" in defaults else (defaults[0] if defaults else "")
    default_name = next((name for name in SN_CANDIDATES if name in defaults), "")
    return {
        "sheet": parsed["sheet"], "header_row": parsed["header_row"],
        "headers": headers, "columns": columns, "rows": len(rows),
        "default_match": default_match, "default_name": default_name,
    }


def build_workbook_mapping(path: str | Path, match_col: str, name_col: str) -> tuple[dict[str, str | None], dict]:
    parsed = _read_mapping_workbook(Path(path))
    mapping, stats = _mapping_from_rows(parsed["headers"], parsed["rows"], match_col, name_col)
    stats["sheet"] = parsed["sheet"]
    return mapping, stats


def stage_workbook(conn, data_dir: str | Path, storage, settings: dict, user_id: int | None) -> dict:
    filename = Path((getattr(storage, "filename", "") or "").replace("\\", "/")).name
    if not filename or not filename.lower().endswith(".xlsx"):
        raise ValueError("临时匹配表格仅支持 .xlsx 文件。")
    normalized_settings = validate_directory_settings(
        settings.get("source_dir", ""), settings.get("output_dir", ""),
        settings.get("mode", ""), bool(settings.get("recursive")), bool(settings.get("preserve_structure")),
    )
    token = secrets.token_hex(12)
    rel = f"directory_staging/{token}.xlsx"
    path = Path(data_dir) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        storage.save(str(path))
        if not path.is_file() or path.stat().st_size <= 0:
            raise ValueError("上传的匹配表格为空。")
        info = inspect_workbook(path)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    stamp = now_text()
    with conn:
        conn.execute(
            "INSERT INTO directory_staging(token, filename, path_rel, created_by, created_at, settings_json) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (token, filename, rel, user_id, stamp, json.dumps(normalized_settings, ensure_ascii=False)),
        )
    return {"token": token, "filename": filename, "info": info, "settings": normalized_settings}


def load_staging(conn, data_dir: str | Path, token: str, user_id: int | None) -> dict:
    if not _staging_token_re.fullmatch(token or ""):
        raise ValueError("上传会话无效，请重新选择工作簿。")
    row = conn.execute(
        "SELECT * FROM directory_staging WHERE token = ? AND created_by = ?", (token, user_id),
    ).fetchone()
    if row is None:
        raise ValueError("上传会话已失效或已使用，请重新选择工作簿。")
    path = Path(data_dir) / row["path_rel"]
    if not path.is_file():
        raise ValueError("暂存的匹配表格已丢失，请重新选择工作簿。")
    try:
        settings = json.loads(row["settings_json"])
    except (ValueError, TypeError) as exc:
        raise ValueError("上传会话数据损坏，请重新选择工作簿。") from exc
    try:
        info = inspect_workbook(path)
    except ValueError:
        raise
    return {"token": token, "filename": row["filename"], "path": path, "settings": settings, "info": info}


def discard_staging(conn, data_dir: str | Path, token: str) -> None:
    if not _staging_token_re.fullmatch(token or ""):
        return
    row = conn.execute("SELECT path_rel FROM directory_staging WHERE token = ?", (token,)).fetchone()
    with conn:
        conn.execute("DELETE FROM directory_staging WHERE token = ?", (token,))
    if row:
        path = Path(data_dir) / row["path_rel"]
        if path.parent.resolve() == (Path(data_dir) / "directory_staging").resolve():
            path.unlink(missing_ok=True)


def get_task(conn, task_id: str):
    if not _task_id_re.fullmatch(task_id or ""):
        return None
    return conn.execute("SELECT * FROM directory_tasks WHERE id = ?", (task_id,)).fetchone()


def get_directory_items(conn, task_id: str):
    return conn.execute(
        "SELECT * FROM directory_items WHERE task_id = ? ORDER BY seq ASC", (task_id,),
    ).fetchall()


def directory_counts(conn, task_id: str) -> dict:
    counts = {key: 0 for key in ITEM_STATUS}
    for row in conn.execute(
        "SELECT status, COUNT(*) AS n FROM directory_items WHERE task_id = ? GROUP BY status", (task_id,),
    ):
        if row["status"] in counts:
            counts[row["status"]] = row["n"]
    total = sum(counts.values())
    return {
        "total": total, "ready": counts["ready"], "already_named": counts["already_named"],
        "unmatched": counts["unmatched"], "no_qr": counts["no_qr"], "conflicts": counts["conflict"],
        "invalid_sn": counts["invalid_sn"], "errors": counts["error"] + counts["apply_error"],
        "apply_errors": counts["apply_error"], "copied": counts["copied"], "renamed": counts["renamed"],
        "restored": counts["restored"], "by_status": counts,
    }


def list_directory_tasks(conn, limit: int = 50) -> list[dict]:
    tasks = conn.execute(
        "SELECT * FROM directory_tasks ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,),
    ).fetchall()
    result = []
    for task in tasks:
        item = dict(task)
        item["counts"] = directory_counts(conn, task["id"])
        item["status_label"] = TASK_STATUS.get(task["status"], task["status"])
        item["mode_label"] = MODE_LABELS.get(task["mode"], task["mode"])
        item["trigger_label"] = "自动方案" if task["trigger_source"] == "auto" else "手动"
        result.append(item)
    return result


def _mapping_for_task(conn, data_dir: Path, task) -> tuple[dict[str, str | None], dict]:
    if task["mapping_source"] == "workbook":
        rel = task["workbook_rel"]
        if not rel or not rel.startswith("directory_inputs/"):
            raise ValueError("任务的匹配表格快照路径无效。")
        path = _safe_rel_join(data_dir, rel)
        if not path.is_file():
            raise ValueError("任务的匹配表格快照已丢失，无法重新扫描。")
        return build_workbook_mapping(path, task["match_col"], task["name_col"])
    return build_ledger_mapping(conn, task["match_col"], task["name_col"])


def _scan_images(root: Path, recursive: bool) -> list[Path]:
    files: list[Path] = []
    if recursive:
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            current = Path(dirpath)
            dirnames[:] = sorted(
                name for name in dirnames if not (current / name).is_symlink()
            )
            for name in sorted(filenames):
                path = current / name
                if path.suffix.lower() in IMAGE_EXTENSIONS and not path.is_symlink() and path.is_file():
                    files.append(path)
                    if len(files) > MAX_DIRECTORY_FILES:
                        raise ValueError(f"源目录中的图片超过 {MAX_DIRECTORY_FILES} 张，请拆分后处理。")
    else:
        try:
            entries = sorted(os.scandir(root), key=lambda entry: entry.name.lower())
        except OSError as exc:
            raise ValueError(f"无法读取源目录：{exc}") from exc
        for entry in entries:
            path = Path(entry.path)
            if path.suffix.lower() in IMAGE_EXTENSIONS and not entry.is_symlink() and entry.is_file(follow_symlinks=False):
                files.append(path)
                if len(files) > MAX_DIRECTORY_FILES:
                    raise ValueError(f"源目录中的图片超过 {MAX_DIRECTORY_FILES} 张，请拆分后处理。")
    return sorted(files, key=lambda p: (_norm_key(p.relative_to(root).as_posix())))


def _target_for_item(
    root: Path, destination: Path, mode: str, recursive: bool, preserve_structure: bool,
) -> Callable[[Path, str], tuple[str, Path]]:
    def calculate(path: Path, target_name: str) -> tuple[str, Path]:
        rel_parent = path.parent.relative_to(root)
        if mode == "copy":
            dest_parent = rel_parent if recursive and preserve_structure else Path()
            target_path = destination / dest_parent / target_name
        else:
            target_path = root / rel_parent / target_name
        return target_path.relative_to(destination if mode == "copy" else root).as_posix(), target_path
    return calculate


def _counts_summary(counts: dict) -> str:
    return (
        f"共 {counts['total']} 张：待改名 {counts['ready']}，已是目标名 {counts['already_named']}，"
        f"未匹配 {counts['unmatched']}，未识别二维码 {counts['no_qr']}，命名冲突 {counts['conflicts']}，"
        f"命名值无效 {counts['invalid_sn']}，读取异常 {counts['errors']}。"
    )


def _audit_preview(
    conn, task, counts: dict, *, action: str, actor_id, actor_name, source: str, duration_ms: int,
    extra: dict | None = None,
) -> None:
    destination = "（与源目录相同）" if task["mode"] == "inplace" else task["output_dir"]
    record_event(
        conn, category="rename", action=action, status="preview", title="扫描本地目录，生成改名预览",
        summary=(
            f"仅扫描预览，未修改任何文件。{MODE_LABELS[task['mode']]}；{_counts_summary(counts)}"
        ),
        detail={
            "任务编号": task["id"], "操作模式": MODE_LABELS[task["mode"]],
            "源目录": task["source_dir"], "目标目录": destination,
            "包含子文件夹": "是" if task["recursive"] else "否",
            "保留目录结构": "是" if task["preserve_structure"] else "否",
            "匹配数据来源": "当前资产台账" if task["mapping_source"] == "ledger" else f"临时表格 {task['workbook_name']}",
            "二维码匹配列": task["match_col"], "命名取值列": task["name_col"],
            "命名模板": task["name_template"], "图片总数": counts["total"],
            "待改名": counts["ready"], "已是目标名": counts["already_named"],
            "未匹配表格": counts["unmatched"], "未识别二维码": counts["no_qr"],
            "命名冲突": counts["conflicts"], "命名值无效": counts["invalid_sn"],
            "读取异常": counts["errors"], "提示": "预览不会修改任何文件；确认执行后才会改动。",
            **(extra or {}),
        },
        actor_id=actor_id, actor_name=actor_name, entity_type="directory_task",
        entity_id=task["id"], related_task_id=task["id"], source=source, duration_ms=duration_ms,
    )


def plan_directory_task(
    conn, data_dir: str | Path, task_id: str, *, record_audit: bool = True,
    actor_id: int | None = None, actor_name: str | None = None,
    event_source: str = "manual", audit_action: str = "scan_directory",
    extra_detail: dict | None = None,
) -> dict:
    """Recompute and persist a preview. This function never modifies image files."""
    started = time.perf_counter()
    task = get_task(conn, task_id)
    if task is None:
        raise ValueError("改目录任务不存在。")
    if task["status"] != "preview":
        raise ValueError("只有待确认的任务可以重新生成预览。")
    settings = validate_directory_settings(
        task["source_dir"], task["output_dir"], task["mode"], bool(task["recursive"]),
        bool(task["preserve_structure"]),
    )
    root, destination = Path(settings["source_dir"]), Path(settings["output_dir"])
    template = normalize_name_template(task["name_template"])
    mapping, map_stats = _mapping_for_task(conn, Path(data_dir), task)
    files = _scan_images(root, bool(task["recursive"]))
    if not files:
        raise ValueError("源目录中没有可处理的 JPG / JPEG / PNG 图片。")
    target_for = _target_for_item(
        root, destination, task["mode"], bool(task["recursive"]), bool(task["preserve_structure"]),
    )
    planned: list[dict] = []
    needs_sn = "{设备序列号}" in template

    for seq, path in enumerate(files, start=1):
        source_rel = path.relative_to(root).as_posix()
        original_name = path.name
        extension = path.suffix
        try:
            stat = path.stat()
            file_size, mtime_ns = int(stat.st_size), int(stat.st_mtime_ns)
        except OSError:
            file_size, mtime_ns = 0, 0
        target_name, target_rel, target_path = original_name, source_rel, path
        qr_text = match_value = name_value = ""
        status, message = "ready", ""
        if file_size <= 0:
            status, message = "error", "图片文件为空"
        elif file_size > MAX_IMAGE_BYTES:
            status, message = "error", "单张图片超过 25 MB 上限"
        else:
            qr, why = decode_qr(path)
            if not qr:
                status, message = "no_qr", why or "未识别到二维码"
            else:
                qr_text, match_value = qr[:MAX_QR_TEXT], qr[:MAX_QR_TEXT]
                if qr not in mapping:
                    status, message = "unmatched", "二维码在所选匹配列中没有对应记录"
                else:
                    raw_name = mapping[qr]
                    if raw_name is None:
                        status, message = "invalid_sn", "匹配列中该值对应多个不一致的命名值，请先核表"
                    else:
                        name_value = str(raw_name).strip()
                        if needs_sn and not name_value:
                            status, message = "invalid_sn", "命名取值列为空，无法生成文件名"
                        else:
                            stem = render_name_template(template, name_value, qr)
                            ok, invalid = validate_generated_stem(stem)
                            if not ok:
                                status, message = "invalid_sn", invalid
                            else:
                                target_name = stem + extension
                                target_rel, target_path = target_for(path, target_name)
                                if task["mode"] == "inplace":
                                    if _norm_key(target_name) == _norm_key(original_name):
                                        status, message = "already_named", "文件名已是目标命名，无需改名"
                                        target_rel, target_path = source_rel, path
                                    elif os.path.lexists(target_path):
                                        status, message = "conflict", f"目标文件已存在：{target_rel}"
                                    else:
                                        message = f"将就地改名为 {target_rel}"
                                else:
                                    if os.path.lexists(target_path):
                                        if target_path.is_dir():
                                            status, message = "conflict", f"目标位置已有同名文件夹：{target_rel}"
                                        elif target_path.is_file() and not target_path.is_symlink():
                                            try:
                                                identical = filecmp.cmp(path, target_path, shallow=False)
                                            except OSError as exc:
                                                identical = False
                                                status, message = "error", f"无法比较目标文件：{exc}"
                                            if identical:
                                                status, message = "already_named", "目标目录已有同名且内容一致的文件，无需重复复制"
                                            elif status != "error":
                                                status, message = "conflict", f"目标文件已存在且内容不同：{target_rel}"
                                        else:
                                            status, message = "conflict", f"目标位置已有占用项：{target_rel}"
                                    else:
                                        message = f"将复制并改名为 {target_rel}"
        planned.append({
            "seq": seq, "source_rel": source_rel, "target_rel": target_rel,
            "original_name": original_name, "target_name": target_name, "extension": extension,
            "file_size": file_size, "mtime_ns": mtime_ns, "qr_text": qr_text,
            "match_value": match_value, "name_value": name_value, "status": status,
            "message": message, "_target_path": Path(target_path),
        })

    # Multiple ready images mapping to the same concrete target path conflict as a group.
    groups: dict[str, list[dict]] = {}
    for item in planned:
        if item["status"] == "ready":
            groups.setdefault(_norm_key(str(item["_target_path"])), []).append(item)
    for group in groups.values():
        if len(group) > 1:
            names = "、".join(item["source_rel"] for item in group)
            for item in group:
                item["status"] = "conflict"
                item["message"] = f"多张图片将写入同一目标文件名（{names}）"

    with conn:
        conn.execute("DELETE FROM directory_items WHERE task_id = ?", (task_id,))
        conn.executemany(
            "INSERT INTO directory_items(task_id, seq, source_rel, target_rel, original_name, target_name, "
            "extension, file_size, mtime_ns, qr_text, match_value, name_value, status, message) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    task_id, p["seq"], p["source_rel"], p["target_rel"], p["original_name"],
                    p["target_name"], p["extension"], p["file_size"], p["mtime_ns"], p["qr_text"],
                    p["match_value"], p["name_value"], p["status"], p["message"],
                ) for p in planned
            ],
        )
        conn.execute("UPDATE directory_tasks SET error = '' WHERE id = ?", (task_id,))
        counts = directory_counts(conn, task_id)
        if record_audit:
            _audit_preview(
                conn, task, counts, action=audit_action, actor_id=actor_id, actor_name=actor_name,
                source=event_source, duration_ms=int((time.perf_counter() - started) * 1000),
                extra=extra_detail,
            )
    return counts


def _log_creation_failure(
    conn, *, action: str, actor_id, actor_name, filename: str, reason: str,
) -> None:
    with conn:
        record_event(
            conn, category="rename", action=action, status="failed",
            title="本地目录改名预览生成失败",
            summary=f"{reason} 未修改任何文件。",
            detail={"匹配表格": filename or "当前台账", "原因": reason, "提示": "失败发生在预览阶段，没有改动任何图片。"},
            actor_id=actor_id, actor_name=actor_name, source="manual",
        )


def _create_task(
    conn, data_dir: str | Path, *, settings: dict, match_col: str, name_col: str,
    name_template: str, mapping_source: str, actor_id: int | None, actor_name: str | None,
    trigger_source: str, plan_id: int | None, plan_name: str, record_scan: bool,
    workbook: dict | None,
) -> str:
    data = Path(data_dir)
    match_col, name_col = (match_col or "").strip(), (name_col or "").strip()
    template = normalize_name_template(name_template)
    if not match_col or not name_col:
        raise ValueError("请选择二维码匹配列与命名取值列。")
    task_id = secrets.token_hex(8)
    workbook_rel = ""
    copied_path: Path | None = None
    if mapping_source == "workbook":
        if not workbook or not Path(workbook.get("path", "")).is_file():
            raise ValueError("临时匹配表格已失效，请重新选择工作簿。")
        workbook_rel = f"directory_inputs/{task_id}.xlsx"
        copied_path = data / workbook_rel
        copied_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(Path(workbook["path"]), copied_path)
    stamp = now_text()
    try:
        with conn:
            conn.execute(
                "INSERT INTO directory_tasks(id, created_by, created_at, status, mode, source_dir, output_dir, "
                "recursive, preserve_structure, match_col, name_col, name_template, mapping_source, "
                "workbook_name, workbook_rel, trigger_source, plan_id, plan_name) "
                "VALUES (?, ?, ?, 'preview', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id, actor_id, stamp, settings["mode"], settings["source_dir"], settings["output_dir"],
                    int(bool(settings["recursive"])), int(bool(settings["preserve_structure"])), match_col,
                    name_col, template, mapping_source,
                    (workbook or {}).get("filename", "") if mapping_source == "workbook" else "",
                    workbook_rel, trigger_source, plan_id, plan_name or "",
                ),
            )
        plan_directory_task(
            conn, data, task_id, record_audit=record_scan, actor_id=actor_id,
            actor_name=actor_name, event_source=trigger_source, audit_action="scan_directory",
        )
        return task_id
    except Exception as exc:
        try:
            with conn:
                conn.execute("DELETE FROM directory_tasks WHERE id = ?", (task_id,))
        except Exception:
            pass
        if copied_path is not None:
            copied_path.unlink(missing_ok=True)
        if record_scan:
            _log_creation_failure(
                conn, action="scan_directory", actor_id=actor_id, actor_name=actor_name,
                filename=(workbook or {}).get("filename", "") if mapping_source == "workbook" else "",
                reason=str(exc),
            )
        raise ValueError(str(exc)) from exc


def create_directory_task_from_ledger(
    conn, data_dir: str | Path, settings: dict, match_col: str, name_col: str,
    name_template: str = "", *, actor_id: int | None = None, actor_name: str | None = None,
    trigger_source: str = "manual", plan_id: int | None = None, plan_name: str = "",
    record_scan: bool = True,
) -> str:
    try:
        normalized = validate_directory_settings(
            settings.get("source_dir", ""), settings.get("output_dir", ""), settings.get("mode", ""),
            bool(settings.get("recursive")), bool(settings.get("preserve_structure")),
        )
        return _create_task(
            conn, data_dir, settings=normalized, match_col=match_col, name_col=name_col,
            name_template=name_template, mapping_source="ledger", actor_id=actor_id,
            actor_name=actor_name, trigger_source=trigger_source, plan_id=plan_id,
            plan_name=plan_name, record_scan=record_scan, workbook=None,
        )
    except Exception as exc:
        if record_scan and not str(exc).startswith("__logged__"):
            # _create_task logs failures that happen after the task row exists;
            # validation failures are logged here instead.
            # Avoid a duplicate event by checking whether a failed preview event
            # was just recorded for this actor and exact reason.
            last = conn.execute(
                "SELECT summary FROM audit_events WHERE category = 'rename' AND status = 'failed' "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if not (last and last["summary"] == f"{exc} 未修改任何文件。"):
                _log_creation_failure(
                    conn, action="scan_directory", actor_id=actor_id, actor_name=actor_name,
                    filename="", reason=str(exc),
                )
        raise ValueError(str(exc)) from exc


def create_directory_task_from_workbook(
    conn, data_dir: str | Path, staging: dict, match_col: str, name_col: str,
    name_template: str = "", *, actor_id: int | None = None, actor_name: str | None = None,
    trigger_source: str = "manual", plan_id: int | None = None, plan_name: str = "",
    record_scan: bool = True,
) -> str:
    filename = staging.get("filename", "")
    try:
        normalized = validate_directory_settings(
            staging["settings"].get("source_dir", ""), staging["settings"].get("output_dir", ""),
            staging["settings"].get("mode", ""), bool(staging["settings"].get("recursive")),
            bool(staging["settings"].get("preserve_structure")),
        )
        return _create_task(
            conn, data_dir, settings=normalized, match_col=match_col, name_col=name_col,
            name_template=name_template, mapping_source="workbook", actor_id=actor_id,
            actor_name=actor_name, trigger_source=trigger_source, plan_id=plan_id,
            plan_name=plan_name, record_scan=record_scan, workbook=staging,
        )
    except Exception as exc:
        if record_scan:
            last = conn.execute(
                "SELECT summary FROM audit_events WHERE category = 'rename' AND status = 'failed' "
                "ORDER BY id DESC LIMIT 1"
            ).fetchone()
            if not (last and last["summary"] == f"{exc} 未修改任何文件。"):
                _log_creation_failure(
                    conn, action="scan_directory", actor_id=actor_id, actor_name=actor_name,
                    filename=filename, reason=str(exc),
                )
        raise ValueError(str(exc)) from exc


def refresh_directory_task(
    conn, data_dir: str | Path, task_id: str, *, actor_id: int | None = None,
    actor_name: str | None = None,
) -> dict:
    task = get_task(conn, task_id)
    if task is None:
        raise ValueError("改名任务不存在。")
    if task["status"] != "preview":
        raise ValueError("只有待确认的改名任务可以刷新预览。")
    try:
        return plan_directory_task(
            conn, data_dir, task_id, record_audit=True, actor_id=actor_id,
            actor_name=actor_name, event_source="manual", audit_action="refresh_directory",
        )
    except Exception as exc:
        with conn:
            record_event(
                conn, category="rename", action="refresh_directory", status="failed",
                title="刷新本地目录改名预览失败",
                summary=f"{exc} 未修改任何文件。",
                detail={"任务编号": task_id, "源目录": task["source_dir"], "原因": str(exc)},
                actor_id=actor_id, actor_name=actor_name, entity_type="directory_task",
                entity_id=task_id, related_task_id=task_id, source="manual",
            )
        raise ValueError(str(exc)) from exc


def _ensure_parents(path: Path, created_dirs: list[Path]) -> None:
    missing: list[Path] = []
    parent = path.parent
    while not parent.exists():
        missing.append(parent)
        if parent.parent == parent:
            break
        parent = parent.parent
    for directory in reversed(missing):
        try:
            directory.mkdir()
        except FileExistsError:
            continue
        else:
            created_dirs.append(directory)


def _copy_exclusive(source: Path, target: Path, created_dirs: list[Path]) -> None:
    """Copy into a brand-new file; never overwrite an existing target."""
    _ensure_parents(target, created_dirs)
    created = False
    try:
        with open(source, "rb") as src, open(target, "xb") as dst:
            created = True
            shutil.copyfileobj(src, dst, length=1024 * 1024)
            dst.flush()
            os.fsync(dst.fileno())
        shutil.copystat(source, target)
    except Exception:
        if created:
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _move_exclusive(source: Path, target: Path) -> None:
    """Move a file without replacing any existing target."""
    if os.path.lexists(target):
        raise FileExistsError(f"目标已存在：{target}")
    if os.name == "nt":
        # Windows os.rename refuses an existing destination.
        os.rename(source, target)
        return
    try:
        os.link(source, target)
    except FileExistsError:
        raise
    except OSError:
        if os.path.lexists(target):
            raise FileExistsError(f"目标已存在：{target}")
        os.rename(source, target)
    else:
        try:
            os.unlink(source)
        except Exception:
            try:
                os.unlink(target)
            except OSError:
                pass
            raise


def _remove_created_dirs(created_dirs: list[Path]) -> list[str]:
    errors: list[str] = []
    for directory in reversed(created_dirs):
        try:
            directory.rmdir()
        except FileNotFoundError:
            continue
        except OSError as exc:
            errors.append(f"{directory}：{exc}")
    return errors


def apply_directory_task(
    conn, data_dir: str | Path, task_id: str, *, actor_id: int | None = None,
    actor_name: str | None = None,
) -> dict:
    """Refresh the plan, refuse conflicts, then copy or rename ready images.

    Manual batches may skip non-ready items. Automatic batches additionally
    refuse invalid names/errors up front and roll back any applied items if an
    operation raises mid-batch.
    """
    with _directory_lock:
        started = time.perf_counter()
        task = get_task(conn, task_id)
        if task is None:
            raise ValueError("改名任务不存在。")
        auto = task["trigger_source"] == "auto"
        action = "auto_apply_directory" if auto else "apply_directory"
        mode = task["mode"]
        mode_label = "复制模式" if mode == "copy" else "原地模式"
        if task["status"] != "preview":
            with conn:
                record_event(
                    conn, category="rename", action=action, status="blocked",
                    title=f"执行目录改名被阻止（{mode_label}）",
                    summary="任务不是待确认状态，本次未修改任何文件。",
                    detail={"任务编号": task_id, "原因": "任务已处理或状态无效，不能重复执行。"},
                    actor_id=actor_id, actor_name=actor_name, entity_type="directory_task",
                    entity_id=task_id, related_task_id=task_id, source=task["trigger_source"],
                )
            raise ValueError("该任务已处理或状态无效，不能重复执行；未修改任何文件。")

        def refuse(reason: str, *, event_status: str = "blocked", auto_status: str = "blocked",
                   counts: dict | None = None) -> dict:
            duration_ms = int((time.perf_counter() - started) * 1000)
            stamp = now_text()
            counts = counts or directory_counts(conn, task_id)
            final_status = task["status"]
            with conn:
                if auto:
                    final_status = auto_status
                    conn.execute(
                        "UPDATE directory_tasks SET status=?, error=?, duration_ms=?, executed_at=? WHERE id=?",
                        (final_status, reason, duration_ms, stamp, task_id),
                    )
                else:
                    conn.execute(
                        "UPDATE directory_tasks SET error=?, duration_ms=? WHERE id=?",
                        (reason, duration_ms, task_id),
                    )
                record_event(
                    conn, category="rename", action=action, status=event_status,
                    title=f"{'自动执行' if auto else '执行'}目录改名未完成（{mode_label}）",
                    summary=f"{reason} 未修改任何图片文件。",
                    detail={
                        "任务编号": task_id, "操作模式": MODE_LABELS[mode],
                        "触发方式": "自动方案" if auto else "手动确认",
                        "方案名称": task["plan_name"] or "—",
                        "源目录": task["source_dir"],
                        "目标目录": "（与源目录相同）" if mode == "inplace" else task["output_dir"],
                        "原因": reason, "提示": "阻止或失败发生在改动文件之前；没有任何图片被改名或复制。",
                        "计划统计": _counts_summary(counts),
                    },
                    actor_id=actor_id, actor_name=actor_name,
                    entity_type="directory_task", entity_id=task_id, related_task_id=task_id,
                    source=task["trigger_source"], duration_ms=duration_ms,
                )
            return {"ok": False, "task_id": task_id, "status": final_status, "error": reason, "counts": counts}

        try:
            counts = plan_directory_task(conn, data_dir, task_id, record_audit=False)
        except Exception as exc:
            return refuse(str(exc), event_status="failed", auto_status="failed")

        if counts["conflicts"] > 0:
            return refuse(
                f"存在 {counts['conflicts']} 个命名冲突或目标已被占用，整批停止。请处理后刷新预览。",
                counts=counts,
            )
        if auto and counts["invalid_sn"] > 0:
            return refuse(
                f"自动模式发现 {counts['invalid_sn']} 个命名值无效或缺失的项目，整批停止。", counts=counts,
            )
        if auto and counts["errors"] > 0:
            return refuse(
                f"自动模式发现 {counts['errors']} 个读取异常的项目，整批停止。", counts=counts,
            )
        if not auto and counts["ready"] == 0:
            return refuse("当前没有待改名的图片，无需执行。", counts=counts)

        try:
            settings = validate_directory_settings(
                task["source_dir"], task["output_dir"], mode, bool(task["recursive"]),
                bool(task["preserve_structure"]),
            )
            root, destination = Path(settings["source_dir"]), Path(settings["output_dir"])
            ready_items = [dict(row) for row in get_directory_items(conn, task_id) if row["status"] == "ready"]
            prepared: list[dict] = []
            seen_targets: set[str] = set()
            for item in ready_items:
                source = _safe_rel_join(root, item["source_rel"])
                target = _safe_rel_join(destination if mode == "copy" else root, item["target_rel"])
                if not source.is_file():
                    raise DirectoryBlocked(f"源文件在执行前已不存在：{item['source_rel']}")
                if os.path.lexists(target):
                    raise DirectoryBlocked(f"目标在执行前被占用：{item['target_rel']}")
                key = _norm_key(str(target))
                if key in seen_targets:
                    raise DirectoryBlocked(f"多个图片指向同一目标：{item['target_rel']}")
                seen_targets.add(key)
                prepared.append({**item, "_source_path": source, "_target_path": target})
        except DirectoryBlocked as exc:
            return refuse(str(exc), counts=counts)
        except Exception as exc:
            return refuse(f"执行前检查失败：{exc}", event_status="failed", auto_status="failed", counts=counts)

        ready_count = len(prepared)
        started_at = now_text()
        done: list[dict] = []
        failed_items: list[dict] = []
        created_dirs: list[Path] = []

        if prepared:
            for item in prepared:
                source, target = item["_source_path"], item["_target_path"]
                try:
                    if mode == "copy":
                        _copy_exclusive(source, target, created_dirs)
                        new_status, msg = "copied", f"已复制并改名为 {item['target_rel']}"
                    else:
                        _move_exclusive(source, target)
                        new_status, msg = "renamed", f"已就地改名为 {item['target_rel']}"
                except Exception as exc:
                    msg = f"执行失败：{exc}"
                    with conn:
                        conn.execute(
                            "UPDATE directory_items SET status='apply_error', message=? WHERE id=?",
                            (msg, item["id"]),
                        )
                    failed_items.append({"id": item["id"], "reason": str(exc)})
                    if auto:
                        break
                else:
                    with conn:
                        conn.execute(
                            "UPDATE directory_items SET status=?, message=? WHERE id=?",
                            (new_status, msg, item["id"]),
                        )
                    done.append({**item, "_new_status": new_status})

        duration_ms = int((time.perf_counter() - started) * 1000)
        if auto and failed_items:
            first_reason = failed_items[0]["reason"]
            rollback_failures: list[str] = []
            rolled_back = 0
            for item in reversed(done):
                try:
                    if mode == "copy":
                        target = item["_target_path"]
                        if os.path.lexists(target):
                            target.unlink()
                    else:
                        _move_exclusive(item["_target_path"], item["_source_path"])
                except Exception as exc:
                    rollback_failures.append(f"{item['source_rel']}：{exc}")
                    with conn:
                        conn.execute(
                            "UPDATE directory_items SET status='apply_error', message=? WHERE id=?",
                            (f"自动回滚失败：{exc}", item["id"]),
                        )
                else:
                    rolled_back += 1
                    with conn:
                        conn.execute(
                            "UPDATE directory_items SET status='error', message=? WHERE id=?",
                            ("自动执行遇到异常，此项已回滚，文件保持在执行前位置", item["id"]),
                        )
            if mode == "copy":
                rollback_failures.extend(_remove_created_dirs(created_dirs))
            final_status = "failed" if not rollback_failures else "partial"
            event_status = "failed" if not rollback_failures else "partial"
            reason = (
                f"自动执行遇到异常：{first_reason}。已回滚 {rolled_back} 项，"
                + ("全部恢复到执行前状态。" if not rollback_failures else f"但 {len(rollback_failures)} 项回滚未成功。")
            )
            counts_after = directory_counts(conn, task_id)
            with conn:
                conn.execute(
                    "UPDATE directory_tasks SET status=?, executed_at=?, duration_ms=?, error=? WHERE id=?",
                    (final_status, started_at, duration_ms, reason, task_id),
                )
                record_event(
                    conn, category="rename", action=action, status=event_status,
                    title=f"自动执行目录改名异常（{mode_label}）",
                    summary=reason,
                    detail={
                        "任务编号": task_id, "操作模式": MODE_LABELS[mode],
                        "方案名称": task["plan_name"] or "—", "源目录": task["source_dir"],
                        "目标目录": "（与源目录相同）" if mode == "inplace" else task["output_dir"],
                        "计划待处理": ready_count, "执行失败": len(failed_items),
                        "已回滚": rolled_back, "回滚异常": rollback_failures or "无",
                        "触发方式": "自动方案", "原因": first_reason,
                        "提示": "自动模式要求整批成功；异常时尝试恢复到执行前位置，绝不覆盖已有文件。",
                    },
                    actor_id=actor_id, actor_name=actor_name, entity_type="directory_task",
                    entity_id=task_id, related_task_id=task_id, source=task["trigger_source"],
                    duration_ms=duration_ms,
                )
            return {
                "ok": False, "task_id": task_id, "status": final_status,
                "error": reason, "counts": counts_after,
            }

        failed_count = len(failed_items)
        final_status = "partial" if failed_count else "applied"
        event_status = "partial" if failed_count else "success"
        counts_after = directory_counts(conn, task_id)
        changed = counts_after["copied"] if mode == "copy" else counts_after["renamed"]
        unchanged = counts_after["total"] - changed - failed_count
        error_text = f"{failed_count} 项执行失败；详见逐项报告。" if failed_count else ""
        if ready_count == 0:
            summary = "自动检查完成：没有需要新增或改名的图片，未修改任何文件。"
        elif mode == "copy":
            summary = f"复制并改名 {changed} 张图片到目标目录；{unchanged} 张按规则未改动，{failed_count} 张执行失败。"
        else:
            summary = f"就地改名 {changed} 张图片；{unchanged} 张按规则未改动，{failed_count} 张执行失败。"
        with conn:
            conn.execute(
                "UPDATE directory_tasks SET status=?, executed_at=?, duration_ms=?, error=? WHERE id=?",
                (final_status, started_at, duration_ms, error_text, task_id),
            )
            record_event(
                conn, category="rename", action=action, status=event_status,
                title=f"{'自动执行' if auto else '执行'}目录改名（{mode_label}）",
                summary=summary,
                detail={
                    "任务编号": task_id, "操作模式": MODE_LABELS[mode],
                    "触发方式": "自动方案" if auto else "手动确认",
                    "方案名称": task["plan_name"] or "—",
                    "源目录": task["source_dir"],
                    "目标目录": "（与源目录相同）" if mode == "inplace" else task["output_dir"],
                    "图片总数": counts_after["total"], "计划待处理": ready_count,
                    "本次复制改名": changed, "执行失败": failed_count,
                    "按规则未改动": unchanged, "无法撤销": "复制模式只新增目标副本，不回写源目录。" if mode == "copy" else "原地改名可在详情页撤销。",
                    "提示": "只改文件名或目标副本，不修改图片内容。" if mode == "inplace" else "源目录保持不变；目标已有同名不同内容的文件时不会覆盖。",
                },
                actor_id=actor_id, actor_name=actor_name, entity_type="directory_task",
                entity_id=task_id, related_task_id=task_id, source=task["trigger_source"],
                duration_ms=duration_ms,
            )
        return {"ok": failed_count == 0, "task_id": task_id, "status": final_status, "error": error_text, "counts": counts_after}


def undo_directory_task(
    conn, task_id: str, *, actor_id: int | None = None, actor_name: str | None = None,
) -> dict:
    """Undo successful renames of an in-place task after an all-or-nothing preflight."""
    with _directory_lock:
        started = time.perf_counter()
        task = get_task(conn, task_id)
        if task is None:
            raise ValueError("改名任务不存在。")

        def refuse(reason: str, *, event_status: str = "blocked", auto_status: str | None = None) -> dict:
            duration_ms = int((time.perf_counter() - started) * 1000)
            with conn:
                if auto_status:
                    conn.execute(
                        "UPDATE directory_tasks SET status=?, error=?, duration_ms=? WHERE id=?",
                        (auto_status, reason, duration_ms, task_id),
                    )
                else:
                    conn.execute("UPDATE directory_tasks SET error=? WHERE id=?", (reason, task_id))
                record_event(
                    conn, category="undo", action="undo_directory", status=event_status,
                    title="撤销原地改名未完成",
                    summary=f"{reason} 未修改任何文件。",
                    detail={"任务编号": task_id, "源目录": task["source_dir"], "原因": reason},
                    actor_id=actor_id, actor_name=actor_name, entity_type="directory_task",
                    entity_id=task_id, related_task_id=task_id, source="manual", duration_ms=duration_ms,
                )
            return {"ok": False, "task_id": task_id, "status": task["status"], "error": reason}

        if task["mode"] != "inplace":
            return refuse("复制模式只新增目标副本，未修改源目录，因此本任务不提供撤销。")
        if task["status"] not in ("applied", "partial"):
            return refuse("任务当前状态不能撤销：只有已执行或部分完成的原地改名任务可以撤销。")
        items = [dict(row) for row in get_directory_items(conn, task_id) if row["status"] == "renamed"]
        if not items:
            return refuse("没有可撤销的已改名文件。")
        root = Path(task["source_dir"])
        if not root.is_dir():
            return refuse("源目录不存在，无法撤销；未修改任何文件。")
        prepared: list[dict] = []
        conflicts: list[str] = []
        for item in reversed(items):
            try:
                original = _safe_rel_join(root, item["source_rel"])
                target = _safe_rel_join(root, item["target_rel"])
                if not target.is_file():
                    conflicts.append(f"{item['target_rel']}：改名后的文件已不存在")
                    continue
                if os.path.lexists(original):
                    conflicts.append(f"{item['source_rel']}：原文件名位置已被占用")
                    continue
                stat = target.stat()
                if (item["file_size"] and stat.st_size != item["file_size"]) or (
                    item["mtime_ns"] and stat.st_mtime_ns != item["mtime_ns"]
                ):
                    conflicts.append(f"{item['target_rel']}：文件已被外部修改，不能自动撤销")
                    continue
                prepared.append({**item, "_original_path": original, "_target_path": target})
            except Exception as exc:
                conflicts.append(f"{item['source_rel']}：{exc}")
        if conflicts:
            shown = "；".join(conflicts[:4]) + (" 等" if len(conflicts) > 4 else "")
            return refuse(f"无法撤销以下项目：{shown}。整批未改动。")

        restored: list[dict] = []
        try:
            for item in prepared:
                _move_exclusive(item["_target_path"], item["_original_path"])
                with conn:
                    conn.execute(
                        "UPDATE directory_items SET status='restored', message='已恢复原文件名与位置' WHERE id=?",
                        (item["id"],),
                    )
                restored.append(item)
        except Exception as exc:
            rollback_failures: list[str] = []
            for item in reversed(restored):
                try:
                    _move_exclusive(item["_original_path"], item["_target_path"])
                    with conn:
                        conn.execute(
                            "UPDATE directory_items SET status='renamed', message=? WHERE id=?",
                            ("撤销回滚：已恢复为改名后的文件名", item["id"]),
                        )
                except Exception as rollback_exc:
                    rollback_failures.append(f"{item['source_rel']}：{rollback_exc}")
                    with conn:
                        conn.execute(
                            "UPDATE directory_items SET status='apply_error', message=? WHERE id=?",
                            (f"撤销中文件移动异常且未能回滚：{rollback_exc}", item["id"]),
                        )
            duration_ms = int((time.perf_counter() - started) * 1000)
            if rollback_failures:
                final_status = "partial"
                reason = (
                    f"撤销中途失败：{exc}；已恢复的 {len(restored) - len(rollback_failures)} 项已回滚，"
                    f"但 {len(rollback_failures)} 项未能回到改名后位置。"
                )
            else:
                final_status = task["status"]
                reason = f"撤销中途失败：{exc}；已回滚本次撤销尝试，文件保持执行后的状态。"
            with conn:
                conn.execute(
                    "UPDATE directory_tasks SET status=?, error=? WHERE id=?", (final_status, reason, task_id),
                )
                record_event(
                    conn, category="undo", action="undo_directory",
                    status="partial" if rollback_failures else "failed",
                    title="撤销原地改名异常",
                    summary=reason,
                    detail={
                        "任务编号": task_id, "源目录": task["source_dir"],
                        "原因": str(exc), "已回滚的撤销项": len(restored) - len(rollback_failures),
                        "回滚异常": rollback_failures or "无",
                    },
                    actor_id=actor_id, actor_name=actor_name, entity_type="directory_task",
                    entity_id=task_id, related_task_id=task_id, source="manual", duration_ms=duration_ms,
                )
            return {"ok": False, "task_id": task_id, "status": final_status, "error": reason}

        duration_ms = int((time.perf_counter() - started) * 1000)
        counts = directory_counts(conn, task_id)
        stamp = now_text()
        with conn:
            conn.execute(
                "UPDATE directory_tasks SET status='undone', undone_at=?, error='' WHERE id=?",
                (stamp, task_id),
            )
            record_event(
                conn, category="undo", action="undo_directory", status="success",
                title="撤销原地改名",
                summary=f"已将 {len(restored)} 张图片恢复到原文件名与原目录。",
                detail={
                    "任务编号": task_id, "操作模式": MODE_LABELS["inplace"],
                    "源目录": task["source_dir"], "恢复文件数": len(restored),
                    "提示": "仅恢复本任务成功改名的文件；未参与改名的文件保持原样。",
                },
                actor_id=actor_id, actor_name=actor_name, entity_type="directory_task",
                entity_id=task_id, related_task_id=task_id, source="manual", duration_ms=duration_ms,
            )
        return {"ok": True, "task_id": task_id, "status": "undone", "restored": len(restored), "counts": counts}


def report_bytes(conn, task_id: str) -> bytes:
    task = get_task(conn, task_id)
    if task is None:
        raise ValueError("改名任务不存在。")
    root = Path(task["source_dir"])
    destination = Path(task["output_dir"])
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow([
        "序号", "操作模式", "源文件", "目标文件", "原文件名", "目标文件名",
        "二维码内容", "匹配值", "命名取值", "状态", "说明",
    ])
    for item in get_directory_items(conn, task_id):
        target_base = root if task["mode"] == "inplace" else destination
        writer.writerow([csv_safe(value) for value in [
            item["seq"], MODE_LABELS.get(task["mode"], task["mode"]),
            str(root / item["source_rel"]), str(target_base / item["target_rel"]),
            item["original_name"], item["target_name"], item["qr_text"], item["match_value"],
            item["name_value"], ITEM_STATUS.get(item["status"], item["status"]), item["message"],
        ]])
    return ("\ufeff" + out.getvalue()).encode("utf-8")
