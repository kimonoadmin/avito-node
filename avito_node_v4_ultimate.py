"""
Avito Monitor v4.5 FINAL — All-in-One Multi-Engine Node (GUI + CLI + Cloud/Termux).
Объединяет все движки и гибридные режимы в одном файле:
  1. auto_smart   — Умный каскад без дублирования уже проверенного донора
  2. curl_hybrid  — ТУРБО-ГИБРИД: curl_cffi (с синхронизацией TLS-семейства) +
                    авто-прохождение HTTP 439 PoW / 423 / Qrator через браузер-донор
                    с МГНОВЕННЫМ авто-закрытием браузера и без перехвата фокуса ОС!
  3. curl_cffi    — Прокачанный curl_cffi + персистентные cookies + Mobile API v13
  4. patchright   — Undetected Chrome (фоновый режим без перехвата фокуса, CDP minimize,
                    гарантированное закрытие процесса, микро-имитация пользователя)
  5. camoufox     — Anti-Detect Firefox (нативный C++ headless без фокуса, без uBO,
                    отключённый occlusion throttling)
  6. obscura_cdp  — Obscura CDP (domcontentloaded, ожидание 439/Qrator, таймаут close)
  7. obscura_cli  — Obscura CLI (целый --wait, domcontentloaded, подробные логи stderr)

Запуск:
  python avito_node_v4_ultimate.py                           # GUI панель
  python avito_node_v4_ultimate.py --cli                     # Консоль (VPS / Termux / Docker)
  python avito_node_v4_ultimate.py --cli --health-port 8000  # Для Web-хостингов (Railway/Render/FPS)
  python avito_node_v4_ultimate.py --cli --max-runtime-sec 240  # Для GitHub Actions cron
  python avito_node_v4_ultimate.py --benchmark               # Тест всех движков сразу
  python avito_node_v4_ultimate.py --test-url URL            # Тест одной ссылки
  python avito_node_v4_ultimate.py --install                 # Установка пакетов и браузеров
  python avito_node_v4_ultimate.py --make-zip                # Сборка переносимого ZIP-архива
"""

from __future__ import annotations

import argparse
import asyncio
import atexit
import html as html_lib
import json
import logging
import math
import os
import queue
import random
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import zipfile
from dataclasses import asdict, dataclass, field
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Set, Tuple

# ---------------------------------------------------------------------
# OPTIONAL ENGINE IMPORTS (graceful availability detection)
# ---------------------------------------------------------------------
try:
    import httpx
except ImportError:
    httpx = None  # type: ignore

try:
    from bs4 import BeautifulSoup, Tag
except ImportError:
    BeautifulSoup = None  # type: ignore
    Tag = Any  # type: ignore

try:
    from curl_cffi.requests import AsyncSession as CurlAsyncSession
    HAS_CURL_CFFI = True
except ImportError:
    CurlAsyncSession = None  # type: ignore
    HAS_CURL_CFFI = False

try:
    from patchright.async_api import async_playwright as patchright_async_playwright
    HAS_PATCHRIGHT = True
except ImportError:
    patchright_async_playwright = None  # type: ignore
    HAS_PATCHRIGHT = False

try:
    from playwright.async_api import async_playwright as std_async_playwright
    HAS_PLAYWRIGHT = True
except ImportError:
    std_async_playwright = None  # type: ignore
    HAS_PLAYWRIGHT = False

try:
    from camoufox.async_api import AsyncCamoufox
    HAS_CAMOUFOX = True
except ImportError:
    AsyncCamoufox = None  # type: ignore
    HAS_CAMOUFOX = False

try:
    from camoufox import DefaultAddons as CamoufoxDefaultAddons
except Exception:
    CamoufoxDefaultAddons = None  # type: ignore

IS_WINDOWS = sys.platform == "win32"
CREATE_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0
CONFIG_FILE = "node_config.json"
MANUAL_COOKIES_FILE = os.path.join(".sessions", "manual_cookies.json")
AVITO_MOBILE_API_KEY = "af0deccbgcgidddjgnvljitntccdduijhdinfgjgfjir"

logger = logging.getLogger("avito_v4")

# Реестр активных папок профилей для гарантированной зачистки процессов при выходе
_ACTIVE_PROFILE_DIRS: Set[str] = set()
_PROFILE_LOCK = threading.Lock()


# =====================================================================
# 0. WINDOWS FOCUS PRESERVER & SAFE PROCESS CLEANUP (NO ZOMBIES!)
# =====================================================================

def _get_win_foreground_hwnd() -> int:
    if not IS_WINDOWS:
        return 0
    try:
        import ctypes
        return int(ctypes.windll.user32.GetForegroundWindow() or 0)
    except Exception:
        return 0


def _restore_win_foreground_hwnd(hwnd: int) -> None:
    if not IS_WINDOWS or not hwnd:
        return
    try:
        import ctypes
        user32 = ctypes.windll.user32
        cur = int(user32.GetForegroundWindow() or 0)
        if cur == hwnd or not user32.IsWindow(hwnd):
            return
        # Привязываем потоки ввода на долю секунды, чтобы Windows гарантированно вернул фокус
        cur_tid = user32.GetWindowThreadProcessId(cur, None) if cur else 0
        tgt_tid = user32.GetWindowThreadProcessId(hwnd, None)
        my_tid = ctypes.windll.kernel32.GetCurrentThreadId()
        if cur_tid and cur_tid != my_tid:
            user32.AttachThreadInput(my_tid, cur_tid, True)
        if tgt_tid and tgt_tid != my_tid:
            user32.AttachThreadInput(my_tid, tgt_tid, True)
        try:
            user32.SetForegroundWindow(hwnd)
            user32.BringWindowToTop(hwnd)
        finally:
            if cur_tid and cur_tid != my_tid:
                user32.AttachThreadInput(my_tid, cur_tid, False)
            if tgt_tid and tgt_tid != my_tid:
                user32.AttachThreadInput(my_tid, tgt_tid, False)
    except Exception:
        pass


def _register_profile_dir(profile_dir: str) -> None:
    if profile_dir:
        with _PROFILE_LOCK:
            _ACTIVE_PROFILE_DIRS.add(os.path.abspath(profile_dir))


def _unregister_profile_dir(profile_dir: str) -> None:
    if profile_dir:
        with _PROFILE_LOCK:
            _ACTIVE_PROFILE_DIRS.discard(os.path.abspath(profile_dir))


def _kill_browser_processes_for_profile(profile_dir: str) -> int:
    """
    Точечно добивает ТОЛЬКО зависшие процессы браузера (chrome/chromium/firefox/camoufox/obscura),
    запущенные с нашей уникальной папкой профиля `profile_dir`.
    Личный браузер пользователя никогда не затрагивается.
    """
    if not profile_dir:
        return 0
    abs_dir = os.path.abspath(profile_dir)
    base_name = os.path.basename(abs_dir)
    # Защита от случайного совпадения со слишком коротким путём
    if len(base_name) < 8 or not any(tok in base_name for tok in ("patchright_w", "camoufox_w", "obscura_")):
        return 0

    my_pid = os.getpid()
    killed = 0

    if IS_WINDOWS:
        safe_path = abs_dir.replace("'", "''")
        ps_cmd = (
            "$ErrorActionPreference='SilentlyContinue';"
            f"$target='{safe_path}';"
            f"$me={my_pid};"
            "$names=@('chrome.exe','chromium.exe','chrome-headless-shell.exe','firefox.exe','camoufox.exe','obscura.exe');"
            "$procs=Get-CimInstance Win32_Process | Where-Object { "
            "$_.ProcessId -ne $me -and $_.CommandLine -and "
            "($names -contains $_.Name.ToLower()) -and "
            "$_.CommandLine.IndexOf($target, [System.StringComparison]::OrdinalIgnoreCase) -ge 0 };"
            "$cnt=0;"
            "foreach($p in $procs){ Stop-Process -Id $p.ProcessId -Force; $cnt++ };"
            "Write-Output $cnt"
        )
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                timeout=6,
                creationflags=CREATE_NO_WINDOW,
            )
            out = (res.stdout or "").strip()
            if out.isdigit():
                killed = int(out)
        except Exception:
            pass
    else:
        # Linux / macOS: ищем по /proc или pgrep только бинарники браузера с нашим профилем
        try:
            res = subprocess.run(["pgrep", "-f", abs_dir], capture_output=True, text=True, timeout=4)
            for line in (res.stdout or "").splitlines():
                line = line.strip()
                if not line.isdigit():
                    continue
                pid = int(line)
                if pid == my_pid:
                    continue
                try:
                    os.kill(pid, 9)
                    killed += 1
                except OSError:
                    pass
        except Exception:
            pass

    if killed > 0:
        logger.info(f"🧹 [Cleanup] Принудительно завершено зависших процессов браузера ({base_name}): {killed}")
    return killed


def _atexit_cleanup_all_profiles() -> None:
    with _PROFILE_LOCK:
        dirs = list(_ACTIVE_PROFILE_DIRS)
        _ACTIVE_PROFILE_DIRS.clear()
    for d in dirs:
        try:
            _kill_browser_processes_for_profile(d)
        except Exception:
            pass


atexit.register(_atexit_cleanup_all_profiles)


# =====================================================================
# 1. CONFIGURATION, PROXY & COOKIE HELPERS
# =====================================================================

def load_dotenv_file(env_path: str = ".env") -> None:
    if not env_path or not os.path.isfile(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key, value = key.strip(), value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                    value = value[1:-1]
                if key and key not in os.environ:
                    os.environ[key] = value
    except OSError:
        pass


@dataclass
class NodeConfig:
    # Сервер управления (секреты загружаются из node_config.json или .env, НЕ храните токены в .py!)
    server_url: str = "https://gleh-avetobot.hf.space"
    api_secret_key: str = ""
    hf_access_token: str = ""
    node_id: str = "windows_node_1"

    # Потоки и задержки
    concurrent_workers: int = 1
    min_delay: float = 10.0
    max_delay: float = 16.0
    request_timeout: int = 30
    max_ads_limit: int = 10
    enable_warmup: bool = False

    # Движок: auto_smart | curl_hybrid | curl_cffi | patchright | camoufox | obscura_cdp | obscura_cli
    engine: str = "auto_smart"
    hybrid_donor: str = "auto"                # auto | camoufox | patchright | obscura_cdp
    browser_window_mode: str = "background"   # background (без фокуса!) | headless | visible
    browser_headless: bool = False            # Сохранено для обратной совместимости конфига
    hybrid_close_donor_after_use: bool = True # Сразу закрывать браузер-донор после обхода 439!
    pow_wait_timeout: int = 25                # Секунд ожидания авто-решения 439 PoW / Qrator
    use_mobile_api_fallback: bool = True
    rotate_curl_profiles: bool = True

    # Анти-спам чата
    send_system_alerts_to_chat: bool = False  # False = не слать диагностику/ошибки в Telegram-чат!
    alert_cooldown_sec: int = 1800            # Мин. интервал системных алертов (30 мин), если включены

    # Облачный / Cron запуск
    health_port: int = 0                      # >0 поднимает HTTP /health (для Railway/Render/SnapDeploy)
    max_runtime_sec: int = 0                  # >0 штатно завершает ноду через N сек (для GitHub Actions)

    # Настройки Obscura
    obscura_bin: str = ""
    obscura_stealth: bool = True
    obscura_block_trackers: bool = False
    obscura_wait_until: str = "domcontentloaded"
    obscura_settle_wait: float = 2.0
    obscura_script_deadline_ms: int = 45000
    obscura_cdp_base_port: int = 9222
    obscura_storage_root: str = ".profiles"

    # Прокси
    proxies: List[str] = field(default_factory=list)
    proxy_rotation_url: str = ""

    # VPN ротация
    use_vpn_rotation: bool = False
    vpn_package: str = "org.amnezia.awg"
    vpn_token: str = ""
    wg_tunnel_secret: str = ""
    vpn_config_dir: Optional[str] = None
    vpn_tunnels: List[str] = field(default_factory=lambda: ["Tunnel-1", "Tunnel-2", "Tunnel-3"])

    @property
    def cleaned_server_url(self) -> str:
        raw = self.server_url.strip().rstrip("/")
        if raw.endswith("/api"):
            raw = raw[:-4].rstrip("/")
        return raw

    @property
    def effective_window_mode(self) -> str:
        m = (self.browser_window_mode or "background").strip().lower()
        if m in ("background", "headless", "visible"):
            return m
        return "headless" if self.browser_headless else "background"

    def get_control_headers(self) -> dict:
        headers = {
            "x-api-key": self.api_secret_key,
            "User-Agent": "AvitoMonitorNode/4.5",
        }
        if self.hf_access_token:
            headers["Authorization"] = f"Bearer {self.hf_access_token}"
        return headers

    @classmethod
    def load(cls, path: str = CONFIG_FILE) -> "NodeConfig":
        load_dotenv_file(".env")
        data: Dict[str, Any] = {}
        if path and os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                    if isinstance(loaded, dict):
                        data = loaded
            except (OSError, json.JSONDecodeError):
                pass

        if data.get("engine") == "auto":
            data["engine"] = "auto_smart"
        if data.get("obscura_wait_until") == "load":
            data["obscura_wait_until"] = "domcontentloaded"
        # Плавная миграция старого конфига без browser_window_mode -> ставим background (без фокуса!)
        if "browser_window_mode" not in data:
            data["browser_window_mode"] = "headless" if data.get("browser_headless") else "background"

        valid_fields = cls.__dataclass_fields__.keys()
        filtered = {k: v for k, v in data.items() if k in valid_fields}
        cfg = cls(**filtered)

        # Полная поддержка ENV для облаков / Docker / GitHub Actions / Termux
        def _parse_bool(v: str) -> bool:
            return v.strip().lower() in ("1", "true", "yes", "on")

        env_map: Dict[str, Tuple[str, Any]] = {
            "SERVER_URL": ("server_url", str),
            "API_SECRET_KEY": ("api_secret_key", str),
            "HF_ACCESS_TOKEN": ("hf_access_token", str),
            "NODE_ID": ("node_id", str),
            "FETCH_ENGINE": ("engine", str),
            "HYBRID_DONOR": ("hybrid_donor", str),
            "BROWSER_WINDOW_MODE": ("browser_window_mode", str),
            "HYBRID_CLOSE_DONOR": ("hybrid_close_donor_after_use", _parse_bool),
            "SEND_SYSTEM_ALERTS": ("send_system_alerts_to_chat", _parse_bool),
            "OBSCURA_BIN": ("obscura_bin", str),
            "PROXY_ROTATION_URL": ("proxy_rotation_url", str),
            "VPN_CONFIG_DIR": ("vpn_config_dir", str),
            "CONCURRENT_WORKERS": ("concurrent_workers", int),
            "MIN_DELAY": ("min_delay", float),
            "MAX_DELAY": ("max_delay", float),
            "REQUEST_TIMEOUT": ("request_timeout", int),
            "MAX_ADS_LIMIT": ("max_ads_limit", int),
            "HEALTH_PORT": ("health_port", int),
            "MAX_RUNTIME_SEC": ("max_runtime_sec", int),
        }
        for env_key, (attr_name, caster) in env_map.items():
            val = os.getenv(env_key)
            if val is not None and val.strip() != "":
                try:
                    setattr(cfg, attr_name, caster(val.strip()))
                except ValueError:
                    pass

        env_proxies = os.getenv("PROXIES") or os.getenv("PROXY_URL")
        if env_proxies:
            parsed_p = [p.strip() for p in re.split(r"[\n,;]+", env_proxies) if p.strip()]
            if parsed_p:
                cfg.proxies = parsed_p

        return cfg

    def save(self, path: str = CONFIG_FILE) -> None:
        self.browser_headless = (self.effective_window_mode == "headless")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(asdict(self), fh, indent=2, ensure_ascii=False)


def normalize_proxy(raw_proxy: Optional[str]) -> Tuple[Optional[str], Optional[Dict[str, str]]]:
    if not raw_proxy or not raw_proxy.strip():
        return None, None
    s = raw_proxy.strip()

    if "://" not in s and "@" not in s:
        parts = s.split(":")
        if len(parts) == 4:
            host, port, user, pwd = parts
            s = f"http://{user}:{pwd}@{host}:{port}"
        else:
            s = f"http://{s}"
    elif "://" not in s:
        s = f"http://{s}"

    parsed = urllib.parse.urlsplit(s)
    scheme = parsed.scheme or "http"
    host = parsed.hostname or ""
    port = f":{parsed.port}" if parsed.port else ""
    server = f"{scheme}://{host}{port}"
    pw_dict: Dict[str, str] = {"server": server}
    if parsed.username is not None:
        pw_dict["username"] = urllib.parse.unquote(parsed.username)
    if parsed.password is not None:
        pw_dict["password"] = urllib.parse.unquote(parsed.password)
    return s, pw_dict


def parse_cookies_text(raw_text: str) -> List[Dict[str, Any]]:
    text = (raw_text or "").strip()
    if not text:
        return []

    if text.startswith("[") or text.startswith("{"):
        try:
            data = json.loads(text)
            out: List[Dict[str, Any]] = []
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict) and item.get("name") and item.get("value") is not None:
                        out.append({
                            "name": str(item["name"]),
                            "value": str(item["value"]),
                            "domain": str(item.get("domain") or ".avito.ru"),
                            "path": str(item.get("path") or "/"),
                        })
                return out
            if isinstance(data, dict):
                if "cookies" in data and isinstance(data["cookies"], list):
                    return parse_cookies_text(json.dumps(data["cookies"]))
                for k, v in data.items():
                    if isinstance(v, (str, int, float)):
                        out.append({"name": str(k), "value": str(v), "domain": ".avito.ru", "path": "/"})
                return out
        except json.JSONDecodeError:
            pass

    if "\t" in text:
        out = []
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            cols = line.split("\t")
            if len(cols) >= 7:
                out.append({
                    "name": cols[5].strip(),
                    "value": cols[6].strip(),
                    "domain": cols[0].strip() or ".avito.ru",
                    "path": cols[2].strip() or "/",
                })
        if out:
            return out

    if text.lower().startswith("cookie:"):
        text = text.split(":", 1)[1].strip()
    out = []
    for pair in text.split(";"):
        pair = pair.strip()
        if "=" not in pair:
            continue
        k, v = pair.split("=", 1)
        k, v = k.strip(), v.strip()
        if k:
            out.append({"name": k, "value": v, "domain": ".avito.ru", "path": "/"})
    return out


def deduplicate_cookies(cookies: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Убирает дубликаты cookies по (name, normalized_domain, path), оставляя самые свежие."""
    dedup: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for c in cookies:
        name = str(c.get("name") or "").strip()
        val = c.get("value")
        if not name or val is None:
            continue
        dom = str(c.get("domain") or ".avito.ru").strip().lower()
        if dom in ("avito.ru", "www.avito.ru", "m.avito.ru"):
            dom = ".avito.ru"
        path = str(c.get("path") or "/").strip() or "/"
        dedup[(name, dom, path)] = {
            "name": name,
            "value": str(val),
            "domain": dom,
            "path": path,
        }
    return list(dedup.values())


def save_cookies_file(path: str, cookies: List[Dict[str, Any]], meta: Optional[Dict[str, Any]] = None) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    payload = {
        "updated_at": int(time.time()),
        "meta": meta or {},
        "cookies": deduplicate_cookies(cookies),
    }
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, ensure_ascii=False)


def load_cookies_file(path: str, max_age_sec: int = 86400 * 7) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    if not path or not os.path.isfile(path):
        return [], {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("cookies"), list):
            updated_at = int(data.get("updated_at") or 0)
            if updated_at and max_age_sec > 0 and (time.time() - updated_at) > max_age_sec:
                return [], {}
            return deduplicate_cookies(data["cookies"]), data.get("meta") or {}
        if isinstance(data, list):
            return deduplicate_cookies(data), {}
    except Exception:
        pass
    return [], {}


def build_avito_mobile_api_url(url: str, limit: int = 10) -> Optional[str]:
    if not url or "avito.ru" not in url.lower():
        return None
    try:
        parsed = urllib.parse.urlparse(url)
        rel = parsed.path or "/"
        if parsed.query:
            rel += "?" + parsed.query
        encoded = urllib.parse.quote(rel, safe="")
        return (
            f"https://m.avito.ru/api/13/items?"
            f"key={AVITO_MOBILE_API_KEY}&limit={max(5, int(limit))}&display=list&url={encoded}"
        )
    except Exception:
        return None


def find_obscura_binary(custom_path: str = "") -> Optional[str]:
    candidates: List[str] = []
    if custom_path:
        candidates.append(custom_path)
    env_bin = os.getenv("OBSCURA_BIN")
    if env_bin:
        candidates.append(env_bin)

    exe_name = "obscura.exe" if IS_WINDOWS else "obscura"
    script_dir = os.path.dirname(os.path.abspath(__file__))
    cwd = os.getcwd()

    for base in (cwd, script_dir, os.path.dirname(script_dir)):
        candidates.append(os.path.join(base, "bin", "obscura", exe_name))
        candidates.append(os.path.join(base, "bin", exe_name))
        candidates.append(os.path.join(base, "obscura", exe_name))
        candidates.append(os.path.join(base, exe_name))

    if IS_WINDOWS:
        up = os.getenv("USERPROFILE", "")
        if up:
            candidates.append(os.path.join(up, "scoop", "shims", "obscura.exe"))
            candidates.append(os.path.join(up, "scoop", "apps", "obscura", "current", "obscura.exe"))
    else:
        candidates.append(os.path.expanduser("~/.local/bin/obscura"))
        candidates.append("/usr/local/bin/obscura")

    for path in candidates:
        if path and os.path.isfile(path):
            return os.path.abspath(path)
    return shutil.which("obscura")


def _safe_wipe_dir(path: str) -> None:
    if path and os.path.isdir(path):
        shutil.rmtree(path, ignore_errors=True)
    if path:
        os.makedirs(path, exist_ok=True)


# =====================================================================
# 2. AVITO FIREWALL CLASSIFIER (439/423/QRATOR/429) & ANTI-SPAM PARSER
# =====================================================================

EXCLUDED_JSON_KEYS = (
    "recommendation", "similar", "recentlyviewed", "vip", "sponsored",
    "context", "extra", "banner", "promo", "carousel", "advert", "nearest", "othercit",
)

# Границы выдачи: всё, что идёт ПОСЛЕ этих маркеров/фраз — не из запроса пользователя!
STOP_SECTION_MARKERS_RE = re.compile(
    r"items-extra|extra-items|items-nearest|nearest-items|other-cities|"
    r"recommendations|similar-items|more-items|geo-radius|empty-search",
    re.IGNORECASE,
)
SKIP_INLINE_MARKERS_RE = re.compile(
    r"carousel|banner|sponsored|advert|promo-widget|vip-items|recently-viewed",
    re.IGNORECASE,
)
STOP_SECTION_TEXT_PHRASES = (
    "в других городах",
    "из других городов",
    "похожие объявления",
    "возможно, вам подойдут",
    "другие предложения",
    "объявления рядом",
    "в соседних городах",
    "популярные объявления",
    "вы недавно смотрели",
    "ничего не найдено",
    "по вашему запросу ничего не найдено",
)
EMPTY_SEARCH_PHRASES = (
    "ничего не найдено",
    "по вашему запросу ничего не найдено",
    "объявлений не найдено",
    "попробуйте изменить запрос",
)


class _VisibleTextExtractor(HTMLParser):
    SKIP_TAGS = {"script", "style", "noscript", "template", "svg"}

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: List[str] = []
        self.text_parts: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS:
            self._skip_depth += 1
        elif t == "title":
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif t == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        s = data.strip()
        if not s:
            return
        if self._in_title:
            self.title_parts.append(s)
        else:
            self.text_parts.append(s)


def normalize_text(value: Optional[str]) -> str:
    if not value:
        return ""
    cleaned = str(value).replace("\xa0", " ").replace("\u202f", " ").replace("\u2009", " ")
    return " ".join(cleaned.split()).strip()


def clean_avito_url(href: str) -> str:
    """Канонизирует URL к https://www.avito.ru/... (одинаково для cURL, Mobile API и браузеров)."""
    if not href:
        return ""
    url = href.strip()
    if url.startswith("//"):
        url = "https:" + url
    elif not url.startswith("http"):
        if not url.startswith("/"):
            url = "/" + url
        url = "https://www.avito.ru" + url
    parsed = urllib.parse.urlsplit(url)
    netloc = parsed.netloc.lower()
    if netloc in ("m.avito.ru", "avito.ru"):
        netloc = "www.avito.ru"
    if re.search(r"_\d{7,12}/?$", parsed.path):
        return urllib.parse.urlunsplit((parsed.scheme or "https", netloc, parsed.path, "", ""))
    return urllib.parse.urlunsplit((parsed.scheme or "https", netloc, parsed.path, parsed.query, ""))


def extract_visible_text_and_title(html_content: str) -> Tuple[str, str]:
    if not html_content:
        return "", ""
    if BeautifulSoup is not None:
        soup = BeautifulSoup(html_content, "html.parser")
        title_tag = soup.find("title")
        title = normalize_text(title_tag.get_text()) if title_tag else ""
        for hidden in soup.find_all(["script", "style", "noscript", "template", "svg"]):
            hidden.decompose()
        body = soup.body if soup.body else soup
        return title, normalize_text(body.get_text(" "))
    ext = _VisibleTextExtractor()
    try:
        ext.feed(html_content)
    except Exception:
        pass
    return normalize_text(" ".join(ext.title_parts)), normalize_text(" ".join(ext.text_parts))


def extract_page_diagnostic(html_content: str) -> Tuple[str, str]:
    title, visible = extract_visible_text_and_title(html_content)
    return title or "Без заголовка", (visible[:220] if visible else "Пустая страница")


def has_rendered_ad_cards(html_content: str) -> bool:
    """Строгая проверка: реально ли отрендерились КАРТОЧКИ объявлений (а не пустой скелет catalog-serp)."""
    if not html_content:
        return False
    return (
        'data-marker="item"' in html_content
        or "data-marker='item'" in html_content
        or "data-item-id=" in html_content
        or "iva-item-root" in html_content
        or "ListingItem" in html_content
    )


def has_listing_markers(html_content: str) -> bool:
    if not html_content:
        return False
    return (
        has_rendered_ad_cards(html_content)
        or 'data-marker="catalog-serp"' in html_content
        or "data-marker='catalog-serp'" in html_content
    )


def is_explicit_empty_search(html_content: str) -> bool:
    """True, если Авито честно вернул страницу «По вашему запросу ничего не найдено»."""
    if not html_content:
        return False
    if 'data-marker="empty-search"' in html_content or "data-marker='empty-search'" in html_content:
        return True
    _, vis = extract_visible_text_and_title(html_content)
    low = vis.lower()
    return any(p in low for p in EMPTY_SEARCH_PHRASES)


def is_suspicious_redirect(requested_url: str, final_url: str) -> Tuple[bool, str]:
    """
    Защита от спама в чат: если браузер/cURL незаметно перекинуло с конкретного поиска
    на главную avito.ru или сбросило параметр ?q= — не шлём мусорные объявления в бота!
    """
    if not requested_url or not final_url:
        return False, ""
    req = urllib.parse.urlsplit(requested_url)
    fin = urllib.parse.urlsplit(final_url)

    fin_low = final_url.lower()
    if any(tok in fin_low for tok in ("/blocked", "/captcha", "showcaptcha", "firewall", "qrator")):
        return True, f"Редирект на страницу защиты ({final_url})"

    if "avito.ru" in req.netloc.lower():
        req_segs = [s for s in req.path.split("/") if s]
        fin_segs = [s for s in fin.path.split("/") if s]
        # Просили категорию/поиск (/moskva/telefony), а кинуло на главную (/)
        if len(req_segs) >= 2 and len(fin_segs) == 0:
            return True, f"Тихий редирект на главную страницу Авито ({final_url})"

        req_q = urllib.parse.parse_qs(req.query).get("q")
        fin_q = urllib.parse.parse_qs(fin.query).get("q")
        if req_q and not fin_q:
            return True, f"Сброшен поисковый запрос ?q= при редиректе ({final_url})"

    return False, ""


def is_avito_js_challenge(html_content: Optional[str], status_code: int) -> bool:
    """Распознаёт JS-челленджи Авито: HTTP 439 (/web/3/firewallPow/), HTTP 423 и Qrator JS."""
    if status_code in (439, 423):
        return True
    if not html_content:
        return False
    if has_rendered_ad_cards(html_content):
        return False
    low = html_content.lower()
    if (
        "firewallpow" in low
        or "/web/3/firewallpow" in low
        or "__qrator" in low
        or "qrator_jsid" in low
        or ("qrator" in low and len(html_content) < 60000)
    ):
        return True
    if len(html_content) < 45000 and (
        "подождите, идет загрузка" in low
        or "подождите, идёт загрузка" in low
        or "проверка браузера" in low
    ):
        return True
    return False


def classify_avito_response(
    html_content: Optional[str],
    status_code: int,
    final_url: str = "",
    requested_url: str = "",
) -> Tuple[str, bool, str]:
    """
    Классифицирует ответ на 5 состояний:
      - ("ok", False, "OK")
      - ("pow_439", True, "...")       — JS Proof-of-Work / Qrator / 423 (браузер решает сам!)
      - ("captcha_429", True, "...")   — Капча (GeeTest / кнопка 'Продолжить')
      - ("ip_block", True, "...")      — Жёсткий блок IP (429 без капчи / 403)
      - ("error", True, "...")         — Таймаут / пустой ответ / подозрительный редирект / 5xx
    """
    if status_code in (439, 423) or is_avito_js_challenge(html_content, status_code):
        return (
            "pow_439",
            True,
            f"HTTP {status_code} JS Challenge (PoW/Qrator) — решается браузером-донором или свежими cookies.",
        )

    if status_code == 403:
        return ("ip_block", True, "HTTP 403 Forbidden — доступ ограничен защитой Авито.")

    if status_code == 429:
        low = (html_content or "").lower()
        if any(k in low for k in ("geetest", "h-captcha", "form-input", "продолжить", "captcha")):
            return ("captcha_429", True, "HTTP 429 + Капча (GeeTest) — нужен чистый IP или прохождение капчи.")
        return ("ip_block", True, "HTTP 429 Too Many Requests — лимит запросов с текущего IP.")

    if status_code != 200:
        return ("error", True, f"Нестандартный HTTP статус ({status_code}).")

    if not html_content or len(html_content.strip()) < 200:
        return ("error", True, "Получен пустой или слишком короткий ответ.")

    # Чистый JSON от Mobile API v13
    stripped = html_content.lstrip()
    if stripped.startswith("{") and ('"items"' in html_content or '"result"' in html_content):
        return ("ok", False, "OK (JSON API)")

    if requested_url and final_url:
        bad_redir, redir_reason = is_suspicious_redirect(requested_url, final_url)
        if bad_redir:
            if any(k in final_url.lower() for k in ("/blocked", "/captcha", "showcaptcha")):
                return ("captcha_429", True, redir_reason)
            return ("error", True, redir_reason)

    url_lower = (final_url or "").lower()
    if any(tok in url_lower for tok in ("/blocked", "/captcha", "showcaptcha", "firewall")):
        return ("captcha_429", True, f"Редирект на страницу защиты ({final_url}).")

    if has_rendered_ad_cards(html_content):
        return ("ok", False, "OK")

    title, visible_text = extract_visible_text_and_title(html_content)
    title_low = title.lower()
    text_low = visible_text.lower()

    for sig in ("подтвердите, что вы не робот", "докажите, что вы человек", "выглядит подозрительно", "solve captcha", "введите символы"):
        if sig in text_low or sig in title_low:
            return ("captcha_429", True, f"Найдена КАПЧА защиты Авито ('{sig}').")

    for sig in ("доступ ограничен", "проблема с ip", "слишком много запросов", "ваш ip временно заблокирован", "access denied", "403 forbidden"):
        if sig in title_low or sig in text_low:
            return ("ip_block", True, f"Страница блокировки IP (Заголовок: '{title}').")

    if len(visible_text) < 40 and "__initialdata__" not in html_content.lower():
        return ("error", True, "Получена пустая JS-заглушка без контента.")

    return ("ok", False, "OK")


def _extract_best_image_from_json(item: Dict[str, Any]) -> Optional[str]:
    candidates: List[Any] = []
    for key in ("images", "imagesDetailed", "imageUrls", "gallery", "image"):
        val = item.get(key)
        if isinstance(val, list) and val:
            candidates.extend(val)
        elif isinstance(val, (dict, str)) and val:
            candidates.append(val)
    for entry in candidates:
        if isinstance(entry, str) and entry.startswith(("http", "//")):
            return ("https:" + entry) if entry.startswith("//") else entry
        if isinstance(entry, dict):
            for k in ("src", "url", "preview", "main", "636x476", "640x480", "432x324", "236x177"):
                v = entry.get(k)
                if isinstance(v, str) and v.startswith(("http", "//")):
                    return ("https:" + v) if v.startswith("//") else v
            best_url, best_area = None, -1
            for k, v in entry.items():
                if not isinstance(v, str) or not v.startswith(("http", "//")):
                    continue
                m = re.match(r"^(\d+)x(\d+)$", str(k))
                area = int(m.group(1)) * int(m.group(2)) if m else 0
                if area >= best_area:
                    best_area = area
                    best_url = ("https:" + v) if v.startswith("//") else v
            if best_url:
                return best_url
    return None


def parse_avito_mobile_api_json(raw_json: str, max_ads: int = 10) -> List[Dict[str, Any]]:
    """Парсер Mobile API v13: берёт СТРОГО органику (type='item'), останавливается на блоке других городов."""
    if not raw_json:
        return []
    try:
        data = json.loads(raw_json)
    except Exception:
        return []

    raw_items = None
    if isinstance(data, dict):
        if isinstance(data.get("items"), list):
            raw_items = data["items"]
        elif isinstance(data.get("result"), dict) and isinstance(data["result"].get("items"), list):
            raw_items = data["result"]["items"]
    if not raw_items:
        return []

    ads: List[Dict[str, Any]] = []
    seen = set()
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        etype = str(entry.get("type") or "").strip()
        val_obj = entry.get("value") if isinstance(entry.get("value"), dict) else entry

        # Если встретили разделитель «в других городах / похожие» — прекращаем парсинг!
        if etype and etype != "item":
            header_txt = normalize_text(
                str(val_obj.get("title") or val_obj.get("text") or val_obj.get("name") or "")
            ).lower()
            if header_txt and any(p in header_txt for p in STOP_SECTION_TEXT_PHRASES):
                break
            continue

        item = val_obj
        if item.get("isRecommendation") or item.get("isVip") or item.get("fromOtherCities"):
            continue

        item_id = item.get("id")
        if not item_id:
            continue
        sid = str(item_id).strip()
        if not sid.isdigit() or sid in seen:
            continue

        title = normalize_text(item.get("title") or item.get("name"))
        uri = item.get("urlPath") or item.get("uri") or item.get("uri_mweb") or item.get("url")
        if not title or not uri:
            continue

        price = "Не указана"
        if isinstance(item.get("price"), str) and item["price"].strip():
            price = normalize_text(item["price"])
        elif isinstance(item.get("priceDetailed"), dict):
            pd = item["priceDetailed"]
            price = normalize_text(pd.get("string") or f"{pd.get('value', '')} {pd.get('postfix', '₽')}")
        elif item.get("price") is not None:
            price = normalize_text(f"{item['price']} ₽")

        desc = item.get("description") or item.get("normalizedPrice") or item.get("location")
        desc_str = normalize_text(str(desc))[:150] if desc else None

        seen.add(sid)
        ads.append({
            "id": f"avito_{sid}",
            "title": title[:120],
            "price": price,
            "url": clean_avito_url(str(uri)),
            "image": _extract_best_image_from_json(item),
            "description": desc_str,
        })
        if len(ads) >= max_ads:
            break
    return ads


def _is_valid_avito_json_item(entry: Any) -> bool:
    if not isinstance(entry, dict) or "id" not in entry:
        return False
    if entry.get("isRecommendation") or entry.get("isVip"):
        return False
    return bool((entry.get("urlPath") or entry.get("url")) and (entry.get("title") or entry.get("name")))


def _collect_item_lists_in_json(obj: Any, parent_key: str = "", path: str = "", results: Optional[list] = None):
    if results is None:
        results = []
    if parent_key and any(t in parent_key.lower() for t in EXCLUDED_JSON_KEYS):
        return results
    if isinstance(obj, dict):
        if "items" in obj and isinstance(obj["items"], list) and obj["items"]:
            valid = [x for x in obj["items"] if _is_valid_avito_json_item(x)]
            if valid:
                pl = path.lower()
                if any(t in pl for t in EXCLUDED_JSON_KEYS):
                    return results
                score = len(valid)
                if "catalog" in pl or "serp" in pl or "data" in pl:
                    score += 100
                results.append((score, valid))
        for k, v in obj.items():
            _collect_item_lists_in_json(v, str(k), f"{path}.{k}", results)
    elif isinstance(obj, list):
        for i, it in enumerate(obj):
            _collect_item_lists_in_json(it, parent_key, f"{path}[{i}]", results)
    return results


def _decode_json_blob(raw_val: str) -> Optional[Any]:
    if not raw_val:
        return None
    s = raw_val.strip()
    try:
        if s.startswith("%"):
            return json.loads(urllib.parse.unquote(s))
        return json.loads(s)
    except Exception:
        try:
            return json.loads(html_lib.unescape(s))
        except Exception:
            return None


def parse_initial_data_ads(html_content: str, max_ads: int = 10) -> List[Dict[str, Any]]:
    if not html_content:
        return []
    blobs: List[Any] = []
    patterns = [
        r'(?:__initialData__|__initialState__|__INITIAL_STATE__)\s*=\s*"((?:[^"\\]|\\.)*)"\s*;?',
        r"(?:__initialData__|__initialState__|__INITIAL_STATE__)\s*=\s*'((?:[^'\\]|\\.)*)'\s*;?",
        r'(?:__initialData__|__initialState__|__INITIAL_STATE__)\s*=\s*(\{.*?\})\s*;?\s*</script>',
    ]
    for pat in patterns:
        for m in re.finditer(pat, html_content, re.DOTALL):
            raw = m.group(1)
            if not raw.startswith("{") and not raw.startswith("%") and '\\"' in raw:
                try:
                    raw = json.loads(f'"{raw}"')
                except Exception:
                    pass
            parsed = _decode_json_blob(raw)
            if parsed is not None:
                blobs.append(parsed)

    for m in re.finditer(r'<script[^>]+type=["\']application/json["\'][^>]*>(.*?)</script>', html_content, re.I | re.S):
        parsed = _decode_json_blob(m.group(1))
        if parsed is not None:
            blobs.append(parsed)

    candidates: List[Tuple[int, List[Dict[str, Any]]]] = []
    for b in blobs:
        _collect_item_lists_in_json(b, results=candidates)
    if not candidates:
        return []
    candidates.sort(key=lambda x: x[0], reverse=True)

    ads: List[Dict[str, Any]] = []
    seen = set()
    for item in candidates[0][1]:
        sid = str(item.get("id", "")).strip()
        if not sid or not sid.isdigit() or sid in seen:
            continue
        title = normalize_text(item.get("title") or item.get("name"))
        url_path = item.get("urlPath") or item.get("url")
        if not title or not url_path:
            continue
        price = "Не указана"
        pd = item.get("priceDetailed")
        if isinstance(pd, dict):
            price = normalize_text(pd.get("string") or (f"{pd['value']} {pd.get('postfix', '₽')}" if pd.get("value") is not None else "Не указана"))
        elif item.get("price") is not None:
            price = normalize_text(str(item["price"]))
        desc = item.get("description") or item.get("snippet") or item.get("body")
        seen.add(sid)
        ads.append({
            "id": f"avito_{sid}",
            "title": title[:120],
            "price": price,
            "url": clean_avito_url(str(url_path)),
            "image": _extract_best_image_from_json(item),
            "description": normalize_text(str(desc))[:150] if desc else None,
        })
        if len(ads) >= max_ads:
            break
    return ads


def _extract_img_url_from_tag(img_node: Any) -> Optional[str]:
    if not img_node:
        return None
    for attr in ("data-src", "src", "data-original"):
        val = img_node.get(attr)
        if val and not str(val).startswith("data:image"):
            u = str(val).strip()
            return ("https:" + u) if u.startswith("//") else u
    srcset = img_node.get("srcset") or img_node.get("data-srcset")
    if srcset:
        parts = [p.strip().split(" ")[0] for p in str(srcset).split(",") if p.strip()]
        if parts:
            u = parts[-1]
            return ("https:" + u) if u.startswith("//") else u
    return None


def _parse_avito_dom_regex(html_content: str, max_ads: int = 10) -> List[Dict[str, Any]]:
    ads, seen = [], set()
    idx = html_content.find('data-marker="catalog-serp"')
    chunk = html_content[idx:] if idx != -1 else html_content
    for cut in (
        'data-marker="items-extra"',
        'data-marker="extra-items"',
        'data-marker="items-nearest"',
        'data-marker="nearest-items"',
        'data-marker="recommendations"',
        "в других городах",
        "Похожие объявления",
        "Возможно, вам подойдут",
    ):
        pos = chunk.lower().find(cut.lower())
        if pos != -1:
            chunk = chunk[:pos]

    for card_html in re.split(r'(?=<div[^>]+data-marker=["\']item["\'])', chunk):
        if 'data-marker="item"' not in card_html and "data-marker='item'" not in card_html:
            continue
        id_m = re.search(r'data-item-id=["\'](\d+)["\']', card_html)
        href_m = re.search(r'<a[^>]+data-marker=["\']item-title["\'][^>]+href=["\']([^"\']+)["\']', card_html) or re.search(
            r'<a[^>]+href=["\']([^"\']*_\d{7,12}[^"\']*)["\']', card_html
        )
        if not href_m:
            continue
        ad_url = clean_avito_url(href_m.group(1))
        ad_id = id_m.group(1) if id_m else None
        if not ad_id:
            m2 = re.search(r"_(\d{7,12})(?:[/?#]|$)", ad_url)
            ad_id = m2.group(1) if m2 else None
        if not ad_id or ad_id in seen:
            continue
        title_m = re.search(r'data-marker=["\']item-title["\'][^>]*>(.*?)</a>', card_html, re.S) or re.search(r'<h3[^>]*>(.*?)</h3>', card_html, re.S)
        title = normalize_text(re.sub(r"<[^>]+>", " ", title_m.group(1))) if title_m else ""
        if not title:
            continue
        price_m = re.search(r'data-marker=["\']item-price["\'][^>]*>(.*?)</(?:span|p|div)>', card_html, re.S)
        price = normalize_text(re.sub(r"<[^>]+>", " ", price_m.group(1))) if price_m else "Не указана"
        img_m = re.search(r'<img[^>]+(?:data-src|src)=["\'](https?:[^"\']+|//[^"\']+)["\']', card_html)
        image = (("https:" + img_m.group(1)) if img_m.group(1).startswith("//") else img_m.group(1)) if img_m else None
        seen.add(ad_id)
        ads.append({
            "id": f"avito_{ad_id}",
            "title": html_lib.unescape(title)[:120],
            "price": html_lib.unescape(price) or "Не указана",
            "url": ad_url,
            "image": image,
            "description": None,
        })
        if len(ads) >= max_ads:
            break
    return ads


def _parse_single_dom_card(card: Any, seen: Set[str]) -> Optional[Dict[str, Any]]:
    try:
        ad_id = card.get("data-item-id") or card.get("data-id")
        url_node = (
            card.find("a", {"data-marker": "item-title"})
            or card.find("a", {"itemprop": "url"})
            or card.find("a", href=re.compile(r"_\d{7,12}"))
            or card.find("a", href=True)
        )
        href = url_node.get("href", "") if url_node else ""
        if not href:
            return None
        ad_url = clean_avito_url(href)
        if not ad_id:
            m = re.search(r"_(\d{7,12})(?:[/?#]|$)", ad_url)
            ad_id = m.group(1) if m else None
        if not ad_id:
            return None
        ad_id = str(ad_id).strip()
        if not ad_id.isdigit() or ad_id in seen:
            return None

        title_node = (
            card.find(attrs={"data-marker": "item-title"})
            or card.find("h3", {"itemprop": "name"})
            or card.find("h3")
        )
        title = normalize_text(title_node.get_text(" ")) if title_node else ""
        if not title and url_node and url_node.get("title"):
            title = normalize_text(url_node.get("title"))
        if not title:
            return None

        price = "Не указана"
        price_node = card.find(attrs={"data-marker": "item-price"}) or card.find("meta", {"itemprop": "price"})
        if price_node:
            if price_node.name == "meta":
                price = normalize_text(f"{price_node.get('content', '')} ₽")
            else:
                tp = normalize_text(price_node.get_text(" "))
                if tp:
                    price = tp
                else:
                    mp = price_node.find("meta", {"itemprop": "price"})
                    if mp and mp.get("content"):
                        price = normalize_text(f"{mp.get('content')} ₽")

        desc_node = (
            card.find(attrs={"data-marker": "item-specific-params"})
            or card.find(attrs={"data-marker": "item-description"})
        )
        desc = normalize_text(desc_node.get_text(" "))[:150] if desc_node else None

        seen.add(ad_id)
        return {
            "id": f"avito_{ad_id}",
            "title": title[:120],
            "price": price,
            "url": ad_url,
            "image": _extract_img_url_from_tag(card.find("img")),
            "description": desc,
        }
    except Exception:
        return None


def parse_avito_dom(html_content: str, max_ads: int = 10) -> List[Dict[str, Any]]:
    """
    Анти-спам DOM-парсер Авито: обходит `catalog-serp` строго в порядке документа
    и МГНОВЕННО останавливается на границе «Объявления в других городах» / «Похожие» / «Ничего не найдено»,
    чтобы браузерные движки не тащили чужую выдачу в чат!
    """
    if not html_content:
        return []
    if BeautifulSoup is None:
        return _parse_avito_dom_regex(html_content, max_ads=max_ads)

    soup = BeautifulSoup(html_content, "html.parser")
    root = soup.find(attrs={"data-marker": "catalog-serp"}) or soup

    ads: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    stopped = False

    def _is_item_card(node: Any) -> bool:
        marker = str(node.get("data-marker") or "")
        if marker == "item":
            return True
        cls_val = node.get("class")
        cls_str = " ".join(cls_val) if isinstance(cls_val, list) else str(cls_val or "")
        if "iva-item-root" in cls_str:
            return True
        if node.name == "div" and node.get("itemprop") == "offers":
            return True
        return False

    def _walk(node: Any) -> None:
        nonlocal stopped
        if stopped or len(ads) >= max_ads:
            return
        for child in node.children:
            if stopped or len(ads) >= max_ads:
                return
            if not isinstance(child, Tag):
                continue

            marker = str(child.get("data-marker") or "")
            cls_val = child.get("class")
            cls_str = " ".join(cls_val).lower() if isinstance(cls_val, list) else str(cls_val or "").lower()

            # 1. Явная граница секции «другие города / похожие / рекомендации» -> СТОП!
            if marker and STOP_SECTION_MARKERS_RE.search(marker):
                stopped = True
                return
            if any(t in cls_str for t in ("items-extra", "items-nearest", "recommendation", "other-cities")):
                stopped = True
                return

            # 2. Встроенный баннер / карусель / реклама -> пропускаем поддерево, идём дальше
            if (marker and SKIP_INLINE_MARKERS_RE.search(marker)) or any(
                t in cls_str for t in ("carousel", "banner", "sponsored", "advert")
            ):
                continue

            # 3. Карточка объявления -> парсим и не лезем внутрь
            if _is_item_card(child):
                parsed = _parse_single_dom_card(child, seen)
                if parsed:
                    ads.append(parsed)
                continue

            # 4. Проверяем текстовый заголовок-разделитель («Объявления в других городах» и т.п.)
            if child.name in ("h1", "h2", "h3", "h4", "p", "span", "div"):
                # Берём только собственный короткий текст узла, если внутри нет карточек item
                if not child.find(attrs={"data-marker": "item"}):
                    txt = normalize_text(child.get_text(" ")).lower()
                    if 5 <= len(txt) <= 130 and any(p in txt for p in STOP_SECTION_TEXT_PHRASES):
                        stopped = True
                        return

            _walk(child)

    _walk(root)
    return ads


def parse_autoru(html_content: str, max_ads: int = 10) -> List[Dict[str, Any]]:
    if not html_content or BeautifulSoup is None:
        return []
    soup = BeautifulSoup(html_content, "html.parser")
    ads, seen = [], set()
    for card in soup.find_all("div", class_=lambda x: x and "ListingItem" in str(x)):
        try:
            url_node = card.find("a", class_=lambda x: x and "link" in str(x).lower(), href=True)
            title_node = card.find("h3") or card.find("a", class_=lambda x: x and "title" in str(x).lower())
            price_node = card.find("div", class_=lambda x: x and "price" in str(x).lower())
            if not (url_node and title_node):
                continue
            href = url_node.get("href", "")
            ad_url = href if href.startswith("http") else "https://auto.ru" + href
            parts = [p for p in urllib.parse.urlsplit(ad_url).path.split("/") if p]
            ad_id = parts[-1] if parts else None
            if not ad_id or ad_id in seen:
                continue
            seen.add(ad_id)
            ads.append({
                "id": f"autoru_{ad_id}",
                "title": normalize_text(title_node.get_text(" "))[:120],
                "price": normalize_text(price_node.get_text(" ")) if price_node else "Не указана",
                "url": ad_url,
                "image": _extract_img_url_from_tag(card.find("img")),
                "description": None,
            })
            if len(ads) >= max_ads:
                break
        except Exception:
            continue
    return ads


def parse_listings(content: str, url: str, max_ads: int = 10) -> Tuple[List[Dict[str, Any]], str]:
    if not content:
        return [], "none"
    stripped = content.lstrip()
    if stripped.startswith("{"):
        api_ads = parse_avito_mobile_api_json(content, max_ads=max_ads)
        if api_ads:
            return api_ads, "avito_mobile_api"
    if "auto.ru" in (url or "").lower():
        return parse_autoru(content, max_ads=max_ads), "autoru_dom"
    if 'data-marker="catalog-serp"' in content or "data-marker='catalog-serp'" in content:
        dom_ads = parse_avito_dom(content, max_ads=max_ads)
        if dom_ads:
            return dom_ads, "avito_dom"
        # Если на странице честно написано «Ничего не найдено», не лезем в JSON за похожими!
        if is_explicit_empty_search(content):
            return [], "avito_empty"
    json_ads = parse_initial_data_ads(content, max_ads=max_ads)
    if json_ads:
        return json_ads, "avito_initial_data"
    dom_ads = parse_avito_dom(content, max_ads=max_ads)
    if dom_ads:
        return dom_ads, "avito_dom"
    return [], "none"


def _extract_react_redirect(html_content: str) -> Optional[str]:
    if not html_content:
        return None
    m = re.search(r'"redirect"\s*:\s*"(/[^"]+)"', html_content)
    if not m:
        return None
    path = m.group(1)
    try:
        path = json.loads(f'"{path}"')
    except Exception:
        pass
    return ("https://www.avito.ru" + path) if path.startswith("/") else None


# =====================================================================
# 3. NETWORK ROTATOR (PROXY API + NON-BLOCKING WINDOWS VPN)
# =====================================================================

class NetworkRotator:
    def __init__(self, config: NodeConfig, min_rotation_interval: float = 20.0) -> None:
        self.config = config
        self.min_rotation_interval = min_rotation_interval
        self._lock = asyncio.Lock()
        self._last_rotation_ts = 0.0
        self._tunnels: List[str] = []
        self._tunnel_idx = 0
        self._active_tunnel: Optional[str] = None
        self.refresh_tunnels()

    def refresh_tunnels(self) -> None:
        found: List[str] = []
        vdir = self.config.vpn_config_dir
        if vdir and os.path.isdir(vdir):
            for fname in sorted(os.listdir(vdir)):
                if fname.lower().endswith((".conf", ".awg")):
                    found.append(os.path.join(vdir, fname))
        if not found:
            found = [t.strip() for t in self.config.vpn_tunnels if t.strip()]
        self._tunnels = found

    def _find_wg_exe(self) -> Optional[str]:
        if not IS_WINDOWS:
            return shutil.which("awg-quick") or shutil.which("wg-quick")
        for path in (
            r"C:\Program Files\AmneziaWG\amneziawg.exe",
            r"C:\Program Files\WireGuard\wireguard.exe",
        ):
            if os.path.isfile(path):
                return path
        return shutil.which("amneziawg") or shutil.which("wireguard")

    async def _rotate_proxy_api(self) -> bool:
        url = (self.config.proxy_rotation_url or "").strip()
        if not url or httpx is None:
            return False
        try:
            logger.info(f"🔄 [Proxy API] Запрос смены IP: {url[:60]}...")
            async with httpx.AsyncClient(timeout=15, follow_redirects=True) as cl:
                r = await cl.get(url)
                logger.info(f"✅ [Proxy API] Ответ HTTP {r.status_code}")
                await asyncio.sleep(3.0)
                return r.status_code < 400
        except Exception as exc:
            logger.warning(f"⚠️ [Proxy API] Ошибка смены IP: {exc}")
            return False

    async def _rotate_vpn_windows(self) -> bool:
        if not self._tunnels:
            logger.warning("⚠️ [VPN] Нет доступных туннелей / .conf файлов для ротации.")
            return False
        exe = self._find_wg_exe()
        if not exe:
            logger.warning("⚠️ [VPN] Не найден amneziawg.exe / wireguard.exe.")
            return False

        target = self._tunnels[self._tunnel_idx % len(self._tunnels)]
        self._tunnel_idx += 1
        target_name = os.path.splitext(os.path.basename(target))[0]

        def _run_cmd_sync(cmd: List[str]) -> subprocess.CompletedProcess:
            return subprocess.run(cmd, capture_output=True, text=True, creationflags=CREATE_NO_WINDOW)

        try:
            if self._active_tunnel:
                old_name = os.path.splitext(os.path.basename(self._active_tunnel))[0]
                await asyncio.to_thread(_run_cmd_sync, [exe, "/uninstalltunnelservice", old_name])
                await asyncio.sleep(1.5)

            if os.path.isfile(target):
                res = await asyncio.to_thread(_run_cmd_sync, [exe, "/installtunnelservice", target])
                if res.returncode == 0:
                    self._active_tunnel = target
                    logger.info(f"🛡️ [VPN] Переключено на туннель: {target_name}")
                    await asyncio.sleep(4.0)
                    return True
                logger.warning(f"⚠️ [VPN] Ошибка активации {target_name}: {res.stderr.strip()}")
            else:
                svc_prefix = "AmneziaWGTunnel$" if "amnezia" in exe.lower() else "WireGuardTunnel$"
                await asyncio.to_thread(_run_cmd_sync, ["sc", "start", f"{svc_prefix}{target_name}"])
                self._active_tunnel = target
                logger.info(f"🛡️ [VPN] Запущена служба туннеля: {target_name}")
                await asyncio.sleep(4.0)
                return True
        except Exception as exc:
            logger.error(f"❌ [VPN] Исключение при переключении: {exc}")
        return False

    async def rotate_if_enabled(self) -> bool:
        if not self.config.proxy_rotation_url and not self.config.use_vpn_rotation:
            return False
        async with self._lock:
            now = time.monotonic()
            if (now - self._last_rotation_ts) < self.min_rotation_interval:
                return False
            rotated = False
            if self.config.proxy_rotation_url:
                rotated = await self._rotate_proxy_api()
            if not rotated and self.config.use_vpn_rotation:
                rotated = await self._rotate_vpn_windows()
            if rotated:
                self._last_rotation_ts = time.monotonic()
            return rotated


# =====================================================================
# 4. ALL FETCH ENGINES (CURL_CFFI, PATCHRIGHT, CAMOUFOX, OBSCURA, HYBRID, AUTO)
# =====================================================================

@dataclass
class FetchResult:
    html: str
    status_code: int
    final_url: str
    engine: str
    elapsed_ms: int
    error: Optional[str] = None
    cookies: Optional[List[Dict[str, Any]]] = None
    user_agent: Optional[str] = None
    browser_family: Optional[str] = None  # "chrome" | "firefox"


def _parse_http_status_from_stderr(stderr_text: str) -> int:
    if not stderr_text:
        return 500
    m = re.search(r"\b(403|423|429|439|404|500|502|503|504)\b", stderr_text)
    if m:
        return int(m.group(1))
    low = stderr_text.lower()
    if "too many requests" in low or "rate limit" in low:
        return 429
    if "forbidden" in low or "access denied" in low:
        return 403
    if "timeout" in low or "timed out" in low:
        return 504
    return 500


async def _subtle_human_nudge(page: Any) -> None:
    """Мягкая имитация живого пользователя (микро-движение мыши + лёгкий скролл) для телеметрии Авито."""
    try:
        x = random.randint(180, 720)
        y = random.randint(160, 480)
        await page.mouse.move(x, y, steps=random.randint(4, 9))
        await asyncio.sleep(random.uniform(0.15, 0.35))
        await page.mouse.wheel(0, random.randint(120, 320))
    except Exception:
        pass


async def _wait_out_avito_challenges(
    page: Any,
    initial_status: int,
    max_wait_sec: int,
    worker_id: int,
    label: str,
) -> Tuple[str, int, str]:
    """
    Обрабатывает каскад JS-защит Авито 2026 (HTTP 439 PoW, HTTP 423, Qrator JS):
    ждёт авто-вычисления JS и перезагрузки страницы на реальную выдачу с карточками.
    """
    html_content = ""
    status_code = initial_status
    final_url = ""

    for _ in range(3):
        try:
            html_content = await page.content()
            final_url = page.url or ""
            break
        except Exception:
            await asyncio.sleep(0.7)

    if not is_avito_js_challenge(html_content, status_code):
        return html_content, status_code, final_url

    logger.info(
        f"⏳ [Поток #{worker_id}][{label}] Обнаружен JS-челлендж (HTTP {status_code}). "
        f"Ждём до {max_wait_sec} сек авто-решения..."
    )
    deadline = time.monotonic() + max(6, int(max_wait_sec))
    nudged = False

    while time.monotonic() < deadline:
        await asyncio.sleep(1.3)
        if not nudged:
            nudged = True
            await _subtle_human_nudge(page)
        try:
            cur_html = await page.content()
            cur_url = page.url or final_url
        except Exception:
            # Страница прямо сейчас перезагружается после решения PoW/Qrator
            continue

        if has_rendered_ad_cards(cur_html):
            logger.info(f"🎉 [Поток #{worker_id}][{label}] JS-челлендж ПРОЙДЕН! Карточки загружены.")
            return cur_html, 200, cur_url

        if not is_avito_js_challenge(cur_html, 200) and len(cur_html) > 5000:
            state, _, _ = classify_avito_response(cur_html, 200, cur_url)
            if state == "ok":
                # Если появился скелет catalog-serp, даём ещё чуть времени на рендер карточек
                if not has_rendered_ad_cards(cur_html) and not is_explicit_empty_search(cur_html):
                    try:
                        await page.wait_for_selector('[data-marker="item"], [data-marker="empty-search"]', timeout=4000)
                        cur_html = await page.content()
                        cur_url = page.url or cur_url
                    except Exception:
                        pass
                logger.info(f"🎉 [Поток #{worker_id}][{label}] JS-челлендж ПРОЙДЕН!")
                return cur_html, 200, cur_url
            if state in ("captcha_429", "ip_block"):
                return cur_html, 429, cur_url

        html_content = cur_html
        final_url = cur_url

    logger.warning(f"⚠️ [Поток #{worker_id}][{label}] JS-челлендж не завершился за {max_wait_sec} сек.")
    return html_content, (status_code if status_code in (423, 439) else 439), final_url


async def _wait_manual_captcha_if_visible(
    page: Any,
    html_content: str,
    status_code: int,
    final_url: str,
    window_mode: str,
    worker_id: int,
    label: str,
    wait_sec: int = 25,
) -> Tuple[str, int, str]:
    """Ждёт ручного клика капчи ТОЛЬКО если включён видимый режим (`visible`)."""
    if window_mode != "visible":
        return html_content, status_code, final_url
    state, _, _ = classify_avito_response(html_content, status_code, final_url)
    if state != "captcha_429":
        return html_content, status_code, final_url

    logger.warning(
        f"🧩 [Поток #{worker_id}][{label}] Капча в видимом окне! "
        f"Если пройдёте за {wait_sec} сек — cookies сохранятся автоматически."
    )
    deadline = time.monotonic() + wait_sec
    while time.monotonic() < deadline:
        await asyncio.sleep(1.5)
        try:
            cur_html = await page.content()
            cur_url = page.url or final_url
        except Exception:
            continue
        if has_rendered_ad_cards(cur_html):
            logger.info(f"🎉 [Поток #{worker_id}][{label}] Капча пройдена! Cookies сохранены.")
            return cur_html, 200, cur_url
    return html_content, status_code, final_url


async def _wait_for_cards_in_browser(page: Any, html_content: str, status_code: int) -> Tuple[str, str]:
    """Ждёт реальные карточки объявлений (не пустой catalog-serp), чтобы браузер не слал пустышки."""
    final_url = ""
    try:
        final_url = page.url or ""
    except Exception:
        pass
    if status_code != 200 or has_rendered_ad_cards(html_content) or is_explicit_empty_search(html_content):
        return html_content, final_url

    await _subtle_human_nudge(page)
    try:
        await page.wait_for_selector(
            '[data-marker="item"], [data-marker="empty-search"], .ListingItem',
            timeout=8000,
        )
        html_content = await page.content()
        final_url = page.url or final_url
    except Exception:
        try:
            html_content = await page.content()
            final_url = page.url or final_url
        except Exception:
            pass
    return html_content, final_url


class BaseFetcher:
    engine_name: str = "base"
    browser_family: Optional[str] = None

    async def fetch(self, url: str, is_fast: bool = False, api_url: Optional[str] = None) -> FetchResult:
        raise NotImplementedError

    async def export_session_cookies(self) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        return [], None

    async def reset_session(self, hard: bool = False) -> None:
        pass

    async def close(self) -> None:
        pass


# ---------------------------------------------------------------------
# ENGINE 1: MODERN CURL_CFFI (Family-Lockable TLS + Clean Cookie Jar + Mobile API)
# ---------------------------------------------------------------------

class ModernCurlCffiFetcher(BaseFetcher):
    engine_name = "curl_cffi"

    CHROME_CANDIDATES = (
        "chrome152", "chrome151", "chrome150", "chrome146", "chrome145",
        "chrome142", "chrome136", "chrome133a", "chrome131", "chrome124", "chrome",
    )
    FIREFOX_CANDIDATES = (
        "firefox155", "firefox154", "firefox153", "firefox147", "firefox144", "firefox135", "firefox133",
    )
    SAFARI_CANDIDATES = (
        "safari270", "safari2601", "safari260", "safari184", "safari180",
    )
    MOBILE_CANDIDATES = (
        "chrome131_android", "safari270_ios", "safari260_ios", "safari184_ios", "safari180_ios", "chrome",
    )

    def __init__(
        self,
        config: NodeConfig,
        worker_id: int,
        proxy: Optional[str] = None,
        preferred_family: Optional[str] = None,
    ) -> None:
        self.config = config
        self.worker_id = worker_id
        self.proxy_url, _ = normalize_proxy(proxy)
        self._session = None
        self._preferred_family = preferred_family  # "chrome" | "firefox" | None
        self._profiles = self._discover_profiles(preferred_family)
        self._profile_idx = worker_id % len(self._profiles)
        self._profile = self._profiles[self._profile_idx]
        self._mobile_profile = self._pick_first_supported(self.MOBILE_CANDIDATES)
        self._warmed_up = False
        self.cookies_path = os.path.abspath(os.path.join(".sessions", f"curl_w{worker_id}.json"))

    def _get_available_browser_types(self) -> set:
        if CurlAsyncSession is None:
            return set()
        try:
            from curl_cffi.requests import BrowserType
            return {m.value for m in BrowserType}
        except Exception:
            return set()

    def _pick_first_supported(self, candidates: Tuple[str, ...]) -> str:
        avail = self._get_available_browser_types()
        for c in candidates:
            if not avail or c in avail:
                return c
        return "chrome"

    def _discover_profiles(self, family: Optional[str] = None) -> List[str]:
        avail = self._get_available_browser_types()
        chromes = [c for c in self.CHROME_CANDIDATES if (not avail or c in avail)]
        firefoxes = [c for c in self.FIREFOX_CANDIDATES if (avail and c in avail)]
        safaris = [c for c in self.SAFARI_CANDIDATES if (avail and c in avail)]

        if family == "firefox" and firefoxes:
            return firefoxes[:2]
        if family == "chrome" and chromes:
            return chromes[:2]

        found: List[str] = []
        if chromes:
            found.extend(chromes[:2])
        if firefoxes:
            found.append(firefoxes[0])
        if safaris:
            found.append(safaris[0])
        return found or ["chrome"]

    async def lock_family(self, family: Optional[str]) -> None:
        """Синхронизирует TLS-семейство curl_cffi (chrome/firefox) с браузером-донором!"""
        if not family or family == self._preferred_family:
            return
        new_profiles = self._discover_profiles(family)
        if not new_profiles:
            return
        self._preferred_family = family
        self._profiles = new_profiles
        self._profile_idx = 0
        if self._profile != new_profiles[0]:
            self._profile = new_profiles[0]
            logger.info(f"🧬 [Поток #{self.worker_id}][curl_cffi] TLS-профиль синхронизирован с донором ({family}): {self._profile}")
            await self.close()

    def rotate_profile(self) -> str:
        self._profile_idx = (self._profile_idx + 1) % len(self._profiles)
        self._profile = self._profiles[self._profile_idx]
        return self._profile

    def inject_cookies_list(
        self,
        cookies: List[Dict[str, Any]],
        save_to_disk: bool = True,
        clear_existing: bool = True,
        family: Optional[str] = None,
    ) -> int:
        clean = deduplicate_cookies(cookies)
        if not clean:
            return 0
        count = 0
        if self._session is not None:
            if clear_existing:
                try:
                    self._session.cookies.clear()
                except Exception:
                    pass
            for c in clean:
                try:
                    self._session.cookies.set(
                        c["name"], c["value"], domain=c["domain"], path=c["path"]
                    )
                    count += 1
                except Exception:
                    pass
        else:
            count = len(clean)

        if save_to_disk:
            save_cookies_file(
                self.cookies_path,
                clean,
                meta={"profile": self._profile, "family": family or self._preferred_family or ""},
            )
        self._warmed_up = True
        return count

    def _load_saved_cookies_into_session(self) -> int:
        merged: List[Dict[str, Any]] = []
        for p in (MANUAL_COOKIES_FILE, self.cookies_path):
            cookies, _ = load_cookies_file(p)
            if cookies:
                merged.extend(cookies)
        clean = deduplicate_cookies(merged)
        loaded_total = 0
        if clean and self._session is not None:
            for c in clean:
                try:
                    self._session.cookies.set(
                        c["name"], c["value"], domain=c["domain"], path=c["path"]
                    )
                    loaded_total += 1
                except Exception:
                    pass
        return loaded_total

    def _save_session_cookies(self) -> None:
        if self._session is None:
            return
        try:
            jar = self._session.cookies
            items: List[Dict[str, Any]] = []
            if hasattr(jar, "jar"):
                for c in jar.jar:
                    items.append({
                        "name": c.name,
                        "value": c.value,
                        "domain": getattr(c, "domain", ".avito.ru") or ".avito.ru",
                        "path": getattr(c, "path", "/") or "/",
                    })
            else:
                for k, v in dict(jar).items():
                    items.append({"name": str(k), "value": str(v), "domain": ".avito.ru", "path": "/"})
            if items:
                save_cookies_file(
                    self.cookies_path,
                    items,
                    meta={"profile": self._profile, "family": self._preferred_family or ""},
                )
        except Exception:
            pass

    async def _get_session(self):
        if CurlAsyncSession is None:
            raise RuntimeError("curl_cffi не установлен! Выполните: pip install curl_cffi")
        if self._session is None:
            kwargs: Dict[str, Any] = {
                "impersonate": self._profile,
                "default_headers": True,
                "allow_redirects": True,
            }
            if self.proxy_url:
                kwargs["proxies"] = {"http": self.proxy_url, "https": self.proxy_url}
            logger.info(f"🌐 [Поток #{self.worker_id}][curl_cffi] Новая сессия (профиль: {self._profile})...")
            self._session = CurlAsyncSession(**kwargs)
            cnt = self._load_saved_cookies_into_session()
            if cnt > 0:
                logger.info(f"🍪 [Поток #{self.worker_id}][curl_cffi] Загружено {cnt} уникальных cookies.")
                self._warmed_up = True

            if self.config.enable_warmup and not self._warmed_up:
                self._warmed_up = True
                try:
                    headers = {
                        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
                        "Referer": "https://www.google.com/",
                        "Sec-Fetch-Site": "cross-site",
                        "Sec-Fetch-Mode": "navigate",
                        "Sec-Fetch-Dest": "document",
                        "Sec-Fetch-User": "?1",
                    }
                    await self._session.get("https://www.avito.ru/", headers=headers, timeout=15)
                    self._save_session_cookies()
                    await asyncio.sleep(random.uniform(1.5, 2.8))
                except Exception as exc:
                    logger.warning(f"⚠️ [Поток #{self.worker_id}][curl_cffi] Прогрев: {exc}")
        return self._session

    async def fetch_mobile_api(self, target_url: str, api_url: Optional[str] = None) -> Optional[FetchResult]:
        if CurlAsyncSession is None:
            return None
        endpoint = api_url or build_avito_mobile_api_url(target_url, limit=self.config.max_ads_limit)
        if not endpoint:
            return None
        started = time.perf_counter()
        kwargs: Dict[str, Any] = {
            "impersonate": self._mobile_profile,
            "default_headers": True,
            "allow_redirects": True,
        }
        if self.proxy_url:
            kwargs["proxies"] = {"http": self.proxy_url, "https": self.proxy_url}

        try:
            async with CurlAsyncSession(**kwargs) as msess:
                merged: List[Dict[str, Any]] = []
                for p in (MANUAL_COOKIES_FILE, self.cookies_path):
                    cookies, _ = load_cookies_file(p)
                    merged.extend(cookies)
                for c in deduplicate_cookies(merged):
                    try:
                        msess.cookies.set(c["name"], c["value"], domain=".avito.ru", path="/")
                    except Exception:
                        pass
                headers = {
                    "Accept": "application/json, text/plain, */*",
                    "Accept-Language": "ru-RU,ru;q=0.9",
                    "Origin": "https://m.avito.ru",
                    "Referer": "https://m.avito.ru/",
                    "X-Requested-With": "XMLHttpRequest",
                }
                resp = await msess.get(endpoint, headers=headers, timeout=self.config.request_timeout)
                elapsed_ms = int((time.perf_counter() - started) * 1000)
                if resp.status_code == 200 and resp.text and resp.text.lstrip().startswith("{"):
                    ads = parse_avito_mobile_api_json(resp.text, max_ads=self.config.max_ads_limit)
                    if ads:
                        logger.info(
                            f"📱 [Поток #{self.worker_id}][curl_cffi:mobile_api] Успех! "
                            f"Получено {len(ads)} объявлений через Mobile API ({elapsed_ms}ms)."
                        )
                        return FetchResult(
                            html=resp.text,
                            status_code=200,
                            final_url=target_url,
                            engine=f"curl_cffi:mobile_api:{self._mobile_profile}",
                            elapsed_ms=elapsed_ms,
                        )
                logger.info(f"📱 [Поток #{self.worker_id}][curl_cffi:mobile_api] Резерв ответил HTTP {resp.status_code}.")
        except Exception as exc:
            logger.debug(f"Mobile API fallback error: {exc}")
        return None

    async def fetch(self, url: str, is_fast: bool = False, api_url: Optional[str] = None) -> FetchResult:
        started = time.perf_counter()
        try:
            session = await self._get_session()
            headers = {
                "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
                "Referer": "https://www.avito.ru/" if (self._warmed_up and "avito.ru" in url.lower()) else "https://www.google.com/",
                "Sec-Fetch-Site": "same-origin" if (self._warmed_up and "avito.ru" in url.lower()) else "cross-site",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "document",
                "Sec-Fetch-User": "?1",
            }
            resp = await session.get(url, headers=headers, timeout=self.config.request_timeout)
            html_content = resp.text
            status_code = resp.status_code
            final_url = str(getattr(resp, "url", url))

            if status_code == 200:
                self._save_session_cookies()
                redirect_url = _extract_react_redirect(html_content)
                if redirect_url and redirect_url != final_url:
                    logger.info(f"🔄 [Поток #{self.worker_id}][curl_cffi] Редирект: {redirect_url}")
                    await asyncio.sleep(random.uniform(0.7, 1.4))
                    headers["Referer"] = final_url
                    headers["Sec-Fetch-Site"] = "same-origin"
                    resp = await session.get(redirect_url, headers=headers, timeout=self.config.request_timeout)
                    html_content, status_code, final_url = resp.text, resp.status_code, str(getattr(resp, "url", redirect_url))
                    if status_code == 200:
                        self._save_session_cookies()

            if (
                status_code in (439, 423, 403)
                or is_avito_js_challenge(html_content, status_code)
            ) and self.config.use_mobile_api_fallback and "avito.ru" in url.lower():
                api_res = await self.fetch_mobile_api(url, api_url=api_url)
                if api_res is not None:
                    return api_res

            elapsed_ms = int((time.perf_counter() - started) * 1000)
            return FetchResult(
                html=html_content,
                status_code=status_code,
                final_url=final_url,
                engine=f"curl_cffi:{self._profile}",
                elapsed_ms=elapsed_ms,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            logger.error(f"❌ [Поток #{self.worker_id}][curl_cffi] Ошибка сети: {exc}")
            return FetchResult(
                html="",
                status_code=500,
                final_url=url,
                engine=f"curl_cffi:{self._profile}",
                elapsed_ms=elapsed_ms,
                error=str(exc),
            )

    async def reset_session(self, hard: bool = False) -> None:
        await self.close()
        self._warmed_up = False
        if self.config.rotate_curl_profiles and not self._preferred_family:
            new_p = self.rotate_profile()
            logger.info(f"🔁 [Поток #{self.worker_id}][curl_cffi] Смена TLS-профиля на: {new_p}")
        if hard and os.path.isfile(self.cookies_path):
            try:
                os.remove(self.cookies_path)
            except OSError:
                pass

    async def close(self) -> None:
        if self._session is not None:
            try:
                await asyncio.wait_for(self._session.close(), timeout=3.0)
            except Exception:
                pass
            self._session = None


# ---------------------------------------------------------------------
# ENGINE 2: PATCHRIGHT (Background No-Focus Chrome + Guaranteed Close)
# ---------------------------------------------------------------------

class PatchrightFetcher(BaseFetcher):
    engine_name = "patchright"
    browser_family = "chrome"

    def __init__(self, config: NodeConfig, worker_id: int, proxy: Optional[str] = None) -> None:
        self.config = config
        self.worker_id = worker_id
        _, self.proxy_dict = normalize_proxy(proxy)
        self.profile_dir = os.path.abspath(os.path.join(config.obscura_storage_root, f"patchright_w{worker_id}"))
        os.makedirs(self.profile_dir, exist_ok=True)
        self._pw = None
        self._context = None
        self._page = None
        self._warmed_up = False

    async def _minimize_window_via_cdp(self) -> None:
        if self._context is None or self._page is None:
            return
        try:
            cdp = await self._context.new_cdp_session(self._page)
            try:
                info = await cdp.send("Browser.getWindowForTarget")
                win_id = info.get("windowId")
                if win_id is not None:
                    await cdp.send(
                        "Browser.setWindowBounds",
                        {"windowId": win_id, "bounds": {"windowState": "minimized"}},
                    )
            finally:
                try:
                    await cdp.detach()
                except Exception:
                    pass
        except Exception:
            pass

    async def _ensure_started(self) -> None:
        if self._context is not None and self._page is not None and not self._page.is_closed():
            return
        await self.close()
        if patchright_async_playwright is None:
            raise RuntimeError("patchright не установлен! Выполните: pip install patchright && patchright install chrome")

        mode = self.config.effective_window_mode
        saved_hwnd = _get_win_foreground_hwnd() if mode == "background" else 0

        self._pw = await patchright_async_playwright().start()
        _register_profile_dir(self.profile_dir)

        launch_kwargs: Dict[str, Any] = {
            "user_data_dir": self.profile_dir,
            "headless": (mode == "headless"),
            "no_viewport": True,
            "locale": "ru-RU",
        }
        if not self.proxy_dict:
            launch_kwargs["timezone_id"] = "Europe/Moscow"
        if self.proxy_dict:
            launch_kwargs["proxy"] = self.proxy_dict

        # В фоновом режиме уводим окно за пределы экрана и отключаем троттлинг фоновых вкладок,
        # чтобы не мигало на рабочем столе и не перехватывало фокус!
        if mode == "background":
            launch_kwargs["args"] = [
                "--window-position=-32000,-32000",
                "--window-size=1366,768",
                "--disable-background-timer-throttling",
                "--disable-backgrounding-occluded-windows",
                "--disable-renderer-backgrounding",
            ]

        logger.info(
            f"🛡️ [Поток #{self.worker_id}][Patchright] Запуск Chrome "
            f"(режим={mode}, профиль={os.path.basename(self.profile_dir)})..."
        )
        try:
            self._context = await self._pw.chromium.launch_persistent_context(channel="chrome", **launch_kwargs)
        except Exception as exc:
            logger.warning(f"⚠️ [Поток #{self.worker_id}][Patchright] Системный Chrome не найден ({str(exc)[:90]}), запуск Chromium...")
            self._context = await self._pw.chromium.launch_persistent_context(**launch_kwargs)

        manual_cookies, _ = load_cookies_file(MANUAL_COOKIES_FILE)
        if manual_cookies:
            try:
                await self._context.add_cookies(manual_cookies)
            except Exception:
                pass

        self._page = self._context.pages[0] if self._context.pages else await self._context.new_page()

        if mode == "background":
            await self._minimize_window_via_cdp()
            _restore_win_foreground_hwnd(saved_hwnd)

        if self.config.enable_warmup and not self._warmed_up:
            self._warmed_up = True
            try:
                logger.info(f"🐾 [Поток #{self.worker_id}][Patchright] Прогрев https://www.avito.ru/...")
                resp = await self._page.goto("https://www.avito.ru/", wait_until="domcontentloaded", timeout=20000)
                st = resp.status if resp else 200
                await _wait_out_avito_challenges(self._page, st, self.config.pow_wait_timeout, self.worker_id, "Patchright")
                await asyncio.sleep(random.uniform(1.0, 2.0))
            except Exception as exc:
                logger.warning(f"⚠️ [Поток #{self.worker_id}][Patchright] Прогрев: {exc}")

    async def export_session_cookies(self) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        if self._context is None:
            return [], None
        try:
            raw_cookies = await asyncio.wait_for(self._context.cookies(), timeout=3.0)
            cookies = deduplicate_cookies([
                {
                    "name": c["name"],
                    "value": c["value"],
                    "domain": c.get("domain", ".avito.ru"),
                    "path": c.get("path", "/"),
                }
                for c in raw_cookies
                if "avito" in str(c.get("domain", "")).lower() or "auto.ru" in str(c.get("domain", "")).lower()
            ])
            ua = None
            if self._page and not self._page.is_closed():
                try:
                    ua = await asyncio.wait_for(self._page.evaluate("() => navigator.userAgent"), timeout=2.0)
                except Exception:
                    pass
            return cookies, ua
        except Exception:
            return [], None

    async def fetch(self, url: str, is_fast: bool = False, api_url: Optional[str] = None) -> FetchResult:
        started = time.perf_counter()
        mode = self.config.effective_window_mode
        try:
            await self._ensure_started()
            assert self._page is not None
            timeout_ms = max(10000, int(self.config.request_timeout) * 1000)

            response = await self._page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            status_code = response.status if response else 200

            html_content, status_code, final_url = await _wait_out_avito_challenges(
                self._page, status_code, self.config.pow_wait_timeout, self.worker_id, "Patchright"
            )
            html_content, status_code, final_url = await _wait_manual_captcha_if_visible(
                self._page, html_content, status_code, final_url, mode, self.worker_id, "Patchright"
            )

            html_content, waited_url = await _wait_for_cards_in_browser(self._page, html_content, status_code)
            if waited_url:
                final_url = waited_url

            cookies, ua = await self.export_session_cookies()
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            return FetchResult(
                html=html_content,
                status_code=status_code,
                final_url=final_url or url,
                engine=self.engine_name,
                elapsed_ms=elapsed_ms,
                cookies=cookies,
                user_agent=ua,
                browser_family="chrome",
            )
        except asyncio.CancelledError:
            await self.close()
            raise
        except Exception as exc:
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            logger.error(f"❌ [Поток #{self.worker_id}][Patchright] Ошибка: {exc}")
            await self.close()
            return FetchResult(
                html="",
                status_code=_parse_http_status_from_stderr(str(exc)),
                final_url=url,
                engine=self.engine_name,
                elapsed_ms=elapsed_ms,
                error=str(exc),
                browser_family="chrome",
            )

    async def reset_session(self, hard: bool = False) -> None:
        if hard:
            await self.close()
            self._warmed_up = False
            _safe_wipe_dir(self.profile_dir)
            logger.info(f"🧹 [Поток #{self.worker_id}][Patchright] Профиль очищен (hard reset).")

    async def close(self) -> None:
        closed_cleanly = True
        if self._page is not None:
            try:
                await asyncio.wait_for(self._page.close(), timeout=2.0)
            except Exception:
                pass
            self._page = None
        if self._context is not None:
            try:
                await asyncio.wait_for(self._context.close(), timeout=4.0)
            except Exception:
                closed_cleanly = False
            self._context = None
        if self._pw is not None:
            try:
                await asyncio.wait_for(self._pw.stop(), timeout=3.0)
            except Exception:
                closed_cleanly = False
            self._pw = None

        # Гарантия отсутствия «зомби» окон: даём 0.3 сек на выход ОС, иначе добиваем наш профиль!
        if not closed_cleanly:
            await asyncio.to_thread(_kill_browser_processes_for_profile, self.profile_dir)
        else:
            # На Windows Chrome иногда оставляет фоновый процесс-потомок даже после context.close()
            if IS_WINDOWS:
                await asyncio.sleep(0.25)
                await asyncio.to_thread(_kill_browser_processes_for_profile, self.profile_dir)
        _unregister_profile_dir(self.profile_dir)


# ---------------------------------------------------------------------
# ENGINE 3: CAMOUFOX (Native C++ Headless in Background Mode + Safe Close)
# ---------------------------------------------------------------------

class CamoufoxFetcher(BaseFetcher):
    engine_name = "camoufox"
    browser_family = "firefox"

    def __init__(self, config: NodeConfig, worker_id: int, proxy: Optional[str] = None) -> None:
        self.config = config
        self.worker_id = worker_id
        _, self.proxy_dict = normalize_proxy(proxy)
        self.profile_dir = os.path.abspath(os.path.join(config.obscura_storage_root, f"camoufox_w{worker_id}"))
        os.makedirs(self.profile_dir, exist_ok=True)
        self._cm = None
        self._browser_or_ctx = None
        self._context = None
        self._page = None
        self._warmed_up = False

    async def _launch_camoufox(self, use_geoip: bool) -> None:
        assert AsyncCamoufox is not None
        mode = self.config.effective_window_mode
        # В режиме "background" и "headless" Camoufox работает в нативном C++ headless:
        # 0 окон, 0 перехватов фокуса, ~96% пробив антиботов!
        is_headless = (mode != "visible")

        opts: Dict[str, Any] = {
            "headless": is_headless,
            "humanize": True,
            "persistent_context": True,
            "user_data_dir": self.profile_dir,
            "os": "windows" if IS_WINDOWS else "linux",
            "firefox_user_prefs": {
                "widget.windows.window_occlusion_tracking.enabled": False,
                "dom.min_background_timeout_value": 10,
                "dom.timeout.enable_budget_timer_throttling": False,
            },
        }
        if CamoufoxDefaultAddons is not None and hasattr(CamoufoxDefaultAddons, "UBO"):
            opts["exclude_addons"] = [CamoufoxDefaultAddons.UBO]
        if self.proxy_dict:
            opts["proxy"] = self.proxy_dict
            if use_geoip:
                opts["geoip"] = True
        else:
            opts["locale"] = "ru-RU"

        _register_profile_dir(self.profile_dir)
        self._cm = AsyncCamoufox(**opts)
        self._browser_or_ctx = await self._cm.__aenter__()

        if hasattr(self._browser_or_ctx, "pages"):
            self._context = self._browser_or_ctx
        else:
            self._context = await self._browser_or_ctx.new_context()

    async def _ensure_started(self) -> None:
        if self._context is not None and self._page is not None and not self._page.is_closed():
            return
        await self.close()
        if AsyncCamoufox is None:
            raise RuntimeError('camoufox не установлен! Выполните: pip install -U "camoufox[geoip]" && camoufox fetch')

        mode = self.config.effective_window_mode
        logger.info(
            f"🦊 [Поток #{self.worker_id}][Camoufox] Запуск Anti-Detect Firefox "
            f"(режим={mode}, headless={mode != 'visible'})..."
        )
        try:
            await self._launch_camoufox(use_geoip=bool(self.proxy_dict))
        except Exception as exc:
            if self.proxy_dict and "geoip" in str(exc).lower():
                logger.warning(f"⚠️ [Поток #{self.worker_id}][Camoufox] geoip недоступен, запуск без geoip...")
                await self.close()
                await self._launch_camoufox(use_geoip=False)
            else:
                await self.close()
                raise

        manual_cookies, _ = load_cookies_file(MANUAL_COOKIES_FILE)
        if manual_cookies:
            try:
                await self._context.add_cookies(manual_cookies)
            except Exception:
                pass

        self._page = self._context.pages[0] if self._context.pages else await self._context.new_page()

        if self.config.enable_warmup and not self._warmed_up:
            self._warmed_up = True
            try:
                logger.info(f"🐾 [Поток #{self.worker_id}][Camoufox] Прогрев https://www.avito.ru/...")
                resp = await self._page.goto("https://www.avito.ru/", wait_until="domcontentloaded", timeout=20000)
                st = resp.status if resp else 200
                await _wait_out_avito_challenges(self._page, st, self.config.pow_wait_timeout, self.worker_id, "Camoufox")
                await asyncio.sleep(random.uniform(1.0, 2.0))
            except Exception as exc:
                logger.warning(f"⚠️ [Поток #{self.worker_id}][Camoufox] Прогрев: {exc}")

    async def export_session_cookies(self) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        if self._context is None:
            return [], None
        try:
            raw_cookies = await asyncio.wait_for(self._context.cookies(), timeout=3.0)
            cookies = deduplicate_cookies([
                {
                    "name": c["name"],
                    "value": c["value"],
                    "domain": c.get("domain", ".avito.ru"),
                    "path": c.get("path", "/"),
                }
                for c in raw_cookies
                if "avito" in str(c.get("domain", "")).lower() or "auto.ru" in str(c.get("domain", "")).lower()
            ])
            ua = None
            if self._page and not self._page.is_closed():
                try:
                    ua = await asyncio.wait_for(self._page.evaluate("() => navigator.userAgent"), timeout=2.0)
                except Exception:
                    pass
            return cookies, ua
        except Exception:
            return [], None

    async def fetch(self, url: str, is_fast: bool = False, api_url: Optional[str] = None) -> FetchResult:
        started = time.perf_counter()
        mode = self.config.effective_window_mode
        try:
            await self._ensure_started()
            assert self._page is not None
            timeout_ms = max(10000, int(self.config.request_timeout) * 1000)

            response = await self._page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            status_code = response.status if response else 200

            html_content, status_code, final_url = await _wait_out_avito_challenges(
                self._page, status_code, self.config.pow_wait_timeout, self.worker_id, "Camoufox"
            )
            html_content, status_code, final_url = await _wait_manual_captcha_if_visible(
                self._page, html_content, status_code, final_url, mode, self.worker_id, "Camoufox"
            )

            html_content, waited_url = await _wait_for_cards_in_browser(self._page, html_content, status_code)
            if waited_url:
                final_url = waited_url

            cookies, ua = await self.export_session_cookies()
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            return FetchResult(
                html=html_content,
                status_code=status_code,
                final_url=final_url or url,
                engine=self.engine_name,
                elapsed_ms=elapsed_ms,
                cookies=cookies,
                user_agent=ua,
                browser_family="firefox",
            )
        except asyncio.CancelledError:
            await self.close()
            raise
        except Exception as exc:
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            logger.error(f"❌ [Поток #{self.worker_id}][Camoufox] Ошибка: {exc}")
            await self.close()
            return FetchResult(
                html="",
                status_code=_parse_http_status_from_stderr(str(exc)),
                final_url=url,
                engine=self.engine_name,
                elapsed_ms=elapsed_ms,
                error=str(exc),
                browser_family="firefox",
            )

    async def reset_session(self, hard: bool = False) -> None:
        if hard:
            await self.close()
            self._warmed_up = False
            _safe_wipe_dir(self.profile_dir)
            logger.info(f"🧹 [Поток #{self.worker_id}][Camoufox] Профиль очищен (hard reset).")

    async def close(self) -> None:
        closed_cleanly = True
        if self._page is not None:
            try:
                await asyncio.wait_for(self._page.close(), timeout=2.0)
            except Exception:
                pass
            self._page = None
        if self._cm is not None:
            try:
                await asyncio.wait_for(self._cm.__aexit__(None, None, None), timeout=5.0)
            except Exception:
                closed_cleanly = False
            self._cm = None
        self._browser_or_ctx = None
        self._context = None

        if not closed_cleanly or IS_WINDOWS:
            if closed_cleanly:
                await asyncio.sleep(0.25)
            await asyncio.to_thread(_kill_browser_processes_for_profile, self.profile_dir)
        _unregister_profile_dir(self.profile_dir)


# ---------------------------------------------------------------------
# ENGINE 4A & 4B: OBSCURA CLI & OBSCURA CDP
# ---------------------------------------------------------------------

def _build_obscura_env(config: NodeConfig) -> Dict[str, str]:
    env = os.environ.copy()
    env["OBSCURA_SCRIPT_DEADLINE_MS"] = str(max(10000, int(config.obscura_script_deadline_ms)))
    if not config.obscura_block_trackers:
        env["OBSCURA_BLOCK_TRACKERS"] = "0"
    else:
        env.pop("OBSCURA_BLOCK_TRACKERS", None)
    return env


class ObscuraCLIFetcher(BaseFetcher):
    engine_name = "obscura_cli"
    browser_family = "chrome"

    def __init__(self, config: NodeConfig, worker_id: int, binary_path: str, proxy: Optional[str] = None) -> None:
        self.config = config
        self.worker_id = worker_id
        self.binary_path = binary_path
        self.proxy_url, _ = normalize_proxy(proxy)
        self.stealth_enabled = config.obscura_stealth
        self.storage_dir = os.path.abspath(os.path.join(config.obscura_storage_root, f"obscura_cli_w{worker_id}"))
        os.makedirs(self.storage_dir, exist_ok=True)

    def build_command(self, url: str, timeout: int, wait_until: str, settle_wait: float) -> List[str]:
        cmd: List[str] = [self.binary_path]
        if self.stealth_enabled:
            cmd.append("--stealth")
        if self.proxy_url:
            cmd.extend(["--proxy", self.proxy_url])

        cmd.extend([
            "fetch",
            url,
            "--dump", "html",
            "--storage-dir", self.storage_dir,
            "--wait-until", wait_until,
            "--timeout", str(max(5, int(timeout))),
            "--quiet",
        ])
        wait_int = int(round(float(settle_wait)))
        if wait_int >= 1:
            cmd.extend(["--wait", str(wait_int)])
        return cmd

    async def _run_cmd(self, url: str, timeout: int, wait_until: str, settle_wait: float) -> Tuple[int, str, str]:
        cmd = self.build_command(url, timeout, wait_until, settle_wait)
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_build_obscura_env(self.config),
            creationflags=CREATE_NO_WINDOW,
        )
        try:
            out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=max(10, timeout + 12))
            return proc.returncode or 0, out_b.decode("utf-8", errors="replace"), err_b.decode("utf-8", errors="replace").strip()
        except asyncio.TimeoutError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            return -1, "", f"Obscura CLI timed out after {timeout + 12}s"
        except asyncio.CancelledError:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            raise

    async def fetch(self, url: str, is_fast: bool = False, api_url: Optional[str] = None) -> FetchResult:
        started = time.perf_counter()
        wait_until = "domcontentloaded"
        settle = 1 if is_fast else self.config.obscura_settle_wait
        timeout = self.config.request_timeout

        rc, stdout_html, stderr_txt = await self._run_cmd(url, timeout, wait_until, settle)
        if rc != 0 and self.stealth_enabled and "stealth" in stderr_txt.lower():
            logger.warning(f"⚠️ [Поток #{self.worker_id}][Obscura CLI] Бинарник без --stealth, повторяем без флага...")
            self.stealth_enabled = False
            rc, stdout_html, stderr_txt = await self._run_cmd(url, timeout, wait_until, settle)

        elapsed_ms = int((time.perf_counter() - started) * 1000)
        if rc != 0 and stderr_txt:
            logger.warning(f"⚠️ [Поток #{self.worker_id}][Obscura CLI] exit={rc} stderr: {stderr_txt[:260]}")

        if rc == 0 and stdout_html and len(stdout_html.strip()) > 100:
            st = 439 if is_avito_js_challenge(stdout_html, 200) else 200
            return FetchResult(html=stdout_html, status_code=st, final_url=url, engine=self.engine_name, elapsed_ms=elapsed_ms)

        return FetchResult(
            html=stdout_html,
            status_code=_parse_http_status_from_stderr(stderr_txt),
            final_url=url,
            engine=self.engine_name,
            elapsed_ms=elapsed_ms,
            error=stderr_txt or f"Obscura exited with code {rc}",
        )

    async def reset_session(self, hard: bool = False) -> None:
        if hard:
            _safe_wipe_dir(self.storage_dir)


class ObscuraCDPFetcher(BaseFetcher):
    engine_name = "obscura_cdp"
    browser_family = "chrome"

    def __init__(self, config: NodeConfig, worker_id: int, binary_path: str, proxy: Optional[str] = None) -> None:
        self.config = config
        self.worker_id = worker_id
        self.binary_path = binary_path
        self.proxy_url, _ = normalize_proxy(proxy)
        self.stealth_enabled = config.obscura_stealth
        self.port = self._pick_port(config.obscura_cdp_base_port + worker_id)
        self.storage_dir = os.path.abspath(os.path.join(config.obscura_storage_root, f"obscura_cdp_w{worker_id}"))
        os.makedirs(self.storage_dir, exist_ok=True)
        self._proc = None
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None

    @staticmethod
    def _pick_port(preferred: int) -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", preferred)) != 0:
                return preferred
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])

    async def _wait_port(self, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._proc and self._proc.returncode is not None:
                return False
            try:
                _, w = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", self.port), timeout=0.5)
                w.close()
                await w.wait_closed()
                return True
            except Exception:
                await asyncio.sleep(0.15)
        return False

    async def _ensure_started(self) -> None:
        if self._browser is not None and self._proc is not None and self._proc.returncode is None:
            return
        await self.close()
        pw_factory = std_async_playwright or patchright_async_playwright
        if pw_factory is None:
            raise RuntimeError("Для Obscura CDP нужен playwright или patchright")

        cmd: List[str] = [self.binary_path]
        if self.stealth_enabled:
            cmd.append("--stealth")
        if self.proxy_url:
            cmd.extend(["--proxy", self.proxy_url])
        cmd.extend(["serve", "--port", str(self.port), "--storage-dir", self.storage_dir])

        logger.info(f"🦀 [Поток #{self.worker_id}][Obscura CDP] Запуск демона на порту {self.port}...")
        _register_profile_dir(self.storage_dir)
        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_build_obscura_env(self.config),
            creationflags=CREATE_NO_WINDOW,
        )
        if not await self._wait_port(10.0):
            err_msg = ""
            if self._proc and self._proc.stderr:
                try:
                    err_msg = (await asyncio.wait_for(self._proc.stderr.read(4096), timeout=1.0)).decode("utf-8", errors="replace")
                except Exception:
                    pass
            if self.stealth_enabled and "stealth" in err_msg.lower():
                self.stealth_enabled = False
                await self.close()
                await self._ensure_started()
                return
            await self.close()
            raise RuntimeError(f"Obscura CDP не стартовал: {err_msg.strip()}")

        self._pw = await pw_factory().start()
        self._browser = await self._pw.chromium.connect_over_cdp(f"http://127.0.0.1:{self.port}")
        self._context = self._browser.contexts[0] if self._browser.contexts else await self._browser.new_context()
        self._page = await self._context.new_page()

    async def export_session_cookies(self) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        if self._context is None:
            return [], None
        try:
            raw = await asyncio.wait_for(self._context.cookies(), timeout=3.0)
            cookies = deduplicate_cookies([
                {"name": c["name"], "value": c["value"], "domain": c.get("domain", ".avito.ru"), "path": c.get("path", "/")}
                for c in raw if "avito" in str(c.get("domain", "")).lower()
            ])
            return cookies, None
        except Exception:
            return [], None

    async def fetch(self, url: str, is_fast: bool = False, api_url: Optional[str] = None) -> FetchResult:
        started = time.perf_counter()
        try:
            await self._ensure_started()
            assert self._page is not None
            timeout_ms = max(10000, int(self.config.request_timeout) * 1000)
            resp = await self._page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            status_code = resp.status if resp else 200

            if self.config.obscura_settle_wait > 0 and not is_fast:
                await asyncio.sleep(min(3.0, self.config.obscura_settle_wait))

            html_content, status_code, final_url = await _wait_out_avito_challenges(
                self._page, status_code, min(20, self.config.pow_wait_timeout), self.worker_id, "Obscura CDP"
            )
            html_content, waited_url = await _wait_for_cards_in_browser(self._page, html_content, status_code)
            if waited_url:
                final_url = waited_url

            cookies, ua = await self.export_session_cookies()
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            return FetchResult(
                html=html_content,
                status_code=status_code,
                final_url=final_url or url,
                engine=self.engine_name,
                elapsed_ms=elapsed_ms,
                cookies=cookies,
                user_agent=ua,
                browser_family="chrome",
            )
        except asyncio.CancelledError:
            await self.close()
            raise
        except Exception as exc:
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            logger.error(f"❌ [Поток #{self.worker_id}][Obscura CDP] Ошибка: {exc}")
            await self.close()
            return FetchResult(
                html="",
                status_code=_parse_http_status_from_stderr(str(exc)),
                final_url=url,
                engine=self.engine_name,
                elapsed_ms=elapsed_ms,
                error=str(exc),
                browser_family="chrome",
            )

    async def reset_session(self, hard: bool = False) -> None:
        if hard:
            await self.close()
            _safe_wipe_dir(self.storage_dir)
            logger.info(f"🧹 [Поток #{self.worker_id}][Obscura CDP] Профиль очищен (hard reset).")

    async def close(self) -> None:
        if self._browser is not None:
            try:
                await asyncio.wait_for(self._browser.close(), timeout=3.0)
            except Exception:
                pass
            self._browser = None
        self._context = None
        self._page = None
        if self._pw is not None:
            try:
                await asyncio.wait_for(self._pw.stop(), timeout=3.0)
            except Exception:
                pass
            self._pw = None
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
        await asyncio.to_thread(_kill_browser_processes_for_profile, self.storage_dir)
        _unregister_profile_dir(self.storage_dir)


# ---------------------------------------------------------------------
# ENGINE 5: CURL_HYBRID (TLS Family Sync + Instant Auto-Close Donor!)
# ---------------------------------------------------------------------

class CurlHybridFetcher(BaseFetcher):
    """
    СУПЕР-ГИБРИД v4.5:
      1. Основной трафик — быстрый curl_cffi с TLS-профилем, синхронизированным с браузером-донором!
      2. При 439 PoW / 423 / Qrator / 403 поднимает браузер-донор в фоновом режиме (БЕЗ перехвата фокуса!),
         проходит защиту, переносит чистые cookies в curl_cffi и СРАЗУ ЖЕ ЗАКРЫВАЕТ браузер-донор!
      3. Встроенный предохранитель: если IP получил жёсткий 429, не дёргает браузер по кругу.
    """
    engine_name = "curl_hybrid"

    def __init__(self, config: NodeConfig, worker_id: int, proxy: Optional[str] = None) -> None:
        self.config = config
        self.worker_id = worker_id
        self.proxy = proxy
        self.donor_engine_name = self._pick_donor_name()
        donor_family = "firefox" if self.donor_engine_name == "camoufox" else ("chrome" if self.donor_engine_name else None)
        self.curl = ModernCurlCffiFetcher(config, worker_id, proxy, preferred_family=donor_family)
        self._donor: Optional[BaseFetcher] = None
        self._donor_blocked_until: float = 0.0

    def _pick_donor_name(self) -> Optional[str]:
        pref = (self.config.hybrid_donor or "auto").lower()
        obscura_bin = find_obscura_binary(self.config.obscura_bin)

        if pref == "camoufox" and HAS_CAMOUFOX:
            return "camoufox"
        if pref == "patchright" and HAS_PATCHRIGHT:
            return "patchright"
        if pref == "obscura_cdp" and obscura_bin and (HAS_PLAYWRIGHT or HAS_PATCHRIGHT):
            return "obscura_cdp"

        # В фоновом/скрытом режиме Camoufox предпочтительнее: нативный C++ headless = 0 перехватов фокуса!
        mode = self.config.effective_window_mode
        if mode != "visible":
            if HAS_CAMOUFOX:
                return "camoufox"
            if HAS_PATCHRIGHT:
                return "patchright"
        else:
            if HAS_PATCHRIGHT:
                return "patchright"
            if HAS_CAMOUFOX:
                return "camoufox"
        if obscura_bin and (HAS_PLAYWRIGHT or HAS_PATCHRIGHT):
            return "obscura_cdp"
        return None

    def _create_donor(self) -> Optional[BaseFetcher]:
        name = self.donor_engine_name or self._pick_donor_name()
        obscura_bin = find_obscura_binary(self.config.obscura_bin)
        if name == "camoufox" and HAS_CAMOUFOX:
            return CamoufoxFetcher(self.config, self.worker_id, self.proxy)
        if name == "patchright" and HAS_PATCHRIGHT:
            return PatchrightFetcher(self.config, self.worker_id, self.proxy)
        if name == "obscura_cdp" and obscura_bin and (HAS_PLAYWRIGHT or HAS_PATCHRIGHT):
            return ObscuraCDPFetcher(self.config, self.worker_id, obscura_bin, self.proxy)
        return None

    async def fetch(self, url: str, is_fast: bool = False, api_url: Optional[str] = None) -> FetchResult:
        res = await self.curl.fetch(url, is_fast=is_fast, api_url=api_url)
        state, is_blocked, _ = classify_avito_response(res.html, res.status_code, res.final_url, requested_url=url)

        if not is_blocked:
            return res

        # Если жёсткий IP-блок 429 — браузер на том же IP бесполезен, не тратим ресурсы
        if state == "ip_block" and res.status_code == 429:
            return res

        if time.monotonic() < self._donor_blocked_until:
            logger.info(f"⏸️ [Поток #{self.worker_id}][Hybrid] Браузер-донор на кулдауне, пропускаем повторный запуск.")
            return res

        if state in ("pow_439", "ip_block", "error", "captcha_429"):
            if self._donor is None:
                self._donor = self._create_donor()
            if self._donor is None:
                logger.warning(
                    f"⚠️ [Поток #{self.worker_id}][Hybrid] Нет установленного браузера-донора "
                    f"(установите Camoufox или Patchright)."
                )
                return res

            donor = self._donor
            logger.info(
                f"🔥 [Поток #{self.worker_id}][Hybrid] curl получил HTTP {res.status_code} ({state}). "
                f"Вызываем донор [{donor.engine_name}] (режим={self.config.effective_window_mode})..."
            )
            try:
                donor_res = await donor.fetch(url, is_fast=is_fast, api_url=api_url)
                donor_state, donor_blocked, _ = classify_avito_response(
                    donor_res.html, donor_res.status_code, donor_res.final_url, requested_url=url
                )
                if donor_res.browser_family:
                    await self.curl.lock_family(donor_res.browser_family)
                if donor_res.cookies:
                    injected = self.curl.inject_cookies_list(
                        donor_res.cookies,
                        save_to_disk=True,
                        clear_existing=True,
                        family=donor_res.browser_family,
                    )
                    logger.info(
                        f"🍪 [Поток #{self.worker_id}][Hybrid] Перенесено {injected} чистых cookies "
                        f"из {donor.engine_name} -> curl_cffi!"
                    )

                if not donor_blocked:
                    donor_res.engine = f"hybrid({donor.engine_name}->curl)"
                    return donor_res
                if donor_state in ("ip_block", "captcha_429") and donor_res.status_code == 429:
                    self._donor_blocked_until = time.monotonic() + 90.0
                return donor_res
            finally:
                # ГЛАВНЫЙ ФИКС: МГНОВЕННО закрываем внешний браузер после получения cookies!
                if self.config.hybrid_close_donor_after_use and self._donor is not None:
                    logger.info(f"🔒 [Поток #{self.worker_id}][Hybrid] Авто-закрытие донора [{donor.engine_name}]...")
                    await self._donor.close()
                    self._donor = None
        return res

    async def reset_session(self, hard: bool = False) -> None:
        self._donor_blocked_until = 0.0
        await self.curl.reset_session(hard=hard)
        if self._donor is not None:
            await self._donor.reset_session(hard=hard)
            if self.config.hybrid_close_donor_after_use:
                await self._donor.close()
                self._donor = None

    async def close(self) -> None:
        await self.curl.close()
        if self._donor is not None:
            await self._donor.close()
            self._donor = None


# ---------------------------------------------------------------------
# ENGINE 6: AUTO_SMART (Каскад БЕЗ дублирования донора из curl_hybrid!)
# ---------------------------------------------------------------------

class AutoSmartFetcher(BaseFetcher):
    engine_name = "auto_smart"

    def __init__(self, config: NodeConfig, worker_id: int, proxy: Optional[str] = None) -> None:
        self.config = config
        self.worker_id = worker_id
        self.proxy = proxy
        self._chain_names = self._build_chain()
        self._idx = 0
        self._active: Optional[BaseFetcher] = None
        logger.info(f"🧠 [Поток #{worker_id}][AutoSmart] Цепочка движков: {' -> '.join(self._chain_names)}")

    def _build_chain(self) -> List[str]:
        chain: List[str] = []
        obscura_bin = find_obscura_binary(self.config.obscura_bin)
        has_browser = HAS_PATCHRIGHT or HAS_CAMOUFOX or bool(obscura_bin and (HAS_PLAYWRIGHT or HAS_PATCHRIGHT))

        hybrid_donor_used: Optional[str] = None
        if HAS_CURL_CFFI and has_browser:
            chain.append("curl_hybrid")
            # Узнаём, какой донор уже будет внутри curl_hybrid, чтобы не дублировать его вторым шагом!
            tmp = CurlHybridFetcher(self.config, self.worker_id, self.proxy)
            hybrid_donor_used = tmp.donor_engine_name

        # Добавляем альтернативный браузер (отличный от донора внутри hybrid!)
        for cand, avail in (
            ("camoufox", HAS_CAMOUFOX),
            ("patchright", HAS_PATCHRIGHT),
            ("obscura_cdp", bool(obscura_bin and (HAS_PLAYWRIGHT or HAS_PATCHRIGHT))),
        ):
            if avail and cand != hybrid_donor_used:
                chain.append(cand)

        if HAS_CURL_CFFI and "curl_hybrid" not in chain:
            chain.append("curl_cffi")
        if obscura_bin and "obscura_cdp" not in chain and hybrid_donor_used != "obscura_cdp":
            chain.append("obscura_cli")
        return chain or ["curl_cffi"]

    def _ensure_active(self) -> BaseFetcher:
        if self._active is None:
            name = self._chain_names[self._idx % len(self._chain_names)]
            self._active = create_specific_fetcher(name, self.config, self.worker_id, self.proxy)
        return self._active

    async def _switch_next(self) -> None:
        if len(self._chain_names) <= 1:
            return
        if self._active is not None:
            await self._active.close()
            self._active = None
        self._idx = (self._idx + 1) % len(self._chain_names)
        logger.info(f"🔀 [Поток #{self.worker_id}][AutoSmart] Переключение резервного движка -> {self._chain_names[self._idx]}")

    async def fetch(self, url: str, is_fast: bool = False, api_url: Optional[str] = None) -> FetchResult:
        attempts = min(2, len(self._chain_names))
        last_res: Optional[FetchResult] = None
        for i in range(attempts):
            fetcher = self._ensure_active()
            res = await fetcher.fetch(url, is_fast=is_fast, api_url=api_url)
            state, is_blocked, _ = classify_avito_response(res.html, res.status_code, res.final_url, requested_url=url)
            last_res = res
            if not is_blocked:
                # Если сработал резервный чистый браузер — закрываем его, если включён авто-клоуз?
                # Оставляем чистый браузер жить в рамках активного движка, пока не переключится обратно.
                return res
            if state == "ip_block" and res.status_code == 429:
                return res
            if i + 1 < attempts:
                await self._switch_next()
        assert last_res is not None
        return last_res

    async def reset_session(self, hard: bool = False) -> None:
        if self._active is not None:
            await self._active.reset_session(hard=hard)
        if hard and len(self._chain_names) > 1:
            await self._switch_next()

    async def close(self) -> None:
        if self._active is not None:
            await self._active.close()
            self._active = None


def create_specific_fetcher(engine: str, config: NodeConfig, worker_id: int, proxy: Optional[str]) -> BaseFetcher:
    eng = (engine or "auto_smart").strip().lower()
    obscura_bin = find_obscura_binary(config.obscura_bin)

    if eng == "curl_hybrid":
        return CurlHybridFetcher(config, worker_id, proxy)
    if eng == "curl_cffi":
        return ModernCurlCffiFetcher(config, worker_id, proxy)
    if eng == "patchright":
        return PatchrightFetcher(config, worker_id, proxy)
    if eng == "camoufox":
        return CamoufoxFetcher(config, worker_id, proxy)
    if eng == "obscura_cdp":
        if not obscura_bin:
            raise FileNotFoundError("Бинарник obscura.exe не найден! Укажите путь во вкладке 'Движки & Тест'.")
        return ObscuraCDPFetcher(config, worker_id, obscura_bin, proxy)
    if eng == "obscura_cli":
        if not obscura_bin:
            raise FileNotFoundError("Бинарник obscura.exe не найден! Укажите путь во вкладке 'Движки & Тест'.")
        return ObscuraCLIFetcher(config, worker_id, obscura_bin, proxy)
    return AutoSmartFetcher(config, worker_id, proxy)


def create_fetcher(config: NodeConfig, worker_id: int = 0, proxy: Optional[str] = None) -> BaseFetcher:
    return create_specific_fetcher(config.engine, config, worker_id, proxy)


def get_installed_engines_status(config: NodeConfig) -> Dict[str, Tuple[bool, str]]:
    obscura_bin = find_obscura_binary(config.obscura_bin)
    return {
        "curl_cffi": (HAS_CURL_CFFI, "OK" if HAS_CURL_CFFI else "pip install curl_cffi"),
        "patchright": (HAS_PATCHRIGHT, "OK" if HAS_PATCHRIGHT else "pip install patchright"),
        "camoufox": (HAS_CAMOUFOX, "OK" if HAS_CAMOUFOX else "pip install camoufox[geoip]"),
        "obscura": (bool(obscura_bin), obscura_bin or "не найден"),
    }


# =====================================================================
# 5. BUILT-IN HEALTH HTTP SERVER (FOR FREE CLOUD WEB SERVICES)
# =====================================================================

class HealthHTTPServer:
    """Микро-сервер GET /health -> 200 OK (без зависимостей) для Railway / Render / SnapDeploy."""

    def __init__(self, port: int, node_id: str, engine: str) -> None:
        self.port = int(port)
        self.node_id = node_id
        self.engine = engine
        self._server: Optional[asyncio.AbstractServer] = None
        self._started_at = int(time.time())

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await asyncio.wait_for(reader.read(1024), timeout=2.0)
            body = json.dumps({
                "status": "ok",
                "node_id": self.node_id,
                "engine": self.engine,
                "uptime_sec": int(time.time()) - self._started_at,
            }).encode("utf-8")
            resp = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(body)}\r\n".encode("ascii")
                + b"Connection: close\r\n\r\n"
                + body
            )
            writer.write(resp)
            await writer.drain()
        except Exception:
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def start(self) -> None:
        if self.port <= 0:
            return
        self._server = await asyncio.start_server(self._handle, host="0.0.0.0", port=self.port)
        logger.info(f"🩺 [HealthServer] Слушает http://0.0.0.0:{self.port}/health")

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            try:
                await asyncio.wait_for(self._server.wait_closed(), timeout=2.0)
            except Exception:
                pass
            self._server = None


# =====================================================================
# 6. NODE RUNNER, SINGLE URL TESTER & 4-ENGINE BENCHMARK
# =====================================================================

async def test_single_url(config: NodeConfig, url: str, override_engine: Optional[str] = None) -> Dict[str, Any]:
    proxy = config.proxies[0] if config.proxies else None
    eng = override_engine or config.engine
    fetcher = create_specific_fetcher(eng, config, worker_id=99, proxy=proxy)
    try:
        res = await fetcher.fetch(url, is_fast=False, api_url=build_avito_mobile_api_url(url, config.max_ads_limit))
        state, is_blocked, reason = classify_avito_response(res.html, res.status_code, res.final_url, requested_url=url)
        ads: List[Dict[str, Any]] = []
        parser_used = "none"
        if not is_blocked and res.html:
            ads, parser_used = parse_listings(res.html, res.final_url, max_ads=config.max_ads_limit)
        if res.html and not res.html.lstrip().startswith("{"):
            page_title, page_snippet = extract_page_diagnostic(res.html)
        elif res.html:
            page_title, page_snippet = "JSON API Response", res.html[:140]
        else:
            page_title, page_snippet = "Нет HTML", res.error or ""
        return {
            "ok": (not is_blocked) and len(ads) > 0,
            "requested_engine": eng,
            "engine": res.engine,
            "state": state,
            "status_code": res.status_code,
            "elapsed_ms": res.elapsed_ms,
            "html_bytes": len(res.html or ""),
            "is_blocked": is_blocked,
            "block_reason": reason,
            "parser_used": parser_used,
            "ads_count": len(ads),
            "ads": ads,
            "page_title": page_title,
            "page_snippet": page_snippet,
            "error": res.error or "",
        }
    finally:
        await fetcher.close()


async def benchmark_all_engines(config: NodeConfig, url: str) -> List[Dict[str, Any]]:
    obscura_bin = find_obscura_binary(config.obscura_bin)
    candidates = [
        ("curl_cffi", HAS_CURL_CFFI),
        ("curl_hybrid", HAS_CURL_CFFI and (HAS_PATCHRIGHT or HAS_CAMOUFOX or bool(obscura_bin))),
        ("camoufox", HAS_CAMOUFOX),
        ("patchright", HAS_PATCHRIGHT),
        ("obscura_cdp", bool(obscura_bin and (HAS_PLAYWRIGHT or HAS_PATCHRIGHT))),
        ("obscura_cli", bool(obscura_bin)),
    ]
    results: List[Dict[str, Any]] = []
    logger.info("=" * 78)
    logger.info(f"🏆 ЗАПУСК БЕНЧМАРКА ВСЕХ ДВИЖКОВ НА URL: {url}")
    logger.info("=" * 78)

    for eng_name, available in candidates:
        if not available:
            logger.info(f"⏭️ [{eng_name:12s}] ПРОПУЩЕН (не установлен)")
            results.append({"requested_engine": eng_name, "ok": False, "status_code": 0, "ads_count": 0, "elapsed_ms": 0, "block_reason": "не установлен"})
            continue
        logger.info(f"🧪 [{eng_name:12s}] Тестируем...")
        try:
            rep = await test_single_url(config, url, override_engine=eng_name)
            results.append(rep)
            mark = "✅ ПРОБИЛ!" if rep["ok"] else "❌ СБОЙ"
            logger.info(
                f"   -> {mark} | HTTP {rep['status_code']} | {rep['elapsed_ms']}ms | "
                f"Объявлений: {rep['ads_count']} ({rep['parser_used']}) | {rep['block_reason']}"
            )
            if rep["error"]:
                logger.info(f"      stderr/err: {rep['error'][:180]}")
        except Exception as exc:
            logger.error(f"   -> ❌ Исключение [{eng_name}]: {exc}")
            results.append({"requested_engine": eng_name, "ok": False, "status_code": 500, "ads_count": 0, "elapsed_ms": 0, "block_reason": str(exc)})
        await asyncio.sleep(2.5)

    logger.info("=" * 78)
    logger.info("📊 ИТОГОВАЯ ТАБЛИЦА БЕНЧМАРКА:")
    for r in results:
        st = "✅ OK  " if r.get("ok") else "❌ FAIL"
        logger.info(
            f"   {st} | {r['requested_engine']:12s} | HTTP {str(r.get('status_code', 0)):3s} | "
            f"{str(r.get('elapsed_ms', 0)):5s}ms | ads={r.get('ads_count', 0):2d} | {str(r.get('block_reason', ''))[:55]}"
        )
    logger.info("=" * 78)
    return results


class NodeRunner:
    def __init__(self, config: NodeConfig) -> None:
        self.config = config
        self.rotator = NetworkRotator(config)
        self.stop_event = asyncio.Event()
        self._tasks: List[asyncio.Task] = []
        self._last_alert_ts: Dict[int, float] = {}

    def request_stop(self) -> None:
        self.stop_event.set()
        # Мгновенно прерываем активные ожидания / зависшие загрузки браузера!
        for t in list(self._tasks):
            if not t.done():
                t.cancel()

    def _can_send_system_alert(self, task_id: int) -> bool:
        if not self.config.send_system_alerts_to_chat:
            return False
        now = time.monotonic()
        last = self._last_alert_ts.get(task_id, 0.0)
        if (now - last) < max(60, int(self.config.alert_cooldown_sec)):
            return False
        self._last_alert_ts[task_id] = now
        return True

    async def _sleep_interruptible(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self.stop_event.wait(), timeout=max(0.0, seconds))
        except asyncio.TimeoutError:
            pass

    async def _fetch_tasks(self, client: Any, node_worker_id: str, engine_name: str) -> List[Dict[str, Any]]:
        params = {"node_id": node_worker_id, "limit": 1, "wait": 20, "engine": engine_name}
        url = f"{self.config.cleaned_server_url}/api/tasks"
        try:
            resp = await client.get(url, headers=self.config.get_control_headers(), params=params, timeout=30)
            if resp.status_code == 200:
                return resp.json().get("tasks", [])
            logger.warning(f"⚠️ [{node_worker_id}] Сервер вернул HTTP {resp.status_code} на /api/tasks")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(f"❌ [{node_worker_id}] Ошибка получения задач: {exc}")
        return []

    async def _release_task(self, client: Any, task_id: int, retry_immediately: bool) -> None:
        url = f"{self.config.cleaned_server_url}/api/report"
        if retry_immediately:
            payload = {"task_id": task_id, "unlock_only": True, "retry_immediately": True}
        else:
            payload = {"task_id": task_id, "unchanged": True}
        try:
            await client.post(url, json=payload, headers=self.config.get_control_headers(), timeout=15)
        except Exception as exc:
            logger.warning(f"⚠️ Не удалось освободить задачу {task_id}: {exc}")

    async def _send_report(self, client: Any, task_id: int, ads: List[Dict[str, Any]]) -> bool:
        url = f"{self.config.cleaned_server_url}/api/report"
        payload = {"task_id": task_id, "ads": ads}
        for attempt in range(1, 4):
            try:
                resp = await client.post(
                    url, json=payload, headers=self.config.get_control_headers(), timeout=max(15, self.config.request_timeout)
                )
                if resp.status_code == 200:
                    logger.info(f"✅ Отчет по задаче {task_id} доставлен ({len(ads)} шт., попытка {attempt}/3).")
                    return True
                logger.warning(f"⚠️ Отчет {task_id}: HTTP {resp.status_code} (попытка {attempt}/3)")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error(f"❌ Попытка {attempt}/3 отправки отчета {task_id}: {exc}")
            if attempt < 3:
                await self._sleep_interruptible(random.uniform(1.0, 2.5))
        return False

    async def _worker_loop(self, worker_id: int, client: Any) -> None:
        node_worker_id = f"{self.config.node_id}_w{worker_id}"
        proxy_list = [p.strip() for p in self.config.proxies if p.strip()]
        proxy_idx = worker_id % len(proxy_list) if proxy_list else 0
        proxy = proxy_list[proxy_idx] if proxy_list else None

        fetcher: Optional[BaseFetcher] = None
        consecutive_errors = 0

        try:
            fetcher = create_fetcher(self.config, worker_id=worker_id, proxy=proxy)
            logger.info(
                f"🟢 Поток #{worker_id} запущен | ID: {node_worker_id} | Движок: {fetcher.engine_name} "
                f"| Окно: {self.config.effective_window_mode}"
                + (f" | Прокси: {proxy[:28]}..." if proxy else " | Без прокси (прямой IP)")
            )

            while not self.stop_event.is_set():
                tasks = await self._fetch_tasks(client, node_worker_id, fetcher.engine_name)
                if self.stop_event.is_set():
                    break
                if not tasks:
                    await self._sleep_interruptible(2.0)
                    continue

                task = tasks[0]
                task_id = int(task["id"])
                url = str(task["url"])
                api_url = task.get("api_url")
                is_fast = int(task.get("is_one_off", 0)) == 1

                logger.info(f"🧵 [Поток #{worker_id}] Задача #{task_id} (fast={is_fast}): {url[:65]}...")
                await self._sleep_interruptible(random.uniform(0.3, 0.8) if is_fast else random.uniform(1.0, 2.2))
                if self.stop_event.is_set():
                    await self._release_task(client, task_id, retry_immediately=True)
                    break

                result = await fetcher.fetch(url, is_fast=is_fast, api_url=api_url)
                state, is_blocked, reason = classify_avito_response(
                    result.html, result.status_code, result.final_url, requested_url=url
                )

                if is_blocked:
                    consecutive_errors += 1
                    logger.warning(
                        f"🚨 [Поток #{worker_id}][{result.engine}] Блок ({consecutive_errors}/3, "
                        f"state={state}, HTTP {result.status_code}, {result.elapsed_ms}ms): {reason}"
                    )
                    if result.error:
                        logger.warning(f"   Детали ошибки: {result.error[:240]}")

                    rotated = False
                    if len(proxy_list) > 1:
                        proxy_idx = (proxy_idx + 1) % len(proxy_list)
                        proxy = proxy_list[proxy_idx]
                        logger.info(f"🔀 [Поток #{worker_id}] Переключение на следующий прокси: {proxy[:28]}...")
                        await fetcher.close()
                        fetcher = create_fetcher(self.config, worker_id=worker_id, proxy=proxy)
                        rotated = True
                    else:
                        rotated = await self.rotator.rotate_if_enabled()
                        await fetcher.reset_session(hard=(rotated or consecutive_errors >= 3))

                    if consecutive_errors < 3:
                        await self._release_task(client, task_id, retry_immediately=rotated)
                        cooldown = random.randint(4, 9) if rotated else random.randint(40, 80)
                        logger.info(f"⏱️ [Поток #{worker_id}] Ожидание {cooldown} сек...")
                        await self._sleep_interruptible(cooldown)
                        continue

                    cooldown = random.randint(12, 22) if rotated else random.randint(90, 150)
                    logger.error(f"🚨 [Поток #{worker_id}] КРИТИЧЕСКИЙ БЛОК! Пауза-охлаждение {cooldown} сек.")
                    # Анти-спам: шлём системный алерт в чат ТОЛЬКО если явно включено и прошёл кулдаун!
                    if self._can_send_system_alert(task_id):
                        alert_ad = {
                            "id": f"block_critical_{task_id}",
                            "title": (
                                f"🚨 **КРИТИЧЕСКИЙ БЛОК НА НОДЕ `{node_worker_id}`!**\n\n"
                                f"⚙️ Движок: `{result.engine}`\n"
                                f"⚠️ Тип: `{state}` | HTTP `{result.status_code}`\n"
                                f"📝 Причина: *{reason}*\n"
                                f"⏱️ Пауза: `{cooldown}` сек."
                            ),
                            "price": "Защита 🛡️",
                            "url": "https://www.avito.ru/",
                        }
                        await self._send_report(client, task_id, [alert_ad])
                    else:
                        await self._release_task(client, task_id, retry_immediately=rotated)

                    await self._sleep_interruptible(cooldown)
                    consecutive_errors = 0
                    continue

                ads, parser_used = parse_listings(result.html, result.final_url, max_ads=self.config.max_ads_limit)
                if not ads:
                    if parser_used == "avito_empty" or is_explicit_empty_search(result.html):
                        consecutive_errors = 0
                        logger.info(f"📭 [Поток #{worker_id}] По запросу #{task_id} объявлений нет (валидный пустой ответ).")
                    else:
                        page_title, _ = extract_page_diagnostic(result.html)
                        logger.warning(
                            f"⚠️ [Поток #{worker_id}] 200 OK ({result.engine}, {result.elapsed_ms}ms), "
                            f"объявлений 0 (title='{page_title[:60]}') — в чат НЕ спамим, ставим мягкий кулдаун."
                        )
                    # Никакого фейкового diag_empty_ спама в чат — аккуратно освобождаем задачу с кулдауном!
                    await self._release_task(client, task_id, retry_immediately=False)
                else:
                    consecutive_errors = 0
                    logger.info(
                        f"✨ [Поток #{worker_id}] Найдено {len(ads)} объявлений через {parser_used} "
                        f"({result.engine}, {result.elapsed_ms}ms)."
                    )
                    await self._send_report(client, task_id, ads)

                sleep_sec = random.uniform(1.5, 3.0) if is_fast else random.uniform(self.config.min_delay, self.config.max_delay)
                logger.info(f"⏱️ [Поток #{worker_id}] Пауза {sleep_sec:.2f} сек...")
                await self._sleep_interruptible(sleep_sec)

        except asyncio.CancelledError:
            logger.info(f"🛑 Поток #{worker_id} остановлен.")
            raise
        except Exception as exc:
            logger.error(f"❌ Критическая ошибка потока #{worker_id}: {exc}", exc_info=True)
        finally:
            if fetcher is not None:
                try:
                    await fetcher.close()
                except Exception:
                    pass

    async def _max_runtime_guard(self, max_sec: int) -> None:
        try:
            await asyncio.sleep(max(1, int(max_sec)))
            logger.info(f"⏰ Достигнут лимит --max-runtime-sec={max_sec} сек. Штатное завершение ноды...")
            self.request_stop()
        except asyncio.CancelledError:
            pass

    async def run(self) -> None:
        if httpx is None:
            raise RuntimeError("httpx не установлен! Выполните: pip install httpx")
        self.stop_event.clear()
        self.rotator.refresh_tunnels()
        workers_count = max(1, int(self.config.concurrent_workers))

        health_srv = HealthHTTPServer(self.config.health_port, self.config.node_id, self.config.engine)
        await health_srv.start()

        timer_task: Optional[asyncio.Task] = None
        if self.config.max_runtime_sec > 0:
            timer_task = asyncio.create_task(self._max_runtime_guard(self.config.max_runtime_sec))

        async with httpx.AsyncClient(follow_redirects=True) as client:
            self._tasks = [asyncio.create_task(self._worker_loop(i, client), name=f"w_{i}") for i in range(workers_count)]
            try:
                await asyncio.gather(*self._tasks, return_exceptions=True)
            except asyncio.CancelledError:
                pass
            finally:
                if timer_task and not timer_task.done():
                    timer_task.cancel()
                for t in self._tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*self._tasks, return_exceptions=True)
                self._tasks.clear()
                await health_srv.close()


# =====================================================================
# 7. ONE-CLICK INSTALLER & PORTABLE ZIP ARCHIVE BUILDER
# =====================================================================

def run_install_all_engines() -> None:
    steps = [
        ("Базовые библиотеки + свежий curl_cffi", [sys.executable, "-m", "pip", "install", "-U", "curl_cffi", "httpx", "beautifulsoup4"]),
        ("Установка Patchright (Undetected Chrome)", [sys.executable, "-m", "pip", "install", "-U", "patchright"]),
        ("Загрузка браузера для Patchright (chromium)", [sys.executable, "-m", "patchright", "install", "chromium"]),
        ("Установка Camoufox (Anti-Detect Firefox)", [sys.executable, "-m", "pip", "install", "-U", "camoufox[geoip]"]),
        ("Загрузка бинарника Firefox для Camoufox", [sys.executable, "-m", "camoufox", "fetch"]),
    ]
    logger.info("🔧 Начинаем полную установку всех 4 движков (это займёт 2–4 минуты)...")
    for title, cmd in steps:
        logger.info(f"📦 Шаг: {title}...")
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, creationflags=CREATE_NO_WINDOW)
            if proc.returncode == 0:
                logger.info(f"   ✅ Готово: {title}")
            else:
                err_tail = (proc.stderr or proc.stdout or "").strip()[-300:]
                logger.warning(f"   ⚠️ Шаг '{title}' завершился с кодом {proc.returncode}: {err_tail}")
        except Exception as exc:
            logger.error(f"   ❌ Ошибка шага '{title}': {exc}")
    logger.info("🎉 Установка завершена! ПЕРЕЗАПУСТИТЕ программу, чтобы подхватить новые движки.")


def build_portable_zip(output_zip: str = "avito_monitor_v4_final.zip") -> str:
    script_path = os.path.abspath(__file__)
    script_name = os.path.basename(script_path)
    out_abs = os.path.abspath(output_zip)

    install_bat = f"@echo off\r\nchcp 65001 >nul\r\npython \"{script_name}\" --install\r\npause\r\n"
    run_gui_bat = f"@echo off\r\nchcp 65001 >nul\r\nstart \"\" pythonw \"{script_name}\"\r\nif errorlevel 1 python \"{script_name}\"\r\n"
    run_console_bat = f"@echo off\r\nchcp 65001 >nul\r\npython \"{script_name}\"\r\npause\r\n"
    benchmark_bat = f"@echo off\r\nchcp 65001 >nul\r\npython \"{script_name}\" --benchmark \"https://www.avito.ru/moskva/telefony?s=104\"\r\npause\r\n"
    cli_bat = f"@echo off\r\nchcp 65001 >nul\r\npython \"{script_name}\" --cli\r\npause\r\n"
    readme_txt = (
        "AVITO MONITOR v4.5 FINAL — 4 ДВИЖКА В ОДНОМ СКРИПТЕ\n"
        "Новое в v4.5 FINAL:\n"
        "• Авто-закрытие браузера-донора сразу после снятия cookies + зачистка зависших процессов.\n"
        "• Режим окна 'background' (Camoufox нативный C++ headless / Patchright за экраном + возврат фокуса ОС).\n"
        "• Анти-спам: отсечение 'Объявлений в других городах' / 'Похожих', проверка тихих редиректов,\n"
        "  отключены фейковые системные алерты diag_empty в чат.\n"
        "• Поддержка 423 / Qrator / 439 и синхронизация TLS-семейства curl_cffi с донором.\n"
        "• Готов к облакам и Termux: --cli, --health-port 8000, --max-runtime-sec 240, все настройки через ENV.\n"
    )

    with zipfile.ZipFile(out_abs, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(script_path, arcname=script_name)
        zf.writestr("1_INSTALL_ALL.bat", install_bat.encode("utf-8"))
        zf.writestr("2_RUN_GUI.bat", run_gui_bat.encode("utf-8"))
        zf.writestr("2_RUN_GUI_WITH_CONSOLE.bat", run_console_bat.encode("utf-8"))
        zf.writestr("3_BENCHMARK_ALL_4.bat", benchmark_bat.encode("utf-8"))
        zf.writestr("4_RUN_CLI_HEADLESS.bat", cli_bat.encode("utf-8"))
        zf.writestr("README.txt", readme_txt.encode("utf-8"))
        # Сохраняем чистый шаблон конфига без утечки токенов в архив
        tmpl = asdict(NodeConfig())
        zf.writestr("node_config.example.json", json.dumps(tmpl, indent=2, ensure_ascii=False).encode("utf-8"))

    return out_abs


# =====================================================================
# 8. DARK GUI CONSOLE (v4.5 FINAL — CLEAN SHUTDOWN + LOG CAP)
# =====================================================================

log_queue: "queue.Queue[str]" = queue.Queue()


class GUIHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        log_queue.put(self.format(record))


def launch_gui() -> None:
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext, ttk

    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)
    _fmt = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
    if not any(isinstance(h, GUIHandler) for h in root_logger.handlers):
        gh = GUIHandler()
        gh.setFormatter(_fmt)
        root_logger.addHandler(gh)

    class ClientApp:
        def __init__(self, root: tk.Tk) -> None:
            self.root = root
            self.config = NodeConfig.load(CONFIG_FILE)
            self.is_running = False
            self.loop: Optional[asyncio.AbstractEventLoop] = None
            self.runner: Optional[NodeRunner] = None
            self.worker_thread: Optional[threading.Thread] = None

            self.root.title("Авито Мониторинг v4.5 FINAL — [cURL + Camoufox + Patchright + Obscura]")
            self.root.geometry("980x840")
            self.root.configure(bg="#121214")
            self.root.minsize(880, 700)

            self.style = ttk.Style()
            self.style.theme_use("clam")
            self.style.configure("TNotebook", background="#121214", borderwidth=0)
            self.style.configure(
                "TNotebook.Tab",
                background="#1C1C1E",
                foreground="#8E8E93",
                borderwidth=0,
                font=("Segoe UI", 9, "bold"),
                padding=[12, 6],
            )
            self.style.map("TNotebook.Tab", background=[("selected", "#2C2C2E")], foreground=[("selected", "#10B981")])
            self.style.configure(
                "Dark.TCombobox",
                fieldbackground="#2C2C2E",
                background="#2C2C2E",
                foreground="#F3F4F6",
                arrowcolor="#10B981",
            )

            # 1. Top Bar
            top_bar = tk.Frame(root, bg="#0A0A0C", height=38)
            top_bar.pack(fill=tk.X)

            tk.Label(
                top_bar,
                text=" ░▒▓ AVITO NODE v4.5 FINAL ▓▒░ ",
                bg="#0A0A0C",
                fg="#10B981",
                font=("Consolas", 10, "bold"),
            ).pack(side=tk.LEFT, padx=10, pady=6)

            statuses = get_installed_engines_status(self.config)
            for label, key in [("cURL", "curl_cffi"), ("Camoufox", "camoufox"), ("Patchright", "patchright"), ("Obscura", "obscura")]:
                ok, _ = statuses[key]
                tk.Label(
                    top_bar,
                    text=f" {'✓' if ok else '✗'} {label} ",
                    bg="#064E3B" if ok else "#451A03",
                    fg="#34D399" if ok else "#FBBF24",
                    font=("Consolas", 8, "bold"),
                    padx=6,
                    pady=2,
                ).pack(side=tk.LEFT, padx=3, pady=6)

            self.anim_canvas = tk.Canvas(top_bar, width=110, height=24, bg="#0A0A0C", highlightthickness=0)
            self.anim_canvas.pack(side=tk.RIGHT, padx=12, pady=6)
            self.wave_phase = 0.0

            # 2. Control Panel
            ctrl = tk.Frame(root, bg="#121214")
            ctrl.pack(fill=tk.X, padx=14, pady=8)

            self.canvas_status = tk.Canvas(ctrl, width=14, height=14, bg="#121214", highlightthickness=0)
            self.canvas_status.pack(side=tk.LEFT, padx=(4, 8))
            self.draw_status_light("#EF4444")

            self.lbl_status_text = tk.Label(ctrl, text="Статус: Нода Остановлена", bg="#121214", fg="#EF4444", font=("Segoe UI", 10, "bold"))
            self.lbl_status_text.pack(side=tk.LEFT)

            self.btn_stop = tk.Button(
                ctrl, text="🛑 ОСТАНОВИТЬ", command=self.stop_node, state=tk.DISABLED,
                bg="#4B5563", fg="white", relief=tk.FLAT, activebackground="#DC2626", font=("Segoe UI", 9, "bold"), padx=14, pady=6, cursor="hand2"
            )
            self.btn_stop.pack(side=tk.RIGHT, padx=4)

            self.btn_start = tk.Button(
                ctrl, text="🟢 ЗАПУСТИТЬ НОДУ", command=self.start_node,
                bg="#10B981", fg="white", relief=tk.FLAT, activebackground="#059669", font=("Segoe UI", 9, "bold"), padx=14, pady=6, cursor="hand2"
            )
            self.btn_start.pack(side=tk.RIGHT, padx=4)

            self.btn_save = tk.Button(
                ctrl, text="💾 СОХРАНИТЬ", command=self.save_settings_clicked,
                bg="#2C2C2E", fg="#F3F4F6", relief=tk.FLAT, activebackground="#3F3F46", font=("Segoe UI", 9, "bold"), padx=10, pady=6, cursor="hand2"
            )
            self.btn_save.pack(side=tk.RIGHT, padx=4)

            self.btn_zip = tk.Button(
                ctrl, text="📦 ZIP", command=self.export_zip_clicked,
                bg="#3730A3", fg="white", relief=tk.FLAT, activebackground="#4338CA", font=("Segoe UI", 9, "bold"), padx=10, pady=6, cursor="hand2"
            )
            self.btn_zip.pack(side=tk.RIGHT, padx=4)

            # 3. Main Paned Layout
            self.pane = tk.PanedWindow(root, orient=tk.VERTICAL, bg="#121214", bd=0, sashwidth=6, sashpad=2)
            self.pane.pack(fill=tk.BOTH, expand=True, padx=14, pady=(0, 14))

            settings_box = tk.Frame(self.pane, bg="#121214")
            self.pane.add(settings_box, height=405, minsize=290)
            term_box = tk.Frame(self.pane, bg="#121214")
            self.pane.add(term_box, height=300, minsize=170)

            self.notebook = ttk.Notebook(settings_box)
            self.notebook.pack(fill=tk.BOTH, expand=True)

            tab_eng = tk.Frame(self.notebook, bg="#1C1C1E", padx=14, pady=10)
            tab_srv = tk.Frame(self.notebook, bg="#1C1C1E", padx=14, pady=10)
            tab_scr = tk.Frame(self.notebook, bg="#1C1C1E", padx=14, pady=10)
            tab_prx = tk.Frame(self.notebook, bg="#1C1C1E", padx=14, pady=10)
            tab_vpn = tk.Frame(self.notebook, bg="#1C1C1E", padx=14, pady=10)

            self.notebook.add(tab_eng, text=" 🚀 Движки & Тест ")
            self.notebook.add(tab_srv, text=" 🌐 Сервер ")
            self.notebook.add(tab_scr, text=" ⚙️ Парсинг ")
            self.notebook.add(tab_prx, text=" 🔌 Прокси ")
            self.notebook.add(tab_vpn, text=" 🛡️ VPN ")

            # --- TAB 1: ENGINES & BENCHMARK ---
            tk.Label(tab_eng, text="Основной движок:", bg="#1C1C1E", fg="#9CA3AF", font=("Segoe UI", 9, "bold")).grid(row=0, column=0, sticky=tk.W, padx=6, pady=5)
            self.cmb_engine = ttk.Combobox(
                tab_eng,
                values=["auto_smart", "curl_hybrid", "curl_cffi", "camoufox", "patchright", "obscura_cdp", "obscura_cli"],
                state="readonly", style="Dark.TCombobox", width=18,
            )
            self.cmb_engine.set(self.config.engine)
            self.cmb_engine.grid(row=0, column=1, sticky="ew", padx=6, pady=5)

            tk.Label(tab_eng, text="Браузер-донор (Hybrid):", bg="#1C1C1E", fg="#9CA3AF", font=("Segoe UI", 9, "bold")).grid(row=0, column=2, sticky=tk.W, padx=6, pady=5)
            self.cmb_donor = ttk.Combobox(
                tab_eng,
                values=["auto", "camoufox", "patchright", "obscura_cdp"],
                state="readonly", style="Dark.TCombobox", width=16,
            )
            self.cmb_donor.set(self.config.hybrid_donor)
            self.cmb_donor.grid(row=0, column=3, sticky="ew", padx=6, pady=5)

            tk.Label(tab_eng, text="Окно браузера:", bg="#1C1C1E", fg="#9CA3AF", font=("Segoe UI", 9, "bold")).grid(row=1, column=0, sticky=tk.W, padx=6, pady=5)
            self.cmb_window_mode = ttk.Combobox(
                tab_eng,
                values=["background", "headless", "visible"],
                state="readonly", style="Dark.TCombobox", width=18,
            )
            self.cmb_window_mode.set(self.config.effective_window_mode)
            self.cmb_window_mode.grid(row=1, column=1, sticky="ew", padx=6, pady=5)

            self.var_close_donor = tk.BooleanVar(value=self.config.hybrid_close_donor_after_use)
            tk.Checkbutton(
                tab_eng, text="🔒 Авто-закрывать браузер-донор сразу после снятия cookies",
                variable=self.var_close_donor, bg="#1C1C1E", fg="#34D399", selectcolor="#2C2C2E",
                activebackground="#1C1C1E", activeforeground="#10B981", font=("Segoe UI", 9, "bold"), bd=0, highlightthickness=0,
            ).grid(row=1, column=2, columnspan=2, sticky=tk.W, padx=6, pady=5)

            self.var_mobile_api = tk.BooleanVar(value=self.config.use_mobile_api_fallback)
            tk.Checkbutton(
                tab_eng, text="📱 Mobile API v13 резерв для cURL",
                variable=self.var_mobile_api, bg="#1C1C1E", fg="#F3F4F6", selectcolor="#2C2C2E",
                activebackground="#1C1C1E", activeforeground="#10B981", font=("Segoe UI", 9), bd=0, highlightthickness=0,
            ).grid(row=2, column=0, columnspan=2, sticky=tk.W, padx=6, pady=3)

            self.var_send_alerts = tk.BooleanVar(value=self.config.send_system_alerts_to_chat)
            tk.Checkbutton(
                tab_eng, text="🔔 Шлёт системные ошибки в чат (лучше ВЫКЛ — без спама!)",
                variable=self.var_send_alerts, bg="#1C1C1E", fg="#F59E0B", selectcolor="#2C2C2E",
                activebackground="#1C1C1E", activeforeground="#F59E0B", font=("Segoe UI", 9), bd=0, highlightthickness=0,
            ).grid(row=2, column=2, columnspan=2, sticky=tk.W, padx=6, pady=3)

            self.var_stealth = tk.BooleanVar(value=self.config.obscura_stealth)
            tk.Checkbutton(
                tab_eng, text="🦀 Obscura --stealth",
                variable=self.var_stealth, bg="#1C1C1E", fg="#F3F4F6", selectcolor="#2C2C2E",
                activebackground="#1C1C1E", activeforeground="#10B981", font=("Segoe UI", 9), bd=0, highlightthickness=0,
            ).grid(row=3, column=0, columnspan=2, sticky=tk.W, padx=6, pady=3)

            self.var_block_trackers = tk.BooleanVar(value=self.config.obscura_block_trackers)
            tk.Checkbutton(
                tab_eng, text="Блок трекеров Obscura (лучше ВЫКЛ)",
                variable=self.var_block_trackers, bg="#1C1C1E", fg="#9CA3AF", selectcolor="#2C2C2E",
                activebackground="#1C1C1E", activeforeground="#F59E0B", font=("Segoe UI", 8), bd=0, highlightthickness=0,
            ).grid(row=3, column=2, columnspan=2, sticky=tk.W, padx=6, pady=3)

            tk.Label(tab_eng, text="Путь к obscura.exe:", bg="#1C1C1E", fg="#9CA3AF", font=("Segoe UI", 9, "bold")).grid(row=4, column=0, sticky=tk.W, padx=6, pady=5)
            self.ent_obscura_bin = tk.Entry(tab_eng, bg="#2C2C2E", fg="#F3F4F6", insertbackground="#F3F4F6", bd=0, font=("Segoe UI", 9))
            self.ent_obscura_bin.insert(0, self.config.obscura_bin or (find_obscura_binary() or ""))
            self.ent_obscura_bin.grid(row=4, column=1, columnspan=2, sticky="ew", padx=6, pady=5, ipady=4, ipadx=4)
            tk.Button(
                tab_eng, text="Обзор...", command=self.browse_obscura_bin, bg="#2C2C2E", fg="#F3F4F6",
                activebackground="#4B5563", relief=tk.FLAT, font=("Segoe UI", 9, "bold"), padx=10, pady=4, cursor="hand2"
            ).grid(row=4, column=3, sticky="ew", padx=6, pady=5)

            tk.Label(tab_eng, text="🧪 ТЕСТОВЫЙ URL:", bg="#1C1C1E", fg="#10B981", font=("Segoe UI", 9, "bold")).grid(row=5, column=0, sticky=tk.W, padx=6, pady=(8, 4))
            self.ent_test_url = tk.Entry(tab_eng, bg="#2C2C2E", fg="#F3F4F6", insertbackground="#F3F4F6", bd=0, font=("Segoe UI", 10))
            self.ent_test_url.insert(0, "https://www.avito.ru/moskva/telefony?s=104")
            self.ent_test_url.grid(row=5, column=1, columnspan=3, sticky="ew", padx=6, pady=(8, 4), ipady=5, ipadx=5)

            btn_bar = tk.Frame(tab_eng, bg="#1C1C1E")
            btn_bar.grid(row=6, column=0, columnspan=4, sticky="ew", padx=6, pady=(8, 4))
            btn_bar.columnconfigure((0, 1, 2, 3), weight=1)

            self.btn_test_one = tk.Button(
                btn_bar, text="⚡ ТЕСТ ВЫБРАННОГО", command=self.trigger_url_test,
                bg="#2563EB", fg="white", activebackground="#1D4ED8", relief=tk.FLAT, font=("Segoe UI", 9, "bold"), pady=7, cursor="hand2"
            )
            self.btn_test_one.grid(row=0, column=0, sticky="ew", padx=3)

            self.btn_bench = tk.Button(
                btn_bar, text="🏆 ТЕСТ ВСЕХ ДВИЖКОВ", command=self.trigger_benchmark,
                bg="#7C3AED", fg="white", activebackground="#6D28D9", relief=tk.FLAT, font=("Segoe UI", 9, "bold"), pady=7, cursor="hand2"
            )
            self.btn_bench.grid(row=0, column=1, sticky="ew", padx=3)

            self.btn_cookies = tk.Button(
                btn_bar, text="🍪 ИМПОРТ COOKIES", command=self.open_cookie_import_dialog,
                bg="#D97706", fg="white", activebackground="#B45309", relief=tk.FLAT, font=("Segoe UI", 9, "bold"), pady=7, cursor="hand2"
            )
            self.btn_cookies.grid(row=0, column=2, sticky="ew", padx=3)

            self.btn_install = tk.Button(
                btn_bar, text="🔧 ДОУСТАНОВИТЬ ВСЁ", command=self.trigger_install_all,
                bg="#059669", fg="white", activebackground="#047857", relief=tk.FLAT, font=("Segoe UI", 9, "bold"), pady=7, cursor="hand2"
            )
            self.btn_install.grid(row=0, column=3, sticky="ew", padx=3)

            tab_eng.columnconfigure(1, weight=1)
            tab_eng.columnconfigure(3, weight=1)

            # --- TAB 2: SERVER ---
            self.ent_server_url = self.create_field(tab_srv, "URL Сервера:", 0, 0, self.config.server_url)
            self.ent_api_key = self.create_field(tab_srv, "API Secret Key:", 0, 2, self.config.api_secret_key, show="*")
            self.ent_node_id = self.create_field(tab_srv, "Node ID:", 1, 0, self.config.node_id)
            self.ent_hf_token = self.create_field(tab_srv, "HF Access Token:", 1, 2, self.config.hf_access_token, show="*")
            tab_srv.columnconfigure(1, weight=1)
            tab_srv.columnconfigure(3, weight=1)

            # --- TAB 3: SCRAPING ---
            self.ent_workers = self.create_slider(tab_scr, "Потоков (Workers):", 0, 0, 1, 6, self.config.concurrent_workers, 1)
            self.ent_max_ads = self.create_slider(tab_scr, "Лимит объявлений:", 0, 2, 5, 50, self.config.max_ads_limit, 1)
            self.ent_min_delay = self.create_slider(tab_scr, "Мин. задержка (сек):", 1, 0, 1.0, 30.0, self.config.min_delay, 0.5)
            self.ent_max_delay = self.create_slider(tab_scr, "Макс. задержка (сек):", 1, 2, 2.0, 60.0, self.config.max_delay, 0.5)
            self.ent_timeout = self.create_slider(tab_scr, "Таймаут (сек):", 2, 0, 10, 90, self.config.request_timeout, 1)
            self.ent_pow_wait = self.create_slider(tab_scr, "Ждать 439 PoW (сек):", 2, 2, 10, 60, self.config.pow_wait_timeout, 1)

            self.var_warmup = tk.BooleanVar(value=self.config.enable_warmup)
            tk.Checkbutton(
                tab_scr, text="Прогревать главную avito.ru перед первым запросом (обычно лучше ВЫКЛ)",
                variable=self.var_warmup, bg="#1C1C1E", fg="#F3F4F6", selectcolor="#2C2C2E",
                activebackground="#1C1C1E", activeforeground="#10B981", font=("Segoe UI", 9), bd=0, highlightthickness=0,
            ).grid(row=3, column=0, columnspan=4, sticky=tk.W, padx=8, pady=8)
            tab_scr.columnconfigure(1, weight=1)
            tab_scr.columnconfigure(3, weight=1)

            # --- TAB 4: PROXIES ---
            tk.Label(tab_prx, text="API смены IP прокси:", bg="#1C1C1E", fg="#9CA3AF", font=("Segoe UI", 9, "bold")).grid(row=0, column=0, sticky=tk.W, padx=8, pady=6)
            self.ent_rotation_url = tk.Entry(tab_prx, bg="#2C2C2E", fg="#F3F4F6", insertbackground="#F3F4F6", bd=0, font=("Segoe UI", 10))
            self.ent_rotation_url.insert(0, self.config.proxy_rotation_url)
            self.ent_rotation_url.grid(row=0, column=1, columnspan=3, sticky="ew", padx=8, pady=6, ipady=4, ipadx=4)

            tk.Label(
                tab_prx,
                text="Список прокси (1 на строку;\nформаты: ip:port:user:pass\nили http://user:pass@ip:port\nили socks5://...):",
                bg="#1C1C1E", fg="#9CA3AF", font=("Segoe UI", 8, "bold"), justify=tk.LEFT,
            ).grid(row=1, column=0, sticky=tk.NW, padx=8, pady=8)
            self.txt_proxies = scrolledtext.ScrolledText(tab_prx, bg="#2C2C2E", fg="#F3F4F6", insertbackground="#F3F4F6", bd=0, font=("Consolas", 9))
            self.txt_proxies.insert(tk.END, "\n".join(self.config.proxies))
            self.txt_proxies.grid(row=1, column=1, columnspan=3, sticky="nsew", padx=8, pady=8)
            tab_prx.columnconfigure(1, weight=1)
            tab_prx.rowconfigure(1, weight=1)

            # --- TAB 5: VPN ---
            self.var_vpn_rotation = tk.BooleanVar(value=self.config.use_vpn_rotation)
            tk.Checkbutton(
                tab_vpn, text="Включить авторотацию VPN (AmneziaWG / WireGuard) при блокировках",
                variable=self.var_vpn_rotation, bg="#1C1C1E", fg="#F3F4F6", selectcolor="#2C2C2E",
                activebackground="#1C1C1E", activeforeground="#10B981", font=("Segoe UI", 9, "bold"), bd=0, highlightthickness=0,
            ).grid(row=0, column=0, columnspan=3, sticky=tk.W, padx=8, pady=6)

            tk.Label(tab_vpn, text="Папка с .conf/.awg:", bg="#1C1C1E", fg="#9CA3AF", font=("Segoe UI", 9, "bold")).grid(row=1, column=0, sticky=tk.W, padx=8, pady=6)
            self.ent_vpn_dir = tk.Entry(tab_vpn, bg="#2C2C2E", fg="#F3F4F6", insertbackground="#F3F4F6", bd=0, font=("Segoe UI", 10))
            self.ent_vpn_dir.insert(0, self.config.vpn_config_dir or "")
            self.ent_vpn_dir.grid(row=1, column=1, sticky="ew", padx=8, pady=6, ipady=4, ipadx=4)
            tk.Button(tab_vpn, text="Обзор...", command=self.browse_vpn_dir, bg="#2C2C2E", fg="#F3F4F6", relief=tk.FLAT, padx=10, cursor="hand2").grid(row=1, column=2, sticky="e", padx=8, pady=6)

            tk.Label(tab_vpn, text="Имена туннелей:", bg="#1C1C1E", fg="#9CA3AF", font=("Segoe UI", 9, "bold")).grid(row=2, column=0, sticky=tk.NW, padx=8, pady=6)
            self.txt_vpn_tunnels = scrolledtext.ScrolledText(tab_vpn, height=5, bg="#2C2C2E", fg="#F3F4F6", insertbackground="#F3F4F6", bd=0, font=("Consolas", 9))
            self.txt_vpn_tunnels.insert(tk.END, "\n".join(self.config.vpn_tunnels))
            self.txt_vpn_tunnels.grid(row=2, column=1, columnspan=2, sticky="nsew", padx=8, pady=6)

            tk.Button(
                tab_vpn, text="⚡ ТЕСТ ПЕРЕКЛЮЧЕНИЯ VPN", command=self.trigger_manual_vpn_test,
                bg="#2563EB", fg="white", relief=tk.FLAT, font=("Segoe UI", 9, "bold"), pady=6, cursor="hand2"
            ).grid(row=3, column=0, columnspan=3, sticky="ew", padx=8, pady=8)
            tab_vpn.columnconfigure(1, weight=1)
            tab_vpn.rowconfigure(2, weight=1)

            # --- LOG TERMINAL ---
            log_frame = tk.Frame(term_box, bg="#1C1C1E", padx=10, pady=8)
            log_frame.pack(fill=tk.BOTH, expand=True)
            hdr = tk.Frame(log_frame, bg="#1C1C1E")
            hdr.pack(fill=tk.X, pady=(0, 4))
            tk.Label(hdr, text="📟 ТЕРМИНАЛ ЛОГОВ v4.5 FINAL", bg="#1C1C1E", fg="#9CA3AF", font=("Segoe UI", 9, "bold")).pack(side=tk.LEFT)
            tk.Button(hdr, text="Очистить", command=lambda: self.log_area.delete("1.0", tk.END), bg="#2C2C2E", fg="#9CA3AF", relief=tk.FLAT, font=("Segoe UI", 8), padx=8).pack(side=tk.RIGHT)

            self.log_area = scrolledtext.ScrolledText(log_frame, bg="#0F0F11", fg="#34C759", insertbackground="white", font=("Consolas", 9), bd=0, highlightthickness=0)
            self.log_area.pack(fill=tk.BOTH, expand=True)

            self.root.after(100, self.update_logs)
            self.root.after(100, self.update_wave)

            logger.info("🚀 Avito Monitor v4.5 FINAL готов! Окно браузера: background (фокус ОС не перехватывается, донор закрывается сам).")

        def create_field(self, parent, label_text, row, col, default_val, width=24, show=None):
            tk.Label(parent, text=label_text, bg="#1C1C1E", fg="#9CA3AF", font=("Segoe UI", 9, "bold")).grid(row=row, column=col, sticky=tk.W, padx=8, pady=8)
            ent = tk.Entry(parent, width=width, bg="#2C2C2E", fg="#F3F4F6", insertbackground="#F3F4F6", bd=0, font=("Segoe UI", 10), show=show)
            ent.insert(0, str(default_val))
            ent.grid(row=row, column=col + 1, padx=8, pady=8, sticky="ew", ipady=4, ipadx=4)
            return ent

        def create_slider(self, parent, label_text, row, col, from_, to, default_val, resolution=1):
            fr = tk.Frame(parent, bg="#1C1C1E")
            fr.grid(row=row, column=col, columnspan=2, padx=8, pady=5, sticky="ew")
            fr.columnconfigure(1, weight=1)
            tk.Label(fr, text=label_text, bg="#1C1C1E", fg="#9CA3AF", font=("Segoe UI", 9, "bold"), width=18, anchor="w").grid(row=0, column=0, sticky="w")
            val_var = tk.StringVar(value=f"{default_val}")
            scale = tk.Scale(
                fr, from_=from_, to=to, orient=tk.HORIZONTAL, bg="#1C1C1E", fg="#10B981", troughcolor="#2C2C2E",
                activebackground="#10B981", highlightthickness=0, bd=0, showvalue=False, resolution=resolution,
                command=lambda v: val_var.set(f"{int(float(v))}" if resolution == 1 else f"{float(v):.1f}"),
            )
            scale.set(default_val)
            scale.grid(row=0, column=1, sticky="ew", padx=8)
            tk.Label(fr, textvariable=val_var, bg="#2C2C2E", fg="#10B981", font=("Consolas", 10, "bold"), width=5).grid(row=0, column=2, sticky="e")
            return scale

        def browse_obscura_bin(self) -> None:
            path = filedialog.askopenfilename(title="Выберите obscura.exe / obscura")
            if path:
                self.ent_obscura_bin.delete(0, tk.END)
                self.ent_obscura_bin.insert(0, path)

        def browse_vpn_dir(self) -> None:
            folder = filedialog.askdirectory(title="Выберите папку с .conf/.awg")
            if folder:
                self.ent_vpn_dir.delete(0, tk.END)
                self.ent_vpn_dir.insert(0, folder)

        def read_config_from_ui(self) -> NodeConfig:
            min_d = float(self.ent_min_delay.get())
            max_d = float(self.ent_max_delay.get())
            if max_d < min_d:
                raise ValueError("Макс. задержка должна быть >= Мин. задержки!")
            proxies_raw = self.txt_proxies.get("1.0", tk.END).strip().splitlines()
            tunnels_raw = self.txt_vpn_tunnels.get("1.0", tk.END).strip().splitlines()
            win_mode = self.cmb_window_mode.get().strip() or "background"
            return NodeConfig(
                server_url=self.ent_server_url.get().strip(),
                api_secret_key=self.ent_api_key.get().strip(),
                hf_access_token=self.ent_hf_token.get().strip(),
                node_id=self.ent_node_id.get().strip() or "windows_node_1",
                concurrent_workers=max(1, int(self.ent_workers.get())),
                min_delay=min_d,
                max_delay=max_d,
                request_timeout=max(10, int(self.ent_timeout.get())),
                max_ads_limit=max(1, int(self.ent_max_ads.get())),
                enable_warmup=bool(self.var_warmup.get()),
                engine=self.cmb_engine.get().strip() or "auto_smart",
                hybrid_donor=self.cmb_donor.get().strip() or "auto",
                browser_window_mode=win_mode,
                browser_headless=(win_mode == "headless"),
                hybrid_close_donor_after_use=bool(self.var_close_donor.get()),
                pow_wait_timeout=max(10, int(self.ent_pow_wait.get())),
                use_mobile_api_fallback=bool(self.var_mobile_api.get()),
                send_system_alerts_to_chat=bool(self.var_send_alerts.get()),
                obscura_bin=self.ent_obscura_bin.get().strip(),
                obscura_stealth=bool(self.var_stealth.get()),
                obscura_block_trackers=bool(self.var_block_trackers.get()),
                proxies=[p.strip() for p in proxies_raw if p.strip()],
                proxy_rotation_url=self.ent_rotation_url.get().strip(),
                use_vpn_rotation=bool(self.var_vpn_rotation.get()),
                vpn_config_dir=self.ent_vpn_dir.get().strip() or None,
                vpn_tunnels=[t.strip() for t in tunnels_raw if t.strip()],
            )

        def save_settings_clicked(self) -> None:
            try:
                cfg = self.read_config_from_ui()
                cfg.save(CONFIG_FILE)
                self.config = cfg
                logger.info(f"💾 Настройки сохранены в {CONFIG_FILE}")
            except Exception as exc:
                messagebox.showerror("Ошибка настроек", str(exc))

        def export_zip_clicked(self) -> None:
            try:
                cfg = self.read_config_from_ui()
                cfg.save(CONFIG_FILE)
                out = build_portable_zip("avito_monitor_v4_final.zip")
                logger.info(f"📦 Готовый ZIP-архив собран: {out}")
                messagebox.showinfo("ZIP собран!", f"Архив успешно создан:\n{out}")
            except Exception as exc:
                messagebox.showerror("Ошибка сборки ZIP", str(exc))

        def open_cookie_import_dialog(self) -> None:
            win = tk.Toplevel(self.root)
            win.title("🍪 Импорт Cookies с Авито")
            win.geometry("620x400")
            win.configure(bg="#1C1C1E")

            tk.Label(
                win,
                text=(
                    "Вставьте cookies с открытого avito.ru в любом формате:\n"
                    "• JSON из расширения Cookie-Editor / EditThisCookie\n"
                    "• Строка заголовка 'Cookie: ...' из DevTools -> Network\n"
                    "• Содержимое cookies.txt (Netscape)"
                ),
                bg="#1C1C1E", fg="#D1D5DB", font=("Segoe UI", 9), justify=tk.LEFT,
            ).pack(anchor=tk.W, padx=12, pady=10)

            txt = scrolledtext.ScrolledText(win, bg="#2C2C2E", fg="#F3F4F6", insertbackground="white", font=("Consolas", 9))
            txt.pack(fill=tk.BOTH, expand=True, padx=12, pady=6)

            def do_save():
                parsed = parse_cookies_text(txt.get("1.0", tk.END))
                if not parsed:
                    messagebox.showwarning("Пусто", "Не удалось распознать cookies. Проверьте формат.")
                    return
                save_cookies_file(MANUAL_COOKIES_FILE, parsed, meta={"source": "manual_gui"})
                logger.info(f"🍪 Импортировано {len(parsed)} cookies в {MANUAL_COOKIES_FILE}!")
                win.destroy()

            def do_clear():
                if os.path.isfile(MANUAL_COOKIES_FILE):
                    os.remove(MANUAL_COOKIES_FILE)
                logger.info("🧹 Ручные cookies удалены.")
                win.destroy()

            bf = tk.Frame(win, bg="#1C1C1E")
            bf.pack(fill=tk.X, padx=12, pady=10)
            tk.Button(bf, text="✅ Сохранить cookies", command=do_save, bg="#10B981", fg="white", relief=tk.FLAT, font=("Segoe UI", 9, "bold"), padx=14, pady=6).pack(side=tk.RIGHT, padx=4)
            tk.Button(bf, text="🗑️ Очистить сохранённые", command=do_clear, bg="#DC2626", fg="white", relief=tk.FLAT, font=("Segoe UI", 9, "bold"), padx=12, pady=6).pack(side=tk.LEFT, padx=4)

        def trigger_install_all(self) -> None:
            if not messagebox.askyesno("Установка движков", "Установить/обновить curl_cffi, Patchright (+Chromium) и Camoufox (+Firefox)?\nЭто займёт 2-4 минуты."):
                return
            self.btn_install.configure(state=tk.DISABLED, text="⏳ Установка...")

            def _run():
                try:
                    run_install_all_engines()
                finally:
                    self.root.after(0, lambda: self.btn_install.configure(state=tk.NORMAL, text="🔧 ДОУСТАНОВИТЬ ВСЁ"))

            threading.Thread(target=_run, daemon=True).start()

        def trigger_url_test(self) -> None:
            url = self.ent_test_url.get().strip()
            if not url.startswith("http"):
                messagebox.showerror("Ошибка", "Введите ссылку http(s)://...")
                return
            try:
                cfg = self.read_config_from_ui()
            except Exception as exc:
                messagebox.showerror("Ошибка настроек", str(exc))
                return

            self.btn_test_one.configure(state=tk.DISABLED, text="⏳ Тест...")

            def _run():
                try:
                    logger.info(f"🧪 [Тест] Движок={cfg.engine} | Окно={cfg.effective_window_mode} | URL={url}")
                    rep = asyncio.run(test_single_url(cfg, url))
                    logger.info(
                        f"🧪 [Итог] {'✅ OK' if rep['ok'] else '❌ ПРОБЛЕМА'} | Движок: {rep['engine']} | "
                        f"HTTP {rep['status_code']} | {rep['elapsed_ms']}ms | Состояние: {rep['state']} ({rep['block_reason']})"
                    )
                    if rep["error"]:
                        logger.warning(f"   Детали ошибки: {rep['error'][:240]}")
                    logger.info(f"   Заголовок: {rep['page_title']} | Парсер: {rep['parser_used']} | Объявлений: {rep['ads_count']}")
                    for idx, ad in enumerate(rep["ads"][:5], 1):
                        logger.info(f"   {idx}. [{ad['price']}] {ad['title']} -> {ad['url']}")
                except Exception as exc:
                    logger.error(f"❌ [Тест] Сбой: {exc}")
                finally:
                    self.root.after(0, lambda: self.btn_test_one.configure(state=tk.NORMAL, text="⚡ ТЕСТ ВЫБРАННОГО"))

            threading.Thread(target=_run, daemon=True).start()

        def trigger_benchmark(self) -> None:
            url = self.ent_test_url.get().strip()
            if not url.startswith("http"):
                messagebox.showerror("Ошибка", "Введите ссылку http(s)://...")
                return
            try:
                cfg = self.read_config_from_ui()
            except Exception as exc:
                messagebox.showerror("Ошибка настроек", str(exc))
                return

            self.btn_bench.configure(state=tk.DISABLED, text="⏳ Бенчмарк...")

            def _run():
                try:
                    asyncio.run(benchmark_all_engines(cfg, url))
                except Exception as exc:
                    logger.error(f"❌ Бенчмарк упал: {exc}")
                finally:
                    self.root.after(0, lambda: self.btn_bench.configure(state=tk.NORMAL, text="🏆 ТЕСТ ВСЕХ ДВИЖКОВ"))

            threading.Thread(target=_run, daemon=True).start()

        def trigger_manual_vpn_test(self) -> None:
            try:
                cfg = self.read_config_from_ui()
                cfg.use_vpn_rotation = True
            except Exception as exc:
                messagebox.showerror("Ошибка", str(exc))
                return

            def _run():
                rotator = NetworkRotator(cfg, min_rotation_interval=0.0)
                ok = asyncio.run(rotator.rotate_if_enabled())
                logger.info("✅ [VPN Тест] Переключение выполнено." if ok else "❌ [VPN Тест] Переключение не удалось.")

            threading.Thread(target=_run, daemon=True).start()

        def start_node(self) -> None:
            try:
                cfg = self.read_config_from_ui()
                cfg.save(CONFIG_FILE)
                self.config = cfg
            except Exception as exc:
                messagebox.showerror("Ошибка настроек", str(exc))
                return

            self.btn_start.configure(state=tk.DISABLED, bg="#4B5563")
            self.btn_stop.configure(state=tk.NORMAL, bg="#EF4444")
            self.draw_status_light("#10B981")
            self.lbl_status_text.configure(text=f"Статус: Активна ({cfg.engine})", fg="#10B981")

            self.is_running = True
            self.worker_thread = threading.Thread(target=self._run_loop_thread, args=(cfg,), daemon=True)
            self.worker_thread.start()

        def _run_loop_thread(self, cfg: NodeConfig) -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self.loop = loop
            self.runner = NodeRunner(cfg)
            try:
                logger.info(f"🚀 Запуск ноды v4.5 FINAL (движок={cfg.engine}, окно={cfg.effective_window_mode})...")
                loop.run_until_complete(self.runner.run())
            except Exception as exc:
                logger.error(f"❌ Ошибка цикла ноды: {exc}")
            finally:
                try:
                    loop.close()
                except Exception:
                    pass
                self.loop = None
                self.runner = None
                self.is_running = False
                try:
                    self.root.after(0, self._set_stopped_ui)
                except Exception:
                    pass

        def stop_node(self) -> None:
            logger.info("🛑 Остановка ноды и закрытие всех браузеров...")
            self.btn_stop.configure(state=tk.DISABLED, bg="#4B5563")
            if self.loop and self.runner and not self.loop.is_closed():
                self.loop.call_soon_threadsafe(self.runner.request_stop)

        def _set_stopped_ui(self) -> None:
            self.btn_start.configure(state=tk.NORMAL, bg="#10B981")
            self.btn_stop.configure(state=tk.DISABLED, bg="#4B5563")
            self.draw_status_light("#EF4444")
            self.lbl_status_text.configure(text="Статус: Нода Остановлена", fg="#EF4444")

        def draw_status_light(self, color: str) -> None:
            self.canvas_status.delete("all")
            self.canvas_status.create_oval(1, 1, 13, 13, fill=color, outline="")

        def update_wave(self) -> None:
            self.anim_canvas.delete("wave")
            w, h = 110, 24
            mid = h // 2
            if self.is_running:
                self.wave_phase += 0.25
                pts = [(x, mid + int((h // 2.5) * math.sin(x * 0.12 - self.wave_phase))) for x in range(0, w, 3)]
                for i in range(len(pts) - 1):
                    self.anim_canvas.create_line(pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1], fill="#10B981", width=2, tags="wave")
            else:
                pts = [(x, mid + random.randint(-1, 1)) for x in range(0, w, 5)]
                for i in range(len(pts) - 1):
                    self.anim_canvas.create_line(pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1], fill="#EF4444", width=1.5, tags="wave")
            self.root.after(100, self.update_wave)

        def update_logs(self) -> None:
            inserted = False
            while not log_queue.empty():
                try:
                    self.log_area.insert(tk.END, log_queue.get_nowait() + "\n")
                    inserted = True
                except queue.Empty:
                    break
            if inserted:
                # Ограничиваем буфер логов (1500 строк), чтобы при работе 24/7 не текла память
                lines = int(self.log_area.index("end-1c").split(".")[0])
                if lines > 1500:
                    self.log_area.delete("1.0", f"{lines - 1200}.0")
                self.log_area.see(tk.END)
            self.root.after(120, self.update_logs)

    root = tk.Tk()
    app = ClientApp(root)

    def on_close() -> None:
        app.stop_node()
        # Ждём корректного закрытия всех браузеров до 4 секунд (не рубим через 300мс!)
        def _finish_close():
            if app.worker_thread and app.worker_thread.is_alive():
                app.worker_thread.join(timeout=4.0)
            _atexit_cleanup_all_profiles()
            try:
                root.after(0, root.destroy)
            except Exception:
                pass

        threading.Thread(target=_finish_close, daemon=True).start()

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.mainloop()


# =====================================================================
# ENTRYPOINT (CLI & GUI)
# =====================================================================

def maybe_elevate_windows(cfg: NodeConfig) -> None:
    if not IS_WINDOWS:
        return
    if ("--admin" not in sys.argv) and (not cfg.use_vpn_rotation):
        return
    try:
        import ctypes
        if not ctypes.windll.shell32.IsUserAnAdmin():
            params = subprocess.list2cmdline(sys.argv)
            ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, params, None, 1)
            sys.exit(0)
    except Exception:
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Avito Monitor v4.5 FINAL — Multi-Engine Node")
    parser.add_argument("--cli", action="store_true", help="Запуск без GUI (VPS / Docker / Termux)")
    parser.add_argument("--engine", type=str, default=None, help="Переопределить движок")
    parser.add_argument("--window-mode", type=str, choices=("background", "headless", "visible"), default=None, help="Режим окна браузера")
    parser.add_argument("--health-port", type=int, default=None, help="Порт HTTP /health сервера (для Web-хостингов)")
    parser.add_argument("--max-runtime-sec", type=int, default=None, help="Автовыход через N сек (для GitHub Actions cron)")
    parser.add_argument("--test-url", type=str, default=None, help="Проверить один URL и выйти")
    parser.add_argument("--benchmark", nargs="?", const="https://www.avito.ru/moskva/telefony?s=104", default=None, help="Прогнать все движки на одном URL")
    parser.add_argument("--install", action="store_true", help="Установить curl_cffi, Patchright и Camoufox")
    parser.add_argument("--make-zip", action="store_true", help="Собрать переносимый ZIP-архив")
    parser.add_argument("--admin", action="store_true", help="Запросить права администратора Windows (для VPN)")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

    if args.install:
        run_install_all_engines()
        return

    if args.make_zip:
        out = build_portable_zip()
        print(f"ZIP создан: {out}")
        return

    cfg = NodeConfig.load(CONFIG_FILE)
    if args.engine:
        cfg.engine = args.engine
    if args.window_mode:
        cfg.browser_window_mode = args.window_mode
    if args.health_port is not None:
        cfg.health_port = args.health_port
    elif args.cli and cfg.health_port == 0 and os.getenv("PORT", "").isdigit():
        # Автоподхват переменной PORT от Railway / Render / Back4App / SnapDeploy
        cfg.health_port = int(os.environ["PORT"])
    if args.max_runtime_sec is not None:
        cfg.max_runtime_sec = args.max_runtime_sec

    if args.benchmark:
        asyncio.run(benchmark_all_engines(cfg, args.benchmark))
        return

    if args.test_url:
        rep = asyncio.run(test_single_url(cfg, args.test_url))
        print(json.dumps({k: v for k, v in rep.items() if k != "ads"}, ensure_ascii=False, indent=2))
        for i, ad in enumerate(rep["ads"][:5], 1):
            print(f"  {i}. [{ad['price']}] {ad['title']} -> {ad['url']}")
        return

    if args.cli:
        maybe_elevate_windows(cfg)
        runner = NodeRunner(cfg)
        try:
            asyncio.run(runner.run())
        except KeyboardInterrupt:
            runner.request_stop()
        finally:
            _atexit_cleanup_all_profiles()
        return

    maybe_elevate_windows(cfg)
    launch_gui()


if __name__ == "__main__":
    main()
