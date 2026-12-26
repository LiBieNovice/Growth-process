from __future__ import annotations

import csv
import io

from assetcore.assets import save_asset
from assetcore.directory_rename import (
    apply_directory_task, create_directory_task_from_ledger, directory_counts,
    get_directory_items, get_task, refresh_directory_task, report_bytes, undo_directory_task,
)

from conftest import make_qr, make_plain


def _add_assets(conn):
    save_asset(conn, {"asset_code": "A001", "sn": "SN001", "name": "条码枪一"})
    save_asset(conn, {"asset_code": "A002", "sn": "SN002", "name": "条码枪二"})


def _settings(source, destination, mode="copy", recursive=True):
    return {
        "source_dir": str(source), "output_dir": str(destination) if destination else "",
        "mode": mode, "recursive": recursive, "preserve_structure": True,
    }


def test_copy_preview_and_apply_leave_source_untouched(app, db, tmp_path):
    _add_assets(db)
    source = tmp_path / "source"
    destination = tmp_path / "output" / "renamed"
    destination.parent.mkdir()
    first = make_qr(source / "nested" / "first.png", "A001")
    second = make_qr(source / "second.png", "A002")
    plain = make_plain(source / "plain.png")
    make_qr(source / "unknown.png", "NOT-IN-LEDGER")
    original = {p.relative_to(source): p.read_bytes() for p in (first, second, plain)}
    data_dir = app.config["DATA_DIR"]
    task_id = create_directory_task_from_ledger(
        db, data_dir, _settings(source, destination), "资产编码", "设备序列号",
    )
    counts = directory_counts(db, task_id)
    assert (counts["total"], counts["ready"], counts["no_qr"], counts["unmatched"]) == (4, 2, 1, 1)
    assert not destination.exists()
    result = apply_directory_task(db, data_dir, task_id)
    assert result["ok"] and result["status"] == "applied"
    assert (destination / "nested" / "SN001.png").read_bytes() == original[first.relative_to(source)]
    assert (destination / "SN002.png").read_bytes() == original[second.relative_to(source)]
    assert not (destination / "SN003.png").exists()
    for rel, content in original.items():
        assert (source / rel).read_bytes() == content
    assert get_task(db, task_id)["status"] == "applied"
    # Executed tasks cannot run again.
    try:
        apply_directory_task(db, data_dir, task_id)
        assert False, "applied task must not run twice"
    except ValueError:
        pass


def test_existing_different_target_blocks_whole_copy(app, db, tmp_path):
    _add_assets(db)
    source = tmp_path / "source"
    destination = tmp_path / "output"
    destination.mkdir()
    make_qr(source / "one.png", "A001")
    make_qr(source / "two.png", "A002")
    existing = destination / "SN001.png"
    existing.write_bytes(b"existing-diifferent-content")
    task_id = create_directory_task_from_ledger(
        db, app.config["DATA_DIR"], _settings(source, destination), "资产编码", "设备序列号",
    )
    assert directory_counts(db, task_id)["conflicts"] == 1
    result = apply_directory_task(db, app.config["DATA_DIR"], task_id)
    assert not result["ok"] and result["status"] == "preview"
    assert existing.read_bytes() == b"existing-diifferent-content"
    assert not (destination / "SN002.png").exists()
    assert get_directory_items(db, task_id)[0]["status"] == "conflict"


def test_same_content_at_target_is_already_named_not_a_conflict(app, db, tmp_path):
    _add_assets(db)
    source = tmp_path / "source"
    destination = tmp_path / "output"
    source.mkdir()
    destination.mkdir()
    image = make_qr(source / "one.png", "A001")
    (destination / "SN001.png").write_bytes(image.read_bytes())
    data_dir = app.config["DATA_DIR"]
    task_id = create_directory_task_from_ledger(
        db, data_dir, _settings(source, destination), "资产编码", "设备序列号",
    )
    counts = directory_counts(db, task_id)
    assert counts["already_named"] == 1 and counts["ready"] == 0 and counts["conflicts"] == 0
    result = apply_directory_task(db, data_dir, task_id)
    # Manual execution with nothing left to do is refused without changing files.
    assert not result["ok"] and result["counts"]["ready"] == 0
    assert source.joinpath("one.png").read_bytes() == image.read_bytes()


def test_duplicate_targets_conflict_and_no_files_are_touched(app, db, tmp_path):
    _add_assets(db)
    source = tmp_path / "source"
    destination = tmp_path / "output"
    destination.mkdir()
    make_qr(source / "one.png", "A001")
    make_qr(source / "two.png", "A001")
    data_dir = app.config["DATA_DIR"]
    task_id = create_directory_task_from_ledger(
        db, data_dir, _settings(source, destination), "资产编码", "设备序列号",
    )
    items = get_directory_items(db, task_id)
    assert [item["status"] for item in items] == ["conflict", "conflict"]
    assert not list(destination.iterdir())


def test_inplace_apply_then_undo_restores_original_names_and_bytes(app, db, tmp_path):
    _add_assets(db)
    source = tmp_path / "images"
    first = make_qr(source / "first.png", "A001")
    second = make_qr(source / "second.png", "A002")
    before_first, before_second = first.read_bytes(), second.read_bytes()
    data_dir = app.config["DATA_DIR"]
    task_id = create_directory_task_from_ledger(
        db, data_dir, _settings(source, None, "inplace"), "资产编码", "设备序列号",
    )
    assert directory_counts(db, task_id)["ready"] == 2
    # Preview itself must not rename anything.
    assert sorted(p.name for p in source.iterdir()) == ["first.png", "second.png"]
    result = apply_directory_task(db, data_dir, task_id)
    assert result["ok"] and result["counts"]["renamed"] == 2
    assert sorted(p.name for p in source.iterdir()) == ["SN001.png", "SN002.png"]
    assert (source / "SN001.png").read_bytes() == before_first
    undone = undo_directory_task(db, task_id)
    assert undone["ok"] and undone["status"] == "undone"
    assert (source / "first.png").read_bytes() == before_first
    assert (source / "second.png").read_bytes() == before_second
    assert sorted(p.name for p in source.iterdir()) == ["first.png", "second.png"]


def test_undo_refuses_if_original_name_was_reoccupied(app, db, tmp_path):
    _add_assets(db)
    source = tmp_path / "images"
    make_qr(source / "first.png", "A001")
    data_dir = app.config["DATA_DIR"]
    task_id = create_directory_task_from_ledger(
        db, data_dir, _settings(source, None, "inplace"), "资产编码", "设备序列号",
    )
    assert apply_directory_task(db, data_dir, task_id)["ok"]
    (source / "first.png").write_bytes(b"new file at old name")
    result = undo_directory_task(db, task_id)
    assert not result["ok"]
    assert (source / "first.png").read_bytes() == b"new file at old name"
    assert (source / "SN001.png").exists()


def test_manual_apply_skips_invalid_names_and_copy_is_not_undoable(app, db, tmp_path):
    _add_assets(db)
    save_asset(db, {"asset_code": "A003", "sn": "SN003", "name": "bad/name"})
    source = tmp_path / "images"
    destination = tmp_path / "out"
    destination.mkdir()
    make_qr(source / "one.png", "A001")
    make_qr(source / "bad.png", "A003")
    data_dir = app.config["DATA_DIR"]
    task_id = create_directory_task_from_ledger(
        db, data_dir, _settings(source, destination), "资产编码", "资产名称",
        "{设备序列号}",
    )
    counts = directory_counts(db, task_id)
    assert counts["ready"] == 1 and counts["invalid_sn"] == 1
    result = apply_directory_task(db, data_dir, task_id)
    assert result["ok"] and result["counts"]["copied"] == 1
    assert (destination / "条码枪一.png").exists()
    assert sorted(p.name for p in source.iterdir()) == ["bad.png", "one.png"]
    undo = undo_directory_task(db, task_id)
    assert not undo["ok"]
    assert (destination / "条码枪一.png").exists()


def test_report_is_utf8_bom_csv_and_refresh_replans_preview(app, db, tmp_path):
    _add_assets(db)
    source = tmp_path / "images"
    destination = tmp_path / "out"
    destination.mkdir()
    image = make_qr(source / "one.png", "A001")
    data_dir = app.config["DATA_DIR"]
    task_id = create_directory_task_from_ledger(
        db, data_dir, _settings(source, destination), "资产编码", "设备序列号",
    )
    # New image appears after preview; refresh sees it without touching any file.
    make_qr(source / "two.png", "A002")
    counts = refresh_directory_task(db, data_dir, task_id)
    assert counts["ready"] == 2
    raw = report_bytes(db, task_id)
    assert raw.startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    assert len(rows) == 3 and rows[0][0] == "序号"
    assert rows[1][6] == "A001" and rows[1][9] == "待改名"
    assert image.exists() and not list(destination.iterdir())


def test_inplace_preview_rejects_existing_target_without_touching_it(app, db, tmp_path):
    _add_assets(db)
    source = tmp_path / "images"
    make_qr(source / "one.png", "A001")
    occupied = source / "SN001.png"
    occupied.write_bytes(b"keep me")
    task_id = create_directory_task_from_ledger(
        db, app.config["DATA_DIR"], _settings(source, None, "inplace"), "资产编码", "设备序列号",
    )
    counts = directory_counts(db, task_id)
    assert counts["conflicts"] == 1
    result = apply_directory_task(db, app.config["DATA_DIR"], task_id)
    assert not result["ok"]
    assert occupied.read_bytes() == b"keep me" and (source / "one.png").exists()
