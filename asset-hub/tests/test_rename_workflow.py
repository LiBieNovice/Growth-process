from __future__ import annotations

import csv
import io
import zipfile

from assetcore.assets import save_asset
from assetcore.db import now_text
from assetcore.rename_engine import ITEM_STATUS, apply_batch, batch_counts, get_items
from conftest import csrf, make_plain, make_qr


def test_upload_preview_replan_apply_report_zip_and_delete(admin, app, db, tmp_path):
    for code, sn in [
        ("AST-READY", "SN-Ready-001"), ("AST-UPPER", "AbC-123"), ("AST-DONE", "DONE-001"),
        ("AST-UPPER2", "CASE-002"), ("AST-TAKEN", "TAKEN-001"), ("AST-DUP", "DUP-001"),
        ("AST-TRAV", "TRAV-001"), ("AST-CJK", "资产-SN-中文"),
    ]:
        save_asset(db, {"asset_code": code, "sn": sn, "name": f"测试资产 {code}"})
    # Invalid filename characters are intentionally possible through Excel import.
    stamp = now_text()
    with db:
        db.execute("INSERT INTO assets(asset_code, sn, attributes, created_at, updated_at) VALUES (?,?,?,?,?)",
                   ("AST-BAD", "bad:name", "{}", stamp, stamp))

    upload_dir = tmp_path / "uploads"
    specs = [
        ("IMG_9001.jpg", "AST-READY", None),
        ("origin_AB.png", "AST-UPPER", None),
        ("DONE-001.jpeg", "AST-DONE", None),
        ("upper.JPEG", "AST-UPPER2", None),
        ("IMG_9002.jpg", "AST-TAKEN", None),
        ("dup_one.png", "AST-DUP", None),
        ("dup_two.png", "AST-DUP", None),
        ("unknown.png", "UNKNOWN-999", None),
        ("plain_photo.png", None, "plain"),
        ("bad_sn.png", "AST-BAD", None),
        ("../../evil.jpg", "AST-TRAV", None),
        ("中文 原图.png", "AST-CJK", None),
    ]
    paths = {}
    for filename, qr, kind in specs:
        if kind == "plain":
            paths[filename] = make_plain(upload_dir / filename)
        else:
            paths[filename] = make_qr(upload_dir / filename, qr)
    (upload_dir / "note.txt").write_text("not an image", encoding="utf-8")
    make_qr(upload_dir / "bad:colon.jpg", "AST-READY")
    (upload_dir / "empty.png").write_bytes(b"")
    before_bytes = {name: p.read_bytes() for name, p in paths.items()}
    before_bytes["evil.jpg"] = before_bytes["../../evil.jpg"]

    page = admin.get("/rename")
    assert page.status_code == 200
    text = page.get_data(as_text=True)
    assert "设备序列号" in text
    assert "9" in text  # asset count hint

    assert admin.post("/rename/upload", data={"csrf_token": csrf(admin)}).status_code == 302
    files = [(io.BytesIO(paths[name].read_bytes()), name) for name, _, _ in specs]
    files += [
        (io.BytesIO(b"not an image"), "note.txt"),
        (io.BytesIO((upload_dir / "bad:colon.jpg").read_bytes()), "bad:colon.jpg"),
        (io.BytesIO(b""), "empty.png"),
    ]
    response = admin.post("/rename/upload", data={"csrf_token": csrf(admin), "images": files},
                          content_type="multipart/form-data")
    assert response.status_code == 302
    assert "/batches/" in response.headers["Location"]
    batch_id = response.headers["Location"].rstrip("/").split("/")[-1]
    assert len(batch_id) == 16

    batch = db.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
    assert batch["status"] == "preview" and batch["sn_source"] == "设备序列号"
    folder = app.config["DATA_DIR"]
    batch_dir = __import__("pathlib").Path(folder) / "batches" / batch_id
    accepted_disk = {p.name for p in batch_dir.iterdir() if p.is_file()}
    assert accepted_disk == {"IMG_9001.jpg", "origin_AB.png", "DONE-001.jpeg", "upper.JPEG", "IMG_9002.jpg",
                             "dup_one.png", "dup_two.png", "unknown.png", "plain_photo.png", "bad_sn.png",
                             "evil.jpg", "中文 原图.png"}
    assert not (tmp_path / "evil.jpg").exists()
    # Uploading is a copy into the controlled batch folder; source files stay untouched.
    for name, content in before_bytes.items():
        if name == "evil.jpg":
            continue  # alias for the sanitized basename used after upload
        assert paths[name].read_bytes() == content

    items = {row["original_name"]: row for row in get_items(db, batch_id)}
    assert len(items) == 12
    expected = {
        "IMG_9001.jpg": ("ready", "SN-Ready-001.jpg"),
        "origin_AB.png": ("ready", "AbC-123.png"),
        "upper.JPEG": ("ready", "CASE-002.JPEG"),
        "DONE-001.jpeg": ("already_named", "DONE-001.jpeg"),
        "unknown.png": ("unmatched", ""),
        "plain_photo.png": ("no_qr", ""),
        "bad_sn.png": ("invalid_sn", ""),
        "evil.jpg": ("ready", "TRAV-001.jpg"),
        "中文 原图.png": ("ready", "资产-SN-中文.png"),
    }
    for name, (status, target) in expected.items():
        assert items[name]["status"] == status, (name, items[name]["status"], items[name]["message"])
        assert items[name]["new_name"] == target
    assert items["IMG_9001.jpg"]["sn"] == "SN-Ready-001" and items["IMG_9001.jpg"]["qr_text"] == "AST-READY"
    assert items["bad_sn.png"]["message"].startswith("台账 SN 无法用于命名")
    initial = batch_counts(db, batch_id)
    assert initial["ready"] == 6 and initial["renamed"] == 0 and initial["skipped"] == 1
    assert initial["unmatched"] == 1 and initial["no_qr"] == 1 and initial["invalid_sn"] == 1
    # Preview never modifies names on disk.
    for name, _, _ in specs:
        if name.startswith("../../"):
            continue
        assert results_name(batch_dir, name), name
    assert not list(batch_dir.glob("SN-Ready-001.jpg"))
    detail = admin.get(f"/batches/{batch_id}")
    assert detail.status_code == 200
    detail_text = detail.get_data(as_text=True)
    for label in ("待改名", "未匹配台账", "未识别二维码", "SN 无效", "已是目标名"):
        assert label in detail_text
    assert "SN-Ready-001.jpg" in detail_text

    # A file appearing at a target path is detected by "refresh preview" and not overwritten.
    sentinel = b"do-not-overwrite-me"
    (batch_dir / "TAKEN-001.jpg").write_bytes(sentinel)
    r = admin.post(f"/batches/{batch_id}/plan", data={"csrf_token": csrf(admin)}, follow_redirects=True)
    assert r.status_code == 200
    items = {row["original_name"]: row for row in get_items(db, batch_id)}
    assert items["IMG_9002.jpg"]["status"] == "conflict"
    assert "目标文件已存在" in items["IMG_9002.jpg"]["message"]
    assert items["dup_one.png"]["status"] == items["dup_two.png"]["status"] == "conflict"
    assert "多个图片将使用同一目标文件名" in items["dup_one.png"]["message"]
    counts = batch_counts(db, batch_id)
    assert counts["ready"] == 5 and counts["conflicts"] == 3
    assert (batch_dir / "IMG_9002.jpg").exists() and (batch_dir / "TAKEN-001.jpg").read_bytes() == sentinel
    assert not (batch_dir / "SN-Ready-001.jpg").exists()  # plan still never renames

    # Resolve the external conflict and refresh: this item becomes ready again.
    (batch_dir / "TAKEN-001.jpg").unlink()
    r = admin.post(f"/batches/{batch_id}/plan", data={"csrf_token": csrf(admin)}, follow_redirects=True)
    assert r.status_code == 200
    counts = batch_counts(db, batch_id)
    assert counts["ready"] == 6 and counts["conflicts"] == 2

    # Missing CSRF blocks apply and keeps every file unchanged.
    assert admin.post(f"/batches/{batch_id}/apply").status_code == 400
    assert (batch_dir / "IMG_9001.jpg").exists()

    r = admin.post(f"/batches/{batch_id}/apply", data={"csrf_token": csrf(admin)}, follow_redirects=True)
    assert r.status_code == 200
    apply_text = r.get_data(as_text=True)
    assert "执行完成" in apply_text and "成功改名 6 张" in apply_text
    batch = db.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
    assert batch["status"] == "applied" and batch["applied_at"]
    counts = batch_counts(db, batch_id)
    assert counts["renamed"] == 6 and counts["apply_errors"] == 0 and counts["errors"] == 0
    after = {row["original_name"]: row for row in get_items(db, batch_id)}
    for old, new in [("IMG_9001.jpg", "SN-Ready-001.jpg"), ("origin_AB.png", "AbC-123.png"),
                     ("upper.JPEG", "CASE-002.JPEG"), ("IMG_9002.jpg", "TAKEN-001.jpg"),
                     ("evil.jpg", "TRAV-001.jpg"), ("中文 原图.png", "资产-SN-中文.png")]:
        assert after[old]["status"] == "renamed" and after[old]["current_name"] == new
        assert not (batch_dir / old).exists(), old
        assert (batch_dir / new).is_file(), new
        assert (batch_dir / new).read_bytes() == before_bytes[old]
    # Non-ready items keep their exact bytes and names; duplicate targets never create a DUP file.
    assert (batch_dir / "DONE-001.jpeg").read_bytes() == before_bytes["DONE-001.jpeg"]
    assert (batch_dir / "unknown.png").read_bytes() == before_bytes["unknown.png"]
    assert (batch_dir / "plain_photo.png").read_bytes() == before_bytes["plain_photo.png"]
    assert (batch_dir / "bad_sn.png").read_bytes() == before_bytes["bad_sn.png"]
    for name in ("dup_one.png", "dup_two.png", "DONE-001.jpeg", "unknown.png", "plain_photo.png", "bad_sn.png"):
        assert (batch_dir / name).exists()
    assert not (batch_dir / "DUP-001.png").exists()
    final_disk = {p.name for p in batch_dir.iterdir() if p.is_file()}
    assert len(final_disk) == 12
    assert "SN-Ready-001.jpg" in final_disk and "IMG_9001.jpg" not in final_disk

    # UTF-8 BOM CSV report contains every item, including skipped/conflicted ones.
    report = admin.get(f"/batches/{batch_id}/report.csv")
    assert report.status_code == 200
    assert "attachment" in report.headers["Content-Disposition"]
    assert report.data.startswith(b"\xef\xbb\xbf")
    report_rows = list(csv.DictReader(io.StringIO(report.data.decode("utf-8-sig"))))
    assert len(report_rows) == 12
    by_original = {row["原文件名"]: row for row in report_rows}
    assert by_original["IMG_9001.jpg"]["状态"] == ITEM_STATUS["renamed"]
    assert by_original["IMG_9001.jpg"]["当前文件名"] == "SN-Ready-001.jpg"
    assert by_original["IMG_9001.jpg"]["目标文件名"] == "SN-Ready-001.jpg"
    assert by_original["dup_one.png"]["状态"] == "命名冲突"
    assert by_original["DONE-001.jpeg"]["状态"] == "已是目标名"
    assert by_original["plain_photo.png"]["状态"] == "未识别二维码"
    assert by_original["bad_sn.png"]["状态"] == "SN 无效"
    assert by_original["unknown.png"]["状态"] == "未匹配台账"

    archive = admin.get(f"/batches/{batch_id}/download.zip")
    assert archive.status_code == 200 and archive.mimetype == "application/zip"
    assert "attachment" in archive.headers["Content-Disposition"]
    with zipfile.ZipFile(io.BytesIO(archive.data)) as zf:
        assert zf.testzip() is None
        names = zf.namelist()
        assert len(names) == 13
        assert set(final_disk).issubset(names)
        csv_names = [n for n in names if n.endswith(".csv")]
        assert len(csv_names) == 1 and batch_id in csv_names[0]
        csv_text = zf.read(csv_names[0]).decode("utf-8-sig")
        assert "已改名" in csv_text and "SN-Ready-001.jpg" in csv_text
        assert zf.read("SN-Ready-001.jpg") == before_bytes["IMG_9001.jpg"]
        assert zf.read("TAKEN-001.jpg") == before_bytes["IMG_9002.jpg"]
        assert zf.read("DONE-001.jpeg") == before_bytes["DONE-001.jpeg"]

    # Double execution is refused and cannot rename already-renamed originals.
    snapshot = {p.name: p.read_bytes() for p in batch_dir.iterdir() if p.is_file()}
    r = admin.post(f"/batches/{batch_id}/apply", data={"csrf_token": csrf(admin)}, follow_redirects=True)
    assert "不能重复执行" in r.get_data(as_text=True)
    assert {p.name: p.read_bytes() for p in batch_dir.iterdir() if p.is_file()} == snapshot
    r = admin.post(f"/batches/{batch_id}/plan", data={"csrf_token": csrf(admin)}, follow_redirects=True)
    assert "不能重新生成预览" in r.get_data(as_text=True)
    assert [row["status"] for row in get_items(db, batch_id)].count("renamed") == 6

    assert admin.get("/batches").status_code == 200
    assert admin.get("/").status_code == 200

    # Delete is POST+CSRF, removes the controlled folder, and invalid IDs cannot escape it.
    assert admin.post(f"/batches/{batch_id}/delete").status_code == 400
    assert admin.post(f"/batches/{batch_id}/delete", data={"csrf_token": csrf(admin)}).status_code == 302
    assert not batch_dir.exists()
    assert db.execute("SELECT COUNT(*) AS n FROM batches WHERE id=?", (batch_id,)).fetchone()["n"] == 0
    assert db.execute("SELECT COUNT(*) AS n FROM batch_items WHERE batch_id=?", (batch_id,)).fetchone()["n"] == 0
    assert admin.get(f"/batches/{batch_id}").status_code == 404
    assert admin.get(f"/batches/{batch_id}/report.csv").status_code == 404
    assert admin.get("/batches/../../etc/passwd/download.zip").status_code == 404
    missing = admin.post("/batches/ffffffffffffffff/delete", data={"csrf_token": csrf(admin)},
                         follow_redirects=True)
    assert missing.status_code == 200 and "不存在" in missing.get_data(as_text=True)
    assert admin.get("/batches").status_code == 200


def results_name(folder, name):
    # Helper for the original-name check (the traversal upload is stored under its safe basename).
    import re
    from pathlib import Path
    return (Path(folder) / re.split(r"[\\/]", name)[-1]).exists()


def test_upload_requires_assets_for_a_fresh_admin(admin, app, tmp_path, db):
    image = make_qr(tmp_path / "one.png", "ANY")
    r = admin.post("/rename/upload", data={
        "csrf_token": csrf(admin), "images": [(io.BytesIO(image.read_bytes()), "one.png")],
    }, content_type="multipart/form-data", follow_redirects=True)
    assert r.status_code == 200
    assert "请先导入资产台账" in r.get_data(as_text=True)
    assert db.execute("SELECT COUNT(*) AS n FROM batches").fetchone()["n"] == 0
    r = admin.post("/rename/upload", data={"csrf_token": csrf(admin)}, content_type="multipart/form-data", follow_redirects=True)
    assert "请选择至少一张" in r.get_data(as_text=True)
