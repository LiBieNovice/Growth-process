from __future__ import annotations

import csv
import io
from datetime import date, datetime, timedelta

from assetcore.assets import (ImportFailure, dashboard_stats, import_excel, latest_import,
                              list_assets, save_asset)
from assetcore.db import connect, init_db
from conftest import csrf, make_workbook, upload_bytes

HEADERS = [
    "资产编码", "SN", "设备序列号", "资产分类", "资产名称", "品牌", "规格型号", "配置",
    "资产状态", "使用人", "员工编号", "使用部门", "存放位置", "取得方式", "取得日期",
    "租赁起始日期", "租赁到期日期", "供应商", "采购单号", "数量", "备注", "客户名称",
]


def asset_row(code, sn, **values):
    data = {
        "资产编码": code, "SN": None, "设备序列号": sn, "资产分类": "电脑",
        "资产名称": f"设备-{code}", "品牌": "联想", "规格型号": "T14", "配置": "16G/512G",
        "资产状态": "在用", "使用人": "张伟", "员工编号": "E001", "使用部门": "研发部",
        "存放位置": "总部 3F", "取得方式": "购入", "取得日期": None, "租赁起始日期": None,
        "租赁到期日期": None, "供应商": "供应商A", "采购单号": "PO-001", "数量": 1,
        "备注": "", "客户名称": "",
    }
    data.update(values)
    return [data.get(h) for h in HEADERS]


def post_import(client, path, *, mode="replace", sn_column="", filename=None):
    return client.post("/import", data={
        "csrf_token": csrf(client), "mode": mode, "sn_column": sn_column,
        "workbook": upload_bytes(path, filename),
    }, content_type="multipart/form-data", follow_redirects=True)


def test_import_dashboard_search_filters_and_export(admin, db, tmp_path):
    today = date.today()
    rows = [
        asset_row("A-001", "SNA-001", **{
            "资产名称": "联想笔记本", "取得日期": datetime(2025, 1, 2, 10, 30),
            "备注": "研发用", "客户名称": "华东客户",
        }),
        asset_row("A-002", "SNB-002", **{
            "资产名称": "ThinkPad 租赁机", "资产状态": "在库", "使用人": "李娜", "员工编号": "E002",
            "使用部门": "市场部", "存放位置": "上海 2F", "取得方式": "租赁", "取得日期": date(2025, 3, 1),
            "租赁起始日期": date(2025, 3, 1), "租赁到期日期": today + timedelta(days=30), "数量": 2.5,
        }),
        asset_row("A-PCT", "SN%001", **{"资产名称": "百分之百样本", "使用人": "王芳"}),
        asset_row("A-US", "SN_001", **{"资产名称": "下划线样本", "使用人": "赵强"}),
        asset_row("A-001", "SNA-001", **{"资产名称": "完全重复行"}),
        [None, None, None, "此行缺少资产编码"],
        [],
    ]
    path = make_workbook(tmp_path, HEADERS, rows)
    response = post_import(admin, path)
    assert response.status_code == 200
    text = response.get_data(as_text=True)
    assert "导入成功" in text and "4 条资产" in text
    assert "设备序列号" in text
    assert "整列为空" in text
    assert "跳过 1 行缺少资产编码" in text
    assert "跳过 1 行完全重复" in text

    first = db.execute("SELECT * FROM assets WHERE asset_code='A-001'").fetchone()
    assert first["sn"] == "SNA-001" and first["name"] == "联想笔记本"
    assert first["acquire_date"] == "2025-01-02" and first["quantity"] == 1
    assert "华东客户" in first["attributes"] and "研发用" in first["attributes"]
    second = db.execute("SELECT * FROM assets WHERE asset_code='A-002'").fetchone()
    assert second["acquire_date"] == "2025-03-01"
    assert second["lease_start"] == "2025-03-01"
    assert second["lease_end"] == (today + timedelta(days=30)).isoformat()
    assert second["quantity"] == 2.5

    info = latest_import(db)
    assert info["rows"] == 4 and info["mode"] == "replace" and info["sn_column"] == "设备序列号"
    stats = dashboard_stats(db)
    assert stats["total"] == 4 and stats["purchase_count"] == 3 and stats["rental_count"] == 1
    assert stats["lease_upcoming"] == 1 and stats["lease_expired"] == 0
    assert stats["holders"] == 4
    assert {(r["label"], r["value"]) for r in stats["by_acquisition"]} == {("购入", 3), ("租赁", 1)}

    page = admin.get("/")
    assert page.status_code == 200
    page_text = page.get_data(as_text=True)
    assert "联想" in page_text or "A-002" in page_text
    assert "总部 3F" in page_text or "上海 2F" in page_text

    # Literal search: % and _ must not behave as LIKE wildcards.
    for query, included, excluded in (("SNB-002", "A-002", "A-001"), ("%", "A-PCT", "A-001"),
                                      ("_", "A-US", "A-001"), ("华东", "A-001", "A-002")):
        listed = admin.get("/assets", query_string={"q": query}).get_data(as_text=True)
        assert included in listed and excluded not in listed, query
        selected = admin.get("/assets/export.csv", query_string={"q": query})
        exported = list(csv.reader(io.StringIO(selected.data.decode("utf-8-sig"))))
        assert [row[0] for row in exported[1:]] == [included]

    filtered = admin.get("/assets?category=电脑&acquisition_method=租赁&status=在库").get_data(as_text=True)
    assert "A-002" in filtered and "A-001" not in filtered and "A-PCT" not in filtered

    exported = admin.get("/assets/export.csv")
    assert exported.mimetype == "text/csv"
    assert exported.data.startswith(b"\xef\xbb\xbf")
    rows_out = list(csv.reader(io.StringIO(exported.data.decode("utf-8-sig"))))
    assert len(rows_out) == 5 and rows_out[0][1] == "SN（改名用）"
    assert [r[0] for r in rows_out[1:]] == ["A-001", "A-002", "A-PCT", "A-US"]
    assert rows_out[1][13] == "2025-01-02"

    # Pagination is clamped and reports a consistent range.
    rows2, pagination = list_assets(db, per_page=2, page=99)
    assert len(rows2) == 2 and pagination["pages"] == 2 and pagination["page"] == 2
    assert pagination["start"] == 3 and pagination["end"] == 4
    rows_empty, empty_info = list_assets(db, q="no-such-asset")
    assert rows_empty == [] and empty_info["pages"] == 1 and empty_info["start"] == 0


def test_csv_export_neutralises_spreadsheet_formulas(admin, db, tmp_path):
    # Write the potentially dangerous strings through the normal application
    # path. Excel formula cells intentionally import as their cached value
    # (data_only), so a formula with no cached result would be blank.
    formula = '=HYPERLINK("http://example.invalid")'
    save_asset(db, {
        "asset_code": "A-FORMULA", "sn": "SN-F", "name": formula,
        "notes": "+1+1", "holder": "@SUM(1,2)", "supplier": "-2+3",
    })
    exported = admin.get("/assets/export.csv").data.decode("utf-8-sig")
    rows_out = list(csv.reader(io.StringIO(exported)))
    assert rows_out[1][3] == "'" + formula
    assert rows_out[1][19] == "'+1+1"
    assert rows_out[1][8] == "'@SUM(1,2)" and rows_out[1][16] == "'-2+3"
    # The database itself retains the original truthful text.
    assert db.execute("SELECT name FROM assets").fetchone()["name"].startswith("=HYPERLINK")


def test_merge_validation_failures_and_replace_are_atomic(admin, db, tmp_path):
    w1 = make_workbook(tmp_path, HEADERS, [
        asset_row("A-001", "SN-1", **{"资产名称": "原始一"}),
        asset_row("A-002", "SN-2", **{"资产名称": "原始二"}),
    ], name="one.xlsx")
    assert "导入成功" in post_import(admin, w1).get_data(as_text=True)

    w2 = make_workbook(tmp_path, HEADERS, [
        asset_row("A-002", "SN-2-NEW", **{"资产名称": "更新二", "客户名称": "新增列值"}),
        asset_row("A-003", "SN-3", **{"资产名称": "新增三"}),
    ], name="two.xlsx")
    assert "导入成功" in post_import(admin, w2, mode="merge").get_data(as_text=True)
    assert [r["asset_code"] for r in db.execute("SELECT asset_code FROM assets ORDER BY asset_code")] == ["A-001", "A-002", "A-003"]
    updated = db.execute("SELECT * FROM assets WHERE asset_code='A-002'").fetchone()
    assert updated["sn"] == "SN-2-NEW" and updated["name"] == "更新二"
    assert "新增列值" in updated["attributes"]
    assert db.execute("SELECT name FROM assets WHERE asset_code='A-001'").fetchone()["name"] == "原始一"
    assert latest_import(db)["mode"] == "merge"

    # Conflicting duplicates abort the whole transaction, leaving the previous ledger intact.
    bad = make_workbook(tmp_path, HEADERS, [
        asset_row("A-003", "SN-3", **{"资产名称": "改动不应落库"}),
        asset_row("A-003", "SN-DIFFERENT"),
        asset_row("A-004", "SN-4"),
    ], name="conflict.xlsx")
    text = post_import(admin, bad).get_data(as_text=True)
    assert "导入失败" in text and "重复的资产编码" in text
    assert [r["asset_code"] for r in db.execute("SELECT asset_code FROM assets ORDER BY asset_code")] == ["A-001", "A-002", "A-003"]
    assert db.execute("SELECT name FROM assets WHERE asset_code='A-003'").fetchone()["name"] == "新增三"
    assert latest_import(db)["filename"] == "two.xlsx"

    # Missing header, missing records, missing SN candidate, corrupt file and wrong suffix are rejected.
    no_header = tmp_path / "no_header.xlsx"
    from openpyxl import Workbook
    wb = Workbook()
    wb.active.append(["名称", "型号"])
    wb.active.append(["设备", "X1"])
    wb.save(no_header)
    for candidate, expected in ((no_header, "未找到包含「资产编码」"), (tmp_path / "missing.xlsx", "")):
        if candidate.exists():
            assert "导入失败" in post_import(admin, candidate).get_data(as_text=True)

    no_rows = make_workbook(tmp_path, HEADERS, [], name="empty.xlsx")
    assert "没有可导入" in post_import(admin, no_rows).get_data(as_text=True)

    no_sn_headers = ["资产编码", "资产名称", "品牌"]
    no_sn = make_workbook(tmp_path, no_sn_headers, [["A-010", "没有SN列", "品牌"]], name="no_sn.xlsx")
    assert "未找到改名 SN 列" in post_import(admin, no_sn).get_data(as_text=True)

    corrupt = tmp_path / "corrupt.xlsx"
    corrupt.write_bytes(b"this is certainly not an xlsx workbook")
    r = post_import(admin, corrupt)
    assert r.status_code == 200 and "导入失败" in r.get_data(as_text=True)

    wrong = tmp_path / "legacy.xls"
    wrong.write_bytes(b"not really xls")
    assert "仅支持 .xlsx" in post_import(admin, wrong).get_data(as_text=True)
    assert db.execute("SELECT COUNT(*) AS n FROM assets").fetchone()["n"] == 3

    # Replace is atomic and removes old assets only on success.
    w4 = make_workbook(tmp_path, HEADERS, [asset_row("A-005", "SN-5"), asset_row("A-006", "SN-6")], name="four.xlsx")
    assert "已替换台账" in post_import(admin, w4).get_data(as_text=True)
    assert [r["asset_code"] for r in db.execute("SELECT asset_code FROM assets ORDER BY asset_code")] == ["A-005", "A-006"]

    # Explicit SN selection wins even when both candidate columns are populated.
    w5 = make_workbook(tmp_path, HEADERS, [asset_row("A-007", "OTHER", **{"SN": "CHOSEN-SN"})], name="five.xlsx")
    assert "导入成功" in post_import(admin, w5, sn_column="SN").get_data(as_text=True)
    assert db.execute("SELECT sn FROM assets WHERE asset_code='A-007'").fetchone()["sn"] == "CHOSEN-SN"
    assert latest_import(db)["sn_column"] == "SN"

    # Unknown explicit column and bad mode never modify the database.
    before = db.execute("SELECT COUNT(*) AS n FROM assets").fetchone()["n"]
    r = admin.post("/import", data={
        "csrf_token": csrf(admin), "mode": "replace", "sn_column": "不存在的列",
        "workbook": upload_bytes(w1),
    }, content_type="multipart/form-data", follow_redirects=True)
    assert "不在工作表中" in r.get_data(as_text=True)
    r = admin.post("/import", data={"csrf_token": csrf(admin), "mode": "inject", "workbook": upload_bytes(w1)},
                   content_type="multipart/form-data", follow_redirects=True)
    assert "导入方式无效" in r.get_data(as_text=True)
    r = admin.post("/import", data={"csrf_token": csrf(admin), "mode": "replace"},
                   content_type="multipart/form-data", follow_redirects=True)
    assert "请选择要导入" in r.get_data(as_text=True)
    assert db.execute("SELECT COUNT(*) AS n FROM assets").fetchone()["n"] == before


def test_import_requires_csrf(admin, db, tmp_path):
    path = make_workbook(tmp_path, HEADERS, [asset_row("A-001", "S-1")])
    r = admin.post("/import", data={"mode": "replace", "workbook": upload_bytes(path)}, content_type="multipart/form-data")
    assert r.status_code == 400
    assert db.execute("SELECT COUNT(*) AS n FROM assets").fetchone()["n"] == 0


def test_import_engine_prefers_nonempty_sn_and_warns_when_all_blank(tmp_path):
    db_path = tmp_path / "u.sqlite3"
    init_db(db_path)
    conn = connect(db_path)
    only_sn = make_workbook(tmp_path, ["资产编码", "SN", "设备序列号"], [["X1", None, None]],
                            name="blank_sn.xlsx", preamble=False)
    report = import_excel(conn, only_sn)
    assert report["sn_column"] == "SN" and report["missing_sn"] == ["X1"]
    assert any("不会参与图片改名" in w for w in report["warnings"])
    try:
        import_excel(conn, only_sn, mode="weird")
    except ImportFailure as exc:
        assert "导入方式无效" in str(exc)
    else:
        raise AssertionError("invalid mode accepted")
    conn.close()
