from __future__ import annotations

import io
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
import qrcode
from openpyxl import Workbook
from PIL import Image

from app import create_app
from assetcore.db import connect

ADMIN_USER = "admin"
ADMIN_PASS = "StrongPass1!"


@pytest.fixture
def app(tmp_path):
    data_dir = tmp_path / "data"
    app = create_app({
        "TESTING": True,
        "SECRET_KEY": "test-secret-key",
        "DATA_DIR": str(data_dir),
        "DB_PATH": str(data_dir / "test.sqlite3"),
    })
    yield app
    # Close any request-scoped connection left by direct test-client usage.
    with app.app_context():
        pass


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def db(app):
    connection = connect(app.config["DB_PATH"])
    yield connection
    connection.close()


def csrf(client) -> str:
    with client.session_transaction() as sess:
        return sess["csrf_token"]


def setup_admin(client) -> None:
    client.get("/setup")
    response = client.post("/setup", data={
        "csrf_token": csrf(client), "username": ADMIN_USER,
        "password": ADMIN_PASS, "confirm": ADMIN_PASS,
    })
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/")


@pytest.fixture
def admin(client):
    setup_admin(client)
    return client


def login(client, password=ADMIN_PASS, username=ADMIN_USER):
    client.get("/login")
    return client.post("/login", data={
        "csrf_token": csrf(client), "username": username, "password": password,
    })


def make_workbook(tmp_path: Path, headers, rows, *, name="ledger.xlsx", title="名下资产", preamble=True) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = title
    if preamble:
        ws.append(["某某科技有限公司 · 固定资产台账"] + [None] * (len(headers) - 1))
        ws.append([None] * len(headers))
    ws.append(list(headers))
    for row in rows:
        ws.append(list(row))
    path = tmp_path / name
    wb.save(path)
    return path


def upload_bytes(path: Path, filename: str | None = None):
    return (io.BytesIO(path.read_bytes()), filename or path.name)


def make_qr(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    qr = qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=8, border=4)
    qr.add_data(text)
    qr.make(fit=True)
    qr.make_image(fill_color="black", back_color="white").save(path)
    return path


def make_plain(path: Path, color=(120, 160, 140)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    width, height = 180, 120
    img = Image.new("RGB", (width, height), color)
    for x in range(width):
        img.putpixel((x, height // 2), (10, 20, 30))
    img.save(path)
    return path
