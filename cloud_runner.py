#!/usr/bin/env python3
"""
Универсальный облачный раннер для Railway (Free/Hobby), Render и GitHub Actions.
Оптимизирован по RAM (~50-60 MB) для круглосуточной работы в рамках Railway Free ($1/мес).
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import gc
import json
import logging
import os
import re
import signal
import sys
import time
from typing import List

import avito_node_v4_ultimate as node

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("cloud_runner")


def env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


def parse_proxies_env(raw: str) -> List[str]:
    if not raw or not raw.strip():
        return []
    parts = re.split(r"[\r\n,;]+", raw.strip())
    return [p.strip() for p in parts if p.strip()]


def trim_linux_memory() -> None:
    """Принудительно возвращает освобождённую после парсинга HTML память в ОС (экономит $ на Railway)."""
    gc.collect()
    if sys.platform.startswith("linux"):
        try:
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except Exception:
            pass


def build_config_from_env() -> node.NodeConfig:
    is_railway = bool(
        os.getenv("RAILWAY_ENVIRONMENT")
        or os.getenv("RAILWAY_PROJECT_ID")
        or os.getenv("RAILWAY_SERVICE_NAME")
    )
    is_render = bool(os.getenv("RENDER") or os.getenv("RENDER_SERVICE_NAME"))
    is_gha = env_bool("GITHUB_ACTIONS", False)

    cfg = node.NodeConfig()

    cfg.server_url = os.getenv("SERVER_URL", cfg.server_url).strip()
    cfg.api_secret_key = os.getenv("API_SECRET_KEY", cfg.api_secret_key).strip()
    cfg.hf_access_token = os.getenv("HF_ACCESS_TOKEN", cfg.hf_access_token).strip()

    if is_railway:
        default_node_id = "railway_node_1"
    elif is_render:
        default_node_id = "render_node_1"
    elif is_gha:
        default_node_id = "gha_node_1"
    else:
        default_node_id = "cloud_node_1"
    cfg.node_id = os.getenv("NODE_ID", default_node_id).strip()

    # На Railway Free (512 МБ RAM, биллинг по RAM) и Render — строго лёгкий curl_cffi!
    default_engine = "curl_cffi" if (is_railway or is_render) else ("curl_hybrid" if is_gha else "auto_smart")
    cfg.engine = os.getenv("FETCH_ENGINE", default_engine).strip()
    cfg.hybrid_donor = os.getenv("HYBRID_DONOR", "auto").strip()

    has_display = bool(os.getenv("DISPLAY"))
    is_headless = env_bool("BROWSER_HEADLESS", default=not has_display)
    cfg.browser_headless = is_headless

    # Совместимость с avito_node_v4_ultimate v4.5 FINAL (анти-спам и управление окнами)
    if hasattr(cfg, "browser_window_mode"):
        cfg.browser_window_mode = os.getenv(
            "BROWSER_WINDOW_MODE", "headless" if is_headless else "background"
        ).strip()
    if hasattr(cfg, "hybrid_close_donor_after_use"):
        cfg.hybrid_close_donor_after_use = env_bool("HYBRID_CLOSE_DONOR", True)
    if hasattr(cfg, "send_system_alerts_to_chat"):
        cfg.send_system_alerts_to_chat = env_bool("SEND_SYSTEM_ALERTS", False)
    if hasattr(cfg, "health_port"):
        # Порт держит сам cloud_runner.py, чтобы не было двойного бинда
        cfg.health_port = 0

    cfg.concurrent_workers = max(1, env_int("CONCURRENT_WORKERS", 1))
    cfg.min_delay = env_float("MIN_DELAY", 10.0 if is_railway else 8.0)
    cfg.max_delay = max(cfg.min_delay, env_float("MAX_DELAY", 16.0 if is_railway else 14.0))
    cfg.request_timeout = max(10, env_int("REQUEST_TIMEOUT", 30))
    cfg.max_ads_limit = max(1, env_int("MAX_ADS_LIMIT", 10))
    cfg.pow_wait_timeout = max(10, env_int("POW_WAIT_TIMEOUT", 25))

    cfg.enable_warmup = env_bool("ENABLE_WARMUP", False)
    cfg.use_mobile_api_fallback = env_bool("USE_MOBILE_API_FALLBACK", True)
    cfg.rotate_curl_profiles = env_bool("ROTATE_CURL_PROFILES", True)

    proxies = parse_proxies_env(os.getenv("PROXIES", "") or os.getenv("PROXY_URL", ""))
    if proxies:
        cfg.proxies = proxies
    cfg.proxy_rotation_url = os.getenv("PROXY_ROTATION_URL", "").strip()
    cfg.use_vpn_rotation = False

    # Опциональный импорт cookies из переменной MANUAL_COOKIES (JSON / Cookie header / cookies.txt)
    raw_cookies = os.getenv("MANUAL_COOKIES", "").strip()
    if raw_cookies:
        parsed = node.parse_cookies_text(raw_cookies)
        if parsed:
            node.save_cookies_file(node.MANUAL_COOKIES_FILE, parsed, meta={"source": "env"})
            logger.info(f"🍪 Импортировано {len(parsed)} cookies из переменной MANUAL_COOKIES.")

    if not cfg.server_url or not cfg.api_secret_key:
        raise RuntimeError("Не заданы SERVER_URL или API_SECRET_KEY в Variables!")

    if is_railway and not cfg.proxies:
        logger.warning(
            "⚠️ [Railway] Переменная PROXIES не задана! Датацентровые IP Railway Авито часто режет (429). "
            "Рекомендуется добавить 1 РФ прокси в Variables -> PROXIES."
        )

    return cfg


async def start_health_server(port: int, meta: dict) -> asyncio.AbstractServer:
    """Минимальный HTTP-сервер /health (GET и HEAD) для Railway / Render / UptimeRobot."""
    started_at = time.time()

    async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            req_line = raw_line.decode("utf-8", errors="ignore").strip()
            method = req_line.split(" ", 1)[0].upper() if req_line else "GET"

            while True:
                hdr = await asyncio.wait_for(reader.readline(), timeout=5.0)
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break

            payload = json.dumps(
                {
                    "status": "ok",
                    "node_id": meta["node_id"],
                    "engine": meta["engine"],
                    "uptime_sec": int(time.time() - started_at),
                },
                ensure_ascii=False,
            ).encode("utf-8")

            headers = (
                "HTTP/1.1 200 OK\r\n"
                "Content-Type: application/json; charset=utf-8\r\n"
                f"Content-Length: {len(payload)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("ascii")

            writer.write(headers)
            if method != "HEAD":
                writer.write(payload)
            await writer.drain()
        except Exception:
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    server = await asyncio.start_server(handle_client, "0.0.0.0", port)
    logger.info(f"🌐 Health-сервер запущен на 0.0.0.0:{port} (/health)")
    return server


async def run_cloud_node(max_runtime: int, http_port: int) -> None:
    cfg = build_config_from_env()
    statuses = node.get_installed_engines_status(cfg)
    avail = ", ".join(f"{k}={'OK' if ok else 'NO'}" for k, (ok, _) in statuses.items())
    logger.info(
        f"🚀 Старт облачной ноды | ID={cfg.node_id} | Движок={cfg.engine} | "
        f"Прокси={len(cfg.proxies)} | Задержка={cfg.min_delay}-{cfg.max_delay}с | Движки: {avail}"
    )

    health_server = None
    if http_port > 0:
        health_server = await start_health_server(
            http_port, {"node_id": cfg.node_id, "engine": cfg.engine}
        )

    runner = node.NodeRunner(cfg)
    loop = asyncio.get_running_loop()

    def _handle_stop(sig_name: str) -> None:
        logger.info(f"🛑 Получен сигнал {sig_name}, аккуратно завершаем ноду...")
        runner.request_stop()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _handle_stop, sig.name)
        except NotImplementedError:
            pass

    async def _memory_hygiene_loop() -> None:
        """Раз в 3 минуты чистит мусор и сбрасывает неиспользуемые страницы RAM в ОС."""
        try:
            while not runner.stop_event.is_set():
                await asyncio.sleep(180)
                trim_linux_memory()
        except asyncio.CancelledError:
            pass

    async def _runtime_watchdog() -> None:
        try:
            await asyncio.sleep(max_runtime)
            logger.info(f"⏱️ Достигнут лимит сессии ({max_runtime} сек). Штатный выход...")
            runner.request_stop()
        except asyncio.CancelledError:
            pass

    hygiene_task = asyncio.create_task(_memory_hygiene_loop())
    watchdog_task = asyncio.create_task(_runtime_watchdog()) if max_runtime > 0 else None
    runner_task = asyncio.create_task(runner.run())

    try:
        await runner_task
    finally:
        hygiene_task.cancel()
        if watchdog_task and not watchdog_task.done():
            watchdog_task.cancel()
        if health_server is not None:
            health_server.close()
            await health_server.wait_closed()
        if hasattr(node, "_atexit_cleanup_all_profiles"):
            node._atexit_cleanup_all_profiles()
        logger.info("✅ Облачная нода корректно завершила работу.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Cloud runner for Avito Node v4.5")
    parser.add_argument(
        "--max-runtime",
        type=int,
        default=env_int("MAX_RUNTIME_SEC", 0),
        help="Время работы в секундах до плановой остановки (0 = бесконечно)",
    )
    parser.add_argument(
        "--http-port",
        type=int,
        default=env_int("PORT", 0),
        help="Порт HTTP /health (на Railway/Render подставляется из $PORT автоматически)",
    )
    args = parser.parse_args()
    asyncio.run(run_cloud_node(max_runtime=args.max_runtime, http_port=args.http_port))


if __name__ == "__main__":
    main()