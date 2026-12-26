#!/usr/bin/env python3
"""方式一：用本机 Edge 登录态自动导出飞书在线表格，再交给 local_monitor.py 提醒。

特点：
- 不需要飞书管理员权限、不需要企业自建应用。
- 使用独立的浏览器配置目录（默认 browser_profile/），首次运行 --setup / --login
  时手动登录一次，之后定时任务复用该登录态。
- 自动打开在线表格 → 左上角“菜单” → “表格” → “下载为” → “本地 Excel 表格(.xlsx)”
  （旧版/其他布局自动回退到工具栏“更多” → “下载为”），保存后调用 local_monitor.py。

首次使用：
    python auto_fetch.py --setup --url "https://xxx.feishu.cn/sheets/xxxx"
    # 在弹出的 Edge 窗口里登录；页面就绪后脚本会自动保存登录态并关闭浏览器。

日常运行：
    python auto_fetch.py --config online_config.json
    python auto_fetch.py --config online_config.json --export-only   # 只导出，不提醒
    python auto_fetch.py --config online_config.json --dry-run       # 导出后只预览提醒

注意：飞书网页改版时，菜单文案可能变化；可在 online_config.json 的 menu 中调整正则。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import logging.handlers
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

SCRIPT_DIR = Path(__file__).resolve().parent
VENDOR_DIR = SCRIPT_DIR / "vendor"
if VENDOR_DIR.is_dir() and str(VENDOR_DIR) not in sys.path:
    sys.path.insert(0, str(VENDOR_DIR))

DEFAULT_CONFIG_PATH = SCRIPT_DIR / "online_config.json"
DEFAULT_MENU = {
    "more": r"更多|更多操作|More|…|\.\.\.",
    "main_menu": r"^菜单$|^Menu$",
    "sheet_menu": r"^表格$|^文件$|^Sheet$|^File$",
    "download_as": r"下载为|Download as",
    "table_download_as": r"表格下载为|Table download as",
    "current_sheet_download_as": r"当前工作表下载为|Current worksheet download as",
    "excel": r"本地\s*Excel|Local\s+Excel|\.xlsx",
}

LOG = logging.getLogger("auto_fetch")


class AutoFetchError(Exception):
    """自动导出流程中可读的错误。"""


class ConfigError(AutoFetchError):
    pass


class LoginRequiredError(AutoFetchError):
    pass


class PageNotReadyError(AutoFetchError):
    pass


class MenuNotFoundError(AutoFetchError):
    pass


class DownloadError(AutoFetchError):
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
        pass
    if sys.stdout is not None:
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        sh.setLevel(logging.INFO)
        LOG.addHandler(sh)


def console(msg: str = "") -> None:
    if sys.stdout is not None:
        try:
            print(msg, flush=True)
        except Exception:
            pass


def _read_json(path: Path) -> dict:
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except FileNotFoundError as e:
        raise ConfigError(f"找不到配置文件：{path}") from e
    except json.JSONDecodeError as e:
        raise ConfigError(
            f"配置文件不是合法 JSON：{path}（第 {e.lineno} 行第 {e.colno} 列：{e.msg}）"
        ) from e
    if not isinstance(data, dict):
        raise ConfigError(f"配置文件顶层应为 JSON 对象：{path}")
    return data


def _resolve_path(base: Path, value: str, default: str) -> Path:
    p = Path(str(value or default)).expanduser()
    if not p.is_absolute():
        p = base / p
    return p.resolve()


def _mask_url(url: str) -> str:
    """日志里去掉 query / fragment，避免把可能的 token 写进日志。"""
    try:
        u = urlparse(url)
        return f"{u.scheme}://{u.netloc}{u.path}"
    except Exception:
        return "(url)"


def load_config(path: str | Path = DEFAULT_CONFIG_PATH) -> dict:
    cfg_path = Path(path).expanduser().resolve()
    raw = _read_json(cfg_path)
    base = cfg_path.parent
    default_download_dir = str(Path.home() / "Downloads")

    doc_url = str(raw.get("doc_url") or "").strip()
    allow_local = bool(raw.get("allow_local_test_url", False))
    if doc_url:
        u = urlparse(doc_url)
        if u.scheme == "file":
            if not allow_local:
                raise ConfigError("doc_url 不能是 file://；如仅用于本地模拟测试，请设置 allow_local_test_url=true")
        elif u.scheme not in ("http", "https") or not u.netloc:
            raise ConfigError("doc_url 不是合法的在线文档链接（应形如 https://xxx.feishu.cn/sheets/xxxx）")
        elif not allow_local and not re.search(r"(feishu\.cn|larksuite\.com|larkoffice\.com)$", u.hostname or "", re.I):
            LOG.warning("doc_url 域名不像飞书/Lark（%s），将按普通网页尝试", u.hostname)

    menu = dict(DEFAULT_MENU)
    user_menu = raw.get("menu")
    if isinstance(user_menu, dict):
        for k, v in user_menu.items():
            if isinstance(v, str) and v.strip():
                menu[k] = v
    for k, v in menu.items():
        try:
            re.compile(v, re.I)
        except re.error as e:
            raise ConfigError(f"menu.{k} 正则不合法：{e}") from e

    cfg: dict[str, Any] = {
        "config_path": cfg_path,
        "doc_url": doc_url,
        "sheet_name": str(raw.get("sheet_name") or ""),
        "download_dir": _resolve_path(base, raw.get("download_dir") or default_download_dir, default_download_dir),
        "download_filename": str(raw.get("download_filename") or "入职名单_auto.xlsx"),
        "local_config": _resolve_path(base, raw.get("local_config", "local_config.json"), "local_config.json"),
        "profile_dir": _resolve_path(base, raw.get("profile_dir", "browser_profile"), "browser_profile"),
        "browser_channel": str(raw.get("browser_channel", "msedge") or "msedge"),
        "browser_executable": str(raw.get("browser_executable") or ""),
        "headless": bool(raw.get("headless", True)),
        "login_timeout_seconds": int(raw.get("login_timeout_seconds", 300)),
        "page_ready_timeout_seconds": int(raw.get("page_ready_timeout_seconds", 90)),
        "download_timeout_seconds": int(raw.get("download_timeout_seconds", 120)),
        "local_monitor_timeout_seconds": int(raw.get("local_monitor_timeout_seconds", 180)),
        "allow_local_test_url": allow_local,
        "menu": menu,
        "raw": raw,
    }
    if not re.search(r"\.xlsx$", cfg["download_filename"], re.I):
        raise ConfigError("download_filename 必须以 .xlsx 结尾")
    return cfg


def save_doc_url(path: Path, url: str) -> None:
    raw = _read_json(path)
    raw["doc_url"] = url.strip()
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def ensure_runtime_temp() -> None:
    """Playwright 的驱动需要可写的临时目录；放到项目内避免用户 Temp 权限问题。"""
    run_tmp = SCRIPT_DIR / ".run_tmp"
    run_tmp.mkdir(parents=True, exist_ok=True)
    os.environ["TMP"] = str(run_tmp)
    os.environ["TEMP"] = str(run_tmp)


@dataclass
class Target:
    x: float
    y: float
    tag: str
    text: str
    attrs: str
    score: float
    area: float

    def short(self) -> str:
        return f"<{self.tag} text={self.text!r} attrs={self.attrs!r} @({self.x:.0f},{self.y:.0f})>"


_FIND_JS = r"""
(args) => {
  const pattern = args.pattern;
  const preferTop = !!args.preferTop;
  const menuOnly = !!args.menuOnly;
  let re;
  try { re = new RegExp(pattern, 'i'); } catch (e) { return []; }
  const els = Array.from(document.querySelectorAll('button, [role="button"], [role="menuitem"], [role="menuitemradio"], [role="tab"], a, div, span, li'));
  const out = [];
  for (const el of els) {
    const style = getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || style.pointerEvents === 'none') continue;
    if (el.getClientRects().length === 0) continue;
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) continue;
    if (rect.bottom < 0 || rect.top > innerHeight || rect.right < 0 || rect.left > innerWidth) continue;
    const attrs = [el.getAttribute('aria-label'), el.getAttribute('title'), el.getAttribute('data-tooltip'), el.getAttribute('data-testid'), el.getAttribute('data-menu-id')].filter(Boolean).join(' ');
    const text = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
    const attrHit = !!attrs && re.test(attrs);
    const textHit = !!text && text.length <= 90 && re.test(text);
    if (!attrHit && !textHit) continue;
    const inMenu = !!el.closest('[role="menu"], [role="listbox"], [role="dialog"], .ud__menu, .lark-menu, [class*="menu"]');
    if (menuOnly && !inMenu) continue;
    const area = rect.width * rect.height;
    let score = (attrHit ? 3 : 0) + (textHit ? 2 : 0);
    if (inMenu) score += 10;
    if (preferTop && rect.top < Math.min(240, innerHeight * 0.3)) score += 6;
    if (area < 9000) score += 2;
    if (area > innerWidth * innerHeight * 0.25) score -= 8;
    if (text.length > 40) score -= 2;
    out.push({x: rect.left + rect.width / 2, y: rect.top + rect.height / 2, tag: el.tagName, text: text.slice(0, 90), attrs: attrs.slice(0, 120), score, area});
  }
  out.sort((a, b) => (b.score - a.score) || (a.area - b.area));
  return out.slice(0, 12);
}
"""


def _find_targets(page, pattern: str, *, prefer_top: bool = False, menu_only: bool = False) -> list[Target]:
    try:
        rows = page.evaluate(_FIND_JS, {"pattern": pattern, "preferTop": prefer_top, "menuOnly": menu_only})
    except Exception as e:
        LOG.debug("查找元素失败（%s）：%s", pattern, e)
        return []
    return [
        Target(
            x=float(r.get("x", 0)), y=float(r.get("y", 0)), tag=str(r.get("tag", "")),
            text=str(r.get("text", "")), attrs=str(r.get("attrs", "")),
            score=float(r.get("score", 0)), area=float(r.get("area", 0)),
        )
        for r in rows
    ]


def _wait_for_target(
    page, pattern: str, *, timeout: float, prefer_top: bool = False, menu_only: bool = False,
    require_menu: bool = False,
) -> Target | None:
    deadline = time.monotonic() + max(0.1, timeout)
    while True:
        targets = _find_targets(page, pattern, prefer_top=prefer_top, menu_only=menu_only)
        if targets:
            if require_menu and all(t.score < 10 for t in targets):
                # 允许没带 role=menu 的浮层，但要求分数不能太低（避免命中正文）
                if targets[0].score < 5:
                    targets = []
            if targets:
                return targets[0]
        if time.monotonic() >= deadline:
            return None
        page.wait_for_timeout(250)


def _wait_for_menu_row(page, pattern: str, *, timeout: float = 3.0) -> Target | None:
    """在菜单候选中优先选择整行菜单项，而不是行内的小图标（二者文本可能相同）。

    例如飞书“下载为”行内有一个 width≈80 的图标 DIV，getBoundingClientRect 中心也在
    菜单上，但悬停/点击它不会展开子菜单；真正的可交互行是 area 更大的 LI/DIV。
    """
    deadline = time.monotonic() + max(0.1, timeout)
    while True:
        targets = _find_targets(page, pattern, menu_only=True)
        if targets:
            top_score = max(t.score for t in targets)
            rows = [t for t in targets if t.score >= top_score - 0.01 and len(t.text) <= 50]
            if rows:
                return max(rows, key=lambda t: t.area)
            return targets[0]
        if time.monotonic() >= deadline:
            return None
        page.wait_for_timeout(250)


def _click_target(page, target: Target) -> None:
    page.mouse.move(target.x, target.y)
    page.wait_for_timeout(150)
    page.mouse.click(target.x, target.y)


def _is_login_page(page) -> bool:
    try:
        url = page.url or ""
    except Exception:
        url = ""
    try:
        title = page.title() or ""
    except Exception:
        title = ""
    host = (urlparse(url).hostname or "").lower()
    if any(h in host for h in ("accounts.feishu.cn", "passport.feishu.cn", "login.feishu.cn", "accounts.larksuite.com")):
        return True
    if re.search(r"/(login|signin|sign-in|passport)(/|$)", urlparse(url).path or "", re.I):
        return True
    if re.search(r"登录|Log in|Sign in", title, re.I) and "飞书" not in title and "Feishu" not in title and "Lark" not in title:
        return True
    return False


def _doc_ready(page, sheet_name: str) -> bool:
    try:
        body = page.evaluate("() => document.body ? document.body.innerText : ''") or ""
    except Exception:
        return False
    if sheet_name and sheet_name in body:
        return True
    # 不依赖具体表名时的兜底：页面同时出现“分享”和“评论/表格/Sheet”
    if re.search(r"\b(分享|Share)\b", body, re.I) and re.search(r"(评论|Comment|电子表格|在线表格|Sheet)", body, re.I):
        return True
    return False


def _wait_for_page(page, cfg: dict, *, interactive: bool) -> None:
    timeout = cfg["login_timeout_seconds"] if interactive else cfg["page_ready_timeout_seconds"]
    deadline = time.monotonic() + timeout
    announced_login = False
    last_state = ""
    while True:
        if _is_login_page(page):
            state = "login"
            if not interactive:
                raise LoginRequiredError(
                    "飞书登录态已失效或尚未登录。请在普通桌面终端运行：python auto_fetch.py --login（--config 指向同一配置）完成一次登录。"
                )
            if not announced_login:
                console(f"需要在弹出的浏览器窗口中登录飞书（扫码或账号密码）。登录后会自动继续，最多等待 {timeout} 秒……")
                LOG.info("检测到飞书登录页，等待用户手动登录（最多 %s 秒）", timeout)
                announced_login = True
        elif _doc_ready(page, cfg["sheet_name"]):
            LOG.info("页面已就绪：%s（标题：%s）", _mask_url(page.url), page.title()[:80])
            return
        else:
            state = "loading"
            if interactive and announced_login and last_state == "login":
                LOG.info("已离开登录页，正在等待在线表格加载完成……")
        if state != last_state:
            LOG.debug("页面状态：%s（%s）", state, _mask_url(page.url))
            last_state = state
        if time.monotonic() >= deadline:
            raise PageNotReadyError(
                f"等待在线表格就绪超时（{timeout} 秒）。当前地址：{_mask_url(page.url)}。"
                "如果地址是飞书登录页请先运行 --login；如果地址是文档但未加载出工作表，请检查网络或把 page_ready_timeout_seconds 调大。"
            )
        page.wait_for_timeout(1000)


def _diagnose_page(page) -> None:
    """失败时把可见按钮/菜单文字写入日志，方便调整 menu 正则。"""
    try:
        info = page.evaluate(
            """() => {
              const out = [];
              for (const el of document.querySelectorAll('button, [role="button"], [role="menuitem"], [aria-label], [title], [data-tooltip]')) {
                const st = getComputedStyle(el);
                const r = el.getBoundingClientRect();
                if (st.display === 'none' || st.visibility === 'hidden' || r.width <= 0 || r.height <= 0) continue;
                const text = (el.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 60);
                const attrs = ['aria-label','title','data-tooltip','data-testid'].map(k => el.getAttribute(k)).filter(Boolean).join(' | ').slice(0, 100);
                if (text || attrs) out.push({tag: el.tagName, text, attrs, x: Math.round(r.left), y: Math.round(r.top)});
                if (out.length >= 90) break;
              }
              return out;
            }"""
        )
    except Exception as e:
        LOG.debug("诊断页面失败：%s", e)
        return
    try:
        LOG.error("页面可见控件摘要：%s", json.dumps(info, ensure_ascii=False))
    except Exception:
        pass


def _save_failure_artifacts(page, cfg: dict, reason: str) -> None:
    if page is None:
        return
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    log_dir = SCRIPT_DIR / "logs"
    log_dir.mkdir(exist_ok=True)
    shot = log_dir / f"auto_failure_{stamp}.png"
    try:
        page.screenshot(path=str(shot), full_page=False)
        LOG.info("失败截图已保存：%s", shot)
    except Exception as e:
        LOG.debug("保存失败截图失败：%s", e)
    LOG.debug("失败原因：%s；URL=%s；标题=%s", reason, _mask_url(page.url) if page else "", (page.title() if page else ""))
    _diagnose_page(page)


def _reveal_submenu(page, target: Target, child_patterns: list[str], timeout: float = 4.0) -> bool:
    """悬停展开子菜单；部分版本要点一下才展开，所以悬停后没看到子项再补一次点击。"""
    page.mouse.move(target.x, target.y)
    page.wait_for_timeout(450)
    for pat in child_patterns:
        if _wait_for_target(page, pat, timeout=0.35, menu_only=True):
            return True
    LOG.debug("悬停未展开子菜单，改为点击：%s", target.short())
    page.mouse.click(target.x, target.y)
    page.wait_for_timeout(500)
    for pat in child_patterns:
        if _wait_for_target(page, pat, timeout=1.2, menu_only=True):
            return True
    return False


def _select_excel_from_download_menu(page, menu: dict, dl_as: Target) -> Target | None:
    """在“下载为”子菜单里依次尝试：直接 Excel、表格下载为→Excel、当前工作表下载为→Excel。"""
    children = [menu["excel"], menu["table_download_as"], menu["current_sheet_download_as"]]
    _reveal_submenu(page, dl_as, children, timeout=3)
    excel = _wait_for_menu_row(page, menu["excel"], timeout=1.2)

    if not excel:
        table = _wait_for_menu_row(page, menu["table_download_as"], timeout=2.5)
        if table:
            LOG.debug("表格下载为：%s", table.short())
            _reveal_submenu(page, table, [menu["excel"]], timeout=3)
            excel = _wait_for_menu_row(page, menu["excel"], timeout=5)

    if not excel:
        current = _wait_for_menu_row(page, menu["current_sheet_download_as"], timeout=1.2)
        if current:
            LOG.debug("当前工作表下载为：%s", current.short())
            _reveal_submenu(page, current, [menu["excel"]], timeout=3)
            excel = _wait_for_menu_row(page, menu["excel"], timeout=3)
    return excel


def _pick_entry_button(page, menu: dict, *, timeout: float = 15.0) -> tuple[str | None, Target | None]:
    """等待页面真正加载出导出入口：优先左上角“菜单”，否则回退“更多”。"""
    started = time.monotonic()
    deadline = started + max(0.2, timeout)
    more_seen: Target | None = None
    while True:
        mains = _find_targets(
            page, menu.get("main_menu", r"^菜单$|^Menu$"), prefer_top=True
        )
        if mains:
            return "main", mains[0]
        mores = _find_targets(page, menu["more"], prefer_top=True)
        if mores:
            more_seen = mores[0]
            # 给“菜单”按钮一点时间出现，避免页面刚加载时误选工具栏“更多”
            if time.monotonic() - started >= 2.0:
                return "more", more_seen
        if time.monotonic() >= deadline:
            return ("more", more_seen) if more_seen else (None, None)
        page.wait_for_timeout(250)


def _try_main_menu_flow(page, menu: dict, main_menu: Target) -> bool:
    """尝试：菜单 → 表格 → 下载为 → 本地 Excel 表格(.xlsx)。成功点击导出则返回 True。"""
    LOG.debug("主菜单按钮：%s", main_menu.short())
    _click_target(page, main_menu)
    page.wait_for_timeout(800)
    sheet_tab = _wait_for_menu_row(
        page, menu.get("sheet_menu", r"^表格$|^文件$|^Sheet$|^File$"), timeout=4.0
    )
    if not sheet_tab:
        LOG.debug("顶部菜单里没有找到“表格”入口")
        return False
    LOG.debug("表格菜单：%s", sheet_tab.short())
    _reveal_submenu(page, sheet_tab, [menu["download_as"], menu["excel"]], timeout=3.0)
    dl_as = _wait_for_menu_row(page, menu["download_as"], timeout=4.0)
    if not dl_as:
        LOG.debug("顶部“表格”菜单里没有找到“下载为”入口")
        return False
    LOG.debug("下载为：%s", dl_as.short())
    excel = _select_excel_from_download_menu(page, menu, dl_as)
    if not excel:
        LOG.debug("“下载为”子菜单里没有找到 Excel 选项")
        return False
    LOG.info("找到 Excel 导出选项：%s", excel.short())
    _click_target(page, excel)
    return True


def _trigger_export_download(page, cfg: dict) -> None:
    menu = cfg["menu"]
    LOG.info("正在打开导出菜单（飞书：菜单 → 表格 → 下载为 → 本地 Excel 表格）")

    # 真实飞书在线表格（含 wiki 链接打开的表格）入口：
    # 左上角“菜单” → “表格” → “下载为” → “本地 Excel 表格(.xlsx)”。
    # 页面刚出现表名时工具栏可能还没渲染完，所以最多等 15 秒；失败关闭菜单后重试一次。
    kind, entry = _pick_entry_button(page, menu, timeout=15.0)
    if kind == "main" and entry is not None:
        for attempt in (1, 2):
            if _try_main_menu_flow(page, menu, entry):
                return
            LOG.debug("第 %s 次顶部菜单流程未成功，关闭菜单后重试", attempt)
            page.keyboard.press("Escape")
            page.wait_for_timeout(900)
            if attempt == 1:
                kind, entry = _pick_entry_button(page, menu, timeout=6.0)
                if kind != "main" or entry is None:
                    break
        LOG.debug("顶部“菜单 → 表格 → 下载为”流程未成功，尝试工具栏“更多”流程")
        if kind == "main":
            page.keyboard.press("Escape")
            page.wait_for_timeout(500)
        mores = _find_targets(page, menu["more"], prefer_top=True)
        more = mores[0] if mores else None
    else:
        more = entry

    # 兼容旧版飞书/其他布局：工具栏“更多...” → “下载为” → ...
    if not more:
        more = _wait_for_target(page, menu["more"], timeout=8, prefer_top=True)
    if not more:
        raise MenuNotFoundError("没有找到在线表格的“菜单”或“更多”入口（menu.main_menu / menu.more）。页面可能还在加载，或者飞书改版；可查看日志里的可见控件摘要。")
    LOG.debug("更多按钮：%s", more.short())
    _click_target(page, more)
    page.wait_for_timeout(500)

    dl_as = _wait_for_menu_row(page, menu["download_as"], timeout=6)
    if not dl_as:
        raise MenuNotFoundError("点击“更多”后没有找到“下载为 / Download as”菜单项（menu.download_as）。请查看日志里的可见控件摘要，并检查 online_config.json 的 menu 正则。")
    LOG.debug("下载为：%s", dl_as.short())

    excel = _select_excel_from_download_menu(page, menu, dl_as)
    if not excel:
        raise MenuNotFoundError(
            "没有找到“本地 Excel 表格 (.xlsx)”选项。可能原因：文档没有导出权限、菜单改版、或需要先打开“表格下载为 / 当前工作表下载为”。"
            "请查看日志里的可见控件摘要，并调整 online_config.json 的 menu 正则。"
        )
    LOG.info("找到 Excel 导出选项：%s", excel.short())
    _click_target(page, excel)


def _wait_for_download(page, downloads: list, timeout: float):
    deadline = time.monotonic() + timeout
    while True:
        if downloads:
            return downloads[-1]
        if time.monotonic() >= deadline:
            raise DownloadError(
                f"等待浏览器下载超时（{timeout} 秒）。菜单点击了但文件还没开始下载：可能导出文件较大、网络慢，或该账号没有导出权限；可把 download_timeout_seconds 调大后重试。"
            )
        page.wait_for_timeout(350)


def _export_and_wait_for_download(page, cfg: dict, downloads: list):
    """点击导出并等待下载；飞书菜单偶发点击未生效/导出请求偶发不返回时自动重试。"""
    deadline = time.monotonic() + cfg["download_timeout_seconds"]
    per_try_wait = 15.0
    attempt = 0
    last_menu_error: Exception | None = None
    while time.monotonic() < deadline:
        attempt += 1
        try:
            _trigger_export_download(page, cfg)
        except MenuNotFoundError as e:
            last_menu_error = e
            LOG.warning("第 %s 次打开导出菜单未成功：%s", attempt, e)
            page.keyboard.press("Escape")
            page.wait_for_timeout(1200)
            continue
        wait_until = min(deadline, time.monotonic() + per_try_wait)
        while time.monotonic() < wait_until:
            if downloads:
                return downloads[-1]
            page.wait_for_timeout(350)
        if downloads:
            return downloads[-1]
        LOG.warning(
            "第 %s 次点击“本地 Excel 表格(.xlsx)”后 %.0f 秒内没有收到下载事件，重新打开菜单重试",
            attempt, per_try_wait,
        )
        page.keyboard.press("Escape")
        page.wait_for_timeout(1200)
    if downloads:
        return downloads[-1]
    detail = f"；最近一次菜单错误：{last_menu_error}" if last_menu_error is not None else ""
    raise DownloadError(
        f"等待浏览器下载超时（{cfg['download_timeout_seconds']} 秒，已尝试 {attempt} 次）。"
        "文件还没开始下载：可能导出文件较大、网络慢，或该账号没有导出权限；"
        f"可把 download_timeout_seconds 调大后重试{detail}"
    )


def _validate_xlsx(path: Path) -> None:
    if not path.exists():
        raise DownloadError(f"下载文件不存在：{path}")
    size = path.stat().st_size
    if size < 1000:
        raise DownloadError(f"下载文件过小（{size} 字节），可能不是有效的 xlsx")
    try:
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
            if "xl/workbook.xml" not in names:
                raise DownloadError("下载的文件缺少 xl/workbook.xml，不是有效的 Excel 工作簿")
            bad = z.testzip()
            if bad:
                raise DownloadError(f"下载的 xlsx 文件损坏：{bad}")
    except zipfile.BadZipFile as e:
        raise DownloadError(f"下载的文件不是有效 xlsx（zip 校验失败）：{path}") from e


def _launch_context(pw, cfg: dict, headless: bool):
    ensure_runtime_temp()
    cfg["profile_dir"].mkdir(parents=True, exist_ok=True)
    kwargs: dict[str, Any] = {
        "user_data_dir": str(cfg["profile_dir"]),
        "headless": headless,
        "accept_downloads": True,
        "viewport": {"width": 1500, "height": 950},
        "locale": "zh-CN",
    }
    if cfg.get("browser_executable"):
        kwargs["executable_path"] = cfg["browser_executable"]
    else:
        kwargs["channel"] = cfg.get("browser_channel") or "msedge"
    args = ["--disable-features=msEdgeSidebarV2"]
    kwargs["args"] = args
    try:
        return pw.chromium.launch_persistent_context(**kwargs)
    except Exception as e:
        raise AutoFetchError(
            "无法启动浏览器（Playwright + Edge）。请确认本机已安装 Microsoft Edge 或 Google Chrome，"
            "并把 online_config.json 的 browser_channel 设为 msedge 或 chrome；"
            f"原始错误：{e}"
        ) from e


def export_current_sheet(cfg: dict, *, headless: bool, login_only: bool = False) -> Path | None:
    """打开在线文档并导出 xlsx；login_only=True 时只确认登录态/页面就绪。"""
    ensure_runtime_temp()
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright
    except Exception as e:
        raise AutoFetchError(
            "缺少 Playwright 依赖（vendor/playwright）。请在本项目目录运行："
            "python -m pip install playwright，或使用随项目提供的 vendor 目录。"
        ) from e

    if not cfg.get("doc_url"):
        raise ConfigError(
            "online_config.json 里的 doc_url 为空。请先运行：python auto_fetch.py --setup --url \"你的飞书在线表格链接\""
        )

    LOG.info("启动浏览器（%s，%s）", cfg["browser_channel"] or "custom", "有界面" if not headless else "无界面")
    page = None
    context = None
    pw = None
    try:
        pw = sync_playwright().start()
        context = _launch_context(pw, cfg, headless=headless)
        page = context.pages[0] if context.pages else context.new_page()
        downloads: list = []
        seen_pages: set[int] = set()

        def attach_page(p) -> None:
            if id(p) in seen_pages:
                return
            seen_pages.add(id(p))
            p.on("download", lambda d: (downloads.append(d), LOG.info("捕获到下载事件：建议文件名=%s", d.suggested_filename)))

        context.on("page", attach_page)
        for p in context.pages:
            attach_page(p)

        try:
            page.goto(cfg["doc_url"], wait_until="domcontentloaded", timeout=max(30, cfg["page_ready_timeout_seconds"]) * 1000)
        except PlaywrightTimeoutError:
            LOG.warning("打开文档超时（domcontentloaded 未在限定时间触发），继续检查页面状态")
        _wait_for_page(page, cfg, interactive=not headless)
        if login_only:
            page.wait_for_timeout(1200)
            LOG.info("浏览器登录态和文档页面已就绪，已保存到配置目录：%s", cfg["profile_dir"])
            return None

        download = _export_and_wait_for_download(page, cfg, downloads)
        out_dir: Path = cfg["download_dir"]
        out_dir.mkdir(parents=True, exist_ok=True)
        target = out_dir / cfg["download_filename"]
        tmp = out_dir / (cfg["download_filename"] + ".part")
        # Playwright 的下载保存由 Node 驱动完成；在部分 Windows 环境中该进程没有
        # 用户 Downloads 目录的写权限（copyfile EPERM）。因此先由 Playwright 保存到
        # 项目内暂存目录并校验，再由本 Python 进程复制到最终目录，避免权限差异。
        staging_dir = SCRIPT_DIR / ".run_tmp" / "downloads"
        staging_dir.mkdir(parents=True, exist_ok=True)
        staging = staging_dir / f"download-{uuid.uuid4().hex}.xlsx"
        try:
            download.save_as(str(staging))
            _validate_xlsx(staging)
            shutil.copyfile(staging, tmp)
            os.replace(tmp, target)
        finally:
            try:
                if staging.exists():
                    staging.unlink()
            except OSError:
                pass
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
        LOG.info("导出成功：%s（%d 字节）", target, target.stat().st_size)
        return target
    except AutoFetchError:
        if page is not None:
            _save_failure_artifacts(page, cfg, "auto fetch failed")
        raise
    except Exception as e:
        if page is not None:
            _save_failure_artifacts(page, cfg, str(e))
        if isinstance(e, PlaywrightError):
            raise AutoFetchError(f"浏览器自动化执行失败：{e}") from e
        raise
    finally:
        if context is not None:
            try:
                context.close()
            except Exception:
                pass
        if pw is not None:
            try:
                pw.stop()
            except Exception:
                pass


def run_local_monitor(cfg: dict, *, dry_run: bool = False, show_rows: bool = False, as_of: str | None = None) -> int:
    local_monitor = SCRIPT_DIR / "local_monitor.py"
    local_cfg: Path = cfg["local_config"]
    if not local_monitor.exists():
        raise ConfigError(f"找不到 local_monitor.py：{local_monitor}")
    if not local_cfg.exists():
        raise ConfigError(f"找不到本地提醒配置：{local_cfg}（请检查 online_config.json 的 local_config）")
    cmd = [sys.executable, str(local_monitor), "--config", str(local_cfg)]
    if dry_run:
        cmd.append("--dry-run")
    if show_rows:
        cmd.append("--show-rows")
    if as_of:
        cmd += ["--as-of", as_of]
    LOG.info("调用本地提醒：%s", " ".join([Path(cmd[0]).name] + cmd[1:]))
    # 计划任务从 pythonw.exe 启动时没有控制台：如果子进程继承无效的 stdout 句柄，
    # Python 退出刷新标准输出会返回 120（尽管提醒逻辑已执行完）。因此统一用管道
    # 捕获子进程输出，再转发到当前控制台（如有）和日志。
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    has_console = bool(getattr(sys.stdout, "fileno", None)) and bool(getattr(sys.stderr, "fileno", None))
    try:
        result = subprocess.run(
            cmd,
            cwd=str(SCRIPT_DIR),
            timeout=cfg["local_monitor_timeout_seconds"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as e:
        raise AutoFetchError(f"local_monitor.py 运行超时（{cfg['local_monitor_timeout_seconds']} 秒）") from e
    if result.stdout:
        for line in result.stdout.splitlines():
            LOG.info("local_monitor: %s", line)
        if has_console:
            sys.stdout.write(result.stdout)
            sys.stdout.flush()
    if result.stderr:
        for line in result.stderr.splitlines():
            if "[INFO]" in line or "[DEBUG]" in line:
                LOG.info("local_monitor: %s", line)
            else:
                LOG.warning("local_monitor[stderr]: %s", line)
        if has_console:
            sys.stderr.write(result.stderr)
            sys.stderr.flush()
    LOG.info("local_monitor.py 退出码：%s", result.returncode)
    return int(result.returncode)


def build_parser():
    p = argparse.ArgumentParser(description="飞书在线表格自动导出 + 入职名单提醒（方式一：浏览器登录态）")
    p.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="在线导出配置文件（默认 online_config.json）")
    p.add_argument("--url", help="写入/更新 online_config.json 的在线文档链接")
    p.add_argument("--setup", action="store_true", help="配置文档链接并打开有界面浏览器登录一次（之后保存登录态）")
    p.add_argument("--login", action="store_true", help="打开有界面浏览器检查/完成飞书登录（不导出）")
    p.add_argument("--headed", action="store_true", help="本次以有界面模式运行（观察导出过程时使用）")
    p.add_argument("--headless", action="store_true", help="强制本次无界面运行（覆盖配置）")
    p.add_argument("--export-only", action="store_true", help="只下载 xlsx，不调用 local_monitor 提醒")
    p.add_argument("--dry-run", action="store_true", help="导出后以 --dry-run 运行 local_monitor（只预览提醒，不发送、不改状态）")
    p.add_argument("--show-rows", action="store_true", help="透传给 local_monitor，打印解析到的人员")
    p.add_argument("--as-of", metavar="YYYY-MM-DD", help="透传给 local_monitor，以指定日期为今天")
    p.add_argument("--download-timeout", type=int, help="本次等待下载的秒数（覆盖配置）")
    p.add_argument("--verbose", action="store_true", help="输出更详细日志")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    cfg_path = Path(args.config).expanduser().resolve()
    setup_logging(SCRIPT_DIR / "logs" / "auto_fetch.log", verbose=args.verbose)
    try:
        if not cfg_path.exists():
            raise ConfigError(
                f"找不到在线导出配置：{cfg_path}。请先把 online_config.example.json 复制为 online_config.json，"
                "或运行：python auto_fetch.py --setup --url \"你的飞书在线表格链接\""
            )
        if args.url:
            url = args.url.strip()
            u = urlparse(url)
            if u.scheme not in ("http", "https") or not u.netloc:
                raise ConfigError("--url 必须是完整的 http/https 链接")
            save_doc_url(cfg_path, url)
            LOG.info("已把在线文档链接写入配置：%s", _mask_url(url))
        cfg = load_config(cfg_path)
        if args.download_timeout:
            cfg["download_timeout_seconds"] = int(args.download_timeout)

        if args.setup:
            if not cfg["doc_url"]:
                if sys.stdin is None or not sys.stdin.isatty():
                    raise ConfigError("尚未配置 doc_url，请使用：python auto_fetch.py --setup --url \"https://...\"")
                console("请粘贴飞书在线表格的完整链接（形如 https://xxx.feishu.cn/sheets/xxxx），然后回车：")
                url = input().strip()
                if not url:
                    raise ConfigError("没有输入链接")
                save_doc_url(cfg_path, url)
                cfg = load_config(cfg_path)
            console("即将打开浏览器，请在弹出的窗口里完成飞书登录；登录成功后脚本会自动保存登录态。")
            export_current_sheet(cfg, headless=False, login_only=True)
            console("登录态已保存。接下来可运行：python auto_fetch.py --dry-run")
            return 0

        if args.login:
            export_current_sheet(cfg, headless=False, login_only=True)
            console("登录态有效，文档页面可以正常打开。")
            return 0

        headless = cfg["headless"]
        if args.headed:
            headless = False
        if args.headless:
            headless = True
        target = export_current_sheet(cfg, headless=headless, login_only=False)
        LOG.info("自动导出完成：%s", target)
        console(f"自动导出完成：{target}")
        if args.export_only:
            return 0
        rc = run_local_monitor(cfg, dry_run=args.dry_run, show_rows=args.show_rows, as_of=args.as_of)
        if rc != 0:
            LOG.error("local_monitor.py 返回失败退出码：%s", rc)
        return rc
    except (AutoFetchError, ValueError) as e:
        LOG.error("运行失败：%s", e)
        console(f"运行失败：{e}")
        try:
            (SCRIPT_DIR / "logs").mkdir(exist_ok=True)
            (SCRIPT_DIR / "logs" / "auto_last_error.txt").write_text(
                f"{dt.datetime.now().isoformat(timespec='seconds')} {e}\n", encoding="utf-8"
            )
        except OSError:
            pass
        return 1
    except KeyboardInterrupt:
        LOG.warning("用户中断")
        return 130
    except Exception as e:
        LOG.exception("未预期错误")
        console(f"未预期错误：{e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
