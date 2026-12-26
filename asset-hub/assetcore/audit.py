"""Append-only, human-readable operation history.

Events carry a small structured detail object so the HTML timeline and CSV
export can explain what happened without reading application logs. Nothing in
this module updates or deletes an event.
"""
from __future__ import annotations

import calendar as _calendar
import csv
import io
import json
from collections import OrderedDict
from datetime import date, datetime
from typing import Any, Iterable

from .db import now_text


CATEGORY_LABELS = {
    "import": "导入",
    "rename": "改名",
    "undo": "撤销",
    "ledger": "台账",
    "plan": "方案",
    "account": "账户",
}
STATUS_LABELS = {
    "preview": "仅预览",
    "success": "成功",
    "partial": "部分完成",
    "blocked": "已阻止",
    "failed": "失败",
    "attention": "需关注",
}
SOURCE_LABELS = {"manual": "手动", "auto": "自动", "plan": "方案"}
ACTION_LABELS = {
    "import_ledger": "导入资产台账",
    "batch_upload": "上传图片并预览",
    "batch_plan": "刷新上传图片预览",
    "batch_apply": "执行上传图片改名",
    "batch_delete": "删除上传批次",
    "scan_directory": "扫描本地目录",
    "refresh_directory": "刷新改名预览",
    "apply_directory": "执行目录改名",
    "auto_apply_directory": "自动执行目录改名",
    "create_plan": "新建自动方案",
    "update_plan": "编辑自动方案",
    "toggle_plan": "启用或停用自动方案",
    "delete_plan": "删除自动方案",
    "run_plan": "运行自动方案",
    "undo_directory": "撤销目录改名",
    "asset_create": "新增资产",
    "asset_update": "修改资产",
    "asset_delete": "删除资产",
    "setup": "创建管理员",
    "login": "登录",
    "login_failed": "登录失败",
    "logout": "退出登录",
    "password_change": "修改登录密码",
}
DATE_FORMAT = "%Y-%m-%d"
ATTENTION_STATUSES = ("blocked", "failed", "partial")


def _flatten(value: Any) -> Iterable[tuple[str, str]]:
    if isinstance(value, dict):
        for key, item in value.items():
            for sub_key, text in _flatten(item):
                yield (str(key), text) if not sub_key else (f"{key}.{sub_key}", text)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _flatten(item)
    elif value is not None and value != "":
        yield "", str(value)


def format_detail_value(value: Any) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (list, tuple, set)):
        return "、".join(format_detail_value(v) for v in value) or "—"
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _actor_name(conn, actor_id: int | None, actor_name: str | None) -> str:
    name = (actor_name or "").strip()
    if not name and actor_id is not None:
        try:
            row = conn.execute("SELECT username FROM users WHERE id = ?", (actor_id,)).fetchone()
            name = row["username"] if row else ""
        except Exception:
            name = ""
    return name or "系统"


def record_event(
    conn,
    *,
    category: str,
    action: str,
    status: str,
    title: str,
    summary: str = "",
    detail: dict | None = None,
    actor_id: int | None = None,
    actor_name: str | None = None,
    entity_type: str = "",
    entity_id: Any = "",
    related_task_id: str = "",
    source: str = "manual",
    duration_ms: int | None = None,
    occurred_at: str | None = None,
) -> int:
    """Insert one event using the caller's connection/transaction.

    Callers that batch a business change use this directly inside their own
    ``with conn`` block. Standalone operations call :func:`log_event`.
    """
    if category not in CATEGORY_LABELS:
        raise ValueError(f"未知的操作记录类型：{category}")
    if status not in STATUS_LABELS:
        raise ValueError(f"未知的操作结果：{status}")
    detail = detail or {}
    actor = _actor_name(conn, actor_id, actor_name)
    stamp = occurred_at or now_text()
    detail_json = json.dumps(detail, ensure_ascii=False, default=str)
    action_label = ACTION_LABELS.get(action, action)
    source_label = SOURCE_LABELS.get(source, source)
    search_parts = [
        title, summary, CATEGORY_LABELS[category], action, action_label,
        status, STATUS_LABELS[status], actor, entity_type, str(entity_id),
        related_task_id, source, source_label,
    ]
    for key, value in _flatten(detail):
        search_parts.extend([key, value])
    search_text = " ".join(p for p in search_parts if p).casefold()
    cur = conn.execute(
        "INSERT INTO audit_events "
        "(occurred_at, actor_id, actor_name, category, action, status, title, summary, "
        "detail_json, entity_type, entity_id, related_task_id, source, duration_ms, search_text) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            stamp, actor_id, actor, category, action, status, title, summary,
            detail_json, entity_type, str(entity_id or ""), related_task_id or "",
            source, duration_ms, search_text,
        ),
    )
    return int(cur.lastrowid)


def log_event(conn, **kwargs) -> int:
    """Record a standalone event atomically and return its id."""
    with conn:
        return record_event(conn, **kwargs)


def _escaped_like(value: str) -> str:
    return value.casefold().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _base_query(category: str = "", outcome: str = "", q: str = "") -> tuple[str, list]:
    clauses: list[str] = ["1 = 1"]
    params: list[Any] = []
    if category:
        if category not in CATEGORY_LABELS:
            raise ValueError("未知的记录类型筛选。")
        clauses.append("category = ?")
        params.append(category)
    if outcome:
        if outcome == "attention":
            placeholders = ", ".join("?" for _ in ATTENTION_STATUSES)
            clauses.append(f"status IN ({placeholders})")
            params.extend(ATTENTION_STATUSES)
        elif outcome in STATUS_LABELS and outcome != "attention":
            clauses.append("status = ?")
            params.append(outcome)
        else:
            raise ValueError("未知的操作结果筛选。")
    for token in (q or "").strip().split():
        clauses.append("search_text LIKE ? ESCAPE '\\'")
        params.append(f"%{_escaped_like(token)}%")
    return " AND ".join(clauses), params


def _date_clause(
    clauses: list[str], params: list, *, date_value: str = "",
    start_date: str = "", end_date: str = "",
) -> None:
    def checked(value: str) -> str:
        return date.fromisoformat(value).isoformat()

    if date_value:
        day = checked(date_value)
        clauses.append("substr(occurred_at, 1, 10) = ?")
        params.append(day)
    else:
        if start_date:
            clauses.append("substr(occurred_at, 1, 10) >= ?")
            params.append(checked(start_date))
        if end_date:
            clauses.append("substr(occurred_at, 1, 10) <= ?")
            params.append(checked(end_date))


def _decode_event(row) -> dict:
    event = dict(row)
    try:
        detail = json.loads(event.pop("detail_json", "{}") or "{}")
    except (TypeError, ValueError):
        detail = {}
    event["detail"] = detail if isinstance(detail, dict) else {}
    event["details"] = [(str(k), format_detail_value(v)) for k, v in event["detail"].items()]
    event["category_label"] = CATEGORY_LABELS.get(event["category"], event["category"])
    event["action_label"] = ACTION_LABELS.get(event["action"], event["action"])
    event["status_label"] = STATUS_LABELS.get(event["status"], event["status"])
    event["source_label"] = SOURCE_LABELS.get(event["source"], event["source"])
    station = event["occurred_at"] or ""
    event["date_key"] = station[:10]
    event["time_text"] = station[11:19]
    return event


def list_events(
    conn, *, category: str = "", outcome: str = "", q: str = "",
    date_value: str = "", start_date: str = "", end_date: str = "",
    page: int = 1, per_page: int = 60,
) -> dict:
    where, params = _base_query(category, outcome, q)
    clauses = [where]
    query_params = list(params)
    _date_clause(
        clauses, query_params, date_value=date_value,
        start_date=start_date, end_date=end_date,
    )
    where_sql = " AND ".join(clauses)
    total = conn.execute(f"SELECT COUNT(*) AS n FROM audit_events WHERE {where_sql}", query_params).fetchone()["n"]
    pages = max(1, (total + per_page - 1) // per_page)
    page = max(1, min(int(page or 1), pages))
    rows = conn.execute(
        "SELECT id, occurred_at, actor_id, actor_name, category, action, status, title, summary, "
        "detail_json, entity_type, entity_id, related_task_id, source, duration_ms "
        f"FROM audit_events WHERE {where_sql} ORDER BY occurred_at DESC, id DESC LIMIT ? OFFSET ?",
        query_params + [per_page, (page - 1) * per_page],
    ).fetchall()
    return {
        "events": [_decode_event(row) for row in rows],
        "total": total, "page": page, "pages": pages,
        "has_prev": page > 1, "has_next": page < pages,
    }


def group_events_by_day(events: list[dict]) -> list[dict]:
    grouped: "OrderedDict[str, list[dict]]" = OrderedDict()
    for event in events:
        grouped.setdefault(event.get("date_key") or "unknown", []).append(event)
    weekdays = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
    groups = []
    for key, items in grouped.items():
        try:
            parsed = date.fromisoformat(key)
            label = f"{parsed.year}年{parsed.month}月{parsed.day}日"
            weekday = weekdays[parsed.weekday()]
        except ValueError:
            label, weekday = "日期未知", ""
        groups.append({"date": key, "label": label, "weekday": weekday, "events": items})
    return groups


def month_calendar(
    conn, *, month: str = "", category: str = "", outcome: str = "", q: str = "",
    selected_date: str = "",
) -> dict:
    today = date.today()
    chosen = None
    for candidate in (selected_date,):
        if candidate:
            try:
                chosen = date.fromisoformat(candidate)
            except ValueError:
                chosen = None
    if month:
        try:
            chosen_month = datetime.strptime(month, "%Y-%m").date().replace(day=1)
        except ValueError:
            chosen_month = None
    elif chosen is not None:
        chosen_month = chosen.replace(day=1)
    else:
        chosen_month = today.replace(day=1)
    if chosen_month is None:
        chosen_month = today.replace(day=1)
    where, params = _base_query(category, outcome, q)
    rows = conn.execute(
        "SELECT substr(occurred_at, 1, 10) AS day, COUNT(*) AS n FROM audit_events "
        f"WHERE {where} AND substr(occurred_at, 1, 7) = ? GROUP BY day",
        params + [chosen_month.strftime("%Y-%m")],
    ).fetchall()
    counts = {row["day"]: int(row["n"]) for row in rows}
    weeks = []
    for week in _calendar.Calendar(firstweekday=0).monthdatescalendar(chosen_month.year, chosen_month.month):
        cells = []
        for day in week:
            iso = day.isoformat()
            cells.append({
                "day": day.day, "iso": iso, "in_month": day.month == chosen_month.month,
                "count": counts.get(iso, 0), "selected": bool(selected_date and iso == selected_date),
                "is_today": iso == today.isoformat(),
            })
        weeks.append(cells)
    # Compute adjacent months without relying on dateutil.
    if chosen_month.month == 1:
        prev_value = f"{chosen_month.year - 1:04d}-12"
    else:
        prev_value = f"{chosen_month.year:04d}-{chosen_month.month - 1:02d}"
    if chosen_month.month == 12:
        next_value = f"{chosen_month.year + 1:04d}-01"
    else:
        next_value = f"{chosen_month.year:04d}-{chosen_month.month + 1:02d}"
    return {
        "month": chosen_month.strftime("%Y-%m"), "label": f"{chosen_month.year}年{chosen_month.month}月",
        "prev_month": prev_value, "next_month": next_value, "weeks": weeks,
        "weekdays": ["一", "二", "三", "四", "五", "六", "日"],
    }


def _csv_safe(value: Any) -> str:
    text = format_detail_value(value) if not isinstance(value, str) else value
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def export_csv(
    conn, *, category: str = "", outcome: str = "", q: str = "",
    date_value: str = "", start_date: str = "", end_date: str = "",
) -> bytes:
    where, params = _base_query(category, outcome, q)
    clauses = [where]
    query_params = list(params)
    _date_clause(
        clauses, query_params, date_value=date_value,
        start_date=start_date, end_date=end_date,
    )
    rows = conn.execute(
        "SELECT * FROM audit_events WHERE " + " AND ".join(clauses) +
        " ORDER BY occurred_at DESC, id DESC",
        query_params,
    ).fetchall()
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow([
        "编号", "日期", "时间", "类型", "操作", "结果", "触发方式", "操作账号",
        "标题", "摘要", "关联对象", "关联编号", "耗时(毫秒)", "详情",
    ])
    for row in rows:
        event = _decode_event(row)
        related = " ".join(p for p in (event["entity_type"], event["entity_id"]) if p)
        detail_text = "；".join(f"{k}：{v}" for k, v in event["details"])
        writer.writerow([_csv_safe(v) for v in (
            event["id"], event["date_key"], event["time_text"], event["category_label"],
            event["action_label"], event["status_label"], event["source_label"],
            event["actor_name"], event["title"], event["summary"], related,
            event["related_task_id"], event["duration_ms"] if event["duration_ms"] is not None else "",
            detail_text,
        )])
    return ("\ufeff" + output.getvalue()).encode("utf-8")
