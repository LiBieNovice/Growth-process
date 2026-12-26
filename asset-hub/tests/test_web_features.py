from __future__ import annotations

import io
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlparse

from conftest import ADMIN_PASS, ADMIN_USER, csrf, login, make_qr, make_workbook, upload_bytes


def create_asset(client, code, sn, name="测试主机"):
    response = client.post("/assets/new", data={
        "csrf_token": csrf(client), "asset_code": code, "sn": sn,
        "category": "电子设备", "name": name, "status": "在用",
        "acquisition_method": "购入", "quantity": "1",
    })
    assert response.status_code == 302


def task_id_from(response):
    assert response.status_code == 302
    location = response.headers["Location"]
    assert "/directories/" in location
    return location.rstrip("/").split("/")[-1]


def test_new_pages_render_and_account_events_are_logged(admin, db):
    for path, expected in [
        ("/directories", "扫描本地目录，批量整理图片名"),
        ("/plans", "自动方案"),
        ("/logs", "操作日志与改名记录"),
    ]:
        response = admin.get(path)
        assert response.status_code == 200
        assert expected in response.get_data(as_text=True)

    account_actions = [r["action"] for r in db.execute(
        "SELECT action FROM audit_events WHERE category='account' ORDER BY id"
    ).fetchall()]
    assert "setup" in account_actions

    logout = admin.post("/logout", data={"csrf_token": csrf(admin)})
    assert logout.status_code == 302 and logout.headers["Location"].endswith("/login")
    assert login(admin, password="WrongPass1!").status_code == 401
    assert login(admin).status_code == 302
    page = admin.get("/logs?category=account").get_data(as_text=True)
    assert "登录失败" in page and "登录成功" in page and "退出登录" in page
    failed = db.execute(
        "SELECT actor_name, summary FROM audit_events WHERE action='login_failed' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert failed["actor_name"] == "未登录" and "用户名或密码不正确" in failed["summary"]


def test_directory_copy_flow_from_ledger_and_audit(admin, db, tmp_path):
    create_asset(admin, "DIR-001", "DIRSN-001")
    create_asset(admin, "DIR-002", "DIRSN-002", name="笔记本电脑")
    source = tmp_path / "src"
    output = tmp_path / "out"
    (source / "sub").mkdir(parents=True)
    output.mkdir()
    make_qr(source / "IMG_001.png", "DIR-001")
    make_qr(source / "sub" / "IMG_002.JPG", "DIR-002")
    original_first = (source / "IMG_001.png").read_bytes()

    response = admin.post("/directories/create", data={
        "csrf_token": csrf(admin), "source_dir": str(source), "output_dir": str(output),
        "mode": "copy", "recursive": "1", "preserve_structure": "1",
        "match_col": "资产编码", "name_col": "设备序列号", "name_template": "{设备序列号}",
    })
    task_id = task_id_from(response)
    assert not list(output.rglob("*"))

    detail = admin.get(f"/directories/{task_id}").get_data(as_text=True)
    assert "开始复制并改名" in detail and "IMG_001.png" in detail and "DIRSN-001.png" in detail
    task = db.execute("SELECT status, trigger_source FROM directory_tasks WHERE id=?", (task_id,)).fetchone()
    assert task["status"] == "preview" and task["trigger_source"] == "manual"

    applied = admin.post(f"/directories/{task_id}/apply", data={"csrf_token": csrf(admin)})
    assert applied.status_code == 302
    assert (output / "DIRSN-001.png").read_bytes() == original_first
    assert (output / "sub" / "DIRSN-002.JPG").is_file()
    assert (source / "IMG_001.png").read_bytes() == original_first
    assert not (source / "DIRSN-001.png").exists()
    assert db.execute("SELECT status FROM directory_tasks WHERE id=?", (task_id,)).fetchone()["status"] == "applied"

    report = admin.get(f"/directories/{task_id}/report.csv")
    assert report.status_code == 200
    assert report.data.startswith(b"\xef\xbb\xbf")
    text = report.data.decode("utf-8-sig")
    assert "DIRSN-001.png" in text and "已复制并改名" in text

    actions = [r["action"] for r in db.execute(
        "SELECT action FROM audit_events WHERE category='rename' AND related_task_id=? ORDER BY id", (task_id,)
    ).fetchall()]
    assert "scan_directory" in actions and "apply_directory" in actions
    export = admin.get(f"/logs/export.csv?category=rename&q={task_id}")
    assert export.status_code == 200 and export.data.startswith(b"\xef\xbb\xbf")
    assert task_id in export.data.decode("utf-8-sig")


def test_directory_temp_workbook_inspect_select_columns_and_create(admin, db, tmp_path):
    source = tmp_path / "wb_src"
    output = tmp_path / "wb_out"
    source.mkdir()
    make_qr(source / "TEMP_IMG.png", "TMP-001")
    workbook = make_workbook(
        tmp_path, ["设备编号", "设备序列号", "备注"],
        [["TMP-001", "WBSN-001", "临时表"], ["TMP-002", None, "缺少命名值"]],
        name="临时映射.xlsx", preamble=True,
    )
    response = admin.post("/directories/inspect", data={
        "csrf_token": csrf(admin), "workbook": upload_bytes(workbook),
        "source_dir": str(source), "output_dir": str(output), "mode": "copy",
        "recursive": "1", "preserve_structure": "1",
    }, content_type="multipart/form-data")
    assert response.status_code == 302
    location = response.headers["Location"]
    assert "/directories?stage=" in location
    token = parse_qs(urlparse(location).query)["stage"][0]
    staged = admin.get(location).get_data(as_text=True)
    assert "为临时匹配表选择列" in staged
    assert "设备编号（2 条非空）" in staged and "设备序列号（1 条非空）" in staged
    assert db.execute("SELECT filename FROM directory_staging WHERE token=?", (token,)).fetchone()["filename"] == "临时映射.xlsx"

    created = admin.post("/directories/create", data={
        "csrf_token": csrf(admin), "staging_token": token,
        "match_col": "设备编号", "name_col": "设备序列号",
        "name_template": "{资产编码}_{设备序列号}",
    })
    task_id = task_id_from(created)
    task = db.execute("SELECT * FROM directory_tasks WHERE id=?", (task_id,)).fetchone()
    assert task["mapping_source"] == "workbook" and task["match_col"] == "设备编号"
    assert task["name_col"] == "设备序列号" and task["name_template"] == "{资产编码}_{设备序列号}"
    assert db.execute("SELECT COUNT(*) AS n FROM directory_staging WHERE token=?", (token,)).fetchone()["n"] == 0
    detail = admin.get(f"/directories/{task_id}").get_data(as_text=True)
    assert "TMP-001_WBSN-001.png" in detail and "临时映射.xlsx" in detail
    applied = admin.post(f"/directories/{task_id}/apply", data={"csrf_token": csrf(admin)})
    assert applied.status_code == 302
    assert (output / "TMP-001_WBSN-001.png").is_file()
    assert db.execute("SELECT COUNT(*) AS n FROM assets").fetchone()["n"] == 0


def test_directory_inplace_undo_through_http(admin, db, tmp_path):
    create_asset(admin, "UNDO-001", "UNDOSN-001")
    source = tmp_path / "undo_src"
    source.mkdir()
    original = make_qr(source / "BEFORE.png", "UNDO-001")
    original_bytes = original.read_bytes()
    created = admin.post("/directories/create", data={
        "csrf_token": csrf(admin), "source_dir": str(source), "output_dir": "",
        "mode": "inplace", "recursive": "1",
        "match_col": "资产编码", "name_col": "设备序列号", "name_template": "{设备序列号}",
    })
    task_id = task_id_from(created)
    assert admin.post(f"/directories/{task_id}/apply", data={"csrf_token": csrf(admin)}).status_code == 302
    assert not (source / "BEFORE.png").exists() and (source / "UNDOSN-001.png").is_file()
    detail = admin.get(f"/directories/{task_id}").get_data(as_text=True)
    assert "撤销此次原地改名" in detail
    undone = admin.post(f"/directories/{task_id}/undo", data={"csrf_token": csrf(admin)})
    assert undone.status_code == 302
    assert (source / "BEFORE.png").read_bytes() == original_bytes
    assert not (source / "UNDOSN-001.png").exists()
    assert db.execute("SELECT status FROM directory_tasks WHERE id=?", (task_id,)).fetchone()["status"] == "undone"
    actions = [r["action"] for r in db.execute(
        "SELECT action FROM audit_events WHERE related_task_id=? ORDER BY id", (task_id,)
    ).fetchall()]
    assert "undo_directory" in actions


def test_plan_routes_save_toggle_run_and_delete_keep_audit(admin, db, tmp_path):
    create_asset(admin, "PLAN-001", "PLANSN-001")
    source = tmp_path / "plan_src"
    output = tmp_path / "plan_out"
    source.mkdir()
    output.mkdir()
    saved = admin.post("/plans/save", data={
        "csrf_token": csrf(admin), "name": "夜间自动归档", "source_dir": str(source),
        "output_dir": str(output), "mode": "copy", "recursive": "1",
        "preserve_structure": "1", "match_col": "资产编码", "name_col": "设备序列号",
        "name_template": "{设备序列号}",
    })
    assert saved.status_code == 302 and "/plans" in saved.headers["Location"]
    plan = db.execute("SELECT * FROM rename_plans WHERE name='夜间自动归档'").fetchone()
    assert plan["enabled"] == 0 and not plan["last_task_id"]
    page = admin.get("/plans").get_data(as_text=True)
    assert "夜间自动归档" in page and "立即执行一次" in page

    make_qr(source / "NEW_PHOTO.png", "PLAN-001")
    run = admin.post(f"/plans/{plan['id']}/run", data={"csrf_token": csrf(admin)})
    assert run.status_code == 302 and "/directories/" in run.headers["Location"]
    task_id = run.headers["Location"].rstrip("/").split("/")[-1]
    task = db.execute("SELECT * FROM directory_tasks WHERE id=?", (task_id,)).fetchone()
    assert task["trigger_source"] == "auto" and task["plan_id"] == plan["id"] and task["status"] == "applied"
    assert (output / "PLANSN-001.png").is_file()
    updated = db.execute("SELECT * FROM rename_plans WHERE id=?", (plan["id"],)).fetchone()
    assert updated["last_task_id"] == task_id and updated["last_run_at"]

    toggled = admin.post(f"/plans/{plan['id']}/toggle", data={"csrf_token": csrf(admin), "enabled": "1"})
    assert toggled.status_code == 302
    assert db.execute("SELECT enabled FROM rename_plans WHERE id=?", (plan["id"],)).fetchone()["enabled"] == 1
    deleted = admin.post(f"/plans/{plan['id']}/delete", data={"csrf_token": csrf(admin)})
    assert deleted.status_code == 302
    assert db.execute("SELECT COUNT(*) AS n FROM rename_plans WHERE id=?", (plan["id"],)).fetchone()["n"] == 0
    # Deleting the plan/task configuration never erases the execution history.
    assert db.execute("SELECT COUNT(*) AS n FROM directory_tasks WHERE id=?", (task_id,)).fetchone()["n"] == 1
    titles = [r["title"] for r in db.execute("SELECT title FROM audit_events WHERE category='plan' ORDER BY id").fetchall()]
    assert any("夜间自动归档" in t for t in titles)
    assert db.execute(
        "SELECT COUNT(*) AS n FROM audit_events WHERE action='run_plan' AND related_task_id=?", (task_id,)
    ).fetchone()["n"] >= 1


def test_logs_group_by_local_date_presets_calendar_and_export(admin, db):
    today = datetime.now().date()
    previous_day = today.replace(day=1) - timedelta(days=1)
    previous_month = previous_day.strftime("%Y-%m")
    old_text = f"{previous_day.isoformat()} 09:30:00"
    now_text = f"{today.isoformat()} 08:15:00"
    from assetcore.audit import record_event
    with db:
        record_event(
            db, category="import", action="import_ledger", status="success",
            title="上月导入历史", summary="归档检索词 OLD-ALPHA.xlsx 与旧台账",
            detail={"文件": "OLD-ALPHA.xlsx", "工作表": "sheet1"},
            occurred_at=old_text, actor_name="admin", entity_type="ledger",
        )
        record_event(
            db, category="rename", action="apply_directory", status="success",
            title="今日改名摘要", summary="今日图片改名测试",
            detail={"源目录": "C:/photos"}, occurred_at=now_text, actor_name="admin",
        )

    all_page = admin.get("/logs").get_data(as_text=True)
    assert "上月导入历史" in all_page and "今日改名摘要" in all_page
    assert all_page.index("今日改名摘要") < all_page.index("上月导入历史")
    assert f'data-log-date="{today.isoformat()}"' in all_page
    assert f'data-log-date="{previous_day.isoformat()}"' in all_page

    today_page = admin.get("/logs?period=today").get_data(as_text=True)
    assert "今日改名摘要" in today_page and "上月导入历史" not in today_page
    last_month_page = admin.get("/logs?period=lastmonth").get_data(as_text=True)
    assert "上月导入历史" in last_month_page and "今日改名摘要" not in last_month_page

    calendar_page = admin.get("/logs", query_string={"month": previous_month, "q": "OLD-ALPHA"}).get_data(as_text=True)
    assert "上月导入历史" in calendar_page and "今日改名摘要" not in calendar_page
    assert f"cal-count\">{1}<" in calendar_page.replace("\n", "")
    assert previous_day.isoformat() in calendar_page and 'class="cal-day has-events' in calendar_page

    selected = admin.get("/logs", query_string={"date": previous_day.isoformat()}).get_data(as_text=True)
    assert "上月导入历史" in selected and "今日改名摘要" not in selected
    assert "is-selected" in selected

    custom = admin.get("/logs", query_string={
        "start_date": previous_day.isoformat(), "end_date": previous_day.isoformat(),
        "q": "OLD-ALPHA", "category": "import",
    })
    assert custom.status_code == 200 and "上月导入历史" in custom.get_data(as_text=True)
    exported = admin.get("/logs/export.csv", query_string={
        "start_date": previous_day.isoformat(), "end_date": previous_day.isoformat(),
        "q": "OLD-ALPHA", "category": "import",
    })
    assert exported.status_code == 200 and exported.data.startswith(b"\xef\xbb\xbf")
    csv_text = exported.data.decode("utf-8-sig")
    assert "上月导入历史" in csv_text and "今日改名摘要" not in csv_text and "OLD-ALPHA.xlsx" in csv_text
    invalid = admin.get("/logs?start_date=not-a-date")
    assert invalid.status_code == 200 and "日期" in invalid.get_data(as_text=True)


def test_directory_browse_api_lists_only_directories_and_requires_login(app, admin, tmp_path):
    (tmp_path / "child_a").mkdir()
    (tmp_path / "child_b").mkdir()
    (tmp_path / "plain.txt").write_text("not a directory", encoding="utf-8")
    response = admin.get("/api/directories/browse", query_string={"path": str(tmp_path)})
    assert response.status_code == 200
    data = response.get_json()
    assert data["ok"] is True
    names = [item["name"] for item in data["directories"]]
    assert {"child_a", "child_b"}.issubset(names) and "plain.txt" not in names
    assert data["path"] == str(tmp_path.resolve())
    roots = admin.get("/api/directories/browse").get_json()
    assert roots["ok"] is True and roots["directories"]
    missing = admin.get("/api/directories/browse", query_string={"path": str(tmp_path / "missing")})
    assert missing.status_code == 400 and missing.get_json()["ok"] is False
    anonymous = app.test_client().get("/api/directories/browse", query_string={"path": str(tmp_path)})
    assert anonymous.status_code == 302 and "/login" in anonymous.headers["Location"]
