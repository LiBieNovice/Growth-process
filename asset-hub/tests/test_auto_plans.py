from __future__ import annotations

from assetcore.assets import save_asset
from assetcore.auto_plans import (
    delete_plan, get_plan, interval_from_env, run_enabled_plans, run_plan_now, save_plan,
    set_plan_enabled,
)
from assetcore.directory_rename import get_task
from assetcore import auto_plans, directory_rename

from conftest import make_qr


def _assets(conn):
    save_asset(conn, {"asset_code": "A001", "sn": "SN001", "name": "第一台"})
    save_asset(conn, {"asset_code": "A002", "sn": "SN002", "name": "第二台"})


def _plan(conn, source, destination, *, mode="copy", match="资产编码", name="设备序列号", template="{设备序列号}", enabled=True):
    return save_plan(
        conn, name="测试方案", source_dir=str(source), output_dir=str(destination) if destination else str(source),
        mode=mode, recursive=True, preserve_structure=True, match_col=match, name_col=name,
        template=template, enabled=enabled, actor_name="测试员",
    )


def test_enabled_plan_copies_new_images_then_noops_next_tick(app, db, tmp_path):
    _assets(db)
    source, destination = tmp_path / "src", tmp_path / "out"
    destination.mkdir()
    first = make_qr(source / "one.png", "A001")
    make_qr(source / "two.png", "A002")
    plan_id = _plan(db, source, destination)
    results = run_enabled_plans(db, app.config["DATA_DIR"])
    assert len(results) == 1 and results[0]["ok"] and results[0]["status"] == "applied"
    plan = get_plan(db, plan_id)
    assert plan["enabled"] == 1 and plan["last_status"] == "applied"
    assert plan["last_task_id"] == results[0]["task_id"]
    assert (destination / "SN001.png").read_bytes() == first.read_bytes()
    assert (destination / "SN002.png").exists()
    assert first.exists()
    # Source images stay in place in copy mode; the next tick recognizes identical copies.
    second = run_enabled_plans(db, app.config["DATA_DIR"])
    assert second[0]["ok"] and second[0]["status"] == "applied"
    task = get_task(db, second[0]["task_id"])
    assert task["trigger_source"] == "auto"
    assert second[0]["task_id"] != results[0]["task_id"]
    # A new image arriving later is picked up automatically.
    save_asset(db, {"asset_code": "A003", "sn": "SN003", "name": "第三台"})
    make_qr(source / "three.png", "A003")
    third = run_enabled_plans(db, app.config["DATA_DIR"])
    assert third[0]["ok"] and (destination / "SN003.png").exists()


def test_disabled_plan_is_skipped_but_can_run_immediately(app, db, tmp_path):
    _assets(db)
    source, destination = tmp_path / "src", tmp_path / "out"
    destination.mkdir()
    make_qr(source / "one.png", "A001")
    plan_id = _plan(db, source, destination, enabled=False)
    assert run_enabled_plans(db, app.config["DATA_DIR"]) == []
    assert not (destination / "SN001.png").exists()
    result = run_plan_now(db, app.config["DATA_DIR"], plan_id, actor_name="管理员")
    assert result["ok"] and (destination / "SN001.png").exists()
    set_plan_enabled(db, plan_id, True, actor_name="管理员")
    assert get_plan(db, plan_id)["enabled"] == 1
    set_plan_enabled(db, plan_id, False, actor_name="管理员")
    assert get_plan(db, plan_id)["enabled"] == 0
    assert run_enabled_plans(db, app.config["DATA_DIR"]) == []


def test_auto_plan_blocks_invalid_names_as_a_whole_batch(app, db, tmp_path):
    _assets(db)
    save_asset(db, {"asset_code": "A003", "sn": "SN003", "name": "bad/name"})
    source, destination = tmp_path / "src", tmp_path / "out"
    destination.mkdir()
    make_qr(source / "one.png", "A001")
    bad = make_qr(source / "bad.png", "A003")
    plan_id = _plan(db, source, destination, name="资产名称")
    result = run_plan_now(db, app.config["DATA_DIR"], plan_id)
    assert not result["ok"] and result["status"] == "blocked"
    assert get_task(db, result["task_id"])["status"] == "blocked"
    plan = get_plan(db, plan_id)
    assert plan["last_status"] == "blocked" and plan["last_task_id"] == result["task_id"]
    assert not list(destination.iterdir()) and bad.exists()


def test_auto_plan_blocks_on_conflict_and_keeps_target(app, db, tmp_path):
    _assets(db)
    source, destination = tmp_path / "src", tmp_path / "out"
    destination.mkdir()
    make_qr(source / "one.png", "A001")
    occupied = destination / "SN001.png"
    occupied.write_bytes(b"other content")
    plan_id = _plan(db, source, destination)
    result = run_plan_now(db, app.config["DATA_DIR"], plan_id)
    assert not result["ok"] and result["status"] == "blocked"
    assert occupied.read_bytes() == b"other content"


def test_auto_plan_rolls_back_copied_files_when_later_file_fails(app, db, tmp_path, monkeypatch):
    _assets(db)
    source, destination = tmp_path / "src", tmp_path / "out"
    destination.mkdir()
    make_qr(source / "one.png", "A001")
    make_qr(source / "two.png", "A002")
    plan_id = _plan(db, source, destination)
    real_copy = directory_rename._copy_exclusive
    calls = {"count": 0}

    def flaky_copy(src, dst, created):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("simulated disk failure")
        return real_copy(src, dst, created)

    monkeypatch.setattr(directory_rename, "_copy_exclusive", flaky_copy)
    result = run_plan_now(db, app.config["DATA_DIR"], plan_id)
    assert not result["ok"] and result["status"] == "failed"
    assert not list(destination.iterdir())
    task = get_task(db, result["task_id"])
    assert task["status"] == "failed" and "回滚" in task["error"]
    # The source images were never moved and remain available for a retry.
    assert sorted(p.name for p in source.iterdir()) == ["one.png", "two.png"]


def test_plan_validation_duplicate_name_and_delete(app, db, tmp_path):
    _assets(db)
    source, destination = tmp_path / "src", tmp_path / "out"
    source.mkdir()
    destination.mkdir()
    plan_id = _plan(db, source, destination, enabled=False)
    try:
        _plan(db, source, destination, enabled=False)
        assert False, "duplicate names must be rejected"
    except ValueError as exc:
        assert "同名" in str(exc)
    delete_plan(db, plan_id, actor_name="管理员")
    assert get_plan(db, plan_id) is None
    # History remains after deleting the mutable plan row.
    titles = [r["title"] for r in db.execute("SELECT title FROM audit_events WHERE category='plan' ORDER BY id")]
    assert any("新建自动改名方案" in title for title in titles)
    assert any("删除自动改名方案" in title for title in titles)
    # Deleted plans cannot be run.
    try:
        run_plan_now(db, app.config["DATA_DIR"], plan_id)
        assert False
    except ValueError:
        pass


def test_scheduler_interval_config_is_clamped_and_presented_cleanly(monkeypatch):
    monkeypatch.delenv("ASSET_AUTO_PLAN_INTERVAL", raising=False)
    assert interval_from_env() == 300
    for raw, expected in [("2", 2), ("0", 1), ("-3", 1), ("1.5", 1.5), ("bad", 300)]:
        monkeypatch.setenv("ASSET_AUTO_PLAN_INTERVAL", raw)
        assert interval_from_env() == expected
