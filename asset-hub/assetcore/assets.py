"""Asset ledger: Excel import, search, CRUD and dashboard statistics."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .audit import record_event
from .db import get_meta, now_text, set_meta

ASSET_FIELDS = [
    "asset_code", "sn", "category", "name", "brand", "model", "config",
    "status", "holder", "employee_no", "department", "location",
    "acquisition_method", "acquire_date", "lease_start", "lease_end",
    "supplier", "purchase_order", "quantity", "notes",
]

# UI field -> workbook header. The SN header is resolved dynamically at import.
FIELD_HEADERS = {
    "asset_code": "资产编码",
    "sn": "设备序列号",
    "category": "资产分类",
    "name": "资产名称",
    "brand": "品牌",
    "model": "规格型号",
    "config": "配置",
    "status": "资产状态",
    "holder": "使用人",
    "employee_no": "员工编号",
    "department": "使用部门",
    "location": "存放位置",
    "acquisition_method": "取得方式",
    "acquire_date": "取得日期",
    "lease_start": "租赁起始日期",
    "lease_end": "租赁到期日期",
    "supplier": "供应商",
    "purchase_order": "采购单号",
    "quantity": "数量",
    "notes": "备注",
}

EDITABLE_LABELS = {
    "asset_code": "资产编码", "sn": "设备序列号 / 改名 SN", "category": "资产分类",
    "name": "资产名称", "brand": "品牌", "model": "规格型号", "config": "配置",
    "status": "资产状态", "holder": "使用人", "employee_no": "员工编号",
    "department": "使用部门", "location": "存放位置", "acquisition_method": "取得方式",
    "acquire_date": "取得日期", "lease_start": "租赁起始日期", "lease_end": "租赁到期日期",
    "supplier": "供应商", "purchase_order": "采购单号", "quantity": "数量", "notes": "备注",
}

SN_CANDIDATES = ["资产SN码", "SN", "设备序列号", "主机SN码", "序列号", "SN码"]

# 除标准台账字段外，也识别个人设备登记表中的常见列名。未知列仍会被保留，
# 这里的清单只用于在没有「资产编码」时判断哪一行才是真正的表头。
EXTRA_KNOWN_HEADERS = [
    "已转到名下资产", "显示屏", "显示屏sn码", "第二台显示屏", "第二天显示屏sn码",
    "是否加装过硬盘", "柜子钥匙编号",
]

# Core fields can come from either the original export or a personal asset sheet.
FIELD_ALIASES = {
    "name": ("资产名称", "设备"),
    "holder": ("使用人", "姓名"),
}


class ImportFailure(Exception):
    """Excel 文件无法按当前模板导入。"""


def _norm_header(value: Any) -> str:
    if value is None:
        return ""
    return str(value).replace("\ufeff", "").strip()


def _header_key(value: Any) -> str:
    """Compare headers tolerantly (case / whitespace), while preserving the source text."""
    return re.sub(r"\s+", "", _norm_header(value)).casefold()


def _find_header(headers: list[str], wanted: str) -> str | None:
    wanted_key = _header_key(wanted)
    for header in headers:
        if _header_key(header) == wanted_key:
            return header
    return None


_KNOWN_HEADER_KEYS = {
    _header_key(name)
    for name in [
        *FIELD_HEADERS.values(), *SN_CANDIDATES, *EXTRA_KNOWN_HEADERS,
        *(alias for aliases in FIELD_ALIASES.values() for alias in aliases),
    ]
}


def normalize_cell(value: Any) -> str:
    """Convert an Excel cell to stable plain text (the same text shown in the ledger)."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return format(value, ".15g")
    return str(value).strip()


def normalize_import_date(value: Any) -> str:
    """Store Excel date cells / ISO timestamps as a plain YYYY-MM-DD value."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = normalize_cell(value)
    if not text:
        return ""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?", text):
        return text[:10]
    return text


def _to_float(value: Any):
    text = str(value).strip() if value is not None else ""
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        return None
    return int(number) if number.is_integer() else number


def _parse_sheet_rows(ws):
    """Find the most convincing header row within the first 40 rows.

    The original export is identified by 「资产编码」. Other sheets are accepted
    when at least two known asset columns are present, so arbitrary preamble
    rows and title rows do not need to be removed before importing.
    """
    rows = list(ws.iter_rows(values_only=True))
    best = None
    for idx, row in enumerate(rows[:40]):
        keys = [_header_key(c) for c in row]
        recognized = sum(1 for key in keys if key in _KNOWN_HEADER_KEYS)
        has_code = _header_key("资产编码") in keys
        if not has_code and recognized < 2:
            continue
        score = (1 if has_code else 0, recognized)
        if best is None or score > best[0]:
            best = (score, idx, list(row))
    if best is not None:
        _, idx, raw = best
        return idx, raw, rows[idx + 1:]
    return None, None, []


def _pick_sn_column(headers: list[str], rows: list[tuple], requested: str | None):
    """Pick the rename SN column. Non-empty data wins over an empty template column."""
    by_name = {h: i for i, h in enumerate(headers) if h}
    notice = ""
    if requested:
        requested = requested.strip()
        selected = _find_header(headers, requested)
        if selected is None:
            raise ImportFailure(f"指定的 SN 列「{requested}」不在工作表中。")
        return selected, f"按指定使用「{selected}」作为改名 SN。"
    present: list[str] = []
    for candidate in SN_CANDIDATES:
        actual = _find_header(headers, candidate)
        if actual is not None and actual not in present:
            present.append(actual)
    for name in present:
        i = by_name[name]
        if any(normalize_cell(r[i]) for r in rows if i < len(r)):
            if _header_key(name) == _header_key("设备序列号") and _find_header(headers, "SN"):
                notice = "表头「SN」整列为空，已自动改用有值的「设备序列号」作为改名 SN。"
            return name, notice
    if present:
        return present[0], f"候选列均无内容，暂用「{present[0]}」；请补充 SN 后再执行改名。"
    raise ImportFailure("未找到改名 SN 列（支持：资产SN码 / SN / 设备序列号 / 主机SN码 / 序列号 / SN码）。")


def _attrs_value(attrs: dict, *names: str) -> str:
    """Read a mapped value from source attributes, preferring the first alias."""
    by_key = {_header_key(key): value for key, value in attrs.items()}
    for name in names:
        value = by_key.get(_header_key(name), "")
        if value != "":
            return value
    return ""


def _row_signature(attrs: dict) -> str:
    payload = json.dumps(sorted(attrs.items()), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _generated_asset_code(sn: str, attrs: dict) -> str:
    """Stable AUTO code: anchored by host SN when available, else by full content.

    Keeping this deterministic lets a merge import update the same ledger row
    across renamed files / reordered rows instead of inserting duplicates.
    """
    if sn:
        prefix = "AUTO-SN-"
        payload = "host-sn\0" + sn.casefold()
    else:
        prefix = "AUTO-ROW-"
        payload = "row-content\0" + _row_signature(attrs)
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16].upper()
    return prefix + digest


def import_excel(
    conn: sqlite3.Connection,
    path: str | Path,
    *,
    filename: str = "",
    mode: str = "replace",
    sn_column: str | None = None,
    actor_id: int | None = None,
    actor_name: str | None = None,
    event_source: str = "manual",
) -> dict:
    """Import the first visible sheet with a recognizable asset header.

    Workbooks with 「资产编码」 keep the original behaviour. Other sheets (for
    example a personal equipment register) get deterministic AUTO codes keyed by
    the selected host SN, so merge imports update rows instead of duplicating.
    All non-empty source columns are retained in attributes.
    """
    from openpyxl import load_workbook

    if mode not in ("replace", "merge"):
        raise ImportFailure("导入方式无效。")
    try:
        wb = load_workbook(filename=str(path), read_only=True, data_only=True)
    except Exception as exc:
        raise ImportFailure("无法读取 Excel 文件，请确认它是有效的 .xlsx 工作簿。") from exc
    try:
        found = None
        for ws in wb.worksheets:
            if getattr(ws, "sheet_state", "visible") != "visible":
                continue
            header_idx, raw_header, data_rows = _parse_sheet_rows(ws)
            if header_idx is not None:
                found = (ws.title, raw_header, data_rows)
                break
        if found is None:
            raise ImportFailure(
                "未找到包含「资产编码」或可识别资产字段（如姓名、配置、设备、主机SN码）的表头（已检查前 40 行）。"
            )
        sheet_title, raw_header, data_rows = found
        headers: list[str] = []
        seen: dict[str, int] = {}
        for i, raw in enumerate(raw_header):
            name = _norm_header(raw)
            if not name:
                name = f"未命名列{i + 1}"
            # Duplicate headers must never overwrite each other in attributes.
            seen[name] = seen.get(name, 0) + 1
            headers.append(name if seen[name] == 1 else f"{name}（{seen[name]}）")
        idx_by_header = {h: i for i, h in enumerate(headers)}
        code_header = _find_header(headers, "资产编码")
        code_idx = idx_by_header[code_header] if code_header else None
        sn_col, sn_notice = _pick_sn_column(headers, data_rows, sn_column)

        report_warnings: list[str] = []
        if sn_notice:
            report_warnings.append(sn_notice)

        records: list[dict] = []
        skipped_blank = 0
        skipped_duplicate = 0
        # Explicit-code rows compare SN only (legacy rule); generated rows also
        # compare content so conflicting rows sharing one host SN are rejected.
        seen_codes: dict[str, tuple[str, str, str]] = {}
        missing_sn: list[str] = []
        blank_sn = 0
        for row_no, row in enumerate(data_rows, start=1):
            values = [normalize_cell(row[i]) if i < len(row) else "" for i in range(len(headers))]
            date_values = {
                header: normalize_import_date(row[i]) if i < len(row) else ""
                for i, header in enumerate(headers)
                if header in ("取得日期", "入库日期", "租赁起始日期", "租赁到期日期")
            }
            attrs = {headers[i]: values[i] for i in range(len(headers)) if values[i] != ""}
            sn = values[idx_by_header[sn_col]]
            if code_header is None:
                if not any(values):
                    continue
                code = _generated_asset_code(sn, attrs)
                row_sig = _row_signature(attrs)
                previous = seen_codes.get(code)
                if previous is not None:
                    previous_kind, previous_sn, previous_sig = previous
                    if previous_kind == "generated" and previous_sn.casefold() == sn.casefold() and previous_sig == row_sig:
                        skipped_duplicate += 1
                        continue
                    if sn:
                        raise ImportFailure(f"工作表存在重复的主机 SN「{sn}」，但记录内容不一致，请先核对。")
                    raise ImportFailure("工作表存在自动编号冲突的记录，请先核对。")
                seen_codes[code] = ("generated", sn, row_sig)
            else:
                code = values[code_idx]
                if not code:
                    if any(values):
                        skipped_blank += 1
                    continue
                previous = seen_codes.get(code)
                if previous is not None:
                    if previous[1] == sn:
                        skipped_duplicate += 1
                        continue
                    raise ImportFailure(f"工作表存在重复的资产编码「{code}」，且对应 SN 不一致，请先核对。")
                seen_codes[code] = ("explicit", sn, "")
            if not sn:
                blank_sn += 1
                missing_sn.append(code)

            def attr(key, default=""):
                return attrs.get(key, default)

            rec = {
                "asset_code": code,
                "sn": sn,
                "category": attr("资产分类"),
                "name": _attrs_value(attrs, *FIELD_ALIASES["name"]),
                "brand": attr("品牌"),
                "model": attr("规格型号"),
                "config": attr("配置"),
                "status": attr("资产状态"),
                "holder": _attrs_value(attrs, *FIELD_ALIASES["holder"]),
                "employee_no": attr("员工编号"),
                "department": attr("使用部门"),
                "location": attr("存放位置"),
                "acquisition_method": attr("取得方式"),
                "acquire_date": date_values.get("取得日期", "") or date_values.get("入库日期", ""),
                "lease_start": date_values.get("租赁起始日期", ""),
                "lease_end": date_values.get("租赁到期日期", ""),
                "supplier": attr("供应商"),
                "purchase_order": attr("采购单号"),
                "quantity": _to_float(attrs.get("数量")),
                "notes": attr("备注"),
                "attributes": json.dumps(attrs, ensure_ascii=False),
            }
            records.append(rec)

        if not records:
            raise ImportFailure("工作表中没有可导入的资产记录。")
        if skipped_blank:
            report_warnings.append(f"跳过 {skipped_blank} 行缺少资产编码的记录。")
        if skipped_duplicate:
            report_warnings.append(f"跳过 {skipped_duplicate} 行完全重复的记录。")
        generated_count = len(records) if code_header is None else 0
        code_notice = ""
        if generated_count:
            code_notice = (
                f"工作簿没有「资产编码」列，已为 {generated_count} 条记录生成稳定自动编号；"
                "合并导入会按自动编号更新原记录。"
            )
            report_warnings.append(code_notice)
        if blank_sn:
            shown = "、".join(missing_sn[:8]) + (" 等" if len(missing_sn) > 8 else "")
            report_warnings.append(f"{blank_sn} 条资产缺少 SN，这些资产不会参与图片改名：{shown}。")

        stamp = now_text()
        columns = ASSET_FIELDS + ["attributes", "created_at", "updated_at"]
        placeholders = ", ".join("?" for _ in columns)
        update_cols = ", ".join(f"{c}=excluded.{c}" for c in columns if c not in ("asset_code", "created_at"))
        sql = (
            f"INSERT INTO assets ({', '.join(columns)}) VALUES ({placeholders}) "
            f"ON CONFLICT(asset_code) DO UPDATE SET {update_cols}, updated_at=excluded.updated_at"
        )
        existing_codes = (
            {r["asset_code"] for r in conn.execute("SELECT asset_code FROM assets")}
            if mode == "merge" else set()
        )
        added = sum(1 for rec in records if rec["asset_code"] not in existing_codes)
        updated = len(records) - added if mode == "merge" else 0
        display_name = filename or Path(path).name
        with conn:
            if mode == "replace":
                conn.execute("DELETE FROM assets")
            for rec in records:
                conn.execute(sql, [rec[c] for c in ASSET_FIELDS] + [rec["attributes"], stamp, stamp])
            set_meta(conn, "last_import", json.dumps({
                "filename": display_name,
                "at": stamp,
                "mode": mode,
                "sheet": sheet_title,
                "rows": len(records),
                "columns": len(headers),
                "code_column": code_header,
                "code_mode": "column" if code_header else "generated",
                "generated_codes": generated_count,
                "code_notice": code_notice,
                "sn_column": sn_col,
                "sn_notice": sn_notice,
                "warnings": report_warnings,
            }, ensure_ascii=False))
            set_meta(conn, "excel_headers", json.dumps(headers, ensure_ascii=False))
            set_meta(conn, "sn_column", sn_col or "")
            set_meta(conn, "code_column", code_header or "")
            mode_label = "替换台账" if mode == "replace" else "合并更新"
            record_event(
                conn, category="import", action="import_ledger", status="success",
                title="导入资产台账",
                summary=(
                    f"{mode_label}：读取 {len(records)} 条有效资产，新增 {added} 条、更新 {updated} 条；"
                    f"改名 SN 列「{sn_col or '未指定'}」"
                    + (f"；{generated_count} 条使用自动编号。" if generated_count else "。")
                ),
                detail={
                    "文件名": display_name, "工作表": sheet_title, "导入方式": mode_label,
                    "资产编码列": code_header or "无（系统自动编号）", "自动编号": generated_count,
                    "改名 SN 列": sn_col,
                    "读取的有效资产": len(records), "新增": added, "更新": updated,
                    "跳过缺编码": skipped_blank, "跳过重复": skipped_duplicate,
                    "缺 SN": len(missing_sn),
                    "提示": report_warnings,
                },
                actor_id=actor_id, actor_name=actor_name, entity_type="ledger",
                entity_id=display_name, source=event_source,
            )
        return {
            "rows": len(records), "columns": len(headers), "sheet": sheet_title,
            "mode": mode, "sn_column": sn_col, "sn_notice": sn_notice,
            "code_column": code_header, "code_mode": "column" if code_header else "generated",
            "generated_codes": generated_count, "code_notice": code_notice,
            "warnings": report_warnings, "skipped_blank": skipped_blank,
            "skipped_duplicate": skipped_duplicate, "missing_sn": missing_sn,
            "at": stamp, "filename": display_name,
            "added": added, "updated": updated,
        }
    finally:
        wb.close()


def latest_import(conn) -> dict | None:
    raw = get_meta(conn, "last_import")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _filters_sql(q: str, filters: dict) -> tuple[str, list]:
    clauses = []
    params: list = []
    if q:
        # Treat user input literally: % and _ in an asset name must not turn into
        # SQL wildcards, and the escape character itself needs escaping first.
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like = f"%{escaped}%"
        fields = ["asset_code", "sn", "name", "brand", "model", "config", "holder", "employee_no",
                  "department", "location", "supplier", "purchase_order", "notes", "attributes"]
        clauses.append("(" + " OR ".join(f"{f} LIKE ? ESCAPE '\\'" for f in fields) + ")")
        params.extend([like] * len(fields))
    for key in ("category", "status", "acquisition_method", "location", "department"):
        val = (filters.get(key) or "").strip()
        if val:
            clauses.append(f"{key} = ?")
            params.append(val)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


def list_assets(conn, q="", filters=None, page=1, per_page=10):
    filters = filters or {}
    where, params = _filters_sql(q, filters)
    total = conn.execute(f"SELECT COUNT(*) AS n FROM assets{where}", params).fetchone()["n"]
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(max(1, page), pages)
    offset = (page - 1) * per_page
    rows = conn.execute(
        f"SELECT * FROM assets{where} ORDER BY id ASC LIMIT ? OFFSET ?", params + [per_page, offset]
    ).fetchall()
    return rows, {"total": total, "page": page, "pages": pages, "per_page": per_page,
                  "start": 0 if total == 0 else offset + 1, "end": min(offset + per_page, total)}


def export_assets(conn, q="", filters=None):
    """Return every asset matching the current list filters, in ledger order."""
    where, params = _filters_sql(q, filters or {})
    return conn.execute(f"SELECT * FROM assets{where} ORDER BY id ASC", params).fetchall()


def extra_attribute_columns(conn, rows) -> list[str]:
    """Source columns not already represented by a core export column.

    These are appended after the stable 20-column export so the original
    columns (显示屏、显示屏sn码、柜子钥匙编号等) survive a round trip.
    """
    try:
        source_headers = json.loads(get_meta(conn, "excel_headers", "[]") or "[]")
    except (TypeError, ValueError):
        source_headers = []
    sn_col = get_meta(conn, "sn_column", "设备序列号")
    excluded = {
        _header_key(name)
        for name in [
            "资产编码", sn_col or "",
            *FIELD_HEADERS.values(),
            *(alias for aliases in FIELD_ALIASES.values() for alias in aliases),
        ]
    }
    attrs_rows = [parse_attributes(row) for row in rows]
    candidates: list[str] = []
    seen: set[str] = set()
    for header in [*source_headers, *(key for attrs in attrs_rows for key in attrs)]:
        if not isinstance(header, str):
            continue
        key = _header_key(header)
        if not key or key in excluded or key in seen:
            continue
        seen.add(key)
        candidates.append(header)
    return [
        header for header in candidates
        if any(_attrs_value(attrs, header) != "" for attrs in attrs_rows)
    ]


def csv_safe(value):
    """Neutralise spreadsheet formulas in exported text cells (CSV injection)."""
    if isinstance(value, str) and value and value[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def filter_options(conn) -> dict:
    def distinct(col):
        return [r[col] for r in conn.execute(
            f"SELECT DISTINCT {col} AS {col} FROM assets WHERE {col} <> '' ORDER BY {col}"
        ).fetchall()]
    return {key: distinct(key) for key in ("category", "status", "acquisition_method", "location", "department")}


def get_asset(conn, asset_id: int):
    return conn.execute("SELECT * FROM assets WHERE id = ?", (asset_id,)).fetchone()


def parse_attributes(row) -> dict:
    try:
        data = json.loads(row["attributes"] or "{}")
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError, IndexError):
        return {}


def _validate_date(value: str, label: str, field: str) -> None:
    if not value:
        return
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError(f"{label} 格式应为 YYYY-MM-DD。")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{label} 不是有效日期。") from exc


def save_asset(conn, form, asset_id: int | None = None, *,
               actor_id: int | None = None, actor_name: str | None = None) -> int:
    """Create or update an asset from the HTML form. Empty optional fields clear the value."""
    from .rename_engine import validate_sn

    data: dict[str, Any] = {}
    for f in ASSET_FIELDS:
        data[f] = (form.get(f) or "").strip()
    if not data["asset_code"]:
        raise ValueError("资产编码不能为空。")
    if len(data["asset_code"]) > 120:
        raise ValueError("资产编码过长（最多 120 个字符）。")
    if not data["sn"]:
        raise ValueError("设备序列号 / 改名 SN 不能为空。")
    ok, msg = validate_sn(data["sn"])
    if not ok:
        raise ValueError(f"SN 无法用作文件名：{msg}")
    labels = {"acquire_date": "取得日期", "lease_start": "租赁起始日期", "lease_end": "租赁到期日期"}
    for field, label in labels.items():
        _validate_date(data[field], label, field)
    if data["lease_start"] and data["lease_end"] and data["lease_end"] < data["lease_start"]:
        raise ValueError("租赁到期日期不能早于起始日期。")
    quantity_raw = data["quantity"]
    if quantity_raw == "":
        quantity = None
    else:
        try:
            quantity = float(quantity_raw)
        except ValueError as exc:
            raise ValueError("数量必须是数字。") from exc
        if quantity < 0 or quantity != quantity or quantity in (float("inf"), float("-inf")):
            raise ValueError("数量必须是非负数字。")
        if quantity.is_integer():
            quantity = int(quantity)
    existing = get_asset(conn, asset_id) if asset_id is not None else None
    if asset_id is not None and existing is None:
        raise ValueError("资产不存在或已被删除。")
    attrs = parse_attributes(existing) if existing is not None else {}
    try:
        headers = json.loads(get_meta(conn, "excel_headers", "[]") or "[]")
    except ValueError:
        headers = []
    sn_col = get_meta(conn, "sn_column", "设备序列号") or "设备序列号"
    mapping = dict(FIELD_HEADERS)
    mapping["sn"] = sn_col
    for field, header in mapping.items():
        val = data[field]
        if field in FIELD_ALIASES:
            alias_keys = {_header_key(name) for name in FIELD_ALIASES[field]}
            existing_keys = [key for key in attrs if _header_key(key) in alias_keys]
            for key in (existing_keys or [header]):
                if val == "":
                    attrs.pop(key, None)
                else:
                    attrs[key] = val
            continue
        if val == "":
            attrs.pop(header, None)
        else:
            attrs[header] = val
    # Preserve additional source columns that were non-empty in the sheet (e.g. 客户名称).
    stamp = now_text()
    values = [quantity if f == "quantity" else data[f] for f in ASSET_FIELDS]
    attrs_json = json.dumps(attrs, ensure_ascii=False)
    try:
        with conn:
            if existing is None:
                cur = conn.execute(
                    f"INSERT INTO assets ({', '.join(ASSET_FIELDS)}, attributes, created_at, updated_at) "
                    f"VALUES ({', '.join('?' for _ in ASSET_FIELDS)}, ?, ?, ?)",
                    values + [attrs_json, stamp, stamp],
                )
                new_id = cur.lastrowid
            else:
                sets = ", ".join(f"{f}=?" for f in ASSET_FIELDS)
                conn.execute(
                    f"UPDATE assets SET {sets}, attributes=?, updated_at=? WHERE id=?",
                    values + [attrs_json, stamp, asset_id],
                )
                new_id = asset_id
            # Keep dynamic headers list in sync for the edit form.
            for header in mapping.values():
                if header and header not in headers:
                    headers.append(header)
            if attrs_json != "{}" or existing is None:
                set_meta(conn, "excel_headers", json.dumps(headers, ensure_ascii=False))
            if existing is None:
                record_event(
                    conn, category="ledger", action="asset_create", status="success",
                    title="新增资产",
                    summary=f"在台账中新增资产「{data['name']}」（{data['asset_code']}）。",
                    detail={
                        "资产编码": data["asset_code"], "设备序列号": data["sn"],
                        "资产名称": data["name"], "资产分类": data["category"],
                        "使用人": data["holder"], "存放位置": data["location"],
                    },
                    actor_id=actor_id, actor_name=actor_name,
                    entity_type="asset", entity_id=new_id,
                )
            else:
                changed = []
                for field in ASSET_FIELDS:
                    before = existing[field]
                    after = values[ASSET_FIELDS.index(field)]
                    before_text = str(before) if before is not None else ""
                    after_text = str(after) if after is not None else ""
                    if before_text != after_text:
                        changed.append(EDITABLE_LABELS[field])
                record_event(
                    conn, category="ledger", action="asset_update", status="success",
                    title="修改资产",
                    summary=f"更新资产「{data['name']}」（{data['asset_code']}）的台账信息。",
                    detail={
                        "资产编码": data["asset_code"], "设备序列号": data["sn"],
                        "资产名称": data["name"], "变更字段": changed or ["未改变字段"],
                    },
                    actor_id=actor_id, actor_name=actor_name,
                    entity_type="asset", entity_id=new_id,
                )
        return new_id
    except sqlite3.IntegrityError as exc:
        raise ValueError(f"资产编码「{data['asset_code']}」已存在，请使用其他编码。") from exc


def delete_asset(conn, asset_id: int, *, actor_id: int | None = None,
                 actor_name: str | None = None) -> None:
    existing = get_asset(conn, asset_id)
    with conn:
        conn.execute("DELETE FROM assets WHERE id = ?", (asset_id,))
        if existing is not None:
            record_event(
                conn, category="ledger", action="asset_delete", status="success",
                title="删除资产",
                summary=f"从台账删除资产「{existing['name']}」（{existing['asset_code']}）。",
                detail={
                    "资产编码": existing["asset_code"], "设备序列号": existing["sn"],
                    "资产名称": existing["name"], "资产分类": existing["category"],
                    "使用人": existing["holder"], "存放位置": existing["location"],
                },
                actor_id=actor_id, actor_name=actor_name,
                entity_type="asset", entity_id=asset_id,
            )


def dashboard_stats(conn) -> dict:
    total = conn.execute("SELECT COUNT(*) AS n FROM assets").fetchone()["n"]
    acquisition = conn.execute(
        "SELECT acquisition_method AS label, COUNT(*) AS value FROM assets GROUP BY acquisition_method ORDER BY value DESC"
    ).fetchall()
    purchase_count = sum(r["value"] for r in acquisition if r["label"] == "购入")
    rental_count = sum(r["value"] for r in acquisition if r["label"] == "租赁")
    by_status = conn.execute(
        "SELECT CASE WHEN status='' THEN '未填写' ELSE status END AS label, COUNT(*) AS value "
        "FROM assets GROUP BY label ORDER BY value DESC"
    ).fetchall()
    by_category = conn.execute(
        "SELECT CASE WHEN category='' THEN '未分类' ELSE category END AS label, COUNT(*) AS value "
        "FROM assets GROUP BY label ORDER BY value DESC"
    ).fetchall()
    by_location = conn.execute(
        "SELECT CASE WHEN location='' THEN '未填写' ELSE location END AS label, COUNT(*) AS value "
        "FROM assets GROUP BY label ORDER BY value DESC"
    ).fetchall()
    by_department = conn.execute(
        "SELECT CASE WHEN department='' THEN '未填写' ELSE department END AS label, COUNT(*) AS value "
        "FROM assets GROUP BY label ORDER BY value DESC"
    ).fetchall()
    holders = conn.execute(
        "SELECT COUNT(DISTINCT holder) AS n FROM assets WHERE holder <> ''"
    ).fetchone()["n"]
    raw_lease = conn.execute(
        "SELECT id, asset_code, name, brand, model, holder, department, location, lease_start, lease_end "
        "FROM assets WHERE lease_end <> '' ORDER BY lease_end ASC"
    ).fetchall()
    today = date.today()
    leases = []
    expired = upcoming = 0
    for row in raw_lease:
        item = dict(row)
        try:
            end = date.fromisoformat(item["lease_end"])
        except ValueError:
            item.update(days_left=None, lease_state="unknown")
        else:
            days = (end - today).days
            item["days_left"] = days
            if days < 0:
                item["lease_state"] = "expired"
                expired += 1
            elif days <= 60:
                item["lease_state"] = "upcoming"
                upcoming += 1
            else:
                item["lease_state"] = "active"
        leases.append(item)
    last_import_info = latest_import(conn)
    return {
        "total": total, "purchase_count": purchase_count, "rental_count": rental_count,
        "other_acquisition": total - purchase_count - rental_count,
        "holders": holders, "by_status": by_status, "by_acquisition": acquisition,
        "by_category": by_category,
        "by_location": by_location, "by_department": by_department, "leases": leases,
        "lease_expired": expired, "lease_upcoming": upcoming, "last_import": last_import_info,
        "today": today.isoformat(),
    }
