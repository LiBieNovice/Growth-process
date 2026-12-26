from __future__ import annotations

import csv
import io
import json

from assetcore.assets import ASSET_FIELDS, latest_import, parse_attributes, save_asset
from conftest import csrf, make_workbook, upload_bytes


HEADERS = [
    "姓名", "配置", "设备", "已转到名下资产", "主机SN码", "显示屏", "显示屏sn码",
    "第二台显示屏", "第二天显示屏sn码", "是否加装过硬盘", "柜子钥匙编号", "备注",
]
EXTRA_EXPORT_HEADERS = [
    "已转到名下资产", "显示屏", "显示屏sn码", "第二台显示屏", "第二天显示屏sn码",
    "是否加装过硬盘", "柜子钥匙编号",
]


def personal_row(name, host_sn, **changes):
    data = {
        "姓名": name,
        "配置": "i7 / 32G / 1T",
        "设备": "笔记本电脑",
        "已转到名下资产": "是",
        "主机SN码": host_sn,
        "显示屏": "AOC 24 英寸",
        "显示屏sn码": f"MON-{host_sn}",
        "第二台显示屏": "无",
        "第二天显示屏sn码": "",
        "是否加装过硬盘": "否",
        "柜子钥匙编号": "K-101",
        "备注": "研发测试机",
    }
    data.update(changes)
    return [data.get(header) for header in HEADERS]


def post_import(client, path, *, mode="replace", sn_column="", filename=None):
    return client.post("/import", data={
        "csrf_token": csrf(client), "mode": mode, "sn_column": sn_column,
        "workbook": upload_bytes(path, filename),
    }, content_type="multipart/form-data", follow_redirects=True)


def assets_by_sn(db):
    return {row["sn"]: row for row in db.execute("SELECT * FROM assets ORDER BY id").fetchall()}


def test_import_without_asset_code_keeps_all_fields(admin, db, tmp_path):
    rows = [
        personal_row("张三", "HOST-001", **{
            "显示屏": "AOC 27 英寸", "显示屏sn码": "DISPLAY-A01", "第二天显示屏sn码": "MON-A02",
            "是否加装过硬盘": "是，1TB", "柜子钥匙编号": "KEY-A-07", "备注": "设计部主机",
        }),
        personal_row("李四", "HOST-002", **{
            "配置": "R7 / 16G / 512G", "设备": "主机", "已转到名下资产": "否",
            "显示屏": "Dell 24 英寸", "显示屏sn码": "DISPLAY-B01", "第二台显示屏": "AOC 22 英寸",
            "第二天显示屏sn码": "MON-B02", "是否加装过硬盘": "否", "柜子钥匙编号": "",
            "备注": "财务部备用机",
        }),
    ]
    path = make_workbook(tmp_path, HEADERS, rows, name="个人设备登记.xlsx", title="设备登记")
    response = post_import(admin, path)
    assert response.status_code == 200
    text = response.get_data(as_text=True)
    assert "导入成功" in text
    assert "2 条资产" in text
    assert "主机SN码" in text
    assert "自动编号" in text

    by_sn = assets_by_sn(db)
    assert set(by_sn) == {"HOST-001", "HOST-002"}
    first = by_sn["HOST-001"]
    assert first["asset_code"].startswith("AUTO-SN-") and len(first["asset_code"]) == 24
    assert first["holder"] == "张三" and first["name"] == "笔记本电脑"
    assert first["config"] == "i7 / 32G / 1T" and first["notes"] == "设计部主机"
    assert first["category"] == "" and first["brand"] == "" and first["model"] == ""
    attrs = parse_attributes(first)
    assert attrs == {
        "姓名": "张三", "配置": "i7 / 32G / 1T", "设备": "笔记本电脑",
        "已转到名下资产": "是", "主机SN码": "HOST-001", "显示屏": "AOC 27 英寸",
        "显示屏sn码": "DISPLAY-A01", "第二台显示屏": "无", "第二天显示屏sn码": "MON-A02",
        "是否加装过硬盘": "是，1TB", "柜子钥匙编号": "KEY-A-07", "备注": "设计部主机",
    }
    second_attrs = parse_attributes(by_sn["HOST-002"])
    assert second_attrs["第二台显示屏"] == "AOC 22 英寸"
    assert second_attrs["第二天显示屏sn码"] == "MON-B02"
    assert "柜子钥匙编号" not in second_attrs

    info = latest_import(db)
    assert info["rows"] == 2 and info["columns"] == 12
    assert info["code_column"] is None and info["code_mode"] == "generated"
    assert info["generated_codes"] == 2
    assert info["sn_column"] == "主机SN码"
    assert any("稳定自动编号" in warning for warning in info["warnings"])
    assert len({first["asset_code"], by_sn["HOST-002"]["asset_code"]}) == 2

    # All original fields are visible on the detail page and searchable.
    detail = admin.get(f"/assets/{first['id']}").get_data(as_text=True)
    for value in ("张三", "笔记本电脑", "AOC 27 英寸", "DISPLAY-A01", "MON-A02",
                  "是，1TB", "KEY-A-07", "设计部主机", "主机SN码", "第二天显示屏sn码"):
        assert value in detail
    found = admin.get("/assets", query_string={"q": "MON-B02"}).get_data(as_text=True)
    assert by_sn["HOST-002"]["asset_code"] in found
    assert first["asset_code"] not in found
    found = admin.get("/assets", query_string={"q": "张三"}).get_data(as_text=True)
    assert first["asset_code"] in found and by_sn["HOST-002"]["asset_code"] not in found

    # CSV keeps the stable 20 core columns, then appends non-core source fields.
    exported = admin.get("/assets/export.csv")
    assert exported.status_code == 200
    table = list(csv.reader(io.StringIO(exported.data.decode("utf-8-sig"))))
    header = table[0]
    assert header[:20] == [
        "资产编码", "SN（改名用）", "资产分类", "资产名称", "品牌", "规格型号", "配置", "资产状态",
        "使用人", "员工编号", "使用部门", "存放位置", "取得方式", "取得日期", "租赁起始日期",
        "租赁到期日期", "供应商", "采购单号", "数量", "备注",
    ]
    assert header[20:] == EXTRA_EXPORT_HEADERS
    assert {row[1] for row in table[1:]} == {"HOST-001", "HOST-002"}
    first_csv = next(row for row in table[1:] if row[1] == "HOST-001")
    second_csv = next(row for row in table[1:] if row[1] == "HOST-002")
    assert first_csv[0] == first["asset_code"] and first_csv[3] == "笔记本电脑"
    assert first_csv[6] == "i7 / 32G / 1T" and first_csv[8] == "张三" and first_csv[19] == "设计部主机"
    values = dict(zip(header, first_csv))
    assert values["已转到名下资产"] == "是"
    assert values["显示屏"] == "AOC 27 英寸"
    assert values["显示屏sn码"] == "DISPLAY-A01"
    assert values["第二台显示屏"] == "无"
    assert values["第二天显示屏sn码"] == "MON-A02"
    assert values["是否加装过硬盘"] == "是，1TB"
    assert values["柜子钥匙编号"] == "KEY-A-07"
    second_values = dict(zip(header, second_csv))
    assert second_values["第二台显示屏"] == "AOC 22 英寸"
    assert second_values["第二天显示屏sn码"] == "MON-B02"


def test_generated_codes_are_stable_across_merge_and_reorder(admin, db, tmp_path):
    first_rows = [personal_row("张三", "HOST-001"), personal_row("李四", "HOST-002")]
    response = post_import(admin, make_workbook(tmp_path, HEADERS, first_rows, name="v1.xlsx"), mode="merge")
    assert response.status_code == 200 and "导入成功" in response.get_data(as_text=True)
    original = {sn: row["asset_code"] for sn, row in assets_by_sn(db).items()}
    assert all(code.startswith("AUTO-SN-") for code in original.values())

    # byte-identical re-import, different filename: no duplicates, same code
    reimport = make_workbook(tmp_path, HEADERS, first_rows, name="v2-副本.xlsx")
    assert "导入成功" in post_import(admin, reimport, mode="merge").get_data(as_text=True)
    assert db.execute("SELECT COUNT(*) AS n FROM assets").fetchone()["n"] == 2
    assert {sn: row["asset_code"] for sn, row in assets_by_sn(db).items()} == original

    # changed remarks/display SN and reversed order still update the same rows
    changed_rows = [
        personal_row("李四", "HOST-002", **{"显示屏sn码": "DISPLAY-NEW-002"}),
        personal_row("张三", "HOST-001", **{"备注": "已更换显示器", "显示屏sn码": "DISPLAY-NEW-001"}),
    ]
    changed = make_workbook(tmp_path, HEADERS, changed_rows, name="v3.xlsx")
    assert "导入成功" in post_import(admin, changed, mode="merge").get_data(as_text=True)
    assert db.execute("SELECT COUNT(*) AS n FROM assets").fetchone()["n"] == 2
    by_sn = assets_by_sn(db)
    assert {sn: row["asset_code"] for sn, row in by_sn.items()} == original
    assert by_sn["HOST-001"]["notes"] == "已更换显示器"
    assert parse_attributes(by_sn["HOST-001"])["显示屏sn码"] == "DISPLAY-NEW-001"
    assert parse_attributes(by_sn["HOST-002"])["显示屏sn码"] == "DISPLAY-NEW-002"

    # a new host SN gets a new code; existing codes remain untouched
    extended_rows = changed_rows + [personal_row("王五", "HOST-003", **{"配置": "i5 / 16G"}),
                                    personal_row("张三", "HOST-001", **{"备注": "重复的同一行"})]
    # Last row has the same host SN but different remarks -> a conflict, not silently merged.
    conflict = make_workbook(tmp_path, HEADERS, extended_rows, name="v4-conflict.xlsx")
    failed = post_import(admin, conflict, mode="merge").get_data(as_text=True)
    assert "导入失败" in failed and "重复的主机 SN" in failed
    assert db.execute("SELECT COUNT(*) AS n FROM assets").fetchone()["n"] == 2
    assert {sn: row["asset_code"] for sn, row in assets_by_sn(db).items()} == original

    extended_rows[-1] = personal_row("张三", "HOST-001", **{"备注": "已更换显示器", "显示屏sn码": "DISPLAY-NEW-001"})
    extended = make_workbook(tmp_path, HEADERS, extended_rows, name="v4.xlsx")
    assert "导入成功" in post_import(admin, extended, mode="merge").get_data(as_text=True)
    by_sn = assets_by_sn(db)
    assert set(by_sn) == {"HOST-001", "HOST-002", "HOST-003"}
    assert by_sn["HOST-001"]["asset_code"] == original["HOST-001"]
    assert by_sn["HOST-002"]["asset_code"] == original["HOST-002"]
    assert by_sn["HOST-003"]["asset_code"].startswith("AUTO-SN-")
    assert by_sn["HOST-003"]["asset_code"] not in original.values()
    assert any("跳过 1 行完全重复" in warning for warning in latest_import(db)["warnings"])

    # replace is still atomic and uses the same deterministic code for the same SN
    replacement = [personal_row("王五", "HOST-003", **{"配置": "i5 / 16G"})]
    assert "导入成功" in post_import(
        admin, make_workbook(tmp_path, HEADERS, replacement, name="v5.xlsx"), mode="replace"
    ).get_data(as_text=True)
    assert list(assets_by_sn(db)) == ["HOST-003"]
    assert assets_by_sn(db)["HOST-003"]["asset_code"] == by_sn["HOST-003"]["asset_code"]


def test_conflicting_duplicate_host_sn_is_case_insensitive_and_atomic(admin, db, tmp_path):
    good = make_workbook(tmp_path, HEADERS, [
        personal_row("张三", "HOST-001"), personal_row("李四", "HOST-002"),
    ], name="good.xlsx")
    assert "导入成功" in post_import(admin, good, mode="merge").get_data(as_text=True)
    before = [(r["id"], r["asset_code"], r["sn"], r["attributes"]) for r in db.execute("SELECT * FROM assets ORDER BY id")]

    bad = make_workbook(tmp_path, HEADERS, [
        personal_row("新人", "HOST-NEW-1"),
        personal_row("张三", "HOST-DUP-CASE", **{"备注": "第一行备注"}),
        personal_row("李四", "host-dup-case", **{"备注": "同一主机、不同备注"}),
        personal_row("另一个新人", "HOST-NEW-2"),
    ], name="bad.xlsx")
    response = post_import(admin, bad, mode="merge")
    assert "导入失败" in response.get_data(as_text=True)
    assert "重复的主机 SN" in response.get_data(as_text=True)
    after = [(r["id"], r["asset_code"], r["sn"], r["attributes"]) for r in db.execute("SELECT * FROM assets ORDER BY id")]
    assert after == before

    exact_dups = make_workbook(tmp_path, HEADERS, [
        personal_row("周七", "HOST-DUP"), personal_row("周七", "HOST-DUP"), [None] * len(HEADERS),
    ], name="dups.xlsx")
    assert "导入成功" in post_import(admin, exact_dups, mode="merge").get_data(as_text=True)
    row = db.execute("SELECT * FROM assets WHERE sn='HOST-DUP'").fetchone()
    assert row is not None and row["asset_code"].startswith("AUTO-SN-")
    assert db.execute("SELECT COUNT(*) AS n FROM assets WHERE sn='HOST-DUP'").fetchone()["n"] == 1
    assert any("跳过 1 行完全重复" in warning for warning in latest_import(db)["warnings"])


def test_explicit_sn_column_and_alias_updates_from_edit(admin, db, tmp_path):
    rows = [personal_row("张三", "HOST-001", **{"显示屏sn码": "DISPLAY-USE-001"}),
            personal_row("李四", "HOST-002", **{"显示屏sn码": "DISPLAY-USE-002"})]
    path = make_workbook(tmp_path, HEADERS, rows, name="personal.xlsx")
    assert "导入成功" in post_import(admin, path, sn_column="显示屏sn码").get_data(as_text=True)
    by_sn = assets_by_sn(db)
    assert set(by_sn) == {"DISPLAY-USE-001", "DISPLAY-USE-002"}
    assert by_sn["DISPLAY-USE-001"]["holder"] == "张三"
    info = latest_import(db)
    assert info["sn_column"] == "显示屏sn码" and info["code_column"] is None
    assert any("按指定使用「显示屏sn码」" in warning for warning in info["warnings"])

    asset = by_sn["DISPLAY-USE-001"]
    form = {field: "" if asset[field] is None else str(asset[field]) for field in ASSET_FIELDS}
    form.update(holder="王五", name="台式工作站", config="新配置", notes="更新后的备注")
    save_asset(db, form, asset_id=asset["id"], actor_id=1, actor_name="admin")
    updated = db.execute("SELECT * FROM assets WHERE id=?", (asset["id"],)).fetchone()
    assert updated["holder"] == "王五" and updated["name"] == "台式工作站"
    assert updated["config"] == "新配置" and updated["notes"] == "更新后的备注"
    attrs = parse_attributes(updated)
    assert attrs["姓名"] == "王五" and "使用人" not in attrs
    assert attrs["设备"] == "台式工作站" and "资产名称" not in attrs
    assert attrs["配置"] == "新配置" and attrs["备注"] == "更新后的备注"
    # unrelated raw fields are preserved
    assert attrs["显示屏sn码"] == "DISPLAY-USE-001"
    assert attrs["显示屏"] == "AOC 24 英寸" and attrs["柜子钥匙编号"] == "K-101"


def test_header_detection_supports_title_noise_and_lowercase_host_sn(tmp_path):
    from openpyxl import Workbook
    from assetcore.assets import import_excel
    from assetcore.db import connect, init_db

    # Title row mentions one known field only; it must not be mistaken for the header.
    headers = ["姓名", "配置", "设备", "主机sn码", "显示屏sn码", "备注"]
    wb = Workbook()
    ws = wb.active
    ws.title = "个人设备"
    ws.append(["个人设备登记表", "备注：内部资料"])
    ws.append([None, None])
    ws.append(["本页仅登记个人领用设备"])
    ws.append(headers)
    ws.append(["赵六", "16G", "笔记本", "HOST-LOWER-1", "DISPLAY-LOWER-1", "正常"])
    path = tmp_path / "lowercase.xlsx"
    wb.save(path)
    db_path = tmp_path / "new.sqlite3"
    init_db(db_path)
    conn = connect(db_path)
    try:
        report = import_excel(conn, path, filename="lowercase.xlsx", mode="replace")
        assert report["rows"] == 1 and report["columns"] == 6
        assert report["code_mode"] == "generated" and report["code_column"] is None
        assert report["sn_column"] == "主机sn码"
        row = conn.execute("SELECT * FROM assets").fetchone()
        assert row["asset_code"].startswith("AUTO-SN-")
        assert row["sn"] == "HOST-LOWER-1" and row["holder"] == "赵六" and row["name"] == "笔记本"
        attrs = json.loads(row["attributes"])
        assert attrs["显示屏sn码"] == "DISPLAY-LOWER-1" and attrs["备注"] == "正常"
    finally:
        conn.close()
