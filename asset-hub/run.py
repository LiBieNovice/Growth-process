"""Production entry point: python run.py (Waitress WSGI server)."""

from __future__ import annotations

import os
import sys

from waitress import serve

from app import create_app
from assetcore.auto_plans import PlanScheduler, interval_from_env


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


def main() -> int:
    app = create_app()
    host = os.environ.get("ASSET_HOST", "127.0.0.1").strip() or "127.0.0.1"
    port = _env_int("ASSET_PORT", 8080)
    threads = max(4, _env_int("ASSET_THREADS", 8))
    interval = interval_from_env(float(app.config.get("AUTO_PLAN_INTERVAL_SECONDS", 300)))
    scheduler = PlanScheduler(
        app.config["DATA_DIR"], app.config["DB_PATH"], interval_seconds=interval,
        actor_name="自动方案调度器",
    )
    print(f"物序 · 资产管理台 已启动：http://{host}:{port}", flush=True)
    print(f"自动方案调度器已启动：每 {int(interval)} 秒检查一次已启用方案。", flush=True)
    if host in ("0.0.0.0", "::"):
        print("提示：当前监听所有网卡，请确认防火墙与 HTTPS 反向代理配置。", flush=True)
    scheduler.start()
    try:
        serve(app, host=host, port=port, threads=threads, ident="AssetHub")
    except OSError as exc:
        print(f"启动失败（端口 {port} 可能被占用）：{exc}", file=sys.stderr)
        return 1
    finally:
        scheduler.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
