"""Saved automatic directory-rename plans and their serial runner."""
from __future__ import annotations

import os
import threading
from pathlib import Path

from .audit import record_event
from .db import connect, now_text
from .directory_rename import (
    MODE_LABELS, TASK_STATUS, apply_directory_task, build_ledger_mapping,
    create_directory_task_from_ledger, ledger_columns, normalize_name_template,
    validate_directory_settings,
)

MAX_PLAN_NAME = 80
_run_lock = threading.Lock()


def get_plan(conn, plan_id: int):
    return conn.execute("SELECT * FROM rename_plans WHERE id = ?", (plan_id,)).fetchone()


def list_plans(conn) -> list[dict]:
    rows = conn.execute("SELECT * FROM rename_plans ORDER BY id ASC").fetchall()
    return [dict(row) for row in rows]


def _validated_plan(
    conn, *, name: str, source_dir: str, output_dir: str, mode: str, recursive: bool,
    preserve_structure: bool, match_col: str, name_col: str, template: str,
) -> dict:
    clean_name = (name or "").strip()
    if not clean_name:
        raise ValueError("请填写方案名称。")
    if len(clean_name) > MAX_PLAN_NAME:
        raise ValueError(f"方案名称不能超过 {MAX_PLAN_NAME} 个字符。")
    match_col, name_col = (match_col or "").strip(), (name_col or "").strip()
    if not match_col or not name_col:
        raise ValueError("请选择二维码匹配列与命名取值列。")
    if match_col == name_col:
        raise ValueError("二维码匹配列与命名取值列必须是两列，不能选择同一列。")
    info = ledger_columns(conn)
    available = {item["name"] for item in info["columns"]}
    if match_col not in available:
        raise ValueError(f"当前台账没有匹配列「{match_col}」。")
    if name_col not in available:
        raise ValueError(f"当前台账没有命名取值列「{name_col}」。")
    settings = validate_directory_settings(
        source_dir, output_dir, mode, bool(recursive), bool(preserve_structure),
    )
    normalized_template = normalize_name_template(template)
    return {
        "name": clean_name, **settings,
        "match_col": match_col, "name_col": name_col, "name_template": normalized_template,
    }


def save_plan(
    conn, *, plan_id: int | None = None, name: str, source_dir: str, output_dir: str,
    mode: str, recursive: bool, preserve_structure: bool, match_col: str, name_col: str,
    template: str = "{设备序列号}", enabled: bool = False,
    actor_id: int | None = None, actor_name: str | None = None,
) -> int:
    """Create or update a saved plan. Editing an existing plan may change its switch."""
    with _run_lock:
        values = _validated_plan(
            conn, name=name, source_dir=source_dir, output_dir=output_dir, mode=mode,
            recursive=recursive, preserve_structure=preserve_structure,
            match_col=match_col, name_col=name_col, template=template,
        )
        duplicate = conn.execute(
            "SELECT id FROM rename_plans WHERE lower(trim(name)) = lower(?) "
            "AND id != COALESCE(?, -1)",
            (values["name"], plan_id),
        ).fetchone()
        if duplicate:
            raise ValueError(f"已有同名方案「{values['name']}」，请换一个名称。")
        stamp = now_text()
        if plan_id is None:
            with conn:
                cursor = conn.execute(
                    "INSERT INTO rename_plans(name, enabled, source_dir, output_dir, mode, recursive, "
                    "preserve_structure, match_col, name_col, name_template, created_by, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        values["name"], int(bool(enabled)), values["source_dir"], values["output_dir"],
                        values["mode"], int(values["recursive"]), int(values["preserve_structure"]),
                        values["match_col"], values["name_col"], values["name_template"],
                        actor_id, stamp, stamp,
                    ),
                )
                new_id = int(cursor.lastrowid)
                record_event(
                    conn, category="plan", action="create_plan", status="success",
                    title=f"新建自动改名方案：{values['name']}",
                    summary=("方案已创建并启用，等待定时检查。" if enabled else "方案已创建，当前停用。"),
                    detail=_plan_detail(values, enabled),
                    actor_id=actor_id, actor_name=actor_name, entity_type="rename_plan",
                    entity_id=str(new_id), source="manual",
                )
            return new_id
        existing = get_plan(conn, plan_id)
        if existing is None:
            raise ValueError("自动方案不存在或已删除。")
        with conn:
            conn.execute(
                "UPDATE rename_plans SET name=?, enabled=?, source_dir=?, output_dir=?, mode=?, recursive=?, "
                "preserve_structure=?, match_col=?, name_col=?, name_template=?, updated_at=? WHERE id=?",
                (
                    values["name"], int(bool(enabled)), values["source_dir"], values["output_dir"],
                    values["mode"], int(values["recursive"]), int(values["preserve_structure"]),
                    values["match_col"], values["name_col"], values["name_template"], stamp, plan_id,
                ),
            )
            action = "toggle_plan" if bool(existing["enabled"]) != bool(enabled) else "update_plan"
            record_event(
                conn, category="plan", action=action, status="success",
                title=f"{'启用' if enabled else '更新'}自动改名方案：{values['name']}",
                summary=("方案已启用，等待定时检查。" if enabled else "方案配置已保存，当前停用。"),
                detail=_plan_detail(values, enabled),
                actor_id=actor_id, actor_name=actor_name, entity_type="rename_plan",
                entity_id=str(plan_id), source="manual",
            )
        return int(plan_id)


def set_plan_enabled(
    conn, plan_id: int, enabled: bool, *, actor_id: int | None = None,
    actor_name: str | None = None,
) -> None:
    """Toggle a plan, revalidating every essential setting before enabling it."""
    with _run_lock:
        row = get_plan(conn, plan_id)
        if row is None:
            raise ValueError("自动方案不存在或已删除。")
        plan = dict(row)
        if enabled:
            try:
                values = _validated_plan(
                    conn, name=plan["name"], source_dir=plan["source_dir"],
                    output_dir=plan["output_dir"], mode=plan["mode"],
                    recursive=bool(plan["recursive"]), preserve_structure=bool(plan["preserve_structure"]),
                    match_col=plan["match_col"], name_col=plan["name_col"], template=plan["name_template"],
                )
                build_ledger_mapping(conn, values["match_col"], values["name_col"])
            except Exception as exc:
                with conn:
                    record_event(
                        conn, category="plan", action="toggle_plan", status="blocked",
                        title=f"启用自动方案被阻止：{plan['name']}",
                        summary=f"{exc} 方案保持停用，未扫描或修改任何文件。",
                        detail={"方案": plan["name"], "原因": str(exc)},
                        actor_id=actor_id, actor_name=actor_name, entity_type="rename_plan",
                        entity_id=str(plan_id), source="manual",
                    )
                raise ValueError(f"无法启用方案：{exc}") from exc
        stamp = now_text()
        with conn:
            conn.execute(
                "UPDATE rename_plans SET enabled=?, updated_at=? WHERE id=?",
                (int(bool(enabled)), stamp, plan_id),
            )
            record_event(
                conn, category="plan", action="toggle_plan", status="success",
                title=f"{'启用' if enabled else '停用'}自动改名方案：{plan['name']}",
                summary=("后台将按设定间隔检查并自动执行。" if enabled else "后台将跳过该方案，不影响已执行的历史任务与文件。"),
                detail=_plan_detail(plan, enabled),
                actor_id=actor_id, actor_name=actor_name, entity_type="rename_plan",
                entity_id=str(plan_id), source="manual",
            )


def delete_plan(
    conn, plan_id: int, *, actor_id: int | None = None, actor_name: str | None = None,
) -> None:
    with _run_lock:
        row = get_plan(conn, plan_id)
        if row is None:
            raise ValueError("自动方案不存在或已删除。")
        plan = dict(row)
        with conn:
            record_event(
                conn, category="plan", action="delete_plan", status="success",
                title=f"删除自动改名方案：{plan['name']}",
                summary="方案已删除；既有改名任务、文件和日志保留。",
                detail=_plan_detail(plan, False),
                actor_id=actor_id, actor_name=actor_name, entity_type="rename_plan",
                entity_id=str(plan_id), source="manual",
            )
            conn.execute("DELETE FROM rename_plans WHERE id=?", (plan_id,))


def _plan_detail(plan: dict, enabled: bool) -> dict:
    return {
        "方案名称": plan["name"], "状态": "启用" if enabled else "停用",
        "操作模式": MODE_LABELS.get(plan["mode"], plan["mode"]),
        "源目录": plan["source_dir"],
        "目标目录": "（与源目录相同）" if plan["mode"] == "inplace" else plan["output_dir"],
        "匹配来源": "当前资产台账", "匹配列": plan["match_col"], "命名取值列": plan["name_col"],
        "命名模板": plan["name_template"],
        "包含子文件夹": "是" if plan["recursive"] else "否",
        "保留原目录结构": "是" if plan["preserve_structure"] else "否",
    }


def _plan_title(prefix: str, plan: dict, mode: str) -> str:
    return f"{prefix}：{plan['name']}（{'复制模式' if mode == 'copy' else '原地改名'}）"


def _record_plan_failure(
    conn, plan: dict, *, reason: str, last_status: str, event_status: str, title_prefix: str,
    actor_id, actor_name, source: str, task_id: str = "",
) -> dict:
    stamp = now_text()
    with conn:
        conn.execute(
            "UPDATE rename_plans SET last_run_at=?, last_status=?, last_task_id=?, last_message=? WHERE id=?",
            (stamp, last_status, task_id, reason, plan["id"]),
        )
        record_event(
            conn, category="plan", action="run_plan", status=event_status,
            title=_plan_title(title_prefix, plan, plan["mode"]), summary=reason,
            detail={
                **_plan_detail(plan, True), "任务编号": task_id or "—",
                "执行结果": TASK_STATUS.get(last_status, last_status), "原因": reason,
                "提示": "失败发生在自动执行阶段；请查看对应任务与日志，不会覆盖已有文件。",
            },
            actor_id=actor_id, actor_name=actor_name, entity_type="rename_plan",
            entity_id=str(plan["id"]), related_task_id=task_id, source=source,
        )
    return {
        "plan_id": int(plan["id"]), "name": plan["name"], "ok": False,
        "status": last_status, "task_id": task_id, "message": reason,
    }


def _execute_plan(conn, data_dir: str | Path, plan: dict, *, actor_id, actor_name, source: str) -> dict:
    try:
        values = _validated_plan(
            conn, name=plan["name"], source_dir=plan["source_dir"], output_dir=plan["output_dir"],
            mode=plan["mode"], recursive=bool(plan["recursive"]),
            preserve_structure=bool(plan["preserve_structure"]), match_col=plan["match_col"],
            name_col=plan["name_col"], template=plan["name_template"],
        )
        build_ledger_mapping(conn, values["match_col"], values["name_col"])
    except Exception as exc:
        return _record_plan_failure(
            conn, plan, reason=str(exc), last_status="blocked", event_status="blocked",
            title_prefix="自动方案检查被阻止", actor_id=actor_id, actor_name=actor_name,
            source=source,
        )

    task_id = ""
    try:
        task_id = create_directory_task_from_ledger(
            conn, data_dir, values, values["match_col"], values["name_col"],
            values["name_template"], actor_id=actor_id, actor_name=actor_name,
            trigger_source="auto", plan_id=int(plan["id"]), plan_name=plan["name"],
            record_scan=True,
        )
    except Exception as exc:
        return _record_plan_failure(
            conn, plan, reason=f"扫描或生成预览失败：{exc}", last_status="failed",
            event_status="failed", title_prefix="自动方案扫描失败", actor_id=actor_id,
            actor_name=actor_name, source=source,
        )
    try:
        result = apply_directory_task(
            conn, data_dir, task_id, actor_id=actor_id, actor_name=actor_name,
        )
    except Exception as exc:
        # Keep a failed task visible even if an unexpected exception escaped the engine.
        task = conn.execute("SELECT status FROM directory_tasks WHERE id=?", (task_id,)).fetchone()
        if task and task["status"] == "preview":
            duration = None
            with conn:
                conn.execute(
                    "UPDATE directory_tasks SET status='failed', executed_at=?, error=? WHERE id=?",
                    (now_text(), f"自动执行异常：{exc}", task_id),
                )
        return _record_plan_failure(
            conn, plan, reason=f"自动执行异常：{exc}", last_status="failed",
            event_status="failed", title_prefix="自动方案执行异常", actor_id=actor_id,
            actor_name=actor_name, source=source, task_id=task_id,
        )

    status = result["status"]
    event = conn.execute(
        "SELECT summary FROM audit_events WHERE category='rename' AND action='auto_apply_directory' "
        "AND related_task_id=? ORDER BY id DESC LIMIT 1", (task_id,),
    ).fetchone()
    if result.get("ok"):
        message = event["summary"] if event else "自动执行完成。"
    else:
        message = result.get("error") or (event["summary"] if event else "自动执行未完成。")
    event_status = {"applied": "success", "blocked": "blocked", "failed": "failed", "partial": "partial"}.get(status, "failed")
    if status not in ("applied", "blocked", "failed", "partial"):
        status = "failed"
    title_prefix = {
        "applied": "自动执行目录改名完成", "blocked": "自动执行目录改名被阻止",
        "failed": "自动执行目录改名失败", "partial": "自动执行目录改名部分完成",
    }[status]
    stamp = now_text()
    result_detail = {
        **_plan_detail(plan, True), "任务编号": task_id, "执行结果": TASK_STATUS.get(status, status),
        "本次结果": message,
    }
    with conn:
        conn.execute(
            "UPDATE rename_plans SET last_run_at=?, last_status=?, last_task_id=?, last_message=? WHERE id=?",
            (stamp, status, task_id, message, plan["id"]),
        )
        record_event(
            conn, category="plan", action="run_plan", status=event_status,
            title=_plan_title(title_prefix, plan, plan["mode"]), summary=message,
            detail=result_detail, actor_id=actor_id, actor_name=actor_name,
            entity_type="rename_plan", entity_id=str(plan["id"]),
            related_task_id=task_id, source=source,
        )
    return {
        "plan_id": int(plan["id"]), "name": plan["name"], "ok": bool(result.get("ok")),
        "status": status, "task_id": task_id, "message": message,
    }


def run_enabled_plans(
    conn, data_dir: str | Path, *, actor_id: int | None = None, actor_name: str = "自动方案",
) -> list[dict]:
    """Run every enabled plan once, serialized with manual editing and runs."""
    with _run_lock:
        rows = conn.execute("SELECT * FROM rename_plans WHERE enabled=1 ORDER BY id ASC").fetchall()
        results: list[dict] = []
        for row in rows:
            # Re-read inside the lock so edits cannot leave a stale plan running.
            current = get_plan(conn, row["id"])
            if current is None or not current["enabled"]:
                continue
            results.append(_execute_plan(
                conn, data_dir, dict(current), actor_id=actor_id,
                actor_name=actor_name, source="auto",
            ))
        return results


def run_plan_now(
    conn, data_dir: str | Path, plan_id: int, *, actor_id: int | None = None,
    actor_name: str | None = None,
) -> dict:
    """Immediately run one saved plan; an explicit manual run also works while disabled."""
    with _run_lock:
        row = get_plan(conn, plan_id)
        if row is None:
            raise ValueError("自动方案不存在或已删除。")
        return _execute_plan(
            conn, data_dir, dict(row), actor_id=actor_id, actor_name=actor_name, source="manual",
        )


class PlanScheduler:
    """Small stdlib daemon that wakes at a fixed interval and runs enabled plans."""

    def __init__(self, data_dir: str | Path, db_path: str | Path, interval_seconds: float = 300,
                 *, actor_name: str = "自动方案守护进程") -> None:
        self.data_dir = str(data_dir)
        self.db_path = str(db_path)
        self.interval_seconds = max(1.0, float(interval_seconds))
        self.actor_name = actor_name
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_tick_at = ""
        self.last_error = ""

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="asset-hub-auto-plans", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)

    def _tick(self) -> None:
        conn = connect(self.db_path)
        try:
            run_enabled_plans(conn, self.data_dir, actor_name=self.actor_name)
            self.last_error = ""
        finally:
            conn.close()

    def _loop(self) -> None:
        while not self._stop.wait(self.interval_seconds):
            try:
                self._tick()
                self.last_tick_at = now_text()
            except Exception as exc:  # keep serving the web UI even if one tick fails
                self.last_error = str(exc)


def interval_from_env(default: float = 300.0) -> float:
    raw = os.environ.get("ASSET_AUTO_PLAN_INTERVAL", "").strip()
    try:
        value = max(1.0, float(raw)) if raw else float(default)
    except ValueError:
        value = float(default)
    # Whole-second configurations are displayed as "300" / "2", not "300.0".
    return int(value) if value.is_integer() else value
