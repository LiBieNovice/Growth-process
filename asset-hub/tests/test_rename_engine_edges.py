from __future__ import annotations

import csv
import io
import zipfile
from pathlib import Path

import pytest

from assetcore.assets import save_asset
from assetcore.rename_engine import (
    apply_batch, archive_bytes, batch_counts, create_batch, delete_batch, get_items,
    report_bytes, validate_sn,
)


class MemoryFile:
    def __init__(self, filename, data=b"image-bytes"):
        self.filename = filename
        self.data = data

    def save(self, destination):
        Path(destination).write_bytes(self.data)


@pytest.mark.parametrize("sn,expected", [
    ("SN-ABC_123", True), ("资产-SN-001", True), ("=1+1", True), ("a" * 200, True),
    ("", False), ("   ", False), (" SN-1", False), ("SN-1 ", False), ("SN-1.", False),
    (".", False), ("..", False), ("CON", False), ("nul.txt", False), ("Com1.log", False),
    ("a/b", False), ("a\\b", False), ("a:b", False), ("a*b", False), ("a?b", False),
    ("a\nb", False), ("a" * 201, False), ("中" * 81, False),
])
def test_filename_safety_validation(sn, expected):
    assert validate_sn(sn)[0] is expected


def test_batch_file_hygiene_conflict_recheck_and_csv_formula_safety(app, db, tmp_path):
    for code, sn in (("EDGE-READY", "EDGE-SN-001"), ("EDGE-EVIL", "EVIL-001"), ("EDGE-FORMULA", "=1+1")):
        save_asset(db, {"asset_code": code, "sn": sn, "name": code})
    qr_ready = tmp_path / "ready.png"
    qr_evil = tmp_path / "evil.png"
    qr_formula = tmp_path / "formula.png"
    from conftest import make_qr
    make_qr(qr_ready, "EDGE-READY")
    make_qr(qr_evil, "EDGE-EVIL")
    make_qr(qr_formula, "EDGE-FORMULA")

    data_dir = Path(app.config["DATA_DIR"])
    batch_id, report = create_batch(db, data_dir, [
        # Different QR from keep.PNG: both files are allowed to stay ready so
        # the later external-file collision is exercised on outside.png.
        MemoryFile("../outside.png", qr_evil.read_bytes()),
        MemoryFile("keep.PNG", qr_ready.read_bytes()),
        MemoryFile("KEEP.PNG", qr_ready.read_bytes()),   # duplicate name on case-insensitive Windows
        MemoryFile("broken.jpg", b"not an image at all"),
        MemoryFile("formula.png", qr_formula.read_bytes()),
        MemoryFile("empty.png", b""),
        MemoryFile("note.txt", b"text"),
    ], 1, "设备序列号")
    assert report["accepted"] == 4
    assert report["skipped"] == [
        {"name": "KEEP.PNG", "reason": "同批次文件名重复（Windows 不区分大小写）"},
        {"name": "empty.png", "reason": "文件为空"},
        {"name": "note.txt", "reason": "仅支持 JPG / JPEG / PNG"},
    ]
    folder = data_dir / "batches" / batch_id
    assert {p.name for p in folder.iterdir()} == {"outside.png", "keep.PNG", "broken.jpg", "formula.png"}
    assert not (data_dir / "batches" / "outside.png").exists()
    items = {r["original_name"]: r for r in get_items(db, batch_id)}
    assert items["keep.PNG"]["status"] == "ready" and items["keep.PNG"]["new_name"] == "EDGE-SN-001.PNG"
    assert items["broken.jpg"]["status"] == "no_qr"
    assert items["formula.png"]["status"] == "ready" and items["formula.png"]["new_name"] == "=1+1.png"
    counts = batch_counts(db, batch_id)
    assert counts["ready"] == 3 and counts["no_qr"] == 1

    # A target created after upload is detected during apply's fresh plan and is never overwritten.
    sentinel = b"external-owner-file"
    (folder / "EVIL-001.png").write_bytes(sentinel)
    result = apply_batch(db, data_dir, batch_id)
    assert result["renamed"] == 2 and result["conflicts"] == 1 and result["apply_errors"] == 0
    assert (folder / "EDGE-SN-001.PNG").is_file() and not (folder / "keep.PNG").exists()
    assert (folder / "=1+1.png").is_file() and not (folder / "formula.png").exists()
    assert (folder / "outside.png").exists() and (folder / "EVIL-001.png").read_bytes() == sentinel
    assert db.execute("SELECT status FROM batches WHERE id=?", (batch_id,)).fetchone()["status"] == "applied"
    with pytest.raises(ValueError, match="不能重复执行"):
        apply_batch(db, data_dir, batch_id)
    assert (folder / "outside.png").exists()

    payload = report_bytes(db, batch_id)
    assert payload.startswith(b"\xef\xbb\xbf")
    rows = list(csv.DictReader(io.StringIO(payload.decode("utf-8-sig"))))
    by_original = {r["原文件名"]: r for r in rows}
    # Spreadsheet formula-like cells are prefixed with a visible apostrophe.
    assert by_original["formula.png"]["目标文件名"] == "'=1+1.png"
    assert by_original["formula.png"]["当前文件名"] == "'=1+1.png"
    assert by_original["formula.png"]["SN"] == "'=1+1"
    assert by_original["outside.png"]["状态"] == "命名冲突"
    assert by_original["broken.jpg"]["状态"] == "未识别二维码"
    assert by_original["keep.PNG"]["当前文件名"] == "EDGE-SN-001.PNG"

    archive = archive_bytes(data_dir, db, batch_id)
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        assert zf.testzip() is None
        names = set(zf.namelist())
        assert {"EDGE-SN-001.PNG", "=1+1.png", "outside.png", "broken.jpg"}.issubset(names)
        assert any(n.endswith(".csv") for n in names)
        # The archive only contains files tracked by the batch, never an
        # unrelated external file that happened to be placed in the directory.
        assert "EVIL-001.png" not in names
        assert zf.read("EDGE-SN-001.PNG") == qr_ready.read_bytes()
        assert (folder / "EVIL-001.png").read_bytes() == sentinel

    # Deleting a batch uses a strict generated-ID whitelist.
    assert (data_dir / "batches" / "..").exists()
    with pytest.raises(ValueError):
        delete_batch(db, data_dir, "../outside")
    assert (data_dir / "batches").is_dir()
    with pytest.raises(ValueError):
        delete_batch(db, data_dir, "0" * 16)
    delete_batch(db, data_dir, batch_id)
    assert not folder.exists()


def test_all_rejected_uploads_leave_no_batch_directory(app, db):
    data_dir = Path(app.config["DATA_DIR"])
    before = set((data_dir / "batches").iterdir())
    with pytest.raises(ValueError, match="没有可处理的图片"):
        create_batch(db, data_dir, [MemoryFile("a.txt"), MemoryFile("b.gif")], 1, "设备序列号")
    assert set((data_dir / "batches").iterdir()) == before
    assert db.execute("SELECT COUNT(*) AS n FROM batches").fetchone()["n"] == 0
    with pytest.raises(ValueError, match="没有可处理的图片"):
        create_batch(db, data_dir, [MemoryFile("illegal:name.png", b"abc")], 1, "设备序列号")
    assert set((data_dir / "batches").iterdir()) == before
