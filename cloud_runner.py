#!/usr/bin/env python3
"""
Универсальный облачный раннер для Railway (Free/Hobby), Render и GitHub Actions.
Поддерживает встроенный userspace-туннель WireGuard / AmneziaWG (1.0-3.1) через awg-wireproxy:
просто задайте переменную окружения AWG_CONF (или AWG_CONF_B64), и трафик Авито пойдёт
через локальный socks5h://127.0.0.1:25344 без root и /dev/net/tun!
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import ctypes
import gc
import json
import logging
import os
import re
import shutil
import signal
import sys
import time
from typing import List, Optional, Tuple

import avito_node_v4_ultimate as node

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("cloud_runner")

WARP_PUBLIC_KEY = "bmXOC+F1FxEMF9dyiK2H5/1SUtzH0JuVo51h2wPfgyo="

AWG_V3_ONLY_KEYS = {
    "contentpaddingaddition",
    "rekeyaftertime",
    "rekeytimeout",
    "rejectaftertime",
    "keepalivetimeout",
    "maxhandshakeattempts",
    "randomtrailers",
    "disablecookies",
    "headerprotectionkey",
}
AWG_ALL_OBFUSCATION_KEYS = AWG_V3_ONLY_KEYS | {
    "jc", "jmin", "jmax", "s1", "s2", "s3", "s4",
    "h1", "h2", "h3", "h4", "i1", "i2", "i3", "i4", "i5",
}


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
    """Возвращает освобождённую после парсинга HTML память в ОС (экономит RAM на Railway)."""
    gc.collect()
    if sys.platform.startswith("linux"):
        try:
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except Exception:
            pass


def read_raw_awg_conf() -> str:
    """Читает конфиг из AWG_CONF_B64, AWG_CONF или локального файла awg.conf."""
    b64_val = os.getenv("AWG_CONF_B64", "").strip()
    if b64_val:
        try:
            return base64.b64decode(b64_val).decode("utf-8", errors="replace").strip()
        except Exception as exc:
            logger.error(f"❌ [AWG] Не удалось декодировать AWG_CONF_B64: {exc}")

    raw = os.getenv("AWG_CONF", "").strip()
    if raw:
        # Если в Railway вставили в одну строку с литералами \n
        if "\n" not in raw and "\\n" in raw:
            raw = raw.replace("\\n", "\n")
        return raw.strip()

    for path in ("awg.conf", "/app/awg.conf"):
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    content = fh.read().strip()
                if content:
                    return content
            except OSError:
                pass
    return ""


def _fix_cidr_addresses(value: str) -> str:
    """Добавляет /32 к IPv4 и /128 к IPv6, если в Address указаны голые IP (требование wireproxy)."""
    out: List[str] = []
    for part in value.split(","):
        ip = part.strip()
        if not ip:
            continue
        if "/" not in ip:
            ip = f"{ip}/128" if ":" in ip else f"{ip}/32"
        out.append(ip)
    return ", ".join(out)


def normalize_awg_conf(raw_conf: str, socks_port: int, mode: str = "full") -> str:
    """
    Нормализует .conf для bropines/awg-wireproxy:
      - mode="full": сохраняет все параметры AmneziaWG 1.0–3.1;
      - mode="compat_awg2": убирает только параметры AWG 3.x (RandomTrailers и т.п.);
      - mode="plain_wg": оставляет чистый WireGuard (идеально для WARP вне РФ без ТСПУ).
    """
    out_lines: List[str] = []
    current_section = ""
    skip_section = False
    has_keepalive = False

    for raw_line in raw_conf.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue

        if line.startswith("[") and line.endswith("]"):
            sec = line.strip("[]").strip()
            sec_low = sec.lower()
            # Удаляем возможный старый [Socks5], чтобы добавить наш чистый BindAddress
            if sec_low == "socks5":
                skip_section = True
                current_section = sec_low
                continue
            skip_section = False
            current_section = sec_low
            out_lines.append(f"[{sec}]")
            continue

        if skip_section or "=" not in line:
            continue

        key, val = line.split("=", 1)
        key_clean = key.strip()
        key_low = key_clean.lower()
        val_clean = val.strip()

        if mode == "compat_awg2" and key_low in AWG_V3_ONLY_KEYS:
            continue
        if mode == "plain_wg" and key_low in AWG_ALL_OBFUSCATION_KEYS:
            continue

        if current_section == "interface":
            if key_low == "address":
                val_clean = _fix_cidr_addresses(val_clean)
            elif key_low == "dns":
                # Оставляем первый IPv4 DNS (например 1.1.1.1), чтобы wireproxy не спотыкался о 4 адреса
                dns_parts = [d.strip() for d in val_clean.split(",") if d.strip()]
                ipv4_dns = [d for d in dns_parts if ":" not in d]
                val_clean = ipv4_dns[0] if ipv4_dns else (dns_parts[0] if dns_parts else "1.1.1.1")
            elif key_low in ("randomtrailers", "disablecookies"):
                if val_clean.lower() == "on":
                    val_clean = "true"
                elif val_clean.lower() == "off":
                    val_clean = "false"

        if current_section == "peer" and key_low == "persistentkeepalive":
            has_keepalive = True

        out_lines.append(f"{key_clean} = {val_clean}")

    if not has_keepalive:
        out_lines.append("PersistentKeepalive = 25")

    out_lines.extend([
        "",
        "[Socks5]",
        f"BindAddress = 127.0.0.1:{socks_port}",
        "",
    ])
    return "\n".join(out_lines)


class AWGProxyManager:
    """Запускает локальный userspace awg-wireproxy и проверяет реальный внешний IP туннеля."""

    def __init__(self, raw_conf: str, socks_port: int = 25344) -> None:
        self.raw_conf = raw_conf
        self.socks_port = int(socks_port)
        self.conf_path = "/tmp/awg_wireproxy.conf"
        self._proc: Optional[asyncio.subprocess.Process] = None
        self.proxy_url = f"socks5h://127.0.0.1:{self.socks_port}"

    async def _wait_socks_port(self, timeout_sec: float = 6.0) -> Tuple[bool, str]:
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            if self._proc is not None and self._proc.returncode is not None:
                err_txt = ""
                if self._proc.stderr:
                    try:
                        err_txt = (await self._proc.stderr.read()).decode("utf-8", errors="replace").strip()
                    except Exception:
                        pass
                return False, err_txt or f"wireproxy exited with code {self._proc.returncode}"
            try:
                _, writer = await asyncio.wait_for(
                    asyncio.open_connection("127.0.0.1", self.socks_port), timeout=0.5
                )
                writer.close()
                await writer.wait_closed()
                return True, ""
            except Exception:
                await asyncio.sleep(0.25)
        return False, f"SOCKS5 порт 127.0.0.1:{self.socks_port} не открылся за {timeout_sec}с"

    async def _verify_tunnel_ip(self) -> Tuple[bool, str]:
        """Проверяет реальный выход в интернет через туннель с помощью curl_cffi (socks5h)."""
        if not node.HAS_CURL_CFFI or node.CurlAsyncSession is None:
            return True, "проверка IP пропущена (нет curl_cffi)"
        proxies = {"http": self.proxy_url, "https": self.proxy_url}
        check_urls = (
            "https://ipwho.is/",
            "https://api.ipify.org?format=json",
        )
        try:
            async with node.CurlAsyncSession(impersonate="chrome", proxies=proxies) as sess:
                for url in check_urls:
                    try:
                        resp = await sess.get(url, timeout=10)
                        if resp.status_code == 200 and resp.text:
                            data = json.loads(resp.text)
                            ip = data.get("ip") or ""
                            if ip:
                                country = data.get("country_code") or data.get("country") or "?"
                                isp = (data.get("connection") or {}).get("isp") or data.get("org") or ""
                                info = f"{ip} ({country}" + (f", {isp})" if isp else ")")
                                return True, info
                    except Exception:
                        continue
        except Exception as exc:
            return False, str(exc)
        return False, "нет ответа через туннель (handshake не прошёл или блокировка UDP)"

    async def start(self) -> Optional[str]:
        bin_path = shutil.which("wireproxy") or "/usr/local/bin/wireproxy"
        if not os.path.isfile(bin_path):
            logger.error("❌ [AWG] Бинарник wireproxy не найден! Обновите Dockerfile.")
            return None

        is_warp = (WARP_PUBLIC_KEY in self.raw_conf) or ("172.16.0.2" in self.raw_conf)
        if is_warp:
            logger.warning(
                "⚠️ [AWG] Обнаружен конфиг Cloudflare WARP! На Railway WARP выдаст зарубежный IP "
                "(ближайший к дата-центру Railway), а не РФ — Авито может всё равно вернуть 439/403."
            )

        forced_mode = os.getenv("AWG_MODE", "auto").strip().lower()
        if forced_mode in ("full", "compat_awg2", "plain_wg"):
            modes = [forced_mode]
        elif is_warp:
            # Для Cloudflare WARP вне РФ чистый WG надёжнее всего (сервер WARP не ждёт RandomTrailers=on)
            modes = ["plain_wg", "compat_awg2", "full"]
        else:
            # Для настоящих серверов AmneziaWG сначала пробуем полный AWG 3.1, затем мягкий fallback
            modes = ["full", "compat_awg2", "plain_wg"]

        for mode in modes:
            await self.stop()
            conf_text = normalize_awg_conf(self.raw_conf, self.socks_port, mode=mode)
            with open(self.conf_path, "w", encoding="utf-8") as fh:
                fh.write(conf_text)

            logger.info(f"🛡️ [AWG] Запуск wireproxy (режим={mode}, порт={self.socks_port})...")
            self._proc = await asyncio.create_subprocess_exec(
                bin_path, "-c", self.conf_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

            port_ok, port_err = await self._wait_socks_port(timeout_sec=6.0)
            if not port_ok:
                logger.warning(f"⚠️ [AWG] Режим {mode} не запустился: {port_err[:220]}")
                continue

            # Небольшая пауза на первый UDP handshake
            await asyncio.sleep(0.8)
            net_ok, net_info = await self._verify_tunnel_ip()
            if net_ok:
                logger.info(f"🌍 [AWG] Туннель ПОДНЯТ ({mode})! Внешний IP: {net_info}")
                return self.proxy_url

            logger.warning(f"⚠️ [AWG] Режим {mode}: порт открыт, но трафик не пошёл ({net_info}). Пробуем следующий...")

        await self.stop()
        logger.error("❌ [AWG] Не удалось поднять рабочий туннель ни в одном режиме. Работаем без AWG.")
        return None

    async def stop(self) -> None:
        if self._proc is not None:
            try:
                if self._proc.returncode is None:
                    self._proc.terminate()
                    try:
                        await asyncio.wait_for(self._proc.wait(), timeout=3.0)
                    except asyncio.TimeoutError:
                        self._proc.kill()
                        await self._proc.wait()
            except Exception:
                pass
            self._proc = None


def build_config_from_env(awg_proxy_url: Optional[str] = None) -> node.NodeConfig:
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

    default_engine = "curl_cffi" if (is_railway or is_render) else ("curl_hybrid" if is_gha else "auto_smart")
    cfg.engine = os.getenv("FETCH_ENGINE", default_engine).strip()
    cfg.hybrid_donor = os.getenv("HYBRID_DONOR", "auto").strip()

    has_display = bool(os.getenv("DISPLAY"))
    is_headless = env_bool("BROWSER_HEADLESS", default=not has_display)
    cfg.browser_headless = is_headless

    if hasattr(cfg, "browser_window_mode"):
        cfg.browser_window_mode = os.getenv(
            "BROWSER_WINDOW_MODE", "headless" if is_headless else "background"
        ).strip()
    if hasattr(cfg, "hybrid_close_donor_after_use"):
        cfg.hybrid_close_donor_after_use = env_bool("HYBRID_CLOSE_DONOR", True)
    if hasattr(cfg, "send_system_alerts_to_chat"):
        cfg.send_system_alerts_to_chat = env_bool("SEND_SYSTEM_ALERTS", False)
    if hasattr(cfg, "health_port"):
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
    if awg_proxy_url and awg_proxy_url not in proxies:
        proxies.insert(0, awg_proxy_url)
    if proxies:
        cfg.proxies = proxies
    cfg.proxy_rotation_url = os.getenv("PROXY_ROTATION_URL", "").strip()
    cfg.use_vpn_rotation = False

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
            "⚠️ [Railway] Ни PROXIES, ни AWG_CONF не заданы — запросы идут с прямого IP Railway."
        )

    return cfg


async def start_health_server(port: int, meta: dict) -> asyncio.AbstractServer:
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
    awg_manager: Optional[AWGProxyManager] = None
    awg_proxy_url: Optional[str] = None

    raw_awg = read_raw_awg_conf()
    if raw_awg:
        socks_port = env_int("AWG_SOCKS_PORT", 25344)
        awg_manager = AWGProxyManager(raw_awg, socks_port=socks_port)
        awg_proxy_url = await awg_manager.start()

    cfg = build_config_from_env(awg_proxy_url=awg_proxy_url)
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
        if awg_manager is not None:
            await awg_manager.stop()
        if hasattr(node, "_atexit_cleanup_all_profiles"):
            node._atexit_cleanup_all_profiles()
        logger.info("✅ Облачная нода корректно завершила работу.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Cloud runner for Avito Node v4.5 + AWG")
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
