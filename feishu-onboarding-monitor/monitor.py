#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞书入职列表每日提醒（本地运行，仅用 Python 标准库）。

功能：
  读取一份飞书在线表格（电子表格 / 多维表格 / 云文档内的第一个表格），
  与本地 state.json 对比；发现“新增记录”和/或“今天（或未来 N 天内）入职”的人时，
  通过 Windows 桌面通知 和/或 飞书群自定义机器人 webhook 推送提醒。

常用命令：
  python monitor.py --dry-run --show-rows   # 预览：读取并打印所有行，不发通知、不写状态
  python monitor.py --init                  # 把当前数据重新记为基线（不发送提醒）
  python monitor.py                          # 正常检查 + 推送（首次运行默认静默建立基线）
  python monitor.py --test-notify            # 给已配置的通知通道发一条测试通知
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import hmac
import json
import logging
import logging.handlers
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = APP_DIR / "config.json"
USER_AGENT = "feishu-onboarding-monitor/1.0"
LOG = logging.getLogger("onboarding")

# tenant_access_token 失效/无效时返回的常见错误码，遇到后强制刷新 token 再重试一次
TOKEN_ERROR_CODES = {99991661, 99991663, 99991664, 99991668, 99991691, 99991694}

DEFAULT_COLUMNS = {
    "name": "姓名",
    "date": "入职日期",
    "department": "部门",
    "position": "岗位",
    "employee_id": "工号",
}
DEFAULT_RULES = {
    "notify_new_rows": True,          # 发现表里“多出来”的记录就提醒
    "notify_onboarding_today": True,  # 入职日期 == 今天（或未来 upcoming_days 天内）就提醒
    "upcoming_days": 0,               # 提前几天提醒；0 表示只在入职当天提醒
    "first_run_silent": True,         # 首次运行只建立基线，不把历史记录当新增刷屏
}
DEFAULT_NOTIFY = {
    "desktop": True,
    "feishu_webhook": "",
    "feishu_secret": "",
}


# --------------------------------------------------------------------------- #
# 异常与日志
# --------------------------------------------------------------------------- #
class MonitorError(RuntimeError):
    """本工具所有可预期错误的基类。"""


class ConfigError(MonitorError):
    pass


class FeishuError(MonitorError):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class NotifyError(MonitorError):
    pass


def setup_logging(log_file: Path, verbose: bool = False) -> None:
    LOG.setLevel(logging.DEBUG if verbose else logging.INFO)
    for h in list(LOG.handlers):
        LOG.removeHandler(h)
        try:
            h.close()
        except Exception:
            pass
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(
            str(log_file), maxBytes=1_000_000, backupCount=3, encoding="utf-8"
        )
        fh.setFormatter(fmt)
        fh.setLevel(logging.DEBUG if verbose else logging.INFO)
        LOG.addHandler(fh)
    except OSError:
        pass  # 日志文件不可写不应导致主流程失败
    if sys.stderr is not None:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        sh.setLevel(logging.INFO)
        LOG.addHandler(sh)


def console(msg: str = "", error: bool = False) -> None:
    """向控制台输出；pythonw 下 stdout/stderr 为 None 时静默跳过。"""
    stream = sys.stderr if error else sys.stdout
    if stream is None:
        return
    try:
        print(msg, file=stream)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# HTTP（urllib）
# --------------------------------------------------------------------------- #
def _http_json(method, url, *, what, headers=None, body=None, timeout=20, retries=2):
    """发送请求并解析 JSON。错误信息里不打印 URL（webhook URL 含密钥）。"""
    data = None
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json; charset=utf-8")

    last_err = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
            try:
                return json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as e:
                raise FeishuError(f"{what}：响应不是合法 JSON（{e}）")
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            msg, code = raw[:300], None
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    msg = str(parsed.get("msg") or parsed.get("message") or parsed.get("error") or raw[:300])
                    code = parsed.get("code", parsed.get("StatusCode"))
            except Exception:
                pass
            last_err = FeishuError(f"{what}：HTTP {e.code} {msg}", code=code)
            if e.code not in (429, 500, 502, 503, 504):
                raise last_err
        except FeishuError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            reason = getattr(e, "reason", e)
            last_err = FeishuError(f"{what}：网络错误 {reason}")
        if attempt < retries:
            time.sleep(1.2 * (attempt + 1))
    raise last_err or FeishuError(f"{what}：请求失败")


# --------------------------------------------------------------------------- #
# 飞书 API 客户端
# --------------------------------------------------------------------------- #
def api_base_for_host(host: str) -> str:
    """根据文档域名选择国内飞书或海外 Lark 的开放平台地址。"""
    return "https://open.larksuite.com/open-apis" if "larksuite.com" in (host or "").lower() else "https://open.feishu.cn/open-apis"


class FeishuClient:
    def __init__(self, app_id, app_secret, api_base="https://open.feishu.cn/open-apis", timeout=20):
        self.app_id = app_id
        self.app_secret = app_secret
        self.api_base = api_base.rstrip("/")
        self.timeout = timeout
        self._token = None
        self._token_deadline = 0.0

    def _url(self, path, params=None):
        url = self.api_base + path
        if params:
            q = {k: v for k, v in params.items() if v not in (None, "")}
            if q:
                url += "?" + urllib.parse.urlencode(q)
        return url

    def tenant_token(self, force=False):
        if not force and self._token and time.time() < self._token_deadline:
            return self._token
        res = _http_json(
            "POST",
            self.api_base + "/auth/v3/tenant_access_token/internal",
            what="获取 tenant_access_token",
            body={"app_id": self.app_id, "app_secret": self.app_secret},
            timeout=self.timeout,
            retries=1,
        )
        if res.get("code") != 0:
            raise FeishuError(
                f"获取 tenant_access_token 失败：code={res.get('code')} msg={res.get('msg')}（请检查 app_id / app_secret）",
                code=res.get("code"),
            )
        self._token = res["tenant_access_token"]
        expire = int(res.get("expire") or 7200)
        self._token_deadline = time.time() + max(60, expire - 300)
        return self._token

    def get(self, path, params=None, what="飞书 API"):
        last_exc = None
        for attempt in range(2):
            try:
                url = self._url(path, params)
                res = _http_json(
                    "GET",
                    url,
                    what=what,
                    headers={"Authorization": "Bearer " + self.tenant_token()},
                    timeout=self.timeout,
                )
            except FeishuError as e:
                last_exc = e
                if attempt == 0 and e.code in TOKEN_ERROR_CODES:
                    self.tenant_token(force=True)
                    continue
                raise
            if res.get("code") != 0:
                err = FeishuError(f"{what} 失败：code={res.get('code')} msg={res.get('msg')}", code=res.get("code"))
                if attempt == 0 and err.code in TOKEN_ERROR_CODES:
                    last_exc = err
                    self.tenant_token(force=True)
                    continue
                raise err
            return res.get("data") or {}
        raise last_exc or FeishuError(f"{what} 失败：token 重试后仍无效")

    # ---- 知识库 ----
    def resolve_wiki(self, node_token):
        data = self.get("/wiki/v2/spaces/get_node", {"token": node_token}, what="解析知识库文档")
        node = data.get("node") or {}
        if not node.get("obj_token"):
            raise FeishuError(
                f"无法解析知识库节点 {node_token}（请确认应用已获得该知识库/页面的阅读权限）"
            )
        return node

    # ---- 多维表格 ----
    def list_bitable_tables(self, app_token):
        items, page_token = [], None
        while True:
            data = self.get(
                f"/bitable/v1/apps/{app_token}/tables",
                {"page_size": 100, "page_token": page_token},
                what="列出多维表格数据表",
            )
            items.extend(data.get("items") or [])
            if not data.get("has_more"):
                break
            page_token = data.get("page_token")
            if not page_token:
                break
        return items

    def list_bitable_records(self, app_token, table_id, view_id=None):
        items, page_token = [], None
        while True:
            data = self.get(
                f"/bitable/v1/apps/{app_token}/tables/{table_id}/records",
                {"page_size": 500, "page_token": page_token, "view_id": view_id},
                what="读取多维表格记录",
            )
            items.extend(data.get("items") or [])
            if not data.get("has_more"):
                break
            page_token = data.get("page_token")
            if not page_token:
                break
        return items

    # ---- 电子表格 ----
    def query_sheets(self, spreadsheet_token):
        data = self.get(
            f"/sheets/v3/spreadsheets/{spreadsheet_token}/sheets/query",
            what="查询电子表格工作表",
        )
        return data.get("sheets") or []

    def read_sheet_values(self, spreadsheet_token, cell_range):
        path = "/sheets/v2/spreadsheets/{}/values/{}".format(
            spreadsheet_token, urllib.parse.quote(cell_range, safe="")
        )
        data = self.get(path, {"valueRenderOption": "ToString"}, what="读取电子表格单元格")
        return (data.get("valueRange") or {}).get("values") or []

    # ---- 云文档（docx） ----
    def list_docx_blocks(self, document_id):
        items, page_token = [], None
        while True:
            data = self.get(
                f"/docx/v1/documents/{document_id}/blocks",
                {"page_size": 500, "page_token": page_token, "document_revision_id": -1},
                what="读取云文档内容块",
            )
            items.extend(data.get("items") or [])
            if not data.get("has_more"):
                break
            page_token = data.get("page_token")
            if not page_token:
                break
        return items


# --------------------------------------------------------------------------- #
# 文档链接解析
# --------------------------------------------------------------------------- #
_URL_KINDS = {
    "sheets": "sheet",
    "base": "bitable",
    "wiki": "wiki",
    "docx": "docx",
    "docs": "docx",
    "doc": "docx",
}


def parse_doc_url(url):
    url = (url or "").strip()
    p = urllib.parse.urlparse(url)
    if p.scheme not in ("http", "https") or not p.netloc:
        raise ConfigError("doc_url 不是有效的飞书文档链接")
    segs = [s for s in p.path.split("/") if s]
    if len(segs) < 2:
        raise ConfigError("doc_url 里找不到文档 token")
    head = segs[0].lower()
    kind = _URL_KINDS.get(head)
    if kind is None:
        raise ConfigError(
            f"暂不支持的飞书链接类型：/{head}/（支持 /sheets/、/base/、/wiki/、/docx/ 开头的分享链接）"
        )
    query = {}
    for k, v in urllib.parse.parse_qs(p.query).items():
        query[k] = v[0]
    return {"kind": kind, "token": segs[1], "query": query, "url": url, "host": p.netloc.lower()}


# --------------------------------------------------------------------------- #
# 字段值归一化
# --------------------------------------------------------------------------- #
def text_of(value):
    """把飞书字段值（富文本段、人员、链接、公式结果等）转成纯文本。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        if value and all(isinstance(v, dict) and ("text" in v) for v in value):
            # 富文本片段：直接拼接，避免把“张三”拆成“张, 三”
            return "".join(str(v.get("text") or "") for v in value).strip()
        parts = [text_of(v) for v in value]
        return ", ".join(x for x in parts if x)
    if isinstance(value, dict):
        for key in ("text", "name", "en_name", "full_name"):
            v = value.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip()
        if "value" in value:
            return text_of(value["value"])
        if isinstance(value.get("link"), str):
            return value["link"].strip()
        return ""
    return str(value).strip()


_DATE_PATTERNS = (
    re.compile(r"^(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?(?:[ T].*)?$"),
    re.compile(r"^(\d{4})(\d{2})(\d{2})$"),
)
_MD_PATTERN = re.compile(r"^(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?$")


def normalize_date(value, today=None):
    """把飞书日期字段 / 表格日期文本统一成 YYYY-MM-DD；无法识别或为空时返回 ""。"""
    if value is None or value == "" or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        num = float(value)
        try:
            # 被存成数字的 YYYYMMDD（例如 xlsx 里日期列是纯数字 20261225）
            if num.is_integer() and 19000101 <= int(num) <= 21001231:
                d = dt.datetime.strptime(str(int(num)), "%Y%m%d")
                return d.strftime("%Y-%m-%d")
            if num >= 1e11:  # 毫秒时间戳（多维表格日期字段）
                d = dt.datetime.fromtimestamp(num / 1000.0)
            elif num >= 1e8:  # 秒时间戳
                d = dt.datetime.fromtimestamp(num)
            elif 20000 <= num <= 80000:  # Excel 日期序列号
                d = dt.datetime(1899, 12, 30) + dt.timedelta(days=num)
            else:
                return ""
        except (OverflowError, OSError, ValueError):
            return ""
        return d.strftime("%Y-%m-%d")

    s = text_of(value)
    if not s:
        return ""
    for pat in _DATE_PATTERNS:
        m = pat.match(s)
        if m:
            try:
                return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
            except ValueError:
                return ""
    m = _MD_PATTERN.match(s)
    if m and today is not None:
        try:
            return dt.date(today.year, int(m.group(1)), int(m.group(2))).isoformat()
        except ValueError:
            return ""
    return ""


def column_letter(n):
    """1 -> A, 26 -> Z, 27 -> AA"""
    s = ""
    n = int(n)
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


# --------------------------------------------------------------------------- #
# 记录抽取
# --------------------------------------------------------------------------- #
FIELD_KEYS = ("name", "date", "department", "position", "employee_id")


def make_person(key, name, date_s, department, position, employee_id):
    return {
        "key": key,
        "name": name,
        "date": date_s,
        "department": department,
        "position": position,
        "employee_id": employee_id,
    }


def fingerprint(name, date_s, department, position):
    raw = "\x1f".join([name, date_s, department, position])
    return "fp:" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]


def person_key(employee_id, name, date_s, department, position):
    if employee_id:
        return "eid:" + employee_id
    return fingerprint(name, date_s, department, position)


def _lookup(mapping, name):
    """在字段字典里按列名取值：先精确匹配，再忽略大小写和首尾空格匹配。"""
    if not name:
        return None
    if name in mapping:
        return mapping[name]
    target = name.strip().lower()
    for k, v in mapping.items():
        if k.strip().lower() == target:
            return v
    return None


def rows_from_bitable(records, cols, today):
    out = []
    for rec in records:
        fields = rec.get("fields") or {}
        get = lambda key: _lookup(fields, cols.get(key))  # noqa: E731
        name = text_of(get("name"))
        if not name:
            continue
        date_s = normalize_date(get("date"), today)
        dept = text_of(get("department"))
        pos = text_of(get("position"))
        eid = text_of(get("employee_id"))
        key = rec.get("record_id") or person_key(eid, name, date_s, dept, pos)
        out.append(make_person(key, name, date_s, dept, pos, eid))
    return out


def rows_from_sheet(values, cols, today):
    """把二维数组解析成人员记录：自动在前 15 行里找包含 columns.name 的表头行。"""
    want_name = cols.get("name") or "姓名"
    header_idx, header = None, []
    for i, row in enumerate((values or [])[:15]):
        cells = [text_of(c) for c in (row or [])]
        if want_name in cells:
            header_idx, header = i, cells
            break
    if header_idx is None:
        raise FeishuError(
            f"在工作表前 15 行里找不到表头列「{want_name}」，请把 columns.name 改成表格里的实际列名"
        )

    idx = {}
    for key in FIELD_KEYS:
        colname = cols.get(key)
        idx[key] = header.index(colname) if colname and colname in header else None
    if idx["name"] is None:
        idx["name"] = header.index(want_name)
    for key, label in (("date", "入职日期"), ("department", "部门"), ("position", "岗位")):
        if cols.get(key) and idx.get(key) is None:
            LOG.warning("表头中找不到列「%s」（%s），该字段将为空", cols.get(key), label)

    out = []
    for row in (values or [])[header_idx + 1:]:
        if not row:
            continue
        cells = list(row)

        def cell(key):
            j = idx.get(key)
            if j is None or j >= len(cells):
                return None
            return cells[j]

        name = text_of(cell("name"))
        if not name or name == want_name:
            continue
        date_s = normalize_date(cell("date"), today)
        dept = text_of(cell("department"))
        pos = text_of(cell("position"))
        eid = text_of(cell("employee_id"))
        out.append(make_person(person_key(eid, name, date_s, dept, pos), name, date_s, dept, pos, eid))
    return out


def rows_from_docx_blocks(blocks, cols, today):
    """从云文档的块结构里提取第一个带表头的表格。"""
    by_id = {b.get("block_id"): b for b in blocks if b.get("block_id")}
    tables = [b for b in blocks if b.get("block_type") == 31]
    if not tables:
        raise FeishuError("文档里没有找到表格（云文档模式只支持读取表格）")

    def block_text(block_id, depth=0):
        if depth > 10:
            return ""
        b = by_id.get(block_id)
        if not b:
            return ""
        parts = []
        for node in b.values():
            if isinstance(node, dict) and isinstance(node.get("elements"), list):
                for el in node["elements"]:
                    tr = el.get("text_run")
                    if isinstance(tr, dict):
                        parts.append(tr.get("content") or "")
                    md = el.get("mention_doc")
                    if isinstance(md, dict):
                        parts.append(md.get("title") or "")
        for child in b.get("children") or []:
            parts.append(block_text(child, depth + 1))
        return "".join(parts).strip()

    for table in tables:
        t = table.get("table") or {}
        prop = t.get("property") or {}
        cols_n = int(prop.get("column_size") or 0)
        cells = t.get("cells") or table.get("children") or []
        if not cells or cols_n <= 0:
            continue
        grid = []
        for i in range(0, len(cells), cols_n):
            grid.append([block_text(cid) for cid in cells[i:i + cols_n]])
        try:
            rows = rows_from_sheet(grid, cols, today)
        except FeishuError:
            continue
        if rows:
            return rows
    raise FeishuError(
        "文档中没有找到包含「%s」表头的表格，请检查 columns.name 是否与文档表格一致"
        % (cols.get("name") or "姓名")
    )


# --------------------------------------------------------------------------- #
# 数据读取入口
# --------------------------------------------------------------------------- #
def fetch_people_from_feishu(cfg, client, today):
    doc = parse_doc_url(cfg["doc_url"])
    kind, token, query = doc["kind"], doc["token"], doc["query"]

    if kind == "wiki":
        node = client.resolve_wiki(token)
        obj_type = (node.get("obj_type") or "").lower()
        token = node["obj_token"]
        LOG.info("知识库节点「%s」解析为 %s", node.get("title") or "", obj_type)
        kind = {
            "bitable": "bitable",
            "sheet": "sheet",
            "sheets": "sheet",
            "docx": "docx",
            "doc": "docx",
            "doc": "docx",
        }.get(obj_type, obj_type)

    cols = cfg["columns"]

    if kind == "bitable":
        table_id = query.get("table")
        view_id = query.get("view") or None
        if not table_id:
            tables = client.list_bitable_tables(token)
            if not tables:
                raise FeishuError("多维表格里没有任何数据表")
            table_id = tables[0]["table_id"]
            LOG.info("链接中未带 table 参数，使用第一个数据表：%s (%s)", tables[0].get("name") or "", table_id)
        records = client.list_bitable_records(token, table_id, view_id)
        LOG.info("从多维表格读取到 %d 条记录（table=%s）", len(records), table_id)
        return rows_from_bitable(records, cols, today)

    if kind == "sheet":
        sheets = client.query_sheets(token)
        if not sheets:
            raise FeishuError("电子表格里没有任何工作表")
        sheet_id = query.get("sheet") or query.get("sheet_id")
        meta = next((s for s in sheets if s.get("sheet_id") == sheet_id), None)
        if meta is None:
            visible = [s for s in sheets if not s.get("hidden")]
            meta = (visible or sheets)[0]
        grid = meta.get("grid_properties") or {}
        max_rows = int(cfg.get("sheet_max_rows") or 3000)
        row_count = max(1, min(int(grid.get("row_count") or 500), max_rows))
        col_count = max(1, min(int(grid.get("column_count") or 26), 200))
        cell_range = f"{meta['sheet_id']}!A1:{column_letter(col_count)}{row_count}"
        values = client.read_sheet_values(token, cell_range)
        LOG.info("从电子表格「%s」读取到 %d 行（范围 %s）", meta.get("title") or meta["sheet_id"], len(values), cell_range)
        return rows_from_sheet(values, cols, today)

    if kind == "docx":
        blocks = client.list_docx_blocks(token)
        LOG.info("从云文档读取到 %d 个内容块", len(blocks))
        return rows_from_docx_blocks(blocks, cols, today)

    raise FeishuError(f"暂不支持的文档类型：{kind}")


def load_mock_people(path, today):
    """读取本地模拟数据（仅测试用）。格式：[{name,date,department,position,employee_id,key}, ...]"""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as e:
        raise MonitorError(f"读取模拟数据失败：{e}")
    records = raw.get("records") if isinstance(raw, dict) else raw
    if not isinstance(records, list):
        raise MonitorError('模拟数据格式应为数组，或 {"records": [...]}')
    out = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        name = text_of(rec.get("name", rec.get("姓名")))
        if not name:
            continue
        date_raw = rec["date"] if "date" in rec else rec.get("入职日期")
        date_s = normalize_date(date_raw, today)
        dept = text_of(rec["department"] if "department" in rec else rec.get("部门"))
        pos = text_of(rec["position"] if "position" in rec else rec.get("岗位"))
        eid = text_of(rec["employee_id"] if "employee_id" in rec else rec.get("工号"))
        key = rec.get("key") or rec.get("record_id") or person_key(eid, name, date_s, dept, pos)
        out.append(make_person(key, name, date_s, dept, pos, eid))
    return out


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
def load_config(path):
    p = Path(path)
    if not p.exists():
        raise ConfigError(f"找不到配置文件 {p}。请先复制 config.example.json 为 config.json 并填写。")
    try:
        raw = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as e:
        raise ConfigError(f"配置文件读取失败（不是合法 JSON？）：{e}")
    if not isinstance(raw, dict):
        raise ConfigError("配置文件内容应为 JSON 对象")

    cfg = {
        "doc_url": str(raw.get("doc_url") or "").strip(),
        "api_base": str(raw.get("api_base") or "").strip(),
        "app_id": str(raw.get("app_id") or "").strip(),
        "app_secret": str(raw.get("app_secret") or "").strip(),
        "columns": {**DEFAULT_COLUMNS, **(raw.get("columns") or {})},
        "rules": {**DEFAULT_RULES, **(raw.get("rules") or {})},
        "notify": {**DEFAULT_NOTIFY, **(raw.get("notify") or {})},
        "state_file": str(raw.get("state_file") or "state.json"),
        "log_file": str(raw.get("log_file") or "logs/monitor.log"),
        "sheet_max_rows": int(raw.get("sheet_max_rows") or 3000),
    }

    # 环境变量优先（不想把密钥写进配置文件时使用）
    for env_key, cfg_key in (
        ("FEISHU_APP_ID", "app_id"),
        ("FEISHU_APP_SECRET", "app_secret"),
    ):
        val = os.environ.get(env_key)
        if val:
            cfg[cfg_key] = val.strip()
    env_webhook = os.environ.get("FEISHU_WEBHOOK")
    if env_webhook:
        cfg["notify"]["feishu_webhook"] = env_webhook.strip()
    env_webhook_secret = os.environ.get("FEISHU_WEBHOOK_SECRET")
    if env_webhook_secret:
        cfg["notify"]["feishu_secret"] = env_webhook_secret.strip()

    base = p.resolve().parent
    for key in ("state_file", "log_file"):
        fp = Path(cfg[key])
        if not fp.is_absolute():
            fp = base / fp
        cfg[key] = str(fp)
    return cfg


# --------------------------------------------------------------------------- #
# 状态与判定
# --------------------------------------------------------------------------- #
def load_state(path):
    p = Path(path)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError) as e:
        LOG.warning("状态文件 %s 读取失败（将视为首次运行）：%s", p, e)
        return {}


def save_state(path, state):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def due_people(people, today, upcoming_days):
    """入职日期落在 [today, today+N] 的人。"""
    horizon = today + dt.timedelta(days=max(0, int(upcoming_days or 0)))
    out = []
    for p in people:
        d = p.get("date") or ""
        if not d:
            continue
        try:
            dd = dt.date.fromisoformat(d)
        except ValueError:
            continue
        if today <= dd <= horizon:
            out.append(p)
    return out


def evaluate(people, state, today, cfg):
    """纯函数：算出本次需要提醒的新增行和入职行（不修改 state）。"""
    rules = cfg["rules"]
    seen = state.get("seen") or {}
    notified = state.get("onboard_notified") or {}
    due_all = due_people(people, today, rules.get("upcoming_days", 0))
    new_rows = []
    due_rows = []
    if rules.get("notify_new_rows", True):
        new_rows = [p for p in people if p["key"] not in seen]
    if rules.get("notify_onboarding_today", True):
        # 同一人同一个入职日期只提醒一次（即使设置了提前 N 天提醒）
        due_rows = [p for p in due_all if notified.get(p["key"]) != p["date"]]
    return {"new": new_rows, "due": due_rows, "due_all": due_all}


def commit_state(state, people, today_s, mark_due, now=None):
    """更新内存中的 state：所有当前记录记为已见；mark_due 里的人记为已提醒。"""
    seen = state.setdefault("seen", {})
    notified = state.setdefault("onboard_notified", {})
    for p in people:
        entry = seen.get(p["key"])
        if entry is None:
            seen[p["key"]] = {"name": p["name"], "date": p["date"], "first_seen": today_s}
        else:
            entry["name"] = p["name"]
            entry["date"] = p["date"]
    for p in mark_due:
        notified[p["key"]] = p["date"]
    keys_now = {p["key"] for p in people}
    for k in list(notified.keys()):
        if k not in keys_now:
            del notified[k]
    now_iso = (now or dt.datetime.now().astimezone()).isoformat(timespec="seconds")
    state.setdefault("initialized_at", now_iso)
    state["last_run"] = now_iso
    state["version"] = 1
    return state


# --------------------------------------------------------------------------- #
# 消息拼装
# --------------------------------------------------------------------------- #
def compose_messages(new_rows, due_rows, today, cfg):
    today_s = today.isoformat()
    upcoming = max(0, int(cfg["rules"].get("upcoming_days", 0) or 0))

    by_key = {}
    order = []
    for p in list(new_rows) + list(due_rows):
        if p["key"] not in by_key:
            by_key[p["key"]] = p
            order.append(p["key"])
    union = [by_key[k] for k in order]
    new_keys = {p["key"] for p in new_rows}
    due_keys = {p["key"] for p in due_rows}

    title = f"入职提醒 · {today_s}"
    today_due = [p for p in due_rows if p.get("date") == today_s]
    later_due = [p for p in due_rows if (p.get("date") or "") > today_s]
    parts = []
    if new_rows:
        parts.append(f"新增记录 {len(new_rows)} 条")
    if today_due:
        parts.append(f"今日入职 {len(today_due)} 人")
    if later_due:
        parts.append(f"即将入职 {len(later_due)} 人" + (f"（未来 {upcoming} 天内）" if upcoming else ""))

    lines = [f"【入职列表提醒】{today_s}", " · ".join(parts)]
    for p in union:
        seg = [p["name"]]
        extra = [x for x in (p.get("department"), p.get("position")) if x]
        if extra:
            seg.append(" / ".join(extra))
        if p.get("date"):
            seg.append("入职 " + p["date"])
        tags = []
        if p["key"] in new_keys:
            tags.append("新增")
        if p["key"] in due_keys:
            tags.append("今日入职" if p.get("date") == today_s else "即将入职")
        line = "• " + " ｜ ".join(seg)
        if tags:
            line += "（" + "、".join(tags) + "）"
        lines.append(line)
    if cfg.get("doc_url"):
        lines.append("文档：" + cfg["doc_url"])
    text = "\n".join(lines)

    short_people = []
    for p in union[:4]:
        seg = p["name"]
        if p.get("department"):
            seg += "（" + p["department"] + "）"
        if p.get("date"):
            seg += " " + p["date"]
        short_people.append(seg)
    if len(union) > 4:
        short_people.append(f"等共 {len(union)} 人")
    toast_body = " · ".join(parts) + "\n" + "\n".join(short_people)
    return {"title": title, "text": text, "toast_title": title, "toast_body": toast_body}


# --------------------------------------------------------------------------- #
# 通知通道
# --------------------------------------------------------------------------- #
def _run_cmd(cmd, timeout, env=None):
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, env=env, **kwargs
        )
    except FileNotFoundError:
        raise NotifyError(f"找不到命令：{cmd[0]}")
    except subprocess.TimeoutExpired:
        raise NotifyError(f"命令执行超时：{cmd[0]}")
    if proc.returncode != 0:
        detail = (proc.stdout or "").strip() or (proc.stderr or "").strip()
        raise NotifyError((detail or f"exit {proc.returncode}")[:400])
    return proc.stdout


_WIN_TOAST_PS = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
try {
    [void][Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
    [void][Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]
    $template = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
    $xml = $template.GetXml()
    $doc = New-Object Windows.Data.Xml.Dom.XmlDocument
    $doc.LoadXml($xml)
    $nodes = $doc.GetElementsByTagName('text')
    $nodes.Item(0).InnerText = [Environment]::GetEnvironmentVariable('ONBOARD_TOAST_TITLE')
    $nodes.Item(1).InnerText = [Environment]::GetEnvironmentVariable('ONBOARD_TOAST_BODY')
    $toast = New-Object Windows.UI.Notifications.ToastNotification $doc
    $appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
    $notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId)
    $notifier.Show($toast)
} catch {
    Write-Output ("TOAST_FAILED: " + $_.Exception.Message)
    exit 1
}
"""

# 桌面弹窗兜底（系统不支持/不允许 WinRT Toast 时使用）。ASCII 脚本 + 环境变量传中文，避免脚本编码问题。
_WIN_POPUP_VBS = """Set sh = CreateObject("WScript.Shell")
title = sh.ExpandEnvironmentStrings("%ONBOARD_POPUP_TITLE%")
body = sh.ExpandEnvironmentStrings("%ONBOARD_POPUP_BODY%")
sh.Popup body, 15, title, 64
"""


def _windows_toast(title, body):
    env = os.environ.copy()
    env["ONBOARD_TOAST_TITLE"] = title
    env["ONBOARD_TOAST_BODY"] = body
    encoded = base64.b64encode(_WIN_TOAST_PS.encode("utf-16-le")).decode("ascii")
    exe = None
    for cand in ("powershell.exe", "pwsh.exe"):
        try:
            exe = shutil.which(cand)
        except Exception:
            exe = None
        if exe:
            break
    if not exe:
        raise NotifyError("找不到 powershell.exe")
    _run_cmd([exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded], timeout=30, env=env)


def _windows_popup(title, body):
    """用 Windows Script Host 弹出一个带超时自动关闭的消息框，无需第三方组件。"""
    script_path = Path(__file__).resolve().parent / "logs" / "_desktop_popup.vbs"
    try:
        script_path.parent.mkdir(parents=True, exist_ok=True)
        if not script_path.exists() or script_path.read_text(encoding="ascii", errors="ignore") != _WIN_POPUP_VBS:
            script_path.write_text(_WIN_POPUP_VBS, encoding="ascii")
    except OSError:
        import tempfile
        script_path = Path(tempfile.gettempdir()) / "_onboarding_desktop_popup.vbs"
        script_path.write_text(_WIN_POPUP_VBS, encoding="ascii")
    wscript = shutil.which("wscript.exe") or shutil.which("wscript")
    if not wscript:
        raise NotifyError("找不到 wscript.exe，无法显示桌面弹窗")
    env = os.environ.copy()
    env["ONBOARD_POPUP_TITLE"] = title
    env["ONBOARD_POPUP_BODY"] = body
    _run_cmd([wscript, "//nologo", str(script_path)], timeout=30, env=env)


def notify_desktop(title, body):
    """跨平台桌面通知。Windows 优先用 WinRT Toast，失败时自动降级为桌面向导弹窗。"""
    if platform.system() == "Windows":
        try:
            _windows_toast(title, body)
        except NotifyError as e:
            first = (str(e).splitlines() or [""])[0][:160]
            LOG.warning("系统 Toast 通知不可用（%s），改用桌面弹窗", first)
            _windows_popup(title, body)
        return
    if platform.system() == "Darwin":
        def q(s):
            return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
        _run_cmd(["osascript", "-e", f"display notification {q(body)} with title {q(title)}"], timeout=15)
        return
    _run_cmd(["notify-send", "--app-name=入职提醒", title, body], timeout=10)


def feishu_webhook_payload(text, secret="", timestamp=None):
    payload = {"msg_type": "text", "content": {"text": text}}
    if secret:
        ts = str(int(timestamp if timestamp is not None else time.time()))
        string_to_sign = f"{ts}\n{secret}"
        digest = hmac.new(string_to_sign.encode("utf-8"), digestmod=hashlib.sha256).digest()
        payload["timestamp"] = ts
        payload["sign"] = base64.b64encode(digest).decode("utf-8")
    return payload


def notify_feishu_webhook(webhook, text, secret="", timeout=15):
    payload = feishu_webhook_payload(text, secret)
    try:
        res = _http_json("POST", webhook, what="飞书机器人 webhook", body=payload, timeout=timeout, retries=1)
    except FeishuError as e:
        raise NotifyError(str(e))
    code = res.get("code", res.get("StatusCode", 0))
    if code not in (0, None):
        raise NotifyError(f"飞书机器人返回错误：code={code} msg={res.get('msg') or res.get('StatusMessage')}")


def dispatch_notifications(cfg, msg):
    """向所有已启用的通道发送。只要有一个成功就算成功；全部失败抛 NotifyError。"""
    notify_cfg = cfg["notify"]
    channels = []
    if notify_cfg.get("desktop"):
        channels.append("desktop")
    webhook = (notify_cfg.get("feishu_webhook") or "").strip()
    if webhook:
        channels.append("feishu")
    if not channels:
        raise ConfigError("没有启用任何通知通道：请将 notify.desktop 设为 true，或配置 notify.feishu_webhook")

    ok = 0
    errors = []
    for ch in channels:
        try:
            if ch == "desktop":
                notify_desktop(msg["toast_title"], msg["toast_body"])
            else:
                notify_feishu_webhook(webhook, msg["text"], (notify_cfg.get("feishu_secret") or "").strip())
            ok += 1
            LOG.info("通知已通过 %s 发送", "桌面通知" if ch == "desktop" else "飞书机器人")
        except Exception as e:
            errors.append(f"{ch}: {e}")
            LOG.error("通知通道 %s 发送失败：%s", ch, e)
    if ok == 0:
        raise NotifyError("所有通知通道均发送失败：" + "；".join(errors))
    return ok, errors


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def build_parser():
    p = argparse.ArgumentParser(
        description="飞书入职列表每日提醒（本地运行）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="配置文件路径（默认：脚本目录下的 config.json）")
    p.add_argument("--dry-run", action="store_true", help="只预览：不发送通知、不写入状态文件")
    p.add_argument("--init", action="store_true", help="把当前列表重新记为基线（不发送提醒，清空旧的已见记录）")
    p.add_argument("--show-rows", action="store_true", help="打印读取到的全部记录（用于核对列名映射）")
    p.add_argument("--test-notify", action="store_true", help="向已配置的通知通道发送一条测试通知")
    p.add_argument("--as-of", metavar="YYYY-MM-DD", help="以指定日期作为“今天”（测试/补跑用）")
    p.add_argument("--mock-file", help="使用本地模拟数据 JSON（测试用，不访问飞书）")
    p.add_argument("--verbose", action="store_true", help="输出更详细的日志")
    return p


def run(args):
    cfg = load_config(args.config)
    setup_logging(Path(cfg["log_file"]), verbose=args.verbose)

    if args.test_notify:
        msg = {
            "title": "入职提醒（测试）",
            "text": "【入职列表提醒】测试通知：飞书机器人通知通道配置成功。",
            "toast_title": "入职提醒（测试）",
            "toast_body": "桌面通知通道配置成功。\n正式提醒将在检测到新入职人员时发送。",
        }
        ok, errors = dispatch_notifications(cfg, msg)
        console(f"测试通知已发送，成功通道数：{ok}")
        if errors:
            console("部分通道发送失败：" + "；".join(errors))
        return 0

    today = dt.date.fromisoformat(args.as_of) if args.as_of else dt.date.today()

    # 1) 读取数据
    if args.mock_file:
        people = load_mock_people(args.mock_file, today)
        LOG.info("使用本地模拟数据 %s，共 %d 条", args.mock_file, len(people))
    else:
        doc_url = cfg.get("doc_url") or ""
        if not doc_url:
            raise ConfigError("doc_url 未配置：请把飞书入职列表的分享链接填到 config.json")
        app_id, app_secret = cfg.get("app_id", ""), cfg.get("app_secret", "")
        if not app_id or not app_secret:
            raise ConfigError("缺少 app_id / app_secret：请在 config.json 填写（或设置环境变量 FEISHU_APP_ID / FEISHU_APP_SECRET）")
        doc = parse_doc_url(doc_url)
        api_base = cfg.get("api_base") or api_base_for_host(doc["host"])
        client = FeishuClient(app_id, app_secret, api_base=api_base)
        people = fetch_people_from_feishu(cfg, client, today)

    if args.show_rows:
        console(f"共读取到 {len(people)} 条记录：")
        for p in people:
            console(
                "  - {name} | 入职日期={date} | 部门={department} | 岗位={position} | 工号={employee_id} | key={key}".format(**p)
            )

    rules = cfg["rules"]
    if people and rules.get("notify_onboarding_today", True) and not any(p["date"] for p in people):
        LOG.warning(
            "没有解析到任何入职日期，请检查 columns.date（当前：%r）是否与表格列名一致",
            cfg["columns"].get("date"),
        )

    # 2) 读取状态
    state_path = Path(cfg["state_file"])
    state = load_state(state_path)
    baseline = bool(args.init) or not state.get("initialized_at")
    if args.init:
        state = {"seen": {}, "onboard_notified": {}}
    report = evaluate(people, state, today, cfg)

    # 3) 首次运行 / 显式重置：静默建立基线
    if baseline and rules.get("first_run_silent", True):
        if args.dry_run:
            console(f"[dry-run] 首次运行/重置基线：当前共 {len(people)} 条记录，将建立基线、不发送提醒。")
            LOG.info("dry-run 基线预览：记录 %d 条，今日/近期入职 %d 人", len(people), len(report["due_all"]))
            return 0
        commit_state(state, people, today.isoformat(), report["due_all"])
        save_state(state_path, state)
        LOG.info("基线已建立：记录 %d 条（不发送提醒）", len(people))
        console(f"基线已建立：当前共 {len(people)} 条记录，不发送提醒。")
        return 0

    # 4) 没有需要提醒的内容
    if not report["new"] and not report["due"]:
        LOG.info("检查完成：共 %d 条记录，没有新增或今日/即将入职人员", len(people))
        if not args.dry_run:
            commit_state(state, people, today.isoformat(), [])
            save_state(state_path, state)
        console(f"检查完成：共 {len(people)} 条记录，无新提醒。")
        return 0

    # 5) 有内容：拼消息、发送、成功后更新状态
    msg = compose_messages(report["new"], report["due"], today, cfg)
    if args.dry_run:
        console("[dry-run] 将发送以下通知（未发送、未写入状态）：")
        console("----- 飞书 / 完整文本 -----")
        console(msg["text"])
        console("----- 桌面通知 -----")
        console(msg["toast_title"])
        console(msg["toast_body"])
        LOG.info("dry-run：新增 %d 条，今日/近期入职 %d 人（未发送）", len(report["new"]), len(report["due"]))
        return 0

    ok, errors = dispatch_notifications(cfg, msg)
    commit_state(state, people, today.isoformat(), report["due"])
    save_state(state_path, state)
    LOG.info(
        "检查完成并已通知：新增 %d 条，今日/近期入职 %d 人，成功通道 %d 个%s",
        len(report["new"]), len(report["due"]), ok, ("，失败：" + "；".join(errors)) if errors else "",
    )
    console(msg["text"])
    if errors:
        console("部分通道发送失败：" + "；".join(errors))
    return 0


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return run(args)
    except (MonitorError, ValueError) as e:
        if not LOG.handlers:
            setup_logging(APP_DIR / "logs" / "monitor.log")
        LOG.error("运行失败：%s", e)
        console("运行失败：" + str(e), error=True)
        # 尽量把失败原因推到飞书机器人，避免计划任务静默失效
        try:
            cfg = load_config(args.config)
            webhook = (cfg.get("notify", {}).get("feishu_webhook") or "").strip()
            if webhook:
                notify_feishu_webhook(
                    webhook,
                    f"【入职列表监控】运行失败：{e}",
                    (cfg.get("notify", {}).get("feishu_secret") or "").strip(),
                )
        except Exception:
            pass
        return 1
    except Exception as e:  # 未预期的异常也写日志并返回非零
        if not LOG.handlers:
            setup_logging(APP_DIR / "logs" / "monitor.log")
        LOG.exception("未预期的错误：%s", e)
        console("运行失败：" + str(e), error=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
