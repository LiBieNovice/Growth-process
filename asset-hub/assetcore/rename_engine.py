"""Safe two-phase file renaming driven by QR codes and the asset ledger.

Phase 1 (preview/plan) reads images and calculates target names without modifying
any file on disk. Phase 2 ("apply") only renames files marked ``ready`` in a
freshly recomputed plan, refuses to overwrite, and records every outcome.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import secrets
import shutil
import threading
import time
import warnings
import zipfile
from pathlib import Path

from .audit import record_event
from .assets import csv_safe
from .db import now_text

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png"}
MAX_IMAGE_BYTES = 25 * 1024 * 1024
MAX_IMAGE_PIXELS = 50_000_000
MAX_QR_TEXT = 500

ITEM_STATUS = {
    "ready": "待改名",
    "already_named": "已是目标名",
    "unmatched": "未匹配台账",
    "no_qr": "未识别二维码",
    "conflict": "命名冲突",
    "invalid_sn": "SN 无效",
    "error": "读取异常",
    "renamed": "已改名",
    "apply_error": "改名失败",
}

# Kept for the UI/export; the actual set lives in validate_sn().
_WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                     *(f"LPT{i}" for i in range(1, 10))}
_INVALID_CHARS = set('<>:"/\\|?*') | {chr(i) for i in range(32)}

_apply_lock = threading.Lock()
_batch_id_re = re.compile(r"^[a-f0-9]{16}$")


def validate_sn(sn: str) -> tuple[bool, str]:
    """Validate an SN used as a cross-platform filename stem (extension excluded)."""
    if not isinstance(sn, str) or not sn.strip():
        return False, "SN 为空"
    if sn != sn.strip():
        return False, "SN 首尾含空白"
    if sn in (".", "..") or sn.endswith("."):
        return False, "SN 不能以点号结尾"
    if any(ch in _INVALID_CHARS for ch in sn):
        return False, "SN 含有文件名非法字符（<>:\"/\\|?*）"
    if sn.split(".")[0].upper() in _WINDOWS_RESERVED:
        return False, "SN 是系统保留文件名"
    if len(sn) > 200 or len(sn.encode("utf-8")) > 240:
        return False, "SN 过长"
    return True, ""


def _norm_key(name: str) -> str:
    return os.path.normcase(name).casefold() if os.name == "nt" else name


def _batch_dir(data_dir: str | Path, batch_id: str) -> Path:
    if not _batch_id_re.fullmatch(batch_id or ""):
        raise ValueError("批次编号无效。")
    return Path(data_dir) / "batches" / batch_id


def _safe_name(name: str) -> str:
    """Reduce a browser-supplied filename to a safe basename."""
    name = re.split(r"[\\/]", name or "")[-1].strip()
    return name


def decode_qr(path: str | Path) -> tuple[str | None, str]:
    """Decode the first barcode text, equivalent to the original 改名.py flow."""
    try:
        from PIL import Image
        import numpy as np
        import cv2
        import zxingcpp

        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                with Image.open(path) as im:
                    width, height = im.size
            if width <= 0 or height <= 0:
                return None, "图片尺寸无效"
            if width * height > MAX_IMAGE_PIXELS:
                return None, "图片像素过大，已跳过解码"
        except Exception:
            return None, "图片无法解码"
        img = cv2.imdecode(np.fromfile(str(path), dtype=np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return None, "图片无法解码"
        codes = zxingcpp.read_barcodes(img)
        if not codes:
            return None, "未识别到二维码"
        text = str(codes[0].text or "").strip()
        if not text:
            return None, "二维码内容为空"
        return text, ""
    except Exception as exc:  # corrupt images must never abort the whole batch
        return None, f"读取图片异常：{exc}"


def create_batch(conn, data_dir: str | Path, files, user_id: int | None,
                  sn_source: str, code_source: str = "资产编码", *,
                  actor_id: int | None = None, actor_name: str | None = None,
                  event_source: str = "manual") -> tuple[str, dict]:
    """Store uploaded images into a new batch folder and compute a preview plan.

    ``files`` yields objects with ``.filename`` and ``.save(path)``.
    Returns (batch_id, {"accepted": n, "skipped": [{"name","reason"}], "plan": ...}).
    """
    batch_id = secrets.token_hex(8)
    folder = _batch_dir(data_dir, batch_id)
    folder.mkdir(parents=True, exist_ok=False)
    skipped: list[dict] = []
    accepted: list[dict] = []
    seen: set[str] = set()
    try:
        for seq, storage in enumerate(files, start=1):
            original = _safe_name(getattr(storage, "filename", "") or "")
            ext = os.path.splitext(original)[1]
            if not original or ext.lower() not in IMAGE_EXTENSIONS:
                skipped.append({"name": original or f"第{seq}个文件", "reason": "仅支持 JPG / JPEG / PNG"})
                continue
            if original in (".", "..") or any(ch in _INVALID_CHARS for ch in original) or original.endswith("."):
                skipped.append({"name": original, "reason": "文件名含非法字符"})
                continue
            if _norm_key(original) in seen:
                skipped.append({"name": original, "reason": "同批次文件名重复（Windows 不区分大小写）"})
                continue
            dst = folder / original
            storage.save(str(dst))
            size = dst.stat().st_size
            if size <= 0:
                dst.unlink(missing_ok=True)
                skipped.append({"name": original, "reason": "文件为空"})
                continue
            if size > MAX_IMAGE_BYTES:
                dst.unlink(missing_ok=True)
                skipped.append({"name": original, "reason": "单张图片超过 25 MB 上限"})
                continue
            seen.add(_norm_key(original))
            accepted.append({"seq": len(accepted) + 1, "name": original, "ext": ext, "size": size})
        if not accepted:
            raise ValueError("没有可处理的图片（仅支持 JPG / JPEG / PNG）。")
        stamp = now_text()
        with conn:
            conn.execute(
                "INSERT INTO batches(id, created_by, created_at, status, sn_source, code_source) VALUES (?,?,?,?,?,?)",
                (batch_id, user_id, stamp, "preview", sn_source, code_source),
            )
            conn.executemany(
                "INSERT INTO batch_items(batch_id, seq, original_name, current_name, extension, file_size, status, message) "
                "VALUES (?,?,?,?,?,?,?,?)",
                [(batch_id, a["seq"], a["name"], a["name"], a["ext"], a["size"], "ready", "") for a in accepted],
            )
        plan = plan_batch(
            conn, data_dir, batch_id, record_audit=True, actor_id=actor_id or user_id,
            actor_name=actor_name, event_source=event_source, audit_action="batch_upload",
        )
        return batch_id, {"accepted": len(accepted), "skipped": skipped, "plan": plan}
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        shutil.rmtree(folder, ignore_errors=True)
        # Also remove a batch row if planning failed after it was committed.
        try:
            with conn:
                conn.execute("DELETE FROM batches WHERE id = ?", (batch_id,))
        except Exception:
            pass
        raise


def get_batch(conn, batch_id: str):
    if not _batch_id_re.fullmatch(batch_id or ""):
        return None
    return conn.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()


def get_items(conn, batch_id: str):
    return conn.execute("SELECT * FROM batch_items WHERE batch_id = ? ORDER BY seq ASC", (batch_id,)).fetchall()


def batch_counts(conn, batch_id: str) -> dict:
    counts = {key: 0 for key in ITEM_STATUS}
    for row in conn.execute(
        "SELECT status, COUNT(*) AS n FROM batch_items WHERE batch_id = ? GROUP BY status", (batch_id,)
    ):
        if row["status"] in counts:
            counts[row["status"]] = row["n"]
    return {
        "total": sum(counts.values()),
        "ready": counts["ready"],
        "renamed": counts["renamed"],
        "skipped": counts["already_named"],
        "unmatched": counts["unmatched"],
        "no_qr": counts["no_qr"],
        "conflicts": counts["conflict"],
        "invalid_sn": counts["invalid_sn"],
        "errors": counts["error"] + counts["apply_error"],
        "apply_errors": counts["apply_error"],
        "by_status": counts,
    }


def plan_batch(conn, data_dir: str | Path, batch_id: str, *,
               record_audit: bool = True, actor_id: int | None = None,
               actor_name: str | None = None, event_source: str = "manual",
               audit_action: str = "batch_plan") -> dict:
    """(Re)compute the preview for a not-yet-applied batch. No files are renamed here."""
    batch = get_batch(conn, batch_id)
    if batch is None:
        raise ValueError("批次不存在或已被删除。")
    if batch["status"] != "preview":
        raise ValueError("该批次已执行，不能重新生成预览。")
    folder = _batch_dir(data_dir, batch_id)
    if not folder.is_dir():
        raise ValueError("批次文件目录不存在，无法生成预览。")
    mapping: dict[str, str] = {}
    for row in conn.execute("SELECT asset_code, sn FROM assets"):
        key = (row["asset_code"] or "").strip()
        if key:
            mapping[key] = (row["sn"] or "").strip()

    disk_names = []
    try:
        for entry in os.scandir(folder):
            if entry.is_file():
                disk_names.append(entry.name)
    except OSError as exc:
        raise ValueError(f"无法读取批次目录：{exc}") from exc
    reserved = {_norm_key(name): name for name in disk_names}

    items = [r for r in get_items(conn, batch_id) if r["status"] not in ("renamed", "apply_error")]
    planned: list[dict] = []
    for item in items:
        original = item["current_name"]
        ext = item["extension"]
        target = original
        new_name = ""
        sn = ""
        qr_text = ""
        status = "ready"
        message = ""
        path = folder / original
        if (not original or Path(original).name != original or original in (".", "..")
                or not path.is_file()):
            status, message = "error", "图片文件缺失或读取异常"
        else:
            qr, decode_message = decode_qr(path)
            if not qr:
                status, message = "no_qr", decode_message or "未识别到二维码"
            else:
                qr_text = qr[:MAX_QR_TEXT]
                if qr not in mapping:
                    status, message = "unmatched", "二维码在台账中无对应资产编码"
                else:
                    sn = mapping[qr]
                    ok, why = validate_sn(sn)
                    if not ok:
                        status, message = "invalid_sn", f"台账 SN 无法用于命名：{why}"
                    else:
                        new_name = sn + ext
                        norm_new = _norm_key(new_name)
                        if new_name == original or norm_new == _norm_key(original):
                            status, message = "already_named", "文件名已是目标 SN，无需改名"
                        elif norm_new in reserved:
                            status, message = "conflict", f"目标文件已存在：{reserved[norm_new]}"
                        else:
                            # Keep the SN's original casing; the case-folded key
                            # is only for collision detection (Windows).
                            target = new_name
        planned.append({"item": item, "original": original, "target": target, "new_name": new_name,
                        "ext": ext, "sn": sn, "qr_text": qr_text, "status": status, "message": message})

    # Two uploaded images that resolve to the same asset / target name conflict.
    groups: dict[str, list[dict]] = {}
    for p in planned:
        if p["status"] == "ready":
            groups.setdefault(_norm_key(p["target"]), []).append(p)
    for target, group in groups.items():
        if len(group) > 1:
            names = "、".join(p["original"] for p in group)
            for p in group:
                p["status"] = "conflict"
                p["message"] = f"多个图片将使用同一目标文件名（{names}）"

    with conn:
        for p in planned:
            conn.execute(
                "UPDATE batch_items SET new_name=?, sn=?, qr_text=?, status=?, message=? WHERE id=?",
                (p["new_name"], p["sn"], p["qr_text"], p["status"], p["message"], p["item"]["id"]),
            )
        result = batch_counts(conn, batch_id)
        if record_audit:
            record_event(
                conn, category="rename", action=audit_action, status="preview",
                title="上传图片改名预览",
                summary=(
                    f"仅扫描预览，未修改任何图片：共 {result['total']} 张，待改名 {result['ready']} 张，"
                    f"已是目标名 {result['skipped']} 张，命名冲突 {result['conflicts']} 张；"
                    f"使用改名列「{batch['sn_source'] or '资产编码'}」。"
                ),
                detail={
                    "批次编号": batch_id, "命名取值列": batch["sn_source"],
                    "二维码匹配列": batch["code_source"], "图片总数": result["total"],
                    "待改名": result["ready"], "已是目标名": result["skipped"],
                    "未匹配台账": result["unmatched"], "未识别二维码": result["no_qr"],
                    "命名冲突": result["conflicts"], "无效命名值": result["invalid_sn"],
                    "读取异常": result["errors"],
                    "提示": "预览不会修改文件；需确认执行后才会改名。",
                },
                actor_id=actor_id, actor_name=actor_name,
                entity_type="batch", entity_id=batch_id, related_task_id=batch_id,
                source=event_source,
            )
    return result


def apply_batch(conn, data_dir: str | Path, batch_id: str, *,
                actor_id: int | None = None, actor_name: str | None = None,
                event_source: str = "manual") -> dict:
    """Renaming phase: re-plan on the current filesystem, then rename only ready items."""
    with _apply_lock:
        started = time.perf_counter()
        batch = get_batch(conn, batch_id)
        if batch is None:
            raise ValueError("批次不存在或已被删除。")
        if batch["status"] != "preview":
            with conn:
                record_event(
                    conn, category="rename", action="batch_apply", status="blocked",
                    title="执行上传图片改名被阻止",
                    summary="该批次已执行或状态无效，本次未修改任何文件。",
                    detail={"批次编号": batch_id, "原因": "该批次已执行或状态无效，不能重复执行。"},
                    actor_id=actor_id, actor_name=actor_name, entity_type="batch",
                    entity_id=batch_id, related_task_id=batch_id, source=event_source,
                )
            raise ValueError("该批次已执行或状态无效，不能重复执行。")
        folder = _batch_dir(data_dir, batch_id)
        plan_batch(conn, data_dir, batch_id, record_audit=False)
        items = get_items(conn, batch_id)
        renamed = failed = 0
        for item in items:
            if item["status"] != "ready":
                continue
            original, target = item["current_name"], item["new_name"]
            try:
                if Path(original).name != original or Path(target).name != target:
                    raise ValueError("文件名路径无效")
                old_path, new_path = folder / original, folder / target
                if not old_path.is_file():
                    raise FileNotFoundError("源文件已不存在")
                if os.path.lexists(new_path) and _norm_key(str(old_path)) != _norm_key(str(new_path)):
                    raise FileExistsError(f"目标文件已存在：{target}")
                os.rename(old_path, new_path)
                renamed += 1
                with conn:
                    conn.execute(
                        "UPDATE batch_items SET current_name=?, status='renamed', message='已改名' WHERE id=?",
                        (target, item["id"]),
                    )
            except Exception as exc:
                failed += 1
                with conn:
                    conn.execute(
                        "UPDATE batch_items SET status='apply_error', message=? WHERE id=?",
                        (f"改名失败：{exc}", item["id"]),
                    )
        duration_ms = int((time.perf_counter() - started) * 1000)
        with conn:
            conn.execute("UPDATE batches SET status='applied', applied_at=? WHERE id=?", (now_text(), batch_id))
            result = batch_counts(conn, batch_id)
            record_event(
                conn, category="rename", action="batch_apply",
                status="partial" if failed else "success",
                title="执行上传图片改名",
                summary=(
                    f"在批次副本中改名 {renamed} 张，失败 {failed} 张；"
                    f"其余 {result['total'] - renamed - failed} 张未变更并保留原状态。"
                ),
                detail={
                    "批次编号": batch_id, "图片总数": result["total"],
                    "本次改名": renamed, "执行失败": failed,
                    "仍是待改名": result["ready"], "未变更的其它项": (
                        result["total"] - renamed - failed - result["ready"]
                    ),
                    "说明": "仅修改服务端批次副本，不涉及用户电脑上的原图。",
                },
                actor_id=actor_id, actor_name=actor_name, entity_type="batch",
                entity_id=batch_id, related_task_id=batch_id, source=event_source,
                duration_ms=duration_ms,
            )
        return result


def list_batches(conn, limit: int = 50, include_preview: bool = True) -> list[dict]:
    batches = conn.execute("SELECT * FROM batches ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,)).fetchall()
    result = []
    for batch in batches:
        if not include_preview and batch["status"] == "preview":
            continue
        item = dict(batch)
        item["counts"] = batch_counts(conn, batch["id"])
        result.append(item)
    return result


def report_bytes(conn, batch_id: str) -> bytes:
    batch = get_batch(conn, batch_id)
    if batch is None:
        raise ValueError("批次不存在或已被删除。")
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(["原文件名", "当前文件名", "目标文件名", "扩展名", "二维码内容", "SN", "状态", "说明"])
    for item in get_items(conn, batch_id):
        writer.writerow([csv_safe(value) for value in [
            item["original_name"], item["current_name"], item["new_name"], item["extension"],
            item["qr_text"], item["sn"], ITEM_STATUS.get(item["status"], item["status"]), item["message"],
        ]])
    # UTF-8 BOM lets Excel display Chinese filenames correctly.
    return ("\ufeff" + out.getvalue()).encode("utf-8")


def archive_bytes(data_dir: str | Path, conn, batch_id: str) -> bytes:
    """Build an in-memory ZIP with the batch's images and its CSV report."""
    batch = get_batch(conn, batch_id)
    if batch is None:
        raise ValueError("批次不存在或已被删除。")
    folder = _batch_dir(data_dir, batch_id)
    buf = io.BytesIO()
    used: set[str] = set()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for item in get_items(conn, batch_id):
            path = folder / item["current_name"]
            if not path.is_file():
                continue
            arcname = item["current_name"]
            if _norm_key(arcname) in used:
                continue
            used.add(_norm_key(arcname))
            # Images are usually already compressed; store them without extra CPU cost.
            method = zipfile.ZIP_STORED if path.suffix.lower() in IMAGE_EXTENSIONS else zipfile.ZIP_DEFLATED
            zf.write(path, arcname=arcname, compress_type=method)
        zf.writestr(f"改名报告_{batch_id}.csv", report_bytes(conn, batch_id))
    return buf.getvalue()


def delete_batch(conn, data_dir: str | Path, batch_id: str, *,
                 actor_id: int | None = None, actor_name: str | None = None) -> None:
    folder = _batch_dir(data_dir, batch_id)
    batch = get_batch(conn, batch_id)
    if batch is None:
        raise ValueError("批次不存在或已被删除。")
    with conn:
        result = batch_counts(conn, batch_id)
        record_event(
            conn, category="rename", action="batch_delete", status="success",
            title="删除上传图片批次",
            summary=f"删除上传批次 {batch_id} 的服务端副本与批次记录；操作历史仍保留。",
            detail={
                "批次编号": batch_id, "批次状态": "已执行" if batch["status"] == "applied" else "仅预览",
                "图片总数": result["total"], "已改名": result["renamed"],
                "说明": "只删除服务端暂存副本，不删除已下载文件；历史操作记录独立保留。",
            },
            actor_id=actor_id, actor_name=actor_name, entity_type="batch",
            entity_id=batch_id, related_task_id=batch_id,
        )
        conn.execute("DELETE FROM batches WHERE id = ?", (batch_id,))
    if folder.exists():
        # Double-check the target is the controlled batch directory before deleting.
        batches_root = (Path(data_dir) / "batches").resolve()
        resolved = folder.resolve()
        if resolved.parent == batches_root:
            shutil.rmtree(resolved, ignore_errors=True)
