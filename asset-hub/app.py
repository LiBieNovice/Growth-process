"""Flask application for 物序 · 资产管理台."""

from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import os
import secrets
import tempfile
from datetime import datetime, timedelta
from functools import wraps
from pathlib import Path

from flask import (
    Flask, abort, current_app, flash, g, jsonify, redirect, render_template,
    request, send_file, session, url_for,
)
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash, generate_password_hash

from assetcore.assets import (
    ASSET_FIELDS, EDITABLE_LABELS, FIELD_HEADERS, ImportFailure, dashboard_stats,
    csv_safe, delete_asset, export_assets, extra_attribute_columns, filter_options, get_asset, import_excel, latest_import,
    list_assets, parse_attributes, save_asset,
)
from assetcore.audit import (
    ACTION_LABELS, CATEGORY_LABELS, SOURCE_LABELS, STATUS_LABELS,
    export_csv as export_audit_csv, group_events_by_day, list_events, log_event,
    month_calendar, record_event,
)
from assetcore.auto_plans import (
    delete_plan, get_plan, interval_from_env, list_plans, run_plan_now, save_plan,
    set_plan_enabled,
)
from assetcore.db import connect, get_meta, init_db, now_text
from assetcore.directory_rename import (
    ITEM_STATUS as DIRECTORY_ITEM_STATUS, MODE_LABELS as DIRECTORY_MODE_LABELS,
    TASK_STATUS as DIRECTORY_TASK_STATUS, apply_directory_task,
    create_directory_task_from_ledger, create_directory_task_from_workbook,
    directory_counts as dir_directory_counts, discard_staging, get_directory_items,
    get_task as get_directory_task, ledger_columns, list_directory_tasks,
    load_staging, refresh_directory_task,
    report_bytes as directory_report_bytes, stage_workbook, undo_directory_task,
)
from assetcore.rename_engine import (
    ITEM_STATUS, apply_batch, archive_bytes, batch_counts, create_batch, delete_batch,
    get_batch, get_items, list_batches, plan_batch, report_bytes,
)

BASE_DIR = Path(__file__).resolve().parent
APP_NAME = "物序"
APP_FULL_NAME = "物序 · 资产管理台"
DEFAULT_MAX_CONTENT = 200 * 1024 * 1024
ALLOWED_ASSET_FILTERS = ("category", "status", "acquisition_method", "location", "department")


def _load_or_create_secret(data_dir: Path) -> str:
    env_secret = os.environ.get("ASSET_SECRET_KEY", "").strip()
    if env_secret:
        return env_secret
    key_file = data_dir / ".secret_key"
    if key_file.exists():
        value = key_file.read_text(encoding="utf-8").strip()
        if value:
            return value
    value = secrets.token_hex(32)
    key_file.write_text(value, encoding="utf-8")
    try:
        os.chmod(key_file, 0o600)
    except OSError:
        pass
    return value


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__, template_folder="templates", static_folder="static")
    data_dir = Path(os.environ.get("ASSET_DATA_DIR", str(BASE_DIR / "data"))).expanduser().resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "batches").mkdir(exist_ok=True)
    (data_dir / "tmp").mkdir(exist_ok=True)
    app.config.from_mapping(
        SECRET_KEY=_load_or_create_secret(data_dir),
        DATA_DIR=str(data_dir),
        DB_PATH=str(data_dir / "assethub.sqlite3"),
        MAX_CONTENT_LENGTH=DEFAULT_MAX_CONTENT,
        AUTO_PLAN_INTERVAL_SECONDS=interval_from_env(300.0),
    )
    if test_config:
        app.config.update(test_config)
        Path(app.config["DATA_DIR"]).mkdir(parents=True, exist_ok=True)
        Path(app.config["DATA_DIR"], "batches").mkdir(exist_ok=True)
        Path(app.config["DATA_DIR"], "tmp").mkdir(exist_ok=True)
    app.config.setdefault("PERMANENT_SESSION_LIFETIME", timedelta(days=7))
    app.config.update(
        SESSION_COOKIE_NAME="asset_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("ASSET_COOKIE_SECURE", "").lower() in ("1", "true", "yes"),
    )
    init_db(app.config["DB_PATH"])

    # ------------------------------------------------------------------ helpers
    def get_db():
        if "db" not in g:
            g.db = connect(current_app.config["DB_PATH"])
        return g.db

    @app.teardown_appcontext
    def close_db(_error=None):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    def csrf_token() -> str:
        token = session.get("csrf_token")
        if not token:
            token = secrets.token_urlsafe(32)
            session["csrf_token"] = token
        return token

    def password_signature(password_hash: str) -> str:
        """Bind a login session to the current password so resets revoke old sessions."""
        return hmac.new(
            str(app.config["SECRET_KEY"]).encode("utf-8"),
            str(password_hash).encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:24]

    @app.context_processor
    def inject_globals():
        return {
            "app_name": APP_NAME, "app_full_name": APP_FULL_NAME, "csrf_token": csrf_token,
            "editable_labels": EDITABLE_LABELS, "field_order": ASSET_FIELDS,
            "user": g.get("user"), "has_user": getattr(g, "has_user", False),
        }

    @app.template_filter("filesize")
    def filesize_filter(value):
        try:
            size = float(value)
        except (TypeError, ValueError):
            return "0 B"
        if size < 1024:
            return f"{int(size)} B"
        if size < 1024 * 1024:
            return f"{size / 1024:.1f} KB"
        return f"{size / 1024 / 1024:.1f} MB"

    def login_required(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if g.user is None:
                return redirect(url_for("login"))
            return fn(*args, **kwargs)
        return wrapper

    # ----------------------------------------------------------- request guards
    @app.before_request
    def before_request():
        csrf_token()
        g.user = None
        db = get_db()
        g.has_user = db.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None
        user_id = session.get("user_id")
        if user_id is not None:
            row = db.execute("SELECT id, username, password_hash, created_at FROM users WHERE id = ?", (user_id,)).fetchone()
            if row is None or not hmac.compare_digest(
                str(session.get("auth_sig", "")), password_signature(row["password_hash"])
            ):
                session.pop("user_id", None)
                session.pop("auth_sig", None)
            else:
                g.user = row
        if request.method == "POST" and request.endpoint != "healthz":
            sent = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token") or ""
            expected = session.get("csrf_token", "")
            if not expected or not sent or not hmac.compare_digest(str(sent), str(expected)):
                abort(400, description="页面已过期或请求校验失败，请返回上一页刷新后重试。")

    @app.after_request
    def security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
            "script-src 'self'; font-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'self'",
        )
        if response.mimetype == "text/html":
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.errorhandler(HTTPException)
    def http_error(error: HTTPException):
        messages = {
            400: "请求无效或校验失败", 403: "没有访问权限", 404: "页面不存在或已被移除",
            405: "不支持的请求方式", 413: "上传的文件过大，请减小单次上传内容后重试",
        }
        code = error.code or 500
        description = error.description if code in (400, 403, 404) and error.description else messages.get(code, "请求处理失败")
        if code == 400 and not error.description:
            description = messages[400]
        if request.path.startswith("/api/") or request.path == "/healthz":
            return jsonify({"ok": False, "error": description}), code
        return render_template("error.html", code=code, message=description, active_nav=""), code

    @app.errorhandler(500)
    def server_error(_error):
        return render_template("error.html", code=500, message="服务器处理请求时出现异常，请稍后重试。", active_nav=""), 500

    # ------------------------------------------------------------- auth routes
    @app.route("/setup", methods=["GET", "POST"])
    def setup():
        db = get_db()
        if db.execute("SELECT 1 FROM users LIMIT 1").fetchone() is not None:
            return redirect(url_for("login"))
        if request.method == "POST":
            username = (request.form.get("username") or "").strip()
            password = request.form.get("password") or ""
            confirm = request.form.get("confirm") or ""
            error = None
            if not 2 <= len(username) <= 32 or any(c.isspace() for c in username):
                error = "用户名长度需为 2–32 个字符，且不能含空白字符。"
            elif len(password) < 8:
                error = "密码至少需要 8 个字符。"
            elif len(password) > 128:
                error = "密码过长（最多 128 个字符）。"
            elif password != confirm:
                error = "两次输入的密码不一致。"
            if error:
                flash(error, "error")
                return render_template("setup.html", username=username), 400
            try:
                with db:
                    cur = db.execute(
                        "INSERT INTO users(username, password_hash, created_at) VALUES (?,?,?)",
                        (username, generate_password_hash(password), now_text()),
                    )
                    record_event(
                        db, category="account", action="setup", status="success",
                        title="初始化管理员账号",
                        summary=f"创建了管理员账号「{username}」。",
                        detail={"账号": username, "账号编号": cur.lastrowid},
                        actor_id=cur.lastrowid, actor_name=username,
                        entity_type="user", entity_id=cur.lastrowid,
                    )
            except Exception:
                current_app.logger.exception("Failed to create initial administrator")
                flash("初始化失败，请确认尚未创建管理员后重试。", "error")
                return render_template("setup.html", username=username), 400
            session.clear()
            session.permanent = True
            session["user_id"] = cur.lastrowid
            session["auth_sig"] = password_signature(
                db.execute("SELECT password_hash FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()["password_hash"]
            )
            csrf_token()
            flash("管理员账号已创建，欢迎使用。", "success")
            return redirect(url_for("dashboard"))
        return render_template("setup.html", username="")

    @app.route("/login", methods=["GET", "POST"])
    def login():
        db = get_db()
        if db.execute("SELECT 1 FROM users LIMIT 1").fetchone() is None:
            return redirect(url_for("setup"))
        if g.user is not None:
            return redirect(url_for("dashboard"))
        if request.method == "POST":
            username = (request.form.get("username") or "").strip()
            password = request.form.get("password") or ""
            row = db.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
            if row is None or not check_password_hash(row["password_hash"], password):
                with db:
                    record_event(
                        db, category="account", action="login_failed", status="failed",
                        title="登录失败",
                        summary=f"账号「{username[:80]}」登录失败：用户名或密码不正确。",
                        detail={"账号": username[:80], "原因": "用户名或密码不正确"},
                        actor_name="未登录", entity_type="user", entity_id=row["id"] if row else "",
                    )
                flash("用户名或密码不正确。", "error")
                return render_template("login.html", username=username), 401
            session.clear()
            session.permanent = True
            session["user_id"] = row["id"]
            session["auth_sig"] = password_signature(row["password_hash"])
            csrf_token()
            with db:
                record_event(
                    db, category="account", action="login", status="success",
                    title="登录成功",
                    summary=f"账号「{row['username']}」登录了资产管理台。",
                    detail={"账号": row["username"]},
                    actor_id=row["id"], actor_name=row["username"],
                    entity_type="user", entity_id=row["id"],
                )
            return redirect(url_for("dashboard"))
        return render_template("login.html", username="")

    @app.route("/logout", methods=["POST"])
    def logout():
        if g.user is not None:
            db = get_db()
            with db:
                record_event(
                    db, category="account", action="logout", status="success",
                    title="退出登录",
                    summary=f"账号「{g.user['username']}」退出了资产管理台。",
                    detail={"账号": g.user["username"]},
                    actor_id=g.user["id"], actor_name=g.user["username"],
                    entity_type="user", entity_id=g.user["id"],
                )
        session.clear()
        return redirect(url_for("login"))

    @app.route("/account/password", methods=["GET", "POST"])
    @login_required
    def change_password():
        if request.method == "POST":
            current = request.form.get("current_password") or ""
            new = request.form.get("new_password") or ""
            confirm = request.form.get("confirm_password") or ""
            row = get_db().execute("SELECT * FROM users WHERE id = ?", (g.user["id"],)).fetchone()
            if not check_password_hash(row["password_hash"], current):
                flash("当前密码不正确。", "error")
            elif len(new) < 8:
                flash("新密码至少需要 8 个字符。", "error")
            elif len(new) > 128:
                flash("新密码过长（最多 128 个字符）。", "error")
            elif new != confirm:
                flash("两次输入的新密码不一致。", "error")
            elif new == current:
                flash("新密码不能与当前密码相同。", "error")
            else:
                db = get_db()
                with db:
                    db.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                               (generate_password_hash(new), g.user["id"]))
                    record_event(
                        db, category="account", action="password_change", status="success",
                        title="修改登录密码",
                        summary=f"账号「{g.user['username']}」修改了登录密码，当前会话已退出。",
                        detail={"账号": g.user["username"], "结果": "密码已更新，需要重新登录"},
                        actor_id=g.user["id"], actor_name=g.user["username"],
                        entity_type="user", entity_id=g.user["id"],
                    )
                session.clear()
                flash("密码已更新，请使用新密码重新登录。", "success")
                return redirect(url_for("login"))
        return render_template("password.html", active_nav="password")

    # ---------------------------------------------------------------- dashboard
    @app.route("/")
    @login_required
    def dashboard():
        db = get_db()
        stats = dashboard_stats(db)
        jobs = list_batches(db, limit=4)
        return render_template("dashboard.html", stats=stats, jobs=jobs, active_nav="dashboard")

    # ------------------------------------------------------------------- assets
    def _list_args():
        return {key: (request.args.get(key) or "").strip()[:120] for key in ("q", "category", "status", "acquisition_method", "location", "department")}

    @app.route("/assets")
    @login_required
    def assets_list():
        db = get_db()
        args = _list_args()
        q = args.pop("q")
        filters = {k: v for k, v in args.items() if v}
        try:
            page = int(request.args.get("page", "1"))
        except ValueError:
            page = 1
        rows, pagination = list_assets(db, q=q, filters=filters, page=page, per_page=10)
        options = filter_options(db)
        page_args = {k: v for k, v in request.args.items() if k != "page" and v}
        return render_template(
            "assets.html", assets=rows, pagination=pagination, options=options, q=q,
            selected=filters, page_args=page_args, latest=latest_import(db), active_nav="assets",
        )

    @app.route("/assets/export.csv")
    @login_required
    def assets_export():
        q = (request.args.get("q") or "").strip()[:120]
        filters = {key: (request.args.get(key) or "").strip()[:120] for key in ALLOWED_ASSET_FILTERS}
        db = get_db()
        rows = export_assets(db, q=q, filters={k: v for k, v in filters.items() if v})
        extra_columns = extra_attribute_columns(db, rows)
        out = io.StringIO(newline="")
        writer = csv.writer(out, lineterminator="\r\n")
        writer.writerow(["资产编码", "SN（改名用）", "资产分类", "资产名称", "品牌", "规格型号", "配置", "资产状态",
                         "使用人", "员工编号", "使用部门", "存放位置", "取得方式", "取得日期", "租赁起始日期",
                         "租赁到期日期", "供应商", "采购单号", "数量", "备注"] + extra_columns)
        for row in rows:
            attrs = parse_attributes(row)
            writer.writerow([csv_safe(value) for value in [
                row["asset_code"], row["sn"], row["category"], row["name"], row["brand"], row["model"],
                row["config"], row["status"], row["holder"], row["employee_no"], row["department"],
                row["location"], row["acquisition_method"], row["acquire_date"], row["lease_start"],
                row["lease_end"], row["supplier"], row["purchase_order"],
                "" if row["quantity"] is None else row["quantity"], row["notes"],
            ] + [attrs.get(header, "") for header in extra_columns]])
        payload = ("\ufeff" + out.getvalue()).encode("utf-8")
        name = f"assets_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        return send_file(io.BytesIO(payload), mimetype="text/csv; charset=utf-8", as_attachment=True, download_name=name)

    @app.route("/assets/new", methods=["GET", "POST"])
    @login_required
    def asset_new():
        db = get_db()
        if request.method == "POST":
            data = {f: (request.form.get(f) or "").strip() for f in ASSET_FIELDS}
            try:
                new_id = save_asset(db, data, **_actor_kwargs())
                flash("资产已新增。", "success")
                return redirect(url_for("asset_detail", asset_id=new_id))
            except ValueError as exc:
                flash(str(exc), "error")
                return render_template("asset_form.html", asset=None, data=data, active_nav="assets"), 400
        data = {f: "" for f in ASSET_FIELDS}
        data["status"] = "在用"
        data["acquisition_method"] = "购入"
        data["quantity"] = "1"
        return render_template("asset_form.html", asset=None, data=data, active_nav="assets")

    @app.route("/assets/<int:asset_id>")
    @login_required
    def asset_detail(asset_id):
        asset = get_asset(get_db(), asset_id)
        if asset is None:
            abort(404)
        attrs = parse_attributes(asset)
        return render_template("asset_detail.html", asset=asset, attrs=attrs, active_nav="assets")

    @app.route("/assets/<int:asset_id>/edit", methods=["GET", "POST"])
    @login_required
    def asset_edit(asset_id):
        db = get_db()
        asset = get_asset(db, asset_id)
        if asset is None:
            abort(404)
        if request.method == "POST":
            data = {f: (request.form.get(f) or "").strip() for f in ASSET_FIELDS}
            try:
                save_asset(db, data, asset_id=asset_id, **_actor_kwargs())
                flash("资产信息已更新。", "success")
                return redirect(url_for("asset_detail", asset_id=asset_id))
            except ValueError as exc:
                flash(str(exc), "error")
                return render_template("asset_form.html", asset=asset, data=data, active_nav="assets"), 400
        data = {}
        for f in ASSET_FIELDS:
            val = asset[f]
            if f == "quantity" and val is not None:
                val = int(val) if float(val).is_integer() else val
            data[f] = "" if val is None else str(val)
        return render_template("asset_form.html", asset=asset, data=data, active_nav="assets")

    @app.route("/assets/<int:asset_id>/delete", methods=["POST"])
    @login_required
    def asset_delete(asset_id):
        db = get_db()
        asset = get_asset(db, asset_id)
        if asset is None:
            abort(404)
        delete_asset(db, asset_id, **_actor_kwargs())
        flash(f"资产 {asset['asset_code']} 已删除。", "success")
        return redirect(url_for("assets_list"))

    @app.route("/import", methods=["GET", "POST"])
    @login_required
    def import_page():
        db = get_db()
        info = latest_import(db)
        if request.method == "GET":
            try:
                headers = json.loads(get_meta(db, "excel_headers", "[]") or "[]")
            except ValueError:
                headers = []
            return render_template("import.html", info=info, headers=headers, active_nav="import")
        upload = request.files.get("workbook")
        if upload is None or not upload.filename:
            flash("请选择要导入的 Excel 文件（.xlsx）。", "error")
            return redirect(url_for("import_page"))
        lower = upload.filename.lower()
        if not lower.endswith(".xlsx"):
            flash("仅支持 .xlsx 格式的工作簿；.xls / .csv 请先另存为 .xlsx。", "error")
            return redirect(url_for("import_page"))
        mode = request.form.get("mode", "replace")
        if mode not in ("replace", "merge"):
            flash("导入方式无效。", "error")
            return redirect(url_for("import_page"))
        requested_sn = (request.form.get("sn_column") or "").strip()
        tmp_dir = Path(current_app.config["DATA_DIR"], "tmp")
        tmp_path = None
        try:
            fd, tmp_name = tempfile.mkstemp(prefix="import_", suffix=".xlsx", dir=str(tmp_dir))
            tmp_path = Path(tmp_name)
            with os.fdopen(fd, "wb") as handle:
                upload.save(handle)
            report = import_excel(db, tmp_path, filename=upload.filename[:255], mode=mode,
                                  sn_column=requested_sn or None, **_actor_kwargs())
        except ImportFailure as exc:
            db.rollback()
            flash(f"导入失败：{exc}", "error")
            return redirect(url_for("import_page"))
        except Exception:
            db.rollback()
            current_app.logger.exception("Unexpected Excel import failure")
            flash("导入失败：工作簿内容无法解析，请检查文件后重试。", "error")
            return redirect(url_for("import_page"))
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
        verb = "已替换台账" if mode == "replace" else "已合并更新台账"
        flash(f"导入成功：{verb}，共 {report['rows']} 条资产；改名 SN 取自「{report['sn_column']}」列。", "success")
        for warning in report["warnings"]:
            flash(warning, "warning")
        return redirect(url_for("assets_list"))

    # -------------------------------------------------------------- rename flow
    @app.route("/rename")
    @login_required
    def rename_upload():
        db = get_db()
        sn_col = get_meta(db, "sn_column", "设备序列号") or "设备序列号"
        asset_count = db.execute("SELECT COUNT(*) AS n FROM assets").fetchone()["n"]
        return render_template("rename.html", sn_column=sn_col, asset_count=asset_count, active_nav="rename")

    @app.route("/rename/upload", methods=["POST"])
    @login_required
    def rename_upload_post():
        files = [f for f in request.files.getlist("images") if f and f.filename]
        if not files:
            flash("请选择至少一张 JPG / JPEG / PNG 图片。", "error")
            return redirect(url_for("rename_upload"))
        db = get_db()
        if db.execute("SELECT COUNT(*) AS n FROM assets").fetchone()["n"] == 0:
            flash("请先导入资产台账，再上传图片。", "error")
            return redirect(url_for("import_page"))
        sn_source = get_meta(db, "sn_column", "设备序列号") or "设备序列号"
        try:
            batch_id, report = create_batch(
                db, current_app.config["DATA_DIR"], files, g.user["id"], sn_source, "资产编码",
                **_actor_kwargs(),
            )
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("rename_upload"))
        except Exception:
            current_app.logger.exception("Unexpected upload failure")
            flash("上传或生成预览失败，请稍后重试。", "error")
            return redirect(url_for("rename_upload"))
        flash(f"已安全暂存 {report['accepted']} 张图片并生成预览，尚未修改任何文件名。", "success")
        for item in report["skipped"][:8]:
            flash(f"已跳过 {item['name']}：{item['reason']}", "warning")
        if len(report["skipped"]) > 8:
            flash(f"另有 {len(report['skipped']) - 8} 个文件被跳过。", "warning")
        return redirect(url_for("batch_detail", batch_id=batch_id))

    @app.route("/batches")
    @login_required
    def batch_list():
        return render_template("batches.html", batches=list_batches(get_db(), limit=100), active_nav="batches")

    @app.route("/batches/<batch_id>")
    @login_required
    def batch_detail(batch_id):
        db = get_db()
        batch = get_batch(db, batch_id)
        if batch is None:
            abort(404)
        items = get_items(db, batch_id)
        counts = batch_counts(db, batch_id)
        return render_template("batch_detail.html", batch=batch, items=items, counts=counts,
                               status_labels=ITEM_STATUS, active_nav="batches")

    @app.route("/batches/<batch_id>/plan", methods=["POST"])
    @login_required
    def batch_plan(batch_id):
        try:
            counts = plan_batch(get_db(), current_app.config["DATA_DIR"], batch_id, **_actor_kwargs())
            flash(f"预览已更新：{counts['ready']} 张待改名，{counts['conflicts']} 张冲突，{counts['skipped']} 张已符合目标名。", "info")
        except ValueError as exc:
            flash(str(exc), "error")
        return redirect(url_for("batch_detail", batch_id=batch_id))

    @app.route("/batches/<batch_id>/apply", methods=["POST"])
    @login_required
    def batch_apply(batch_id):
        try:
            counts = apply_batch(get_db(), current_app.config["DATA_DIR"], batch_id, **_actor_kwargs())
            if counts["apply_errors"]:
                flash(f"执行完成：成功改名 {counts['renamed']} 张，执行阶段失败 {counts['apply_errors']} 张。", "warning")
            else:
                flash(f"执行完成：成功改名 {counts['renamed']} 张。未改名的图片保持原样。", "success")
        except ValueError as exc:
            flash(str(exc), "error")
        except Exception:
            current_app.logger.exception("Unexpected rename failure")
            flash("执行改名时出现异常，请检查批次详情和文件状态。", "error")
        return redirect(url_for("batch_detail", batch_id=batch_id))

    @app.route("/batches/<batch_id>/report.csv")
    @login_required
    def batch_report(batch_id):
        db = get_db()
        if get_batch(db, batch_id) is None:
            abort(404)
        payload = report_bytes(db, batch_id)
        return send_file(io.BytesIO(payload), mimetype="text/csv; charset=utf-8", as_attachment=True,
                         download_name=f"rename_report_{batch_id}.csv")

    @app.route("/batches/<batch_id>/download.zip")
    @login_required
    def batch_zip(batch_id):
        db = get_db()
        if get_batch(db, batch_id) is None:
            abort(404)
        try:
            payload = archive_bytes(current_app.config["DATA_DIR"], db, batch_id)
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("batch_detail", batch_id=batch_id))
        if not payload or len(payload) <= 22:
            flash("该批次暂无可下载的图片文件。", "warning")
            return redirect(url_for("batch_detail", batch_id=batch_id))
        return send_file(io.BytesIO(payload), mimetype="application/zip", as_attachment=True,
                         download_name=f"renamed_batch_{batch_id}.zip")

    @app.route("/batches/<batch_id>/delete", methods=["POST"])
    @login_required
    def batch_delete(batch_id):
        try:
            delete_batch(get_db(), current_app.config["DATA_DIR"], batch_id, **_actor_kwargs())
            flash("批次及其暂存图片已删除。", "success")
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("batch_list"))
        return redirect(url_for("batch_list"))

    # ---------------------------------------------------------- directory rename
    def _actor_kwargs():
        return {"actor_id": g.user["id"], "actor_name": g.user["username"]}

    def _directory_settings(form):
        return {
            "source_dir": form.get("source_dir", "").strip(),
            "output_dir": form.get("output_dir", "").strip(),
            "mode": form.get("mode", "copy"),
            "recursive": form.get("recursive") in ("1", "on", "true"),
            "preserve_structure": form.get("preserve_structure") in ("1", "on", "true"),
        }

    @app.route("/api/directories/browse")
    @login_required
    def directory_browse_api():
        """List only directories, for the authenticated local folder picker."""
        raw = (request.args.get("path") or "").strip()
        if not raw:
            roots = []
            if os.name == "nt":
                for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
                    candidate = f"{letter}:\\"
                    if os.path.isdir(candidate):
                        roots.append({"name": f"{letter}:\\", "path": candidate})
            else:
                roots.append({"name": "/", "path": "/"})
            return jsonify({"ok": True, "path": "", "parent": None, "directories": roots})
        try:
            folder = Path(raw).expanduser().resolve(strict=True)
            if not folder.is_dir():
                raise ValueError("该路径不是文件夹。")
            directories = []
            with os.scandir(folder) as entries:
                for entry in entries:
                    if entry.name.startswith("."):
                        continue
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    directories.append({"name": entry.name, "path": str(Path(entry.path))})
            directories.sort(key=lambda item: item["name"].casefold())
            parent = str(folder.parent) if folder.parent != folder else None
            return jsonify({"ok": True, "path": str(folder), "parent": parent, "directories": directories[:500]})
        except (OSError, ValueError, RuntimeError) as exc:
            return jsonify({"ok": False, "error": f"无法读取该文件夹：{exc}"}), 400

    @app.route("/directories")
    @login_required
    def directory_list():
        db = get_db()
        staged = None
        token = request.args.get("stage", "").strip()
        if token:
            try:
                staged = load_staging(db, current_app.config["DATA_DIR"], token, g.user["id"])
            except ValueError as exc:
                flash(str(exc), "error")
                return redirect(url_for("directory_list"))
        columns = ledger_columns(db)
        asset_count = db.execute("SELECT COUNT(*) AS n FROM assets").fetchone()["n"]
        return render_template(
            "directory_rename.html", tasks=list_directory_tasks(db, limit=100),
            columns=columns, asset_count=asset_count, staged=staged,
            task_status=DIRECTORY_TASK_STATUS, mode_labels=DIRECTORY_MODE_LABELS,
            active_nav="directory",
        )

    @app.route("/directories/inspect", methods=["POST"])
    @login_required
    def directory_workbook_inspect():
        storage = request.files.get("workbook")
        if storage is None or not storage.filename:
            flash("请选择 .xlsx 临时匹配表格。", "error")
            return redirect(url_for("directory_list"))
        try:
            staged = stage_workbook(
                get_db(), current_app.config["DATA_DIR"], storage,
                _directory_settings(request.form), g.user["id"],
            )
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("directory_list"))
        except Exception:
            current_app.logger.exception("Could not inspect directory workbook")
            flash("读取临时匹配表格失败，请确认它是有效的 .xlsx 文件。", "error")
            return redirect(url_for("directory_list"))
        return redirect(url_for("directory_list", stage=staged["token"]))

    @app.route("/directories/create", methods=["POST"])
    @login_required
    def directory_create():
        db = get_db()
        token = request.form.get("staging_token", "").strip()
        match_col = request.form.get("match_col", "").strip()
        name_col = request.form.get("name_col", "").strip()
        template = request.form.get("name_template", "").strip()
        try:
            if token:
                staged = load_staging(db, current_app.config["DATA_DIR"], token, g.user["id"])
                task_id = create_directory_task_from_workbook(
                    db, current_app.config["DATA_DIR"], staged, match_col, name_col,
                    template, trigger_source="manual", **_actor_kwargs(),
                )
                discard_staging(db, current_app.config["DATA_DIR"], token)
            else:
                task_id = create_directory_task_from_ledger(
                    db, current_app.config["DATA_DIR"], _directory_settings(request.form),
                    match_col, name_col, template, trigger_source="manual", **_actor_kwargs(),
                )
        except ValueError as exc:
            flash(str(exc), "error")
            if token:
                return redirect(url_for("directory_list", stage=token))
            return redirect(url_for("directory_list"))
        except Exception:
            current_app.logger.exception("Could not scan directory")
            flash("扫描目录失败，未修改任何文件名，请检查目录访问权限和表格格式。", "error")
            if token:
                return redirect(url_for("directory_list", stage=token))
            return redirect(url_for("directory_list"))
        flash("扫描完成并生成预览，尚未修改任何文件名。请核对逐项结果后再执行。", "success")
        return redirect(url_for("directory_detail", task_id=task_id))

    @app.route("/directories/staging/<token>/discard", methods=["POST"])
    @login_required
    def directory_staging_discard(token):
        db = get_db()
        try:
            load_staging(db, current_app.config["DATA_DIR"], token, g.user["id"])
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("directory_list"))
        discard_staging(db, current_app.config["DATA_DIR"], token)
        flash("已放弃本次临时表格，没有改动任何图片。", "info")
        return redirect(url_for("directory_list"))

    @app.route("/directories/<task_id>")
    @login_required
    def directory_detail(task_id):
        db = get_db()
        task = get_directory_task(db, task_id)
        if task is None:
            abort(404)
        return render_template(
            "directory_detail.html", task=task, items=get_directory_items(db, task_id),
            counts=dir_directory_counts(db, task_id),
            item_status=DIRECTORY_ITEM_STATUS, task_status=DIRECTORY_TASK_STATUS,
            mode_labels=DIRECTORY_MODE_LABELS, active_nav="directory",
        )

    @app.route("/directories/<task_id>/refresh", methods=["POST"])
    @login_required
    def directory_refresh(task_id):
        try:
            dir_directory_counts(get_db(), task_id)  # distinguish a missing task
            counts = refresh_directory_task(
                get_db(), current_app.config["DATA_DIR"], task_id, **_actor_kwargs(),
            )
            flash(f"预览已刷新：{counts['ready']} 项待处理，{counts['conflicts']} 项冲突，{counts['errors']} 项异常。没有改动任何文件名。", "info")
        except ValueError as exc:
            flash(str(exc), "error")
        except Exception:
            current_app.logger.exception("Could not refresh directory preview")
            flash("刷新目录预览失败，请查看逐项结果。", "error")
        return redirect(url_for("directory_detail", task_id=task_id))

    @app.route("/directories/<task_id>/apply", methods=["POST"])
    @login_required
    def directory_apply(task_id):
        db = get_db()
        try:
            result = apply_directory_task(
                db, current_app.config["DATA_DIR"], task_id, **_actor_kwargs(),
            )
            counts = result["counts"]
            if result["ok"]:
                if result.get("status") == "applied" and counts["copied"] == 0 and counts["renamed"] == 0:
                    flash("没有待处理项，未修改任何文件。", "info")
                elif counts["copied"]:
                    flash(f"已复制并改名 {counts['copied']} 张图片；源目录保持不变。", "success")
                else:
                    flash(f"已就地改名 {counts['renamed']} 张图片；图片内容未改变，可在本页撤销。", "success")
                if counts["errors"]:
                    flash(f"另有 {counts['errors']} 项未处理，详见逐项结果和报告。", "warning")
            else:
                flash(result.get("error") or "执行被阻止：存在冲突、非法命名或异常项，文件没有改动。", "error")
        except ValueError as exc:
            flash(str(exc), "error")
        except Exception:
            current_app.logger.exception("Unexpected directory rename failure")
            flash("执行目录改名时出现异常，请检查逐项结果和磁盘文件。", "error")
        return redirect(url_for("directory_detail", task_id=task_id))

    @app.route("/directories/<task_id>/undo", methods=["POST"])
    @login_required
    def directory_undo(task_id):
        try:
            result = undo_directory_task(get_db(), task_id, **_actor_kwargs())
            if result["ok"]:
                flash("已撤销本次就地改名，成功恢复的图片已回到原文件名。", "success")
            else:
                flash(result.get("error") or "无法撤销本次改名，详见任务详情。", "error")
        except ValueError as exc:
            flash(str(exc), "error")
        except Exception:
            current_app.logger.exception("Unexpected undo failure")
            flash("撤销时出现异常，请检查逐项结果和磁盘文件。", "error")
        return redirect(url_for("directory_detail", task_id=task_id))

    @app.route("/directories/<task_id>/report.csv")
    @login_required
    def directory_report(task_id):
        db = get_db()
        if get_directory_task(db, task_id) is None:
            abort(404)
        payload = directory_report_bytes(db, task_id)
        return send_file(
            io.BytesIO(payload), mimetype="text/csv; charset=utf-8",
            as_attachment=True, download_name=f"directory_report_{task_id}.csv",
        )

    # -------------------------------------------------------------- auto plans
    @app.route("/plans")
    @login_required
    def plan_list():
        db = get_db()
        return render_template(
            "plans.html", plans=list_plans(db), columns=ledger_columns(db),
            mode_labels=DIRECTORY_MODE_LABELS,
            interval=current_app.config.get("AUTO_PLAN_INTERVAL_SECONDS", 300),
            active_nav="plans",
        )

    @app.route("/plans/save", methods=["POST"])
    @login_required
    def plan_save():
        try:
            raw_id = request.form.get("plan_id", "").strip()
            plan_id = int(raw_id) if raw_id else None
            form = request.form
            saved_id = save_plan(
                get_db(), plan_id=plan_id,
                name=form.get("name", "").strip(),
                source_dir=form.get("source_dir", "").strip(),
                output_dir=form.get("output_dir", "").strip(),
                mode=form.get("mode", "copy"),
                recursive=form.get("recursive") in ("1", "on", "true"),
                preserve_structure=form.get("preserve_structure") in ("1", "on", "true"),
                match_col=form.get("match_col", "").strip(),
                name_col=form.get("name_col", "").strip(),
                template=form.get("name_template", "").strip() or "{设备序列号}",
                enabled=form.get("enabled") in ("1", "on", "true"),
                **_actor_kwargs(),
            )
            flash(f"自动方案已保存：{form.get('name', '').strip()}。仅有导入台账中可匹配、无冲突的图片才会被处理。", "success")
            return redirect(url_for("plan_list", _anchor=f"plan-{saved_id}"))
        except ValueError as exc:
            flash(str(exc), "error")
        except Exception:
            current_app.logger.exception("Could not save auto plan")
            flash("保存自动方案失败，请检查目录和表单内容。", "error")
        return redirect(url_for("plan_list"))

    @app.route("/plans/<int:plan_id>/toggle", methods=["POST"])
    @login_required
    def plan_toggle(plan_id):
        enabled = request.form.get("enabled") == "1"
        try:
            set_plan_enabled(get_db(), plan_id, enabled, **_actor_kwargs())
            flash("方案已启用。定时调度器启动后，将按周期检查并处理新增图片。" if enabled else "方案已停用，不会再自动执行。", "success")
        except ValueError as exc:
            flash(str(exc), "error")
        return redirect(url_for("plan_list", _anchor=f"plan-{plan_id}"))

    @app.route("/plans/<int:plan_id>/run", methods=["POST"])
    @login_required
    def plan_run(plan_id):
        try:
            result = run_plan_now(get_db(), current_app.config["DATA_DIR"], plan_id, **_actor_kwargs())
            flash(result.get("message") or ("自动方案执行成功。" if result.get("ok") else "自动方案执行被阻止。"),
                  "success" if result.get("ok") else "error")
            if result.get("task_id"):
                return redirect(url_for("directory_detail", task_id=result["task_id"]))
        except ValueError as exc:
            flash(str(exc), "error")
        except Exception:
            current_app.logger.exception("Could not run auto plan")
            flash("立即执行自动方案失败，请查看方案状态和磁盘文件。", "error")
        return redirect(url_for("plan_list"))

    @app.route("/plans/<int:plan_id>/delete", methods=["POST"])
    @login_required
    def plan_delete(plan_id):
        try:
            delete_plan(get_db(), plan_id, **_actor_kwargs())
            flash("自动方案已删除，历史任务和操作日志仍保留。", "info")
        except ValueError as exc:
            flash(str(exc), "error")
        return redirect(url_for("plan_list"))

    # -------------------------------------------------------------- audit log
    def _audit_filters():
        category = request.args.get("category", "").strip()
        outcome = request.args.get("outcome", "").strip()
        q = request.args.get("q", "").strip()
        period = request.args.get("period", "").strip()
        date_value = request.args.get("date", "").strip()
        start_date = request.args.get("start_date", "").strip()
        end_date = request.args.get("end_date", "").strip()
        today = datetime.now().date()
        if period == "today":
            start_date = end_date = today.isoformat()
            date_value = ""
        elif period == "yesterday":
            start_date = end_date = (today - timedelta(days=1)).isoformat()
            date_value = ""
        elif period == "7d":
            start_date = (today - timedelta(days=6)).isoformat()
            end_date = today.isoformat()
            date_value = ""
        elif period == "month":
            start_date = today.replace(day=1).isoformat()
            end_date = today.isoformat()
            date_value = ""
        elif period == "lastmonth":
            last_day = today.replace(day=1) - timedelta(days=1)
            start_date = last_day.replace(day=1).isoformat()
            end_date = last_day.isoformat()
            date_value = ""
        elif period == "custom" or period == "":
            pass
        elif period:
            # Let an unknown preset surface as a validation error from list_events.
            raise ValueError("未知的日期快捷筛选。")
        if date_value:
            start_date = start_date or date_value
            end_date = end_date or date_value
        return {
            "category": category, "outcome": outcome, "q": q,
            "date_value": date_value, "start_date": start_date, "end_date": end_date,
            "period": period,
        }

    @app.route("/logs")
    @login_required
    def audit_log():
        filters = _audit_filters()
        try:
            page = max(1, int(request.args.get("page", "1")))
        except (TypeError, ValueError):
            page = 1
        try:
            query_filters = dict(filters)
            query_filters.pop("period", None)
            data = list_events(get_db(), page=page, per_page=40, **query_filters)
            groups = group_events_by_day(data["events"])
            calendar = month_calendar(
                get_db(), month=request.args.get("month", "").strip(),
                category=filters["category"], outcome=filters["outcome"], q=filters["q"],
                selected_date=filters["date_value"],
            )
        except (ValueError, TypeError) as exc:
            flash(str(exc), "error")
            filters = {
                "category": "", "outcome": "", "q": "", "date_value": "",
                "start_date": "", "end_date": "", "period": "",
            }
            data = list_events(get_db(), page=1, per_page=40)
            groups = group_events_by_day(data["events"])
            calendar = month_calendar(get_db())
        return render_template(
            "logs.html", data=data, groups=groups, calendar=calendar, filters=filters,
            category_labels=CATEGORY_LABELS,
            status_labels=STATUS_LABELS, action_labels=ACTION_LABELS,
            source_labels=SOURCE_LABELS, active_nav="logs",
        )

    @app.route("/logs/export.csv")
    @login_required
    def audit_log_export():
        try:
            filters = _audit_filters()
            filters.pop("period", None)
            payload = export_audit_csv(get_db(), **filters)
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("audit_log"))
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        return send_file(
            io.BytesIO(payload), mimetype="text/csv; charset=utf-8", as_attachment=True,
            download_name=f"audit_log_{stamp}.csv",
        )

    # ------------------------------------------------------------------- health
    @app.route("/healthz")
    def healthz():
        try:
            get_db().execute("SELECT 1").fetchone()
        except Exception:
            return jsonify({"status": "error", "database": "unavailable"}), 503
        return jsonify({"status": "ok", "database": "ok"})

    return app
