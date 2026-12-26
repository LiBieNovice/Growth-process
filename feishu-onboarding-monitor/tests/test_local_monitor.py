# -*- coding: utf-8 -*-
"""本地导出文件模式离线测试：python -m unittest discover -s tests -v"""
import contextlib
import datetime as dt
import io
import json
import logging
import os
import sys
import unittest
import uuid
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import local_monitor  # noqa: E402
import monitor  # noqa: E402

TEST_TMP_ROOT = ROOT / ".test_tmp"
TEST_TMP_ROOT.mkdir(exist_ok=True)


class _TmpDir:
    def __init__(self):
        self.path = TEST_TMP_ROOT / ("l_" + uuid.uuid4().hex[:12])
        self.path.mkdir(parents=True, exist_ok=True)

    def __enter__(self):
        return self.path

    def __exit__(self, *exc):
        root_abs = self.path.resolve()
        for h in list(monitor.LOG.handlers):
            if isinstance(h, logging.FileHandler):
                try:
                    if Path(h.baseFilename).resolve().is_relative_to(root_abs):
                        monitor.LOG.removeHandler(h)
                        h.close()
                except Exception:
                    pass
        try:
            children = sorted(self.path.rglob("*"), key=lambda p: len(p.parts), reverse=True)
        except OSError:
            children = []
        for child in children:
            try:
                if child.is_dir() and not child.is_symlink():
                    child.rmdir()
                else:
                    child.unlink()
            except OSError:
                pass
        try:
            self.path.rmdir()
        except OSError:
            pass
        return False


class _S(str):
    """标记为 sharedStrings 里的字符串。"""


def _col(n):
    s = ""
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _xml_escape(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def write_xlsx(path, sheets):
    """生成最小 xlsx 供读取测试：sheets = [(name, rows, state), ...]。"""
    shared = []
    shared_idx = {}
    sheet_xmls = []
    for _, rows, _ in sheets:
        row_xmls = []
        for rno, row in enumerate(rows, 1):
            cell_xmls = []
            for cno, val in enumerate(row, 1):
                if val is None:
                    continue
                ref = f"{_col(cno)}{rno}"
                if isinstance(val, _S):
                    word = str(val)
                    if word not in shared_idx:
                        shared_idx[word] = len(shared)
                        shared.append(word)
                    cell_xmls.append(f'<c r="{ref}" t="s"><v>{shared_idx[word]}</v></c>')
                elif isinstance(val, (int, float)) and not isinstance(val, bool):
                    cell_xmls.append(f'<c r="{ref}"><v>{val}</v></c>')
                else:
                    cell_xmls.append(f'<c r="{ref}" t="inlineStr"><is><t>{_xml_escape(val)}</t></is></c>')
            row_xmls.append(f'<row r="{rno}">' + "".join(cell_xmls) + "</row>")
        sheet_xmls.append(
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
            + "".join(row_xmls) + "</sheetData></worksheet>"
        )

    sheet_tags = []
    rel_tags = []
    for i, (name, _, state) in enumerate(sheets, 1):
        st = f' state="{state}"' if state else ""
        sheet_tags.append(f'<sheet name="{_xml_escape(name)}" sheetId="{i}"{st} r:id="rId{i}"/>')
        rel_tags.append(
            f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{i}.xml"/>'
        )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
        + "".join(sheet_tags) + "</sheets></workbook>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(rel_tags) + "</Relationships>"
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("xl/workbook.xml", workbook)
        z.writestr("xl/_rels/workbook.xml.rels", rels)
        for i, xml in enumerate(sheet_xmls, 1):
            z.writestr(f"xl/worksheets/sheet{i}.xml", xml)
        if shared:
            items = "".join(f"<si><t>{_xml_escape(w)}</t></si>" for w in shared)
            z.writestr(
                "xl/sharedStrings.xml",
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">' + items + "</sst>",
            )


def _excel_serial(d):
    return (d - dt.date(1899, 12, 30)).days


HEADER = ["序号", "姓名", "人选状态", "联系电话", "预计入场日期", "管线", "岗位名称", "方向", "岗位类型"]


class LocalFileReadTests(unittest.TestCase):
    def test_xlsx_named_sheet_shared_inline_numeric_date(self):
        with _TmpDir() as tmp:
            p = tmp / "人员名单.xlsx"
            sheet1 = [HEADER, [1, "失效的人", "失效", "13800000000", dt.date(2026, 12, 24).isoformat(), "A", "岗位X", "方向", "类型"]]
            sheet2 = [
                ["项目人员名单（示例标题行）"],
                HEADER,
                [55, _S("张三"), _S("待入场"), _S("13800001111"), _excel_serial(dt.date(2026, 12, 24)), "A", _S("3D场景"), "美术", "全职"],
                [56, "李四", "已入场", "13800002222", "2026/12/23", "A", "角色原画", "美术", "全职"],
            ]
            write_xlsx(p, [("归档名单", sheet1, ""), ("人员名单", sheet2, ""), ("隐藏表", [], "hidden")])
            grid = local_monitor.read_xlsx_grid(p, "人员名单")
            people = local_monitor.rows_from_grid(grid, local_monitor.DEFAULT_LOCAL_COLUMNS, dt.date(2026, 12, 23))
            self.assertEqual(len(people), 2)
            self.assertEqual(people[0]["name"], "张三")
            self.assertEqual(people[0]["date"], "2026-12-24")
            self.assertEqual(people[0]["status"], "待入场")
            self.assertEqual(people[0]["position"], "3D场景")
            self.assertEqual(people[1]["date"], "2026-12-23")
            # 默认选第一个可见工作表，跳过隐藏表
            grid_default = local_monitor.read_xlsx_grid(p, "")
            self.assertEqual(local_monitor.rows_from_grid(grid_default, local_monitor.DEFAULT_LOCAL_COLUMNS, dt.date(2026, 12, 23))[0]["name"], "失效的人")
            # 缺少指定工作表给出明确错误
            with self.assertRaises(monitor.ConfigError):
                local_monitor.read_xlsx_grid(p, "不存在的表")
            # 手机号只进哈希，不写进记录
            self.assertNotIn("phone", people[0])
            self.assertNotIn("13800001111", json.dumps(people, ensure_ascii=False))

    def test_csv_bom_and_gb18030_and_title_rows(self):
        with _TmpDir() as tmp:
            csv_text = "示例项目-人员名单\n" + ",".join(HEADER) + "\n" + "55,王五,待入场,13900001234,2026/12/25,A,3D动作,美术,全职\n56,赵六,offer中,,,A,场景地编,美术,全职\n"
            p1 = tmp / "a.csv"
            p1.write_text(csv_text, encoding="utf-8-sig")
            people = local_monitor.rows_from_grid(local_monitor.read_csv_grid(p1), local_monitor.DEFAULT_LOCAL_COLUMNS, dt.date(2026, 12, 23))
            self.assertEqual([x["name"] for x in people], ["王五", "赵六"])
            self.assertEqual(people[0]["date"], "2026-12-25")
            self.assertEqual(people[1]["date"], "")
            p2 = tmp / "b.csv"
            p2.write_bytes(csv_text.encode("gb18030"))
            people2 = local_monitor.rows_from_grid(local_monitor.read_csv_grid(p2), local_monitor.DEFAULT_LOCAL_COLUMNS, dt.date(2026, 12, 23))
            self.assertEqual([x["name"] for x in people2], ["王五", "赵六"])

    def test_parse_local_date_variants(self):
        today = dt.date(2026, 12, 23)
        self.assertEqual(local_monitor.parse_local_date("2026-12-25T00:00:00", today), "2026-12-25")
        self.assertEqual(local_monitor.parse_local_date("2026/12/25", today), "2026-12-25")
        self.assertEqual(local_monitor.parse_local_date(str(_excel_serial(dt.date(2026, 12, 25))), today), "2026-12-25")
        self.assertEqual(local_monitor.parse_local_date("20261225", today), "2026-12-25")
        self.assertEqual(local_monitor.parse_local_date("12-25", today), "2026-12-25")
        self.assertEqual(local_monitor.parse_local_date("", today), "")
        self.assertEqual(local_monitor.parse_local_date("无", today), "")
        # 原有 API 模式也支持纯数字 YYYYMMDD
        self.assertEqual(monitor.normalize_date(20261225, today), "2026-12-25")
        self.assertEqual(monitor.normalize_date(20261332, today), "")
        # 11 位数字仍按秒级时间戳处理，不受 8 位 YYYYMMDD 逻辑影响
        self.assertTrue(monitor.normalize_date(13800001111, today).startswith("2407-"))

    def test_resolve_latest_file_skips_excel_lock_and_other_files(self):
        with _TmpDir() as tmp:
            old = tmp / "示例项目-人员名单_old.xlsx"
            new = tmp / "示例项目-人员名单_new.csv"
            lock = tmp / "~$示例项目-人员名单_new.xlsx"
            other = tmp / "其他表.xlsx"
            for p in (old, new, lock, other):
                p.write_text("x", encoding="utf-8")
            os.utime(old, (1000, 1000))
            os.utime(new, (3000, 3000))
            os.utime(lock, (4000, 4000))
            os.utime(other, (5000, 5000))
            base = {
                "_base_dir": tmp, "local_file": "", "local_dir": str(tmp),
                "file_pattern": "示例项目-人员名单*",
            }
            self.assertEqual(local_monitor.resolve_input_file(base).name, new.name)
            # 显式 local_file 优先
            base["local_file"] = old.name
            self.assertEqual(local_monitor.resolve_input_file(base).name, old.name)
            # 空目录/无匹配
            base2 = dict(base, local_file="", file_pattern="不存在*")
            with self.assertRaises(monitor.ConfigError):
                local_monitor.resolve_input_file(base2)

    def test_bad_xlsx_raises_monitor_error(self):
        with _TmpDir() as tmp:
            p = tmp / "bad.xlsx"
            p.write_bytes(b"not a zip")
            with self.assertRaises(monitor.MonitorError):
                local_monitor.read_xlsx_grid(p)

    def test_missing_date_column_raises_clear_config_error(self):
        grid = [
            ["姓名", "人选状态", "岗位名称"],
            ["张三", "待入场", "3D场景"],
        ]
        with self.assertRaises(monitor.ConfigError) as ctx:
            local_monitor.rows_from_grid(grid, local_monitor.DEFAULT_LOCAL_COLUMNS, dt.date(2026, 12, 23))
        self.assertIn("预计入场日期", str(ctx.exception))
        self.assertIn("columns.date", str(ctx.exception))


class ReminderLogicTests(unittest.TestCase):
    TODAY = dt.date(2026, 12, 23)  # Wednesday

    def _people(self):
        def p(name, date, status="待入场", position="3D场景", key=None):
            return {"key": key or "k-" + name, "name": name, "date": date, "status": status, "position": position, "department": "", "employee_id": ""}
        return [
            p("周一已入场", "2026-12-21", "已入场"),
            p("周二已入场", "2026-12-22", "已入场"),
            p("今日入职", "2026-12-23"),
            p("明日甲", "2026-12-24"),
            p("明日乙", "2026-12-24"),
            p("周日入职", "2026-12-27"),
            p("下周一", "2026-12-28"),
            p("下周日前", "2026-12-20"),
            p("未定日期", ""),
            p("offer中", "", "offer中"),
            p("待定日期", "待定", "待入场"),
        ]

    def test_week_bounds_monday_and_sunday(self):
        ws, we = local_monitor.week_bounds(self.TODAY)
        self.assertEqual((ws.isoformat(), we.isoformat()), ("2026-12-21", "2026-12-27"))
        ws2, we2 = local_monitor.week_bounds(self.TODAY, "sunday")
        self.assertEqual((ws2.isoformat(), we2.isoformat()), ("2026-12-20", "2026-12-26"))
        ws3, we3 = local_monitor.week_bounds(dt.date(2026, 12, 27), "monday")
        self.assertEqual((ws3.isoformat(), we3.isoformat()), ("2026-12-21", "2026-12-27"))
        with self.assertRaises(monitor.ConfigError):
            local_monitor.week_bounds(self.TODAY, "friday")

    def test_advance_tomorrow_and_weekly_digest(self):
        rules = dict(local_monitor.DEFAULT_LOCAL_RULES)
        due = local_monitor.compute_due(self._people(), {}, self.TODAY, rules)
        self.assertEqual([p["name"] for p in due["advance"]], ["明日甲", "明日乙"])
        self.assertEqual([p["name"] for p in due["weekly_all"]], ["周一已入场", "周二已入场", "今日入职", "明日甲", "明日乙", "周日入职"])
        self.assertTrue(due["weekly_due"])
        msg = local_monitor.compose_message(due, self.TODAY, rules)
        self.assertIn("明日入职（2026-12-24，提前 1 天）：2 人", msg["text"])
        self.assertIn("本周入职（2026-12-21 ~ 2026-12-27）：共 6 人", msg["text"])
        self.assertIn("明日甲", msg["toast_body"])
        self.assertNotIn("下周一", msg["text"])
        self.assertNotIn("未定日期", msg["text"])

    def test_state_dedupes_same_day_and_new_advance_still_notifies(self):
        rules = dict(local_monitor.DEFAULT_LOCAL_RULES)
        people = self._people()
        due = local_monitor.compute_due(people, {}, self.TODAY, rules)
        state = local_monitor.commit_state({}, self.TODAY, due, True, Path("x.xlsx"))
        self.assertEqual(state["weekly_digest_date"], "2026-12-23")
        self.assertEqual(len(state["advance_notified"]), 2)

        # 同一天再次运行：不重复提醒
        due2 = local_monitor.compute_due(people, state, self.TODAY, rules)
        self.assertEqual(due2["advance"], [])
        self.assertFalse(due2["weekly_due"])

        # 同一天名单新增一位明天入职的人：只发这位的提前提醒（本周摘要今天已发）
        extra = {"key": "k-明日丙", "name": "明日丙", "date": "2026-12-24", "status": "待入场", "position": "角色原画", "department": "", "employee_id": ""}
        due3 = local_monitor.compute_due(people + [extra], state, self.TODAY, rules)
        self.assertEqual([p["name"] for p in due3["advance"]], ["明日丙"])
        self.assertFalse(due3["weekly_due"])
        msg = local_monitor.compose_message(dict(due3, weekly_due=False), self.TODAY, rules)
        self.assertIn("明日丙", msg["text"])
        self.assertNotIn("本周入职", msg["text"])

        # 第二天：摘要会再次发送，提前提醒针对 12/25
        next_day = dt.date(2026, 12, 24)
        people2 = people + [extra, {"key": "k-后天", "name": "后天入职", "date": "2026-12-25", "status": "待入场", "position": "", "department": "", "employee_id": ""}]
        due4 = local_monitor.compute_due(people2, state, next_day, rules)
        self.assertTrue(due4["weekly_due"])
        self.assertEqual([p["name"] for p in due4["advance"]], ["后天入职"])

    def test_advance_next_week_still_reminded_even_if_outside_current_week(self):
        # 周日当天看明天（下周一），提前 1 天提醒仍然要发；本周摘要不含下周一
        rules = dict(local_monitor.DEFAULT_LOCAL_RULES)
        sunday = dt.date(2026, 12, 27)
        due = local_monitor.compute_due(self._people(), {}, sunday, rules)
        self.assertEqual([p["name"] for p in due["advance"]], ["下周一"])
        self.assertNotIn("下周一", [p["name"] for p in due["weekly_all"]])

    def test_status_filter_and_toggles(self):
        rules = dict(local_monitor.DEFAULT_LOCAL_RULES, include_statuses=["待入场"])
        due = local_monitor.compute_due(self._people(), {}, self.TODAY, rules)
        self.assertEqual([p["name"] for p in due["weekly_all"]], ["今日入职", "明日甲", "明日乙", "周日入职"])
        self.assertEqual([p["name"] for p in due["advance"]], ["明日甲", "明日乙"])

        rules_only_digest = dict(local_monitor.DEFAULT_LOCAL_RULES, remind_day_before=False)
        due2 = local_monitor.compute_due(self._people(), {}, self.TODAY, rules_only_digest)
        self.assertEqual(due2["advance"], [])
        self.assertTrue(due2["weekly_due"])

        rules_only_advance = dict(local_monitor.DEFAULT_LOCAL_RULES, weekly_digest=False)
        due3 = local_monitor.compute_due(self._people(), {}, self.TODAY, rules_only_advance)
        self.assertEqual(len(due3["advance"]), 2)
        self.assertFalse(due3["weekly_due"])
        self.assertEqual(due3["weekly_all"], [])

    def test_empty_week_message_only_when_enabled(self):
        rules = dict(local_monitor.DEFAULT_LOCAL_RULES)
        due = local_monitor.compute_due([], {}, self.TODAY, rules)
        self.assertEqual(due["weekly_all"], [])
        self.assertTrue(due["weekly_due"])
        msg = local_monitor.compose_message(due, self.TODAY, rules)
        self.assertIn("共 0 人", msg["text"])
        self.assertIn("本周暂无入职安排", msg["text"])

    def test_example_config_is_valid_and_defaults_to_daily_digest(self):
        with (ROOT / "local_config.example.json").open(encoding="utf-8") as f:
            raw = json.load(f)
        self.assertTrue(raw["rules"]["remind_day_before"])
        self.assertTrue(raw["rules"]["weekly_digest"])
        self.assertTrue(raw["rules"]["notify_when_no_onboarding"])
        self.assertEqual(raw["rules"]["week_start"], "monday")
        self.assertTrue(local_monitor.DEFAULT_LOCAL_RULES["notify_when_no_onboarding"])


class LocalCliTests(unittest.TestCase):
    TODAY = "2026-12-23"

    def _write_csv(self, path, rows):
        lines = [",".join(HEADER)]
        for r in rows:
            lines.append(",".join(str(x) for x in r))
        path.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")

    def _write_cfg(self, tmp, csv_path, **overrides):
        cfg = {
            "local_file": str(csv_path),
            "local_dir": str(tmp),
            "file_pattern": "*.csv",
            "sheet_name": "",
            "columns": {},
            "rules": {"remind_day_before": True, "weekly_digest": True, "week_start": "monday", "include_statuses": [], "notify_when_no_onboarding": False},
            "notify": {"desktop": False, "feishu_webhook": "", "feishu_secret": ""},
            "state_file": str(tmp / "state.local.json"),
            "log_file": str(tmp / "logs" / "local_monitor.log"),
        }
        cfg.update(overrides)
        p = tmp / "local_config.json"
        p.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        return p

    def test_cli_dry_run_show_rows_does_not_write_state(self):
        with _TmpDir() as tmp:
            csv_path = tmp / "名单.csv"
            self._write_csv(csv_path, [
                [1, "张三", "待入场", "13800001111", "2026/12/24", "A", "3D场景", "美术", "全职"],
                [2, "李四", "待入场", "13800002222", "2026/12/25", "A", "动作", "美术", "全职"],
            ])
            cfg = self._write_cfg(tmp, csv_path)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = local_monitor.main(["--config", str(cfg), "--dry-run", "--show-rows", "--as-of", self.TODAY])
            self.assertEqual(rc, 0)
            txt = out.getvalue()
            self.assertIn("解析到 2 人", txt)
            self.assertIn("张三", txt)
            self.assertIn("明日入职（2026-12-24，提前 1 天）：1 人", txt)
            self.assertIn("本周入职（2026-12-21 ~ 2026-12-27）：共 2 人", txt)
            self.assertNotIn("13800001111", txt)
            self.assertFalse((tmp / "state.local.json").exists())

    def test_cli_sends_once_and_commits_state_then_respects_dedupe(self):
        with _TmpDir() as tmp:
            csv_path = tmp / "名单.csv"
            self._write_csv(csv_path, [[1, "张三", "待入场", "13800001111", "2026/12/24", "A", "3D场景", "美术", "全职"]])
            cfg = self._write_cfg(tmp, csv_path)
            calls = []

            def fake_dispatch(c, msg):
                calls.append(msg)
                return 1, []

            with mock.patch.object(local_monitor.monitor, "dispatch_notifications", side_effect=fake_dispatch):
                with contextlib.redirect_stdout(io.StringIO()):
                    rc = local_monitor.main(["--config", str(cfg), "--as-of", self.TODAY])
                    self.assertEqual(rc, 0)
                    self.assertEqual(len(calls), 1)
                    self.assertIn("张三", calls[0]["text"])
                    state = json.loads((tmp / "state.local.json").read_text(encoding="utf-8"))
                    self.assertEqual(state["weekly_digest_date"], "2026-12-23")
                    self.assertEqual(len(state["advance_notified"]), 1)

                    # 同一天再次运行：没有新内容，不再发送
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        rc2 = local_monitor.main(["--config", str(cfg), "--as-of", self.TODAY])
                    self.assertEqual(rc2, 0)
                    self.assertEqual(len(calls), 1)
                    self.assertIn("没有需要提醒的新内容", out.getvalue())

                    # 同一天新增一位明天入职：只发新增者的提前提醒，不重发本周摘要
                    self._write_csv(csv_path, [
                        [1, "张三", "待入场", "13800001111", "2026/12/24", "A", "3D场景", "美术", "全职"],
                        [2, "王五", "待入场", "13800003333", "2026/12/24", "A", "角色原画", "美术", "全职"],
                    ])
                    with contextlib.redirect_stdout(io.StringIO()):
                        rc3 = local_monitor.main(["--config", str(cfg), "--as-of", self.TODAY])
                    self.assertEqual(rc3, 0)
                    self.assertEqual(len(calls), 2)
                    self.assertIn("王五", calls[1]["text"])
                    self.assertNotIn("张三", calls[1]["text"])
                    self.assertNotIn("本周入职", calls[1]["text"])

    def test_cli_only_advance_or_only_weekly_toggles(self):
        with _TmpDir() as tmp:
            csv_path = tmp / "名单.csv"
            self._write_csv(csv_path, [[1, "张三", "待入场", "", "2026/12/25", "A", "3D场景", "美术", "全职"]])
            # 今天 12/23，没有明日入职；关闭周摘要 => 不发通知
            cfg = self._write_cfg(tmp, csv_path, rules={"remind_day_before": True, "weekly_digest": False, "week_start": "monday", "include_statuses": [], "notify_when_no_onboarding": False})
            calls = []
            with mock.patch.object(local_monitor.monitor, "dispatch_notifications", side_effect=lambda c, m: (calls.append(m) or (1, []))):
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(local_monitor.main(["--config", str(cfg), "--as-of", self.TODAY]), 0)
                self.assertEqual(calls, [])
                # 12/24 查看：12/25 的人提前 1 天提醒
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(local_monitor.main(["--config", str(cfg), "--as-of", "2026-12-24"]), 0)
                self.assertEqual(len(calls), 1)
                self.assertIn("明日入职（2026-12-25，提前 1 天）：1 人", calls[0]["text"])
                self.assertNotIn("本周入职", calls[0]["text"])

    def test_cli_notify_when_no_onboarding(self):
        with _TmpDir() as tmp:
            csv_path = tmp / "名单.csv"
            self._write_csv(csv_path, [[1, "张三", "待入场", "", "2027/01/05", "A", "3D场景", "美术", "全职"]])
            cfg = self._write_cfg(tmp, csv_path, rules={"remind_day_before": True, "weekly_digest": True, "week_start": "monday", "include_statuses": [], "notify_when_no_onboarding": True})
            calls = []
            with mock.patch.object(local_monitor.monitor, "dispatch_notifications", side_effect=lambda c, m: (calls.append(m) or (1, []))):
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(local_monitor.main(["--config", str(cfg), "--as-of", self.TODAY]), 0)
            self.assertEqual(len(calls), 1)
            self.assertIn("共 0 人", calls[0]["text"])
            self.assertIn("本周暂无入职安排", calls[0]["text"])

    def test_cli_force_weekly_resends_count_and_dates_popup(self):
        with _TmpDir() as tmp:
            csv_path = tmp / "名单.csv"
            self._write_csv(csv_path, [[1, "张三", "待入场", "13800001111", "2026/12/24", "A", "3D场景", "美术", "全职"]])
            cfg = self._write_cfg(tmp, csv_path)
            calls = []
            with mock.patch.object(local_monitor.monitor, "dispatch_notifications", side_effect=lambda c, m: (calls.append(m) or (1, []))):
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(local_monitor.main(["--config", str(cfg), "--as-of", self.TODAY]), 0)
                self.assertEqual(len(calls), 1)
                # 同一天普通运行会去重；--force-weekly 应忽略今天的已发送标记，再次弹出本周摘要
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(local_monitor.main(["--config", str(cfg), "--as-of", self.TODAY, "--force-weekly"]), 0)
                self.assertEqual(len(calls), 2)
                msg = calls[1]
                self.assertIn("本周入职 1 人", msg["toast_title"])
                self.assertIn("本周(12/21-12/27)入职 1 人", msg["toast_body"])
                self.assertIn("12-24（周四）：张三", msg["toast_body"])
                self.assertNotIn("明日入职", msg["text"])  # 提前提醒已发送过，不重复
                state = json.loads((tmp / "state.local.json").read_text(encoding="utf-8"))
                self.assertEqual(state["weekly_digest_date"], self.TODAY)

    def test_cli_missing_file_returns_1_and_notifies_webhook(self):
        with _TmpDir() as tmp:
            cfg = self._write_cfg(tmp, tmp / "不存在.csv", notify={"desktop": False, "feishu_webhook": "https://example.invalid/hook", "feishu_secret": ""})
            sent = []
            with mock.patch.object(local_monitor.monitor, "notify_feishu_webhook", side_effect=lambda url, text, secret="": sent.append((url, text, secret))):
                out = io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                    rc = local_monitor.main(["--config", str(cfg), "--as-of", self.TODAY])
            self.assertEqual(rc, 1)
            self.assertEqual(len(sent), 1)
            self.assertIn("运行失败", sent[0][1])
            self.assertIn("找不到本地名单文件", out.getvalue())


if __name__ == "__main__":
    unittest.main()
