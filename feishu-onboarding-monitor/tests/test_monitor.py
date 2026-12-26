# -*- coding: utf-8 -*-
"""离线单元测试：python -m unittest discover -s tests -v"""
import datetime as dt
import hashlib
import hmac
import base64
import json
import logging
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import monitor  # noqa: E402

# 系统临时目录在受限环境下可能不可写，测试临时文件统一放在项目目录下的 .test_tmp 中；
# 不用 tempfile.TemporaryDirectory，因为其创建的目录在部分受限环境下会被拒绝写入。
TEST_TMP_ROOT = ROOT / ".test_tmp"
TEST_TMP_ROOT.mkdir(exist_ok=True)


class _TmpDir:
    def __init__(self):
        self.path = TEST_TMP_ROOT / ("t_" + uuid.uuid4().hex[:12])
        self.path.mkdir(parents=True, exist_ok=True)

    def __enter__(self):
        return str(self.path)

    def __exit__(self, *exc):
        # 关掉指向本临时目录的日志句柄，否则 Windows 上文件被占用无法删除
        root_abs = self.path.resolve()
        for h in list(monitor.LOG.handlers):
            if isinstance(h, logging.FileHandler):
                try:
                    if Path(h.baseFilename).resolve().is_relative_to(root_abs):
                        monitor.LOG.removeHandler(h)
                        h.close()
                except Exception:
                    pass
        # 在 Windows 受限环境里 shutil.rmtree 直接删非空目录可能被拒绝；
        # 改为自底向上：先删文件，再逐层删空目录。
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


def make_tmpdir():
    return _TmpDir()


def make_cfg(**over):
    cfg = {
        "doc_url": "https://example.feishu.cn/sheets/FOO",
        "columns": dict(monitor.DEFAULT_COLUMNS),
        "rules": dict(monitor.DEFAULT_RULES),
        "notify": dict(monitor.DEFAULT_NOTIFY),
    }
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k].update(v)
        else:
            cfg[k] = v
    return cfg


class ParseUrlTests(unittest.TestCase):
    def test_sheets(self):
        r = monitor.parse_doc_url("https://acme.feishu.cn/sheets/AbC123?sheet=Sh1&from=x")
        self.assertEqual(r["kind"], "sheet")
        self.assertEqual(r["token"], "AbC123")
        self.assertEqual(r["query"]["sheet"], "Sh1")
        self.assertEqual(monitor.api_base_for_host(r["host"]), "https://open.feishu.cn/open-apis")

    def test_bitable(self):
        r = monitor.parse_doc_url("https://acme.feishu.cn/base/BizTok?table=tblXYZ&view=vew1")
        self.assertEqual(r["kind"], "bitable")
        self.assertEqual(r["token"], "BizTok")
        self.assertEqual(r["query"]["table"], "tblXYZ")
        self.assertEqual(r["query"]["view"], "vew1")

    def test_wiki_and_docx(self):
        self.assertEqual(monitor.parse_doc_url("https://acme.feishu.cn/wiki/Wik1?from=a")["kind"], "wiki")
        self.assertEqual(monitor.parse_doc_url("https://acme.feishu.cn/docx/Doc1")["kind"], "docx")

    def test_lark_host(self):
        r = monitor.parse_doc_url("https://acme.larksuite.com/sheets/XXX")
        self.assertEqual(monitor.api_base_for_host(r["host"]), "https://open.larksuite.com/open-apis")

    def test_invalid(self):
        for bad in ("", "not a url", "https://acme.feishu.cn/", "https://acme.feishu.cn/drive/folder/abc"):
            with self.assertRaises(monitor.ConfigError):
                monitor.parse_doc_url(bad)


class NormalizeTests(unittest.TestCase):
    def test_text_of(self):
        self.assertEqual(monitor.text_of(" 张三 "), "张三")
        self.assertEqual(monitor.text_of([{"type": "text", "text": "张"}, {"type": "text", "text": "三"}]), "张三")
        self.assertEqual(monitor.text_of([{"text": "A"}, {"text": "B"}]), "AB")
        self.assertEqual(monitor.text_of({"type": "text", "text": "x"}), "x")
        self.assertEqual(monitor.text_of([{"id": "ou_1", "name": "张三"}]), "张三")
        self.assertEqual(monitor.text_of([{"link": "https://a"}, {"link": "https://b"}]), "https://a, https://b")
        self.assertEqual(monitor.text_of({"value": [{"text": "公式结果"}]}), "公式结果")
        self.assertEqual(monitor.text_of(None), "")
        self.assertEqual(monitor.text_of(3.0), "3.0")

    def test_normalize_date(self):
        self.assertEqual(monitor.normalize_date("2026-12-23"), "2026-12-23")
        self.assertEqual(monitor.normalize_date("2026/1/5"), "2026-01-05")
        self.assertEqual(monitor.normalize_date("2026年1月5日"), "2026-01-05")
        self.assertEqual(monitor.normalize_date("2026-01-05 09:00:00"), "2026-01-05")
        self.assertEqual(monitor.normalize_date("20260105"), "2026-01-05")
        # 多维表格时间戳（毫秒/秒）
        ms = int(dt.datetime(2026, 12, 23, 8, 0).timestamp() * 1000)
        self.assertEqual(monitor.normalize_date(ms), "2026-12-23")
        self.assertEqual(monitor.normalize_date(ms / 1000), "2026-12-23")
        # Excel 序列号
        self.assertEqual(monitor.normalize_date(46379), "2026-12-23")
        # 无年份的月日：按今天所在年份补全
        self.assertEqual(monitor.normalize_date("12-23", today=dt.date(2026, 12, 1)), "2026-12-23")
        self.assertEqual(monitor.normalize_date("12/23", today=dt.date(2026, 12, 1)), "2026-12-23")
        self.assertEqual(monitor.normalize_date([{"text": "2026-12-23"}]), "2026-12-23")
        for bad in ("", None, "abc", "待定", "2026-13-40", True, 12, 0):
            self.assertEqual(monitor.normalize_date(bad), "", f"bad={bad!r}")

    def test_column_letter(self):
        self.assertEqual(monitor.column_letter(1), "A")
        self.assertEqual(monitor.column_letter(26), "Z")
        self.assertEqual(monitor.column_letter(27), "AA")
        self.assertEqual(monitor.column_letter(52), "AZ")


class RowsParsingTests(unittest.TestCase):
    today = dt.date(2026, 12, 23)

    def test_sheet_with_title_rows_and_unknown_dates(self):
        values = [
            ["2026 年入职登记表"],
            [],
            ["序号", "姓名", "部门", "岗位", "入职日期", "工号", "备注"],
            ["1", "张三", "研发部", "工程师", "2026/12/23 09:00", "E1001", ""],
            ["2", "李四", "产品部", "", "待定", "", "应届"],
            ["3", "", "", "", "", "", ""],
            ["4", "王五", "设计部", "设计师", "12月25日", "E1003", ""],
        ]
        rows = monitor.rows_from_sheet(values, monitor.DEFAULT_COLUMNS, self.today)
        self.assertEqual([r["name"] for r in rows], ["张三", "李四", "王五"])
        self.assertEqual(rows[0]["date"], "2026-12-23")
        self.assertEqual(rows[0]["key"], "eid:E1001")
        self.assertEqual(rows[1]["date"], "")
        self.assertEqual(rows[2]["date"], "2026-12-25")
        self.assertEqual(rows[2]["position"], "设计师")

    def test_sheet_without_employee_id_uses_fingerprint(self):
        cols = dict(monitor.DEFAULT_COLUMNS)
        values = [["姓名", "入职日期"], ["张三", "2026-12-23"]]
        rows = monitor.rows_from_sheet(values, cols, self.today)
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["key"].startswith("fp:"))
        # 同样数据再次解析 key 必须稳定
        rows2 = monitor.rows_from_sheet(values, cols, self.today)
        self.assertEqual(rows[0]["key"], rows2[0]["key"])

    def test_sheet_missing_header_raises(self):
        with self.assertRaises(monitor.FeishuError):
            monitor.rows_from_sheet([["a", "b"], ["c", "d"]], monitor.DEFAULT_COLUMNS, self.today)

    def test_bitable_formats(self):
        ts = int(dt.datetime(2026, 12, 25, 0, 0).timestamp() * 1000)
        records = [
            {"record_id": "rec1", "fields": {"姓名": [{"type": "text", "text": "张三"}], "入职日期": ts,
                                              "部门": "研发部", "岗位": [{"text": "工程师"}], "工号": "E1"}},
            {"record_id": "rec2", "fields": {"姓名": "", "入职日期": ts}},
            {"record_id": "rec3", "fields": {"姓名": "李四", "入职日期": None}},
        ]
        rows = monitor.rows_from_bitable(records, monitor.DEFAULT_COLUMNS, self.today)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["key"], "rec1")
        self.assertEqual(rows[0]["name"], "张三")
        self.assertEqual(rows[0]["date"], "2026-12-25")
        self.assertEqual(rows[0]["position"], "工程师")
        self.assertEqual(rows[1]["key"], "rec3")
        self.assertEqual(rows[1]["date"], "")

    def test_docx_blocks(self):
        blocks = [
            {"block_id": "page", "block_type": 1, "children": ["t1", "title"]},
            {"block_id": "title", "block_type": 2, "text": {"elements": [{"text_run": {"content": "入职名单"}}]}},
            {"block_id": "t1", "block_type": 31, "table": {"property": {"column_size": 3}, "cells": ["c1", "c2", "c3", "c4", "c5", "c6"]}},
            {"block_id": "c1", "block_type": 32, "children": ["x1"]},
            {"block_id": "x1", "block_type": 2, "text": {"elements": [{"text_run": {"content": "姓名"}}]}},
            {"block_id": "c2", "block_type": 32, "children": ["x2"]},
            {"block_id": "x2", "block_type": 2, "text": {"elements": [{"text_run": {"content": "入职日期"}}]}},
            {"block_id": "c3", "block_type": 32, "children": ["x3"]},
            {"block_id": "x3", "block_type": 2, "text": {"elements": [{"text_run": {"content": "部门"}}]}},
            {"block_id": "c4", "block_type": 32, "children": ["x4"]},
            {"block_id": "x4", "block_type": 2, "text": {"elements": [{"text_run": {"content": "张三"}}]}},
            {"block_id": "c5", "block_type": 32, "children": ["x5"]},
            {"block_id": "x5", "block_type": 2, "text": {"elements": [{"text_run": {"content": "2026-12-23"}}]}},
            {"block_id": "c6", "block_type": 32, "children": ["x6"]},
            {"block_id": "x6", "block_type": 2, "text": {"elements": [{"text_run": {"content": "研发部"}}]}},
        ]
        rows = monitor.rows_from_docx_blocks(blocks, monitor.DEFAULT_COLUMNS, self.today)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "张三")
        self.assertEqual(rows[0]["date"], "2026-12-23")
        self.assertEqual(rows[0]["department"], "研发部")


class EvaluateTests(unittest.TestCase):
    today = dt.date(2026, 12, 23)

    def person(self, key, date="", name="某人"):
        return monitor.make_person(key, name, date, "研发部", "工程师", "")

    def test_first_run_and_diff(self):
        cfg = make_cfg()
        ppl = [self.person("a", "2026-12-23"), self.person("b", "2026-12-20")]
        empty_state = {}
        rep = monitor.evaluate(ppl, empty_state, self.today, cfg)
        self.assertEqual(len(rep["new"]), 2)  # 空状态时全部算新增（由 baseline 逻辑拦截）
        self.assertEqual([p["key"] for p in rep["due"]], ["a"])

        state = monitor.commit_state({}, ppl, "2026-12-22", rep["due"])
        # 第二天：a 已提醒过，b 超过日期，无提醒
        rep2 = monitor.evaluate(ppl, state, self.today, cfg)
        self.assertEqual(rep2["new"], [])
        self.assertEqual(rep2["due"], [])

    def test_new_row_added_gets_notified_once(self):
        cfg = make_cfg()
        old = [self.person("a", "2026-12-01")]
        state = monitor.commit_state({}, old, "2026-12-01", [])
        people = old + [self.person("c", "2026-12-28", "新人")]
        rep = monitor.evaluate(people, state, self.today, cfg)
        self.assertEqual([p["key"] for p in rep["new"]], ["c"])
        self.assertEqual(rep["due"], [])
        state2 = monitor.commit_state(state, people, "2026-12-23", rep["due"])
        rep2 = monitor.evaluate(people, state2, self.today, cfg)
        self.assertEqual(rep2["new"], [])

    def test_same_person_new_record_key_counts_as_new(self):
        cfg = make_cfg()
        old = [self.person("fp1", "2026-12-23", "张三")]
        state = monitor.commit_state({}, old, "2026-12-22", [])
        people = [self.person("fp2", "2026-12-23", "张三")]  # 记录被重建，key 变了
        rep = monitor.evaluate(people, state, self.today, cfg)
        self.assertEqual([p["key"] for p in rep["new"]], ["fp2"])

    def test_upcoming_days_and_once_only(self):
        cfg = make_cfg(rules={"upcoming_days": 3})
        people = [self.person("a", "2026-12-23"), self.person("b", "2026-12-26"), self.person("c", "2026-12-27")]
        state = monitor.commit_state({}, people, "2026-12-20", [])
        rep = monitor.evaluate(people, state, self.today, cfg)
        self.assertEqual(sorted(p["key"] for p in rep["due"]), ["a", "b"])
        state2 = monitor.commit_state(state, people, "2026-12-23", rep["due"])
        # 次日：b 已提醒过不重复；c 的入职日期 12-27 在 12-24 时恰好进入 3 天窗口 → 提醒一次
        rep2 = monitor.evaluate(people, state2, dt.date(2026, 12, 24), cfg)
        self.assertEqual([p["key"] for p in rep2["due"]], ["c"])
        state3 = monitor.commit_state(state2, people, "2026-12-24", rep2["due"])
        # 12-25：a、b、c 都已提醒过，不再重复
        rep3 = monitor.evaluate(people, state3, dt.date(2026, 12, 25), cfg)
        self.assertEqual(rep3["due"], [])

    def test_switched_off_rules(self):
        cfg = make_cfg(rules={"notify_new_rows": False, "notify_onboarding_today": False})
        people = [self.person("a", "2026-12-23")]
        rep = monitor.evaluate(people, {}, self.today, cfg)
        self.assertEqual(rep["new"], [])
        self.assertEqual(rep["due"], [])

    def test_removed_then_readded_record(self):
        cfg = make_cfg()
        a, b = self.person("a", "2026-12-01"), self.person("b", "2026-12-01")
        state = monitor.commit_state({}, [a, b], "2026-12-01", [])
        # b 被删：仍在 seen 里（保留），但 onboard_notified 会被清理
        state = monitor.commit_state(state, [a], "2026-12-02", [])
        self.assertEqual(state["onboard_notified"], {})
        # b 被加回来：key 仍在 seen 中，不重复报新增
        rep = monitor.evaluate([a, b], state, dt.date(2026, 12, 3), cfg)
        self.assertEqual(rep["new"], [])

    def test_state_file_roundtrip(self):
        with make_tmpdir() as d:
            p = Path(d) / "sub" / "state.json"
            self.assertEqual(monitor.load_state(p), {})
            monitor.save_state(p, {"seen": {"a": {"name": "x"}}, "initialized_at": "t"})
            self.assertEqual(monitor.load_state(p)["seen"]["a"]["name"], "x")
            p.write_text("{broken", encoding="utf-8")
            self.assertEqual(monitor.load_state(p), {})


class ComposeTests(unittest.TestCase):
    today = dt.date(2026, 12, 23)

    def test_compose_union_and_full_text(self):
        cfg = make_cfg(doc_url="https://acme.feishu.cn/sheets/FOO")
        new = [monitor.make_person("e1", "张三", "2026-12-25", "研发部", "工程师", "E1")]
        due = [monitor.make_person("e1", "张三", "2026-12-25", "研发部", "工程师", "E1"),
               monitor.make_person("e2", "李四", "2026-12-23", "产品部", "", "E2")]
        msg = monitor.compose_messages(new, due, self.today, cfg)
        self.assertIn("新增记录 1 条 · 今日入职 1 人 · 即将入职 1 人", msg["text"])
        self.assertEqual(msg["text"].count("张三"), 1)  # 同一人只出现一次
        self.assertIn("（新增、即将入职）", msg["text"])
        self.assertIn("（今日入职）", msg["text"])
        self.assertIn("文档：https://acme.feishu.cn/sheets/FOO", msg["text"])
        self.assertIn("张三", msg["toast_body"])

    def test_compose_upcoming_and_truncation(self):
        cfg = make_cfg(rules={"upcoming_days": 5})
        new = []
        due = [monitor.make_person(f"e{i}", f"人{i}", "2026-12-24", "部", "", "") for i in range(6)]
        msg = monitor.compose_messages(new, due, self.today, cfg)
        self.assertIn("即将入职 6 人（未来 5 天内）", msg["text"])
        self.assertIn("等共 6 人", msg["toast_body"])
        self.assertEqual(msg["title"], "入职提醒 · 2026-12-23")

    def test_compose_empty_due_no_new(self):
        msg = monitor.compose_messages([], [], self.today, make_cfg())
        self.assertIn("入职列表提醒", msg["text"])


class WebhookSignTests(unittest.TestCase):
    def test_payload_plain_and_signed(self):
        self.assertEqual(
            monitor.feishu_webhook_payload("hello", timestamp=1),
            {"msg_type": "text", "content": {"text": "hello"}},
        )
        payload = monitor.feishu_webhook_payload("hi", secret="s3cr3t", timestamp=1700000000)
        expected = base64.b64encode(hmac.new(b"1700000000\ns3cr3t", digestmod=hashlib.sha256).digest()).decode()
        self.assertEqual(payload["timestamp"], "1700000000")
        self.assertEqual(payload["sign"], expected)
        self.assertEqual(payload["content"]["text"], "hi")


class MockDataTests(unittest.TestCase):
    def test_load_mock(self):
        rows = monitor.load_mock_people(ROOT / "mock_data.json", dt.date(2026, 1, 1))
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["date"], "2026-12-23")
        self.assertTrue(all(r["key"].startswith("eid:") for r in rows))

    def test_load_mock_errors(self):
        with make_tmpdir() as d:
            p = Path(d) / "bad.json"
            p.write_text("{oops", encoding="utf-8")
            with self.assertRaises(monitor.MonitorError):
                monitor.load_mock_people(p, dt.date(2026, 1, 1))
            p.write_text('{"records": "x"}', encoding="utf-8")
            with self.assertRaises(monitor.MonitorError):
                monitor.load_mock_people(p, dt.date(2026, 1, 1))


class ConfigAndCliTests(unittest.TestCase):
    def test_load_config_env_override(self):
        import os
        with make_tmpdir() as d:
            p = Path(d) / "config.json"
            p.write_text(json.dumps({
                "doc_url": "https://a.feishu.cn/sheets/X",
                "app_id": "file_id", "app_secret": "file_secret",
                "notify": {"desktop": False, "feishu_webhook": "https://example.invalid/hook", "feishu_secret": "ws"},
                "state_file": "s.json", "log_file": "l.log",
            }), encoding="utf-8")
            old = {k: os.environ.get(k) for k in ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_WEBHOOK", "FEISHU_WEBHOOK_SECRET")}
            try:
                os.environ["FEISHU_APP_ID"] = "env_id"
                os.environ["FEISHU_APP_SECRET"] = "env_secret"
                os.environ.pop("FEISHU_WEBHOOK", None)
                cfg = monitor.load_config(p)
                self.assertEqual(cfg["app_id"], "env_id")
                self.assertEqual(cfg["app_secret"], "env_secret")
                self.assertEqual(cfg["rules"]["first_run_silent"], True)  # 默认值合并
                self.assertEqual(Path(cfg["state_file"]), (Path(d) / "s.json").resolve())
                self.assertEqual(cfg["notify"]["feishu_webhook"], "https://example.invalid/hook")
            finally:
                for k, v in old.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_load_config_missing_file(self):
        with self.assertRaises(monitor.ConfigError):
            monitor.load_config(TEST_TMP_ROOT / "definitely-not-exists-onboarding.json")

    def run_cli(self, *argv):
        return monitor.main(list(argv))

    def test_cli_flow_with_mock_and_webhook_capture(self):
        """端到端：基线 → 新增 → 不重复；用本地假 FeishuClient 与假通知替代网络。"""
        with make_tmpdir() as d:
            d = Path(d)
            cfg_path = d / "config.json"
            cfg_path.write_text(json.dumps({
                "doc_url": "https://a.feishu.cn/sheets/X", "app_id": "a", "app_secret": "b",
                "notify": {"desktop": True, "feishu_webhook": ""},
                "state_file": "state.json", "log_file": "m.log",
            }), encoding="utf-8")
            log = []

            def fake_desktop(title, body):
                log.append(("desktop", title, body))

            orig = monitor.notify_desktop
            monitor.notify_desktop = fake_desktop
            try:
                # 第 1 步：首次运行静默建立基线
                self.assertEqual(self.run_cli("--config", str(cfg_path), "--mock-file", str(ROOT / "mock_data.json"), "--as-of", "2026-12-23"), 0)
                self.assertEqual(log, [])
                state = json.loads((d / "state.json").read_text(encoding="utf-8"))
                self.assertEqual(len(state["seen"]), 3)
                # 第 2 步：同一天再次运行，无新提醒
                self.assertEqual(self.run_cli("--config", str(cfg_path), "--mock-file", str(ROOT / "mock_data.json"), "--as-of", "2026-12-23"), 0)
                self.assertEqual(log, [])
                # 第 3 步：dry-run 有新入职者时不发送、不写状态
                newp = d / "new.json"
                people = json.loads((ROOT / "mock_data.json").read_text(encoding="utf-8"))
                people.append({"name": "赵六", "date": "2026-12-24", "department": "市场部", "position": "运营", "employee_id": "E1009"})
                newp.write_text(json.dumps(people, ensure_ascii=False), encoding="utf-8")
                self.assertEqual(self.run_cli("--config", str(cfg_path), "--mock-file", str(newp), "--as-of", "2026-12-24", "--dry-run"), 0)
                self.assertEqual(log, [])
                # 第 4 步：真实运行 → 桌面通知一次（赵六日期今天；其他人已见）
                self.assertEqual(self.run_cli("--config", str(cfg_path), "--mock-file", str(newp), "--as-of", "2026-12-24"), 0)
                self.assertEqual(len(log), 1)
                self.assertEqual(log[0][0], "desktop")
                self.assertIn("赵六", log[0][2])
                # 第 5 步：再次运行不重复推送
                self.assertEqual(self.run_cli("--config", str(cfg_path), "--mock-file", str(newp), "--as-of", "2026-12-24"), 0)
                self.assertEqual(len(log), 1)
                # 第 6 步：--init 重置基线后不推送
                self.assertEqual(self.run_cli("--config", str(cfg_path), "--mock-file", str(newp), "--as-of", "2026-12-24", "--init"), 0)
                self.assertEqual(len(log), 1)
            finally:
                monitor.notify_desktop = orig

    def test_cli_error_paths_exit_1(self):
        with make_tmpdir() as d:
            cfg_path = Path(d) / "config.json"
            cfg_path.write_text(json.dumps({
                "doc_url": "https://a.feishu.cn/sheets/X", "app_id": "a", "app_secret": "b",
                "notify": {"desktop": False},
                "rules": {"first_run_silent": False},
                "state_file": "state.json", "log_file": "m.log",
            }), encoding="utf-8")
            # 非静默首次运行且有提醒，但没有启用任何通知通道 → 失败（exit 1）
            self.assertEqual(self.run_cli("--config", str(cfg_path), "--mock-file", str(ROOT / "mock_data.json"), "--as-of", "2026-12-25"), 1)
            cfg_path.write_text(json.dumps({"doc_url": "bad"}, ensure_ascii=False), encoding="utf-8")
            # 真实读取路径：非法 doc_url 直接报配置错误（不发网络请求）
            self.assertEqual(self.run_cli("--config", str(cfg_path)), 1)

    def test_first_run_not_silent_sends(self):
        with make_tmpdir() as d:
            d = Path(d)
            cfg_path = d / "config.json"
            cfg_path.write_text(json.dumps({
                "doc_url": "https://a.feishu.cn/sheets/X", "app_id": "a", "app_secret": "b",
                "notify": {"desktop": True},
                "rules": {"first_run_silent": False},
                "state_file": "state.json", "log_file": "m.log",
            }), encoding="utf-8")
            sent = []
            orig = monitor.notify_desktop
            monitor.notify_desktop = lambda t, b: sent.append((t, b))
            try:
                self.assertEqual(self.run_cli("--config", str(cfg_path), "--mock-file", str(ROOT / "mock_data.json"), "--as-of", "2026-12-23"), 0)
                self.assertEqual(len(sent), 1)
            finally:
                monitor.notify_desktop = orig


class HttpIntegrationTests(unittest.TestCase):
    """用本地 HTTP 假飞书服务验证 HTTP 层（不访问外网）。"""

    def setUp(self):
        import threading
        import urllib.parse
        from contextlib import contextmanager
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        @contextmanager
        def local_server(responder):
            calls = []

            class Handler(BaseHTTPRequestHandler):
                def _handle(self):
                    length = int(self.headers.get("Content-Length") or 0)
                    raw = self.rfile.read(length) if length else b""
                    parsed = urllib.parse.urlparse(self.path)
                    body = json.loads(raw.decode("utf-8")) if raw else None
                    call = {
                        "method": self.command,
                        "path": parsed.path,
                        "query": urllib.parse.parse_qs(parsed.query),
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": body,
                    }
                    calls.append(call)
                    status, obj = responder(call)
                    data = json.dumps(obj).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

                do_GET = _handle
                do_POST = _handle

                def log_message(self, *a):
                    pass

            srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                yield f"http://127.0.0.1:{srv.server_port}", calls
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=5)

        self.local_server = local_server

    def test_webhook_success_and_signature(self):
        with self.local_server(lambda call: (200, {"code": 0, "msg": "success"})) as (base, calls):
            monitor.notify_feishu_webhook(base + "/hook", "【入职列表提醒】新增 1 人", secret="s3cr3t")
        self.assertEqual(len(calls), 1)
        call = calls[0]
        self.assertEqual(call["method"], "POST")
        body = call["body"]
        self.assertEqual(body["msg_type"], "text")
        self.assertEqual(body["content"]["text"], "【入职列表提醒】新增 1 人")
        ts = body["timestamp"]
        self.assertTrue(ts.isdigit())
        expected = base64.b64encode(
            hmac.new(f"{ts}\ns3cr3t".encode("utf-8"), digestmod=hashlib.sha256).digest()
        ).decode("utf-8")
        self.assertEqual(body["sign"], expected)

    def test_webhook_plain_without_secret(self):
        with self.local_server(lambda call: (200, {"code": 0, "msg": "success"})) as (base, calls):
            monitor.notify_feishu_webhook(base + "/hook", "hello")
        body = calls[0]["body"]
        self.assertNotIn("timestamp", body)
        self.assertNotIn("sign", body)

    def test_webhook_business_error_raises(self):
        with self.local_server(lambda call: (200, {"code": 19021, "msg": "sign match fail"})) as (base, _):
            with self.assertRaises(monitor.NotifyError) as cm:
                monitor.notify_feishu_webhook(base + "/hook", "hello", secret="wrong")
        self.assertIn("19021", str(cm.exception))

    def test_webhook_http_error_raises(self):
        with self.local_server(lambda call: (400, {"code": 9499, "msg": "Bad Request"})) as (base, _):
            with self.assertRaises(monitor.NotifyError) as cm:
                monitor.notify_feishu_webhook(base + "/hook", "hello")
        self.assertIn("400", str(cm.exception))

    def test_bitable_token_tables_records_flow(self):
        def responder(call):
            p = call["path"]
            if p == "/open-apis/auth/v3/tenant_access_token/internal":
                self.assertEqual(call["body"], {"app_id": "cli_1", "app_secret": "sec"})
                return 200, {"code": 0, "tenant_access_token": "tok123", "expire": 7200}
            if p == "/open-apis/bitable/v1/apps/app1/tables":
                return 200, {"code": 0, "data": {"items": [{"table_id": "tbl1", "name": "入职名单"}], "has_more": False}}
            if p == "/open-apis/bitable/v1/apps/app1/tables/tbl1/records":
                if call["query"].get("page_token") == ["p2"]:
                    return 200, {"code": 0, "data": {"items": [{"record_id": "rec2", "fields": {"姓名": "李四"}}], "has_more": False}}
                return 200, {"code": 0, "data": {"items": [{"record_id": "rec1", "fields": {"姓名": "张三"}}], "has_more": True, "page_token": "p2"}}
            return 404, {"code": 404, "msg": "not found"}

        with self.local_server(responder) as (base, calls):
            client = monitor.FeishuClient("cli_1", "sec", api_base=base + "/open-apis", timeout=5)
            tables = client.list_bitable_tables("app1")
            self.assertEqual(tables[0]["table_id"], "tbl1")
            records = client.list_bitable_records("app1", "tbl1", view_id="vew9")
            self.assertEqual([r["record_id"] for r in records], ["rec1", "rec2"])
        # token 只取了一次；后续请求都带 Bearer
        auth_calls = [c for c in calls if c["path"].endswith("/tenant_access_token/internal")]
        self.assertEqual(len(auth_calls), 1)
        rec_calls = [c for c in calls if c["path"].endswith("/records")]
        self.assertEqual(len(rec_calls), 2)
        self.assertEqual(rec_calls[0]["headers"]["authorization"], "Bearer tok123")
        self.assertEqual(rec_calls[0]["query"].get("view_id"), ["vew9"])
        self.assertEqual(rec_calls[1]["query"].get("page_token"), ["p2"])

    def test_invalid_token_is_refreshed_once(self):
        state = {"auth": 0}

        def responder(call):
            p = call["path"]
            if p == "/open-apis/auth/v3/tenant_access_token/internal":
                state["auth"] += 1
                return 200, {"code": 0, "tenant_access_token": f"tok{state['auth']}", "expire": 7200}
            if p.endswith("/records"):
                if call["headers"]["authorization"] == "Bearer tok1":
                    return 200, {"code": 99991663, "msg": "invalid access token"}
                return 200, {"code": 0, "data": {"items": [{"record_id": "rec1", "fields": {}}], "has_more": False}}
            return 404, {"code": 404, "msg": "not found"}

        with self.local_server(responder) as (base, calls):
            client = monitor.FeishuClient("cli_1", "sec", api_base=base + "/open-apis", timeout=5)
            records = client.list_bitable_records("app1", "tbl1")
        self.assertEqual(len(records), 1)
        self.assertEqual(state["auth"], 2)
        rec_calls = [c for c in calls if c["path"].endswith("/records")]
        self.assertEqual([c["headers"]["authorization"] for c in rec_calls], ["Bearer tok1", "Bearer tok2"])

    def test_api_permission_error_raises(self):
        def responder(call):
            if call["path"].endswith("/tenant_access_token/internal"):
                return 200, {"code": 0, "tenant_access_token": "tok", "expire": 7200}
            return 200, {"code": 91402, "msg": "NOTEXIST"}

        with self.local_server(responder) as (base, calls):
            client = monitor.FeishuClient("cli_1", "sec", api_base=base + "/open-apis", timeout=5)
            with self.assertRaises(monitor.FeishuError) as cm:
                client.query_sheets("sht1")
        self.assertEqual(cm.exception.code, 91402)
        self.assertIn("NOTEXIST", str(cm.exception))
        self.assertEqual(len(calls), 2)  # 权限/不存在类错误不重试

    def test_token_api_error(self):
        with self.local_server(lambda call: (200, {"code": 10003, "msg": "invalid param"})) as (base, _):
            client = monitor.FeishuClient("bad", "bad", api_base=base + "/open-apis", timeout=5)
            with self.assertRaises(monitor.FeishuError) as cm:
                client.tenant_token()
        self.assertIn("10003", str(cm.exception))

    def test_resolve_wiki_node(self):
        def responder(call):
            if call["path"].endswith("/tenant_access_token/internal"):
                return 200, {"code": 0, "tenant_access_token": "tok", "expire": 7200}
            if call["path"] == "/open-apis/wiki/v2/spaces/get_node":
                self.assertEqual(call["query"].get("token"), ["WIK1"])
                return 200, {"code": 0, "data": {"node": {"obj_type": "sheet", "obj_token": "SHT1", "title": "入职"}}}
            return 404, {"code": 404}

        with self.local_server(responder) as (base, _):
            client = monitor.FeishuClient("cli_1", "sec", api_base=base + "/open-apis", timeout=5)
            node = client.resolve_wiki("WIK1")
        self.assertEqual(node["obj_token"], "SHT1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
