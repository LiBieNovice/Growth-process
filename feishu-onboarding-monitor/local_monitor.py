#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞书入职名单 · 本地导出文件模式（仅用 Python 标准库）。

适用场景：没有飞书管理员权限，只在飞书里打开在线表格，手动/定期导出为本地
.xlsx 或 .csv 文件后，由本脚本读取并提醒。

提醒规则（可分别开关）：
  1. 提前 1 天：入职日期 == 明天的人；
  2. 每周摘要：每天提醒“本周（周一至周日）内入职的人数及名单”。

常用命令：
  python local_monitor.py --dry-run --show-rows
  python local_monitor.py --dry-run
  python local_monitor.py
  python local_monitor.py --test-notify
"""

from __future__ import annotations

import argparse
import codecs
import csv
import datetime as dt
import hashlib
import io
import json
import os
import posixpath
import re
import sys
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

import monitor

APP_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = APP_DIR / "local_config.json"
LOG = monitor.LOG

SUPPORTED_SUFFIXES = {".xlsx", ".csv"}

DEFAULT_LOCAL_COLUMNS = {
    "name": "姓名",
    "date": "预计入场日期",
    "status": "人选状态",
    "position": "岗位名称",
    "department": "",
    "employee_id": "",
    "phone": "联系电话",
}
DEFAULT_LOCAL_RULES = {
    "remind_day_before": True,
    "weekly_digest": True,
    "week_start": "monday",
    "include_statuses": [],
    "notify_when_no_onboarding": True,
}
DEFAULT_LOCAL_NOTIFY = {
    "desktop": True,
    "feishu_webhook": "",
    "feishu_secret": "",
}


# --------------------------------------------------------------------------- #
# 配置 / 工具
# --------------------------------------------------------------------------- #
def _resolve_path(value: str, base_dir: Path) -> Path:
    raw = os.path.expandvars(str(value)).strip()
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = base_dir / p
    return p


def load_config(path) -> dict:
    p = Path(path).expanduser()
    if not p.exists():
        raise monitor.ConfigError(
            f"找不到本地配置文件 {p}。请先把 local_config.example.json 复制为 local_config.json 并填写。"
        )
    try:
        raw = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as e:
        raise monitor.ConfigError(f"本地配置文件 {p} 读取失败：{e}") from e
    if not isinstance(raw, dict):
        raise monitor.ConfigError("本地配置文件内容必须是一个 JSON 对象")
    base = p.resolve().parent

    columns = dict(DEFAULT_LOCAL_COLUMNS)
    if isinstance(raw.get("columns"), dict):
        columns.update({k: str(v).strip() if v is not None else "" for k, v in raw["columns"].items()})

    rules = dict(DEFAULT_LOCAL_RULES)
    if isinstance(raw.get("rules"), dict):
        rules.update(raw["rules"])
    rules["remind_day_before"] = bool(rules.get("remind_day_before", True))
    rules["weekly_digest"] = bool(rules.get("weekly_digest", True))
    rules["notify_when_no_onboarding"] = bool(rules.get("notify_when_no_onboarding", True))
    rules["week_start"] = str(rules.get("week_start") or "monday").strip().lower()
    if rules["week_start"] not in ("monday", "sunday"):
        raise monitor.ConfigError("rules.week_start 只能是 monday 或 sunday")
    statuses = rules.get("include_statuses") or []
    if not isinstance(statuses, list):
        raise monitor.ConfigError("rules.include_statuses 必须是字符串数组；留空 [] 表示不按状态过滤")
    rules["include_statuses"] = [str(s).strip() for s in statuses if str(s).strip()]

    notify = dict(DEFAULT_LOCAL_NOTIFY)
    if isinstance(raw.get("notify"), dict):
        notify.update(raw["notify"])
    notify["desktop"] = bool(notify.get("desktop", True))
    # 环境变量覆盖（方便不把 webhook 写进配置文件）
    if os.environ.get("FEISHU_WEBHOOK"):
        notify["feishu_webhook"] = os.environ["FEISHU_WEBHOOK"].strip()
    if os.environ.get("FEISHU_WEBHOOK_SECRET"):
        notify["feishu_secret"] = os.environ["FEISHU_WEBHOOK_SECRET"].strip()

    cfg = {
        "local_file": str(raw.get("local_file") or "").strip(),
        "local_dir": str(raw.get("local_dir") or "").strip(),
        "file_pattern": str(raw.get("file_pattern") or "*.xlsx").strip(),
        "sheet_name": str(raw.get("sheet_name") or "").strip(),
        "columns": columns,
        "rules": rules,
        "notify": notify,
        "state_file": _resolve_path(raw.get("state_file") or "state.local.json", base),
        "log_file": _resolve_path(raw.get("log_file") or "logs/local_monitor.log", base),
        "_base_dir": base,
    }
    return cfg


def resolve_input_file(cfg: dict) -> Path:
    """定位要读取的本地名单文件。local_file 优先；否则在 local_dir 里取最新匹配文件。"""
    base = Path(cfg["_base_dir"])
    explicit = (cfg.get("local_file") or "").strip()
    if explicit:
        p = _resolve_path(explicit, base)
        if not p.exists():
            raise monitor.ConfigError(f"找不到本地名单文件：{p}")
        if not p.is_file():
            raise monitor.ConfigError(f"local_file 不是文件：{p}")
        if p.suffix.lower() not in SUPPORTED_SUFFIXES:
            raise monitor.ConfigError(f"仅支持 .xlsx 或 .csv 文件，当前文件：{p.name}")
        if p.name.startswith("~$"):
            raise monitor.ConfigError("不能读取 Excel 临时锁文件（~$ 开头），请指定实际导出的文件")
        return p

    folder = (cfg.get("local_dir") or "").strip()
    if not folder:
        raise monitor.ConfigError("请在 local_config.json 中配置 local_file，或配置 local_dir + file_pattern")
    d = _resolve_path(folder, base)
    if not d.is_dir():
        raise monitor.ConfigError(f"本地名单目录不存在：{d}")
    pattern = (cfg.get("file_pattern") or "*.xlsx").strip()
    candidates = []
    for p in d.glob(pattern):
        try:
            if not p.is_file():
                continue
            if p.name.startswith("~$"):
                continue
            if p.suffix.lower() not in SUPPORTED_SUFFIXES:
                continue
            candidates.append(p)
        except OSError:
            continue
    if not candidates:
        raise monitor.ConfigError(
            f"在 {d} 中没有找到匹配「{pattern}」的 .xlsx / .csv 文件。"
            "请先从飞书导出到该目录，或检查 local_dir 和 file_pattern。"
        )
    candidates.sort(key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
    return candidates[0]


def parse_local_date(value, today: dt.date) -> str:
    """解析单元格里的日期：支持日期文本、Excel 序列号、YYYYMMDD 数字、ISO 时间。"""
    if value is None:
        return ""
    s = str(value).strip()
    if not s:
        return ""
    # 纯数字（可能是 Excel 序列号 46380、带小数的时间、或 20261225）
    m = re.fullmatch(r"(\d+(?:\.\d+)?)", s)
    if m:
        try:
            num = float(s)
        except ValueError:
            num = -1
        if num.is_integer() and 19000101 <= int(num) <= 21001231:
            return monitor.normalize_date(int(num), today)
        if 20000 <= num <= 80000:
            return monitor.normalize_date(num, today)
    return monitor.normalize_date(s, today)


def _text(value) -> str:
    if value is None:
        return ""
    return str(value).replace("\u3000", " ").strip()


# --------------------------------------------------------------------------- #
# 读取本地 .xlsx / .csv
# --------------------------------------------------------------------------- #
def _tag(elem) -> str:
    return elem.tag.rsplit("}", 1)[-1] if isinstance(elem.tag, str) else ""


def _iter_elems(root, name: str):
    for elem in root.iter():
        if _tag(elem) == name:
            yield elem


def _col_index(cell_ref: str) -> int:
    letters = "".join(ch for ch in cell_ref if ch.isalpha()).upper()
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - 64)
    return max(0, n - 1)


def read_xlsx_grid(path: Path, sheet_name: str = "") -> list[list[str]]:
    """读取 xlsx 指定工作表为字符串二维表（仅标准库）。"""
    try:
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
            if "xl/workbook.xml" not in names:
                raise monitor.MonitorError(f"xlsx 文件缺少 xl/workbook.xml：{path.name}")
            wb = ET.fromstring(z.read("xl/workbook.xml"))

            rel_map = {}
            rels_member = "xl/_rels/workbook.xml.rels"
            if rels_member in names:
                rels = ET.fromstring(z.read(rels_member))
                for rel in _iter_elems(rels, "Relationship"):
                    rid = rel.attrib.get("Id")
                    target = rel.attrib.get("Target")
                    if rid and target:
                        rel_map[rid] = target

            sheets = []
            for sh in _iter_elems(wb, "sheet"):
                sname = sh.attrib.get("name", "")
                state = sh.attrib.get("state", "visible")
                rid = None
                for k, v in sh.attrib.items():
                    if k == "id" or k.endswith("}id"):
                        rid = v
                        break
                target = rel_map.get(rid or "")
                member = ""
                if target:
                    if target.startswith("/"):
                        member = target.lstrip("/")
                    else:
                        member = posixpath.normpath(posixpath.join("xl", target))
                    if member not in names:
                        member = ""
                sheets.append({"name": sname, "state": state, "member": member})

            if not sheets:
                raise monitor.MonitorError(f"xlsx 中没有工作表：{path.name}")

            chosen = None
            if sheet_name:
                for s in sheets:
                    if s["name"] == sheet_name:
                        chosen = s
                        break
                if chosen is None:
                    for s in sheets:
                        if s["name"].casefold() == sheet_name.casefold():
                            chosen = s
                            break
                if chosen is None:
                    available = "、".join(s["name"] for s in sheets)
                    raise monitor.ConfigError(
                        f"xlsx 中找不到工作表「{sheet_name}」，现有工作表：{available}。请检查 local_config.json 的 sheet_name。"
                    )
            else:
                visible = [s for s in sheets if s["state"] not in ("hidden", "veryHidden")]
                chosen = (visible or sheets)[0]

            if not chosen["member"]:
                # 兜底：按顺序找 xl/worksheets/sheetN.xml
                idx = sheets.index(chosen) + 1
                fallback = f"xl/worksheets/sheet{idx}.xml"
                if fallback in names:
                    chosen = dict(chosen, member=fallback)
                else:
                    raise monitor.MonitorError(f"找不到工作表「{chosen['name']}」对应的 XML 文件")

            shared = []
            if "xl/sharedStrings.xml" in names:
                ss = ET.fromstring(z.read("xl/sharedStrings.xml"))
                for si in _iter_elems(ss, "si"):
                    shared.append("".join((t.text or "") for t in _iter_elems(si, "t")))

            sheet = ET.fromstring(z.read(chosen["member"]))
            grid: list[list[str]] = []
            for row in _iter_elems(sheet, "row"):
                cells = {}
                next_idx = 0
                for c in row:
                    if _tag(c) != "c":
                        continue
                    ref = c.attrib.get("r", "")
                    idx = _col_index(ref) if ref else next_idx
                    if idx < 0:
                        idx = next_idx
                    next_idx = idx + 1
                    ctype = c.attrib.get("t", "")
                    val = ""
                    if ctype == "s":
                        v = next((ch for ch in c if _tag(ch) == "v"), None)
                        if v is not None and v.text is not None:
                            try:
                                val = shared[int(v.text)]
                            except (ValueError, IndexError):
                                val = ""
                    elif ctype == "inlineStr":
                        is_el = next((ch for ch in c if _tag(ch) == "is"), None)
                        if is_el is not None:
                            val = "".join((t.text or "") for t in _iter_elems(is_el, "t"))
                    elif ctype == "b":
                        v = next((ch for ch in c if _tag(ch) == "v"), None)
                        val = "TRUE" if (v is not None and v.text == "1") else "FALSE"
                    else:
                        v = next((ch for ch in c if _tag(ch) == "v"), None)
                        if v is not None and v.text is not None:
                            val = v.text
                        else:
                            # 某些导出工具把内联字符串放在 is 里但省略 t
                            is_el = next((ch for ch in c if _tag(ch) == "is"), None)
                            if is_el is not None:
                                val = "".join((t.text or "") for t in _iter_elems(is_el, "t"))
                    cells[idx] = val
                if cells:
                    width = max(cells) + 1
                    grid.append([cells.get(i, "") for i in range(width)])
                else:
                    grid.append([])
            return grid
    except monitor.MonitorError:
        raise
    except zipfile.BadZipFile as e:
        raise monitor.MonitorError(f"读取 xlsx 失败（文件损坏或不是有效的 xlsx）：{path.name}：{e}") from e
    except (OSError, KeyError, ET.ParseError, ValueError) as e:
        raise monitor.MonitorError(f"读取 xlsx 失败：{path.name}：{e}") from e


def read_csv_grid(path: Path) -> list[list[str]]:
    try:
        raw = path.read_bytes()
    except OSError as e:
        raise monitor.MonitorError(f"读取 CSV 失败：{path.name}：{e}") from e
    text = None
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        try:
            text = raw.decode("utf-16")
        except UnicodeDecodeError:
            text = None
    if text is None:
        for enc in ("utf-8-sig", "gb18030", "utf-8"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
    if text is None:
        text = raw.decode("utf-8", errors="replace")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        return []
    sample = text[:8192]
    delimiter = ","
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        delimiter = dialect.delimiter
    except csv.Error:
        delimiter = ","
    try:
        reader = csv.reader(io.StringIO(text), delimiter=delimiter)
        return [list(row) for row in reader]
    except csv.Error as e:
        raise monitor.MonitorError(f"解析 CSV 失败：{path.name}：{e}") from e


def read_grid(path: Path, sheet_name: str = "") -> list[list[str]]:
    suffix = path.suffix.lower()
    if suffix == ".xlsx":
        return read_xlsx_grid(path, sheet_name)
    if suffix == ".csv":
        return read_csv_grid(path)
    raise monitor.ConfigError(f"不支持的文件类型：{path.name}（仅支持 .xlsx / .csv）")


# --------------------------------------------------------------------------- #
# 行解析
# --------------------------------------------------------------------------- #
def _find_header_index(headers: list[str], wanted: str):
    wanted = (wanted or "").strip()
    if not wanted:
        return None
    for i, h in enumerate(headers):
        if h == wanted:
            return i
    for i, h in enumerate(headers):
        if h.casefold() == wanted.casefold():
            return i
    return None


def rows_from_grid(grid: list[list[str]], columns: dict, today: dt.date) -> list[dict]:
    """从二维表定位表头并提取人员记录。表头可在前 30 行内。"""
    name_col = (columns.get("name") or "姓名").strip()
    header_idx = None
    header = []
    for i, row in enumerate(grid[:30]):
        cells = [_text(c) for c in row]
        if _find_header_index(cells, name_col) is not None:
            header_idx = i
            header = cells
            break
    if header_idx is None:
        raise monitor.ConfigError(
            f"没有在前 30 行里找到表头「{name_col}」。请用 --show-rows 查看表格前几行，并检查 columns.name 配置；"
            "如果导出的是横向转置表或合并单元格表头，请调整导出方式。"
        )

    col_idx = {}
    for key in ("name", "date", "status", "position", "department", "employee_id", "phone"):
        col_idx[key] = _find_header_index(header, columns.get(key, ""))
    date_col_name = (columns.get("date") or "").strip()
    if date_col_name and col_idx.get("date") is None:
        found = "、".join(h for h in header if h) or "(空)"
        raise monitor.ConfigError(
            f"表头行中找到了「{name_col}」，但找不到日期列「{date_col_name}」。该行表头为：{found}。"
            "请检查 columns.date 配置，或确认是否导出了包含预计入场日期的正确工作表。"
        )

    def cell(row, key):
        j = col_idx.get(key)
        if j is None or j >= len(row):
            return ""
        return _text(row[j])

    people = []
    for row in grid[header_idx + 1:]:
        if not row:
            continue
        name = cell(row, "name").strip()
        if not name or name == name_col:
            continue
        raw_date = cell(row, "date")
        date_s = parse_local_date(raw_date, today)
        if raw_date and not date_s:
            LOG.warning("无法识别入职日期，已忽略该记录的提醒：%s（原值=%r）", name, raw_date)
        status = cell(row, "status")
        position = cell(row, "position")
        department = cell(row, "department")
        employee_id = cell(row, "employee_id")
        phone = cell(row, "phone")
        # key 只保存哈希，不把手机号写入状态文件或通知；用于区分同名同日的人。
        raw_key = "\x1f".join([employee_id, name, date_s, position, department, phone])
        key = "loc-" + hashlib.sha1(raw_key.encode("utf-8")).hexdigest()[:16]
        people.append(
            {
                "key": key,
                "name": name,
                "date": date_s,
                "status": status,
                "position": position,
                "department": department,
                "employee_id": employee_id,
            }
        )
    return people


# --------------------------------------------------------------------------- #
# 提醒计算 / 文案
# --------------------------------------------------------------------------- #
_WEEK_START_INDEX = {"monday": 0, "sunday": 6}
_WEEKDAY_CN = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def week_bounds(today: dt.date, week_start: str = "monday") -> tuple[dt.date, dt.date]:
    wk = (week_start or "monday").strip().lower()
    if wk not in _WEEK_START_INDEX:
        raise monitor.ConfigError("rules.week_start 只能是 monday 或 sunday")
    offset = (today.weekday() - _WEEK_START_INDEX[wk]) % 7
    start = today - dt.timedelta(days=offset)
    return start, start + dt.timedelta(days=6)


def _eligible(people: list[dict], rules: dict) -> list[dict]:
    statuses = rules.get("include_statuses") or []
    out = []
    for p in people:
        if not p.get("date"):
            continue
        if statuses and p.get("status", "") not in statuses:
            continue
        out.append(p)
    return out


def compute_due(people: list[dict], state: dict, today: dt.date, rules: dict) -> dict:
    """计算本次应提醒内容。

    返回：
      advance: 本次需要发的“明天入职”人员（已去掉之前发过的）
      weekly_all: 本周入职的全部人员（用于摘要统计）
      weekly_due: 是否本次发周摘要（同一天只发一次）
      week_start/week_end
    """
    eligible = _eligible(people, rules)
    tomorrow_s = (today + dt.timedelta(days=1)).isoformat()
    notified = state.get("advance_notified") or {}
    if not isinstance(notified, dict):
        notified = {}

    advance = []
    if rules.get("remind_day_before", True):
        for p in sorted(eligible, key=lambda x: x["date"]):
            if p["date"] == tomorrow_s and notified.get(p["key"]) != p["date"]:
                advance.append(p)

    ws, we = week_bounds(today, rules.get("week_start", "monday"))
    weekly_all = []
    if rules.get("weekly_digest", True):
        ws_s, we_s = ws.isoformat(), we.isoformat()
        weekly_all = sorted(
            [p for p in eligible if ws_s <= p["date"] <= we_s],
            key=lambda x: x["date"],
        )
    already_digest = state.get("weekly_digest_date") == today.isoformat()
    weekly_due = bool(rules.get("weekly_digest", True)) and not already_digest
    return {
        "advance": advance,
        "weekly_all": weekly_all,
        "weekly_due": weekly_due,
        "week_start": ws,
        "week_end": we,
        "tomorrow": tomorrow_s,
    }


def _fmt_person(p: dict, with_date: bool = True, with_position: bool = True, with_status: bool = True) -> str:
    parts = []
    if with_date:
        parts.append(p["date"][5:] if p.get("date") else "")
    parts.append(p["name"])
    if with_position and p.get("position"):
        parts.append(p["position"])
    if with_status and p.get("status"):
        parts.append(p["status"])
    return " ｜ ".join(x for x in parts if x)


def compose_message(due: dict, today: dt.date, rules: dict) -> dict:
    advance = due["advance"]
    weekly_all = due["weekly_all"]
    weekly_due = due["weekly_due"]
    ws, we = due["week_start"], due["week_end"]
    lines = [f"【入职提醒】{today.isoformat()} {_WEEKDAY_CN[today.weekday()]}"]
    if advance:
        lines.append("")
        lines.append(f"⏰ 明日入职（{due['tomorrow']}，提前 1 天）：{len(advance)} 人")
        for p in advance:
            lines.append("  • " + _fmt_person(p, with_date=False))
    if weekly_due:
        lines.append("")
        if weekly_all:
            lines.append(f"📅 本周入职（{ws.isoformat()} ~ {we.isoformat()}）：共 {len(weekly_all)} 人")
            current_date = None
            for p in weekly_all:
                if p["date"] != current_date:
                    current_date = p["date"]
                    lines.append(f"  【{current_date[5:]}】")
                lines.append("    • " + _fmt_person(p, with_date=False))
        else:
            lines.append(f"📅 本周入职（{ws.isoformat()} ~ {we.isoformat()}）：共 0 人")
            lines.append("  本周暂无入职安排。")
    text = "\n".join(lines).rstrip()

    # 桌面弹窗：保持简短（名单多了容易截断，完整名单看飞书消息或日志）
    body_lines = [f"{today.isoformat()} {_WEEKDAY_CN[today.weekday()]}"]
    if advance:
        shown = advance[:10]
        names = "、".join(p["name"] for p in shown)
        more = f" 等共 {len(advance)} 人" if len(advance) > len(shown) else ""
        body_lines.append(f"明日({due['tomorrow'][5:]})入职 {len(advance)} 人：{names}{more}")
    if weekly_due:
        body_lines.append(f"本周({ws.strftime('%m/%d')}-{we.strftime('%m/%d')})入职 {len(weekly_all)} 人")
        if weekly_all:
            by_date = {}
            for p in weekly_all:
                by_date.setdefault(p["date"], []).append(p["name"])
            for d in sorted(by_date):
                names = "、".join(by_date[d])
                weekday = _WEEKDAY_CN[dt.date.fromisoformat(d).weekday()]
                body_lines.append(f"{d[5:]}（{weekday}）：{names}")
        else:
            body_lines.append("本周暂无入职安排")
    toast_body = "\n".join(body_lines)
    if len(toast_body) > 900:
        toast_body = toast_body[:880].rstrip() + "\n…（名单较长，完整内容见日志/飞书）"
    title = f"入职提醒 {today.strftime('%m-%d')}"
    if weekly_due:
        title += f"｜本周入职 {len(weekly_all)} 人"
    return {
        "text": text,
        "toast_title": title,
        "toast_body": toast_body,
    }


def commit_state(state: dict, today: dt.date, due: dict, digest_sent: bool, source_file: Path) -> dict:
    today_s = today.isoformat()
    notified = state.get("advance_notified") or {}
    if not isinstance(notified, dict):
        notified = {}
    for p in due.get("advance") or []:
        notified[p["key"]] = p["date"]
    # 清理已经过去的日期记录，避免状态文件无限增长
    notified = {k: v for k, v in notified.items() if isinstance(v, str) and v >= today_s}
    new_state = dict(state)
    new_state["advance_notified"] = notified
    if digest_sent:
        new_state["weekly_digest_date"] = today_s
    new_state["last_run"] = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    new_state["last_file"] = str(source_file)
    new_state["version"] = 1
    return new_state


# --------------------------------------------------------------------------- #
# 主流程 / CLI
# --------------------------------------------------------------------------- #
def build_parser():
    p = argparse.ArgumentParser(description="飞书入职名单本地导出文件提醒（提前 1 天 + 本周入职每日摘要）")
    p.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="本地配置文件路径（默认：脚本目录下的 local_config.json）")
    p.add_argument("--file", help="临时指定本次读取的本地名单文件（.xlsx / .csv），覆盖配置")
    p.add_argument("--dry-run", action="store_true", help="只预览提醒文案，不发送通知、不写状态文件")
    p.add_argument("--show-rows", action="store_true", help="打印解析到的所有人员记录（核对表头/日期）")
    p.add_argument("--test-notify", action="store_true", help="向已配置的通知通道发送一条测试通知")
    p.add_argument("--force-weekly", action="store_true", help="忽略今日已发送标记，立即补发一次本周入职摘要弹窗（手动触发用）")
    p.add_argument("--as-of", metavar="YYYY-MM-DD", help="以指定日期作为“今天”（测试/补跑用）")
    p.add_argument("--verbose", action="store_true", help="输出更详细的日志")
    return p


def _parse_today(value: str | None) -> dt.date:
    if not value:
        return dt.date.today()
    try:
        return dt.date.fromisoformat(value)
    except ValueError as e:
        raise monitor.ConfigError(f"--as-of 日期格式应为 YYYY-MM-DD：{value}") from e


def run(args) -> int:
    cfg = load_config(args.config)
    monitor.setup_logging(Path(cfg["log_file"]), verbose=args.verbose)
    today = _parse_today(args.as_of)

    if args.test_notify:
        msg = {
            "text": f"【入职提醒】测试通知\n这是一条来自本地入职名单监控的测试消息。\n时间：{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            "toast_title": "入职提醒（测试）",
            "toast_body": f"测试通知：本地入职名单监控运行正常\n{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        }
        ok, errors = monitor.dispatch_notifications(cfg, msg)
        monitor.console(f"测试通知已发送：成功通道 {ok} 个；失败 {len(errors)} 个")
        for e in errors:
            monitor.console("  - " + e, error=True)
        return 0

    source = Path(args.file).expanduser() if args.file else resolve_input_file(cfg)
    if not source.is_absolute() and args.file:
        source = Path.cwd() / source
    if not source.exists():
        raise monitor.ConfigError(f"找不到本地名单文件：{source}")
    grid = read_grid(source, cfg.get("sheet_name") or "")
    people = rows_from_grid(grid, cfg["columns"], today)

    if args.show_rows:
        monitor.console(f"文件：{source}（共 {len(grid)} 行，解析到 {len(people)} 人）")
        for i, p in enumerate(people, 1):
            monitor.console(
                f"{i:>3}. {p['name']} | 日期={p['date'] or '(空/未定)'} | 状态={p['status']} | 岗位={p['position']}"
            )

    state = monitor.load_state(Path(cfg["state_file"]))
    due = compute_due(people, state, today, cfg["rules"])
    rules = cfg["rules"]
    force_weekly = bool(getattr(args, "force_weekly", False))
    if force_weekly:
        if not rules.get("weekly_digest", True):
            raise monitor.ConfigError("--force-weekly 需要 local_config.json 中 rules.weekly_digest=true")
        due["weekly_due"] = True
    show_digest = due["weekly_due"] and (
        bool(due["weekly_all"]) or rules.get("notify_when_no_onboarding", False) or force_weekly
    )
    has_advance = bool(due["advance"])

    if not has_advance and not show_digest:
        LOG.info(
            "检查完成：%s，共 %d 人，无新提醒（明日入职 %d 人，本周入职 %d 人，周摘要今天已发=%s）",
            source, len(people), len(due["advance"]), len(due["weekly_all"]),
            state.get("weekly_digest_date") == today.isoformat(),
        )
        if not args.dry_run:
            new_state = commit_state(state, today, due, False, source)
            monitor.save_state(Path(cfg["state_file"]), new_state)
            monitor.console(f"检查完成：{source.name} 共 {len(people)} 人，本次没有需要提醒的新内容。")
        else:
            monitor.console(f"[dry-run] {source.name} 共 {len(people)} 人，本次没有需要提醒的新内容。")
        return 0

    # 当周摘要今天已经发过、但本次有新出现的“明日入职”人员时，只发提前提醒
    due_for_msg = dict(due)
    due_for_msg["weekly_due"] = show_digest
    msg = compose_message(due_for_msg, today, rules)

    if args.dry_run:
        monitor.console(
            f"[dry-run] 文件：{source.name}；提前 1 天提醒 {len(due['advance'])} 人；"
            f"本周摘要 {len(due['weekly_all'])} 人（本次{'发送' if show_digest else '不发送，今天已发过/未启用'}）"
        )
        monitor.console("")
        monitor.console(msg["text"])
        monitor.console("")
        monitor.console("[桌面弹窗预览]")
        monitor.console(msg["toast_body"])
        return 0

    ok, errors = monitor.dispatch_notifications(cfg, msg)
    # 桌面通知正文空间有限（过长会截断）；完整名单同时写入本地日志，便于回看。
    LOG.info("提醒正文：\n%s", msg["text"])
    new_state = commit_state(state, today, due, show_digest, source)
    monitor.save_state(Path(cfg["state_file"]), new_state)
    LOG.info(
        "提醒已发送：提前 1 天 %d 人；本周摘要 %s（%d 人）；成功通道 %d 个；失败 %d 个；文件 %s",
        len(due["advance"]), "已发" if show_digest else "未发", len(due["weekly_all"]), ok, len(errors), source,
    )
    monitor.console(msg["text"])
    if errors:
        monitor.console("部分通知通道发送失败：", error=True)
        for e in errors:
            monitor.console("  - " + e, error=True)
    return 0


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return run(args)
    except (monitor.MonitorError, ValueError) as e:
        LOG.error("运行失败：%s", e)
        monitor.console(f"运行失败：{e}", error=True)
        try:
            cfg = load_config(args.config)
            webhook = (cfg["notify"].get("feishu_webhook") or "").strip()
            if webhook:
                monitor.notify_feishu_webhook(
                    webhook,
                    f"【入职提醒】本地名单监控运行失败，请检查：{e}",
                    (cfg["notify"].get("feishu_secret") or "").strip(),
                )
        except Exception:
            pass
        return 1
    except KeyboardInterrupt:
        return 130
    except Exception as e:
        LOG.exception("未预期错误")
        monitor.console(f"未预期错误：{e}", error=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
