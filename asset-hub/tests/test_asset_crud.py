from __future__ import annotations

import csv
import io

from conftest import csrf


def valid_form(**overrides):
    data = {
        "asset_code": "MAN-001", "sn": "SN-MAN-001", "category": "网络设备",
        "name": "核心交换机", "brand": "华为", "model": "S6730", "config": "48口",
        "status": "在用", "holder": "陈晨", "employee_no": "E100", "department": "信息部",
        "location": "机房 A", "acquisition_method": "购入", "acquire_date": "2025-02-03",
        "lease_start": "", "lease_end": "", "supplier": "供应商B", "purchase_order": "PO-900",
        "quantity": "2", "notes": "双电源",
    }
    data.update(overrides)
    return data


def test_asset_create_detail_edit_filters_export_and_delete(admin, db):
    page = admin.get("/assets/new")
    assert page.status_code == 200 and "新增资产".encode() in page.data

    missing_csrf = admin.post("/assets/new", data=valid_form())
    assert missing_csrf.status_code == 400
    assert db.execute("SELECT COUNT(*) AS n FROM assets").fetchone()["n"] == 0

    r = admin.post("/assets/new", data={"csrf_token": csrf(admin), **valid_form()})
    assert r.status_code == 302 and "/assets/" in r.headers["Location"]
    asset_id = int(r.headers["Location"].rstrip("/").split("/")[-1])
    saved = db.execute("SELECT * FROM assets WHERE id=?", (asset_id,)).fetchone()
    assert saved["asset_code"] == "MAN-001" and saved["quantity"] == 2 and saved["sn"] == "SN-MAN-001"
    assert saved["acquire_date"] == "2025-02-03"

    detail = admin.get(f"/assets/{asset_id}").get_data(as_text=True)
    for text in ("核心交换机", "MAN-001", "SN-MAN-001", "华为", "S6730", "机房 A", "双电源", "2"):
        assert text in detail

    # Validation errors never write partial rows.
    cases = [
        ({"asset_code": ""}, "资产编码不能为空"),
        ({"asset_code": "MAN-001"}, "已存在"),
        ({"asset_code": "MAN-002", "sn": "bad:sn"}, "SN 无法用作文件名"),
        ({"asset_code": "MAN-002", "sn": "bad*name"}, "SN 无法用作文件名"),
        ({"asset_code": "MAN-002", "sn": "CON.txt"}, "保留文件名"),
        ({"asset_code": "MAN-002", "acquire_date": "2025-02-30"}, "不是有效日期"),
        ({"asset_code": "MAN-002", "lease_start": "2025-05-01", "lease_end": "2025-04-01"}, "不能早于"),
        ({"asset_code": "MAN-002", "quantity": "abc"}, "数量必须是数字"),
        ({"asset_code": "MAN-002", "quantity": "-3"}, "非负"),
        ({"asset_code": "MAN-002", "quantity": "NaN"}, "非负"),
    ]
    for override, message in cases:
        r = admin.post("/assets/new", data={"csrf_token": csrf(admin), **valid_form(**override)})
        assert r.status_code == 400, override
        assert message in r.get_data(as_text=True)
    assert db.execute("SELECT COUNT(*) AS n FROM assets").fetchone()["n"] == 1

    # Create a second, rented asset to make filtering meaningful.
    r = admin.post("/assets/new", data={"csrf_token": csrf(admin), **valid_form(
        asset_code="MAN-002", sn="SN-MAN-002", category="电脑", name="租赁工作站", brand="戴尔",
        status="在库", holder="周敏", department="设计部", location="上海 2F",
        acquisition_method="租赁", lease_start="2025-03-01", lease_end="2027-03-01",
        quantity="1.5", notes="",
    )})
    assert r.status_code == 302
    second_id = int(r.headers["Location"].rstrip("/").split("/")[-1])

    filtered = admin.get("/assets?category=网络设备&status=在用&acquisition_method=购入&location=机房 A&department=信息部").get_data(as_text=True)
    assert "MAN-001" in filtered and "MAN-002" not in filtered
    filtered = admin.get("/assets?category=电脑").get_data(as_text=True)
    assert "MAN-002" in filtered and "MAN-001" not in filtered

    exported = admin.get("/assets/export.csv?category=电脑").data.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(exported)))
    assert len(rows) == 2 and rows[1][0] == "MAN-002" and rows[1][18] == "1.5"
    assert rows[1][11] == "上海 2F" and rows[1][12] == "租赁" and rows[1][14] == "2025-03-01"

    # Edit page pre-fills values; POST updates and clears optional fields.
    edit_page = admin.get(f"/assets/{second_id}/edit").get_data(as_text=True)
    assert "租赁工作站" in edit_page and "1.5" in edit_page
    updated = valid_form(
        asset_code="MAN-002", sn="SN-MAN-002", category="电脑", name="已更新的工作站",
        brand="戴尔", status="维修", holder="周敏", department="设计部", location="维修间",
        acquisition_method="租赁", acquire_date="", lease_start="2025-03-01", lease_end="2027-03-01",
        supplier="", purchase_order="", quantity="3", notes="",
    )
    r = admin.post(f"/assets/{second_id}/edit", data={"csrf_token": csrf(admin), **updated})
    assert r.status_code == 302
    row = db.execute("SELECT * FROM assets WHERE id=?", (second_id,)).fetchone()
    assert row["name"] == "已更新的工作站" and row["quantity"] == 3 and row["status"] == "维修"
    assert row["notes"] == "" and row["supplier"] == "" and row["acquire_date"] == ""
    assert row["lease_start"] == "2025-03-01" and row["location"] == "维修间"
    assert "notes" not in __import__("json").loads(row["attributes"])
    assert admin.get(f"/assets/{second_id}/edit").status_code == 200

    # Invalid edit leaves existing values untouched.
    r = admin.post(f"/assets/{second_id}/edit", data={"csrf_token": csrf(admin), **updated, "quantity": "oops"})
    assert r.status_code == 400 and "数量必须是数字" in r.get_data(as_text=True)
    assert db.execute("SELECT name FROM assets WHERE id=?", (second_id,)).fetchone()["name"] == "已更新的工作站"
    assert admin.post("/assets/9999/edit", data={"csrf_token": csrf(admin), **updated}).status_code == 404

    # Delete uses POST + CSRF only.
    assert admin.get(f"/assets/{second_id}/delete").status_code == 405
    assert admin.post(f"/assets/{second_id}/delete").status_code == 400
    assert admin.post(f"/assets/{second_id}/delete", data={"csrf_token": csrf(admin)}).status_code == 302
    assert admin.get(f"/assets/{second_id}").status_code == 404
    assert admin.post("/assets/9999/delete", data={"csrf_token": csrf(admin)}).status_code == 404
    assert db.execute("SELECT COUNT(*) AS n FROM assets").fetchone()["n"] == 1
    assert admin.get("/assets/9999/edit").status_code == 404
    assert admin.get("/assets/abc").status_code == 404
    assert admin.get("/assets?page=not-a-number").status_code == 200


def test_edit_can_add_new_sn_to_imported_asset(admin, db, tmp_path):
    # An imported asset without SN cannot be renamed until a valid SN is filled in.
    from openpyxl import Workbook
    from conftest import upload_bytes

    wb = Workbook()
    ws = wb.active
    ws.append(["资产编码", "SN", "资产名称", "客户字段"])
    ws.append(["IMP-1", None, "导入设备", "保留我"])
    path = tmp_path / "nosn.xlsx"
    wb.save(path)
    imported = admin.post("/import", data={
        "csrf_token": csrf(admin), "mode": "replace", "workbook": upload_bytes(path),
    }, content_type="multipart/form-data", follow_redirects=True)
    assert "导入成功" in imported.get_data(as_text=True)
    row = db.execute("SELECT * FROM assets WHERE asset_code='IMP-1'").fetchone()
    assert row["sn"] == ""
    detail = admin.get(f"/assets/{row['id']}").get_data(as_text=True)
    assert "未登记" in detail or "导入设备" in detail
    r = admin.post(f"/assets/{row['id']}/edit", data={"csrf_token": csrf(admin), **valid_form(
        asset_code="IMP-1", sn="FILLED-SN-1", name="导入设备", notes="补录 SN",
    )})
    assert r.status_code == 302
    row = db.execute("SELECT * FROM assets WHERE asset_code='IMP-1'").fetchone()
    assert row["sn"] == "FILLED-SN-1"
    attrs = __import__("json").loads(row["attributes"])
    assert attrs["客户字段"] == "保留我"
    assert attrs["SN"] == "FILLED-SN-1"
