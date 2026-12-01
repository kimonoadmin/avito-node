#!/usr/bin/env python3
"""
Универсальный облачный раннер v2 (Multi-AWG + SOCKS5/HTTP чередование + мгновенный Failover).
Работает с avito_node_v4_ultimate.py без дополнительных правок ядра.

Как задавать несколько AWG-конфигов в Railway Variables:
  Вариант А (удобнее всего): отдельные переменные AWG_CONF_1, AWG_CONF_2, AWG_CONF_3...
                             (или AWG_CONF_B64_1, AWG_CONF_B64_2...)
  Вариант Б: вставить несколько [Interface] подряд в одну AWG_CONF (можно разделить строкой ---).

Внешние SOCKS5/HTTP прокси задаются как обычно в переменной PROXIES (через перенос строки или запятую).
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import ctypes
import gc
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import sys
import time
import urllib.parse
from dataclasses import dataclass, replace
from typing import Dict, List, Optional, Tuple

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


# =====================================================================
# ENV & MEMORY HELPERS
# =====================================================================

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
    out: List[str] = []
    seen = set()
    keep_local_dns = env_bool("KEEP_LOCAL_DNS", False)
    for p in parts:
        s = p.strip()
        if not s:
            continue
        if not keep_local_dns and s.lower().startswith("socks5://"):
            s = "socks5h://" + s[len("socks5://"):]
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out


def trim_linux_memory() -> None:
    """Возвращает освобождённую после парсинга HTML память в ОС (экономит RAM на Railway)."""
    gc.collect()
    if sys.platform.startswith("linux"):
        try:
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except Exception:
            pass


# =====================================================================
# MULTI-AWG CONFIG PARSER & PROCESS POOL MANAGER
# =====================================================================

def _natural_sort_key(text: str) -> Tuple[str, int, str]:
    m = re.search(r"(\d+)$", text)
    if m:
        return (text[: m.start()], int(m.group(1)), text)
    return (text, 0, text)


def _split_multi_conf_text(raw: str) -> List[str]:
    """Разрезает текст на отдельные .conf, если их вставили подряд в одну переменную."""
    if not raw or not raw.strip():
        return []
    text = raw.strip()
    if "\n" not in text and "\\n" in text:
        text = text.replace("\\n", "\n")

    # Сначала режем по разделителям --- или ===, затем по заголовкам [Interface]
    chunks: List[str] = []
    for block in re.split(r"(?m)^\s*[-=]{3,}\s*$", text):
        block = block.strip()
        if not block:
            continue
        sub_blocks = re.split(r"(?im)(?=^\s*\[Interface\]\s*$)", block)
        for sb in sub_blocks:
            sb = sb.strip()
            if "[interface]" in sb.lower() and "[peer]" in sb.lower():
                chunks.append(sb)
    return chunks


def read_all_awg_confs(max_tunnels: int = 8) -> List[Tuple[str, str]]:
    """
    Собирает все AWG/WG конфиги из:
      - AWG_CONF, AWG_CONF_1, AWG_CONF_2, ...
      - AWG_CONF_B64, AWG_CONF_B64_1, AWG_CONF_B64_2, ...
      - локальных файлов awg.conf, awg_1.conf, awg_2.conf ...
    Возвращает [(source_name, conf_text), ...] без дубликатов.
    """
    collected: List[Tuple[str, str]] = []
    seen_hashes = set()

    def _add_chunks(src_label: str, raw_text: str) -> None:
        parts = _split_multi_conf_text(raw_text)
        for idx, conf_txt in enumerate(parts, 1):
            digest = hashlib.sha256(conf_txt.encode("utf-8")).hexdigest()
            if digest in seen_hashes:
                continue
            seen_hashes.add(digest)
            lbl = src_label if len(parts) == 1 else f"{src_label}#{idx}"
            collected.append((lbl, conf_txt))

    # 1. Все переменные окружения AWG_CONF*
    env_keys = sorted(
        [k for k in os.environ.keys() if k == "AWG_CONF" or k.startswith("AWG_CONF_")],
        key=_natural_sort_key,
    )
    for k in env_keys:
        val = (os.getenv(k) or "").strip()
        if not val:
            continue
        if k == "AWG_CONF_B64" or k.startswith("AWG_CONF_B64_"):
            try:
                decoded = base64.b64decode(val).decode("utf-8", errors="replace").strip()
                _add_chunks(k, decoded)
            except Exception as exc:
                logger.error(f"❌ [AWG] Не удалось декодировать {k}: {exc}")
        else:
            _add_chunks(k, val)

    # 2. Локальные файлы awg*.conf (опционально)
    for folder in (".", "/app"):
        if not os.path.isdir(folder):
            continue
        for fname in sorted(os.listdir(folder), key=_natural_sort_key):
            if re.match(r"^awg(_\d+)?\.conf$", fname, re.IGNORECASE):
                fpath = os.path.join(folder, fname)
                try:
                    with open(fpath, "r", encoding="utf-8") as fh:
                        _add_chunks(fname, fh.read())
                except OSError:
                    pass

    if len(collected) > max_tunnels:
        logger.warning(
            f"⚠️ [AWG] Найдено {len(collected)} конфигов, но AWG_MAX_TUNNELS={max_tunnels} "
            f"(ограничение для экономии RAM). Запустим первые {max_tunnels}."
        )
        collected = collected[:max_tunnels]
    return collected


def _fix_cidr_addresses(value: str) -> str:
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


class AWGProxyInstance:
    """Один локальный userspace-туннель wireproxy на своём порту."""

    def __init__(self, idx: int, source_name: str, raw_conf: str, socks_port: int) -> None:
        self.idx = idx
        self.source_name = source_name
        self.raw_conf = raw_conf
        self.socks_port = int(socks_port)
        self.conf_path = f"/tmp/awg_wireproxy_{idx}.conf"
        self.proxy_url = f"socks5h://127.0.0.1:{self.socks_port}"
        self.active_mode: Optional[str] = None
        self.country_code: str = "?"
        self.external_ip: str = ""
        self._proc: Optional[asyncio.subprocess.Process] = None

    @property
    def label(self) -> str:
        cc = self.country_code if self.country_code and self.country_code != "?" else ""
        return f"awg#{self.idx}({cc})" if cc else f"awg#{self.idx}"

    def is_process_alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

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
                return False, err_txt or f"exit={self._proc.returncode}"
            try:
                _, writer = await asyncio.wait_for(
                    asyncio.open_connection("127.0.0.1", self.socks_port), timeout=0.5
                )
                writer.close()
                await writer.wait_closed()
                return True, ""
            except Exception:
                await asyncio.sleep(0.25)
        return False, f"порт 127.0.0.1:{self.socks_port} не открылся за {timeout_sec}с"

    async def _verify_tunnel_ip(self) -> Tuple[bool, str, str, str]:
        """Возвращает (ok, ip, country_code, summary)."""
        if not node.HAS_CURL_CFFI or node.CurlAsyncSession is None:
            return True, "", "?", "без проверки IP (нет curl_cffi)"
        proxies = {"http": self.proxy_url, "https": self.proxy_url}
        check_urls = ("https://ipwho.is/", "https://api.ipify.org?format=json")
        try:
            async with node.CurlAsyncSession(impersonate="chrome", proxies=proxies) as sess:
                for url in check_urls:
                    try:
                        resp = await sess.get(url, timeout=10)
                        if resp.status_code == 200 and resp.text:
                            data = json.loads(resp.text)
                            ip = str(data.get("ip") or "")
                            if ip:
                                cc = str(data.get("country_code") or "?")
                                isp = str((data.get("connection") or {}).get("isp") or data.get("org") or "")
                                info = f"{ip} ({cc}" + (f", {isp})" if isp else ")")
                                return True, ip, cc, info
                    except Exception:
                        continue
        except Exception as exc:
            return False, "", "?", str(exc)
        return False, "", "?", "нет ответа через туннель (handshake не прошёл)"

    async def start(self) -> bool:
        bin_path = shutil.which("wireproxy") or "/usr/local/bin/wireproxy"
        if not os.path.isfile(bin_path):
            logger.error("❌ [AWG] Бинарник wireproxy не найден! Проверьте Dockerfile.")
            return False

        is_warp = (WARP_PUBLIC_KEY in self.raw_conf) or ("172.16.0.2" in self.raw_conf)
        forced_mode = os.getenv("AWG_MODE", "auto").strip().lower()
        if forced_mode in ("full", "compat_awg2", "plain_wg"):
            modes = [forced_mode]
        elif is_warp:
            modes = ["plain_wg", "compat_awg2", "full"]
        else:
            modes = ["full", "compat_awg2", "plain_wg"]

        for mode in modes:
            await self.stop()
            conf_text = normalize_awg_conf(self.raw_conf, self.socks_port, mode=mode)
            with open(self.conf_path, "w", encoding="utf-8") as fh:
                fh.write(conf_text)

            self._proc = await asyncio.create_subprocess_exec(
                bin_path, "-c", self.conf_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

            port_ok, port_err = await self._wait_socks_port(timeout_sec=6.0)
            if not port_ok:
                logger.warning(f"⚠️ [AWG #{self.idx}/{self.source_name}] mode={mode} сбой старта: {port_err[:180]}")
                continue

            await asyncio.sleep(0.6)
            net_ok, ip, cc, summary = await self._verify_tunnel_ip()
            if net_ok:
                self.active_mode = mode
                self.external_ip = ip
                self.country_code = cc
                logger.info(
                    f"🌍 [AWG #{self.idx}/{self.source_name}] ПОДНЯТ ({mode}, порт {self.socks_port}) -> {summary}"
                )
                return True

            logger.warning(f"⚠️ [AWG #{self.idx}/{self.source_name}] mode={mode}: {summary}")

        await self.stop()
        logger.error(f"❌ [AWG #{self.idx}/{self.source_name}] Не удалось поднять туннель.")
        return False

    async def restart_fast(self) -> bool:
        """Быстрый перезапуск упавшего wireproxy в уже проверенном режиме."""
        bin_path = shutil.which("wireproxy") or "/usr/local/bin/wireproxy"
        if not os.path.isfile(bin_path) or not os.path.isfile(self.conf_path):
            return await self.start()
        await self.stop()
        self._proc = await asyncio.create_subprocess_exec(
            bin_path, "-c", self.conf_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        ok, _ = await self._wait_socks_port(timeout_sec=5.0)
        if ok:
            logger.info(f"♻️ [AWG #{self.idx}] Процесс wireproxy автоматически перезапущен на порту {self.socks_port}.")
        return ok

    async def stop(self) -> None:
        if self._proc is not None:
            try:
                if self._proc.returncode is None:
                    self._proc.terminate()
                    try:
                        await asyncio.wait_for(self._proc.wait(), timeout=2.5)
                    except asyncio.TimeoutError:
                        self._proc.kill()
                        await self._proc.wait()
            except Exception:
                pass
            self._proc = None


class MultiAWGManager:
    """Управляет пулом всех AWG-туннелей и следит за их живучестью."""

    def __init__(self, base_port: int = 25344, max_tunnels: int = 8) -> None:
        self.base_port = int(base_port)
        self.max_tunnels = max(1, int(max_tunnels))
        self.instances: List[AWGProxyInstance] = []

    async def start_all(self) -> List[Tuple[str, str]]:
        """Запускает все найденные AWG-конфиги. Возвращает [(label, socks5h_url), ...]."""
        raw_confs = read_all_awg_confs(max_tunnels=self.max_tunnels)
        if not raw_confs:
            return []

        logger.info(f"🛡️ [Multi-AWG] Найдено конфигов: {len(raw_confs)}. Поднимаем туннели...")
        ready: List[Tuple[str, str]] = []
        for i, (src_name, conf_txt) in enumerate(raw_confs, 1):
            inst = AWGProxyInstance(
                idx=i,
                source_name=src_name,
                raw_conf=conf_txt,
                socks_port=self.base_port + (i - 1),
            )
            if await inst.start():
                self.instances.append(inst)
                ready.append((inst.label, inst.proxy_url))

        logger.info(f"✅ [Multi-AWG] Активных туннелей: {len(ready)} из {len(raw_confs)}.")
        return ready

    async def watchdog_loop(self, stop_event: asyncio.Event) -> None:
        """Раз в 30 сек проверяет процессы wireproxy и перезапускает упавшие."""
        try:
            while not stop_event.is_set():
                await asyncio.sleep(30)
                for inst in list(self.instances):
                    if not inst.is_process_alive():
                        logger.warning(f"⚠️ [Multi-AWG] Туннель {inst.label} упал — перезапускаем...")
                        await inst.restart_fast()
        except asyncio.CancelledError:
            pass

    async def stop_all(self) -> None:
        for inst in self.instances:
            await inst.stop()
        self.instances.clear()


# =====================================================================
# FAST PRE-CHECK FOR EXTERNAL SOCKS5/HTTP PROXIES
# =====================================================================

async def check_proxy_tcp_alive(raw_proxy: str, timeout: float = 3.5) -> bool:
    norm, _ = node.normalize_proxy(raw_proxy)
    if not norm:
        return False
    parsed = urllib.parse.urlsplit(norm)
    host = parsed.hostname
    scheme = (parsed.scheme or "http").lower()
    port = parsed.port or (1080 if "socks" in scheme else 8080)
    if not host:
        return False
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
        writer.close()
        await writer.wait_closed()
        return True
    except Exception:
        return False


async def classify_external_proxies(raw_proxies: List[str]) -> Tuple[List[str], List[str]]:
    """За ~3.5 секунды параллельно делит внешние прокси на (живые_TCP, мёртвые_TCP)."""
    if not raw_proxies:
        return [], []
    if env_bool("SKIP_PROXY_PRECHECK", False):
        return raw_proxies, []

    logger.info(f"🔎 [ProxyCheck] Быстрая TCP-проверка {len(raw_proxies)} внешних прокси (3.5с)...")
    checks = await asyncio.gather(*(check_proxy_tcp_alive(p, timeout=3.5) for p in raw_proxies))
    alive = [p for p, ok in zip(raw_proxies, checks) if ok]
    dead = [p for p, ok in zip(raw_proxies, checks) if not ok]
    logger.info(f"📊 [ProxyCheck] Живых по TCP: {len(alive)} | Не отвечают (в резерв на кулдаун): {len(dead)}")
    return alive, dead


# =====================================================================
# SMART ALTERNATING FETCHER (AWG <-> SOCKS5 + INSTANT FAILOVER)
# =====================================================================

@dataclass
class ProxySlot:
    label: str
    pool_type: str        # "awg" | "socks"
    proxy_url: str
    fetcher: node.BaseFetcher
    cooldown_until: float = 0.0
    fail_count: int = 0
    ok_count: int = 0


class SmartAlternatingFetcher(node.BaseFetcher):
    """
    Умный мульти-пул прокси с чередованием AWG <-> SOCKS5 и мгновенным Failover:
      1. Чередует пулы на каждом запросе: awg#1 -> socks#1 -> awg#2 -> socks#2...
      2. Если SOCKS5 отвалился (таймаут/блок) — в ЭТУ ЖЕ секунду повторяет запрос через AWG!
      3. Если лёг/заблочился AWG — в ЭТУ ЖЕ секунду повторяет запрос через SOCKS5 (или другой AWG)!
      4. Каждый слот хранит свои отдельные cookies и свой TLS-профиль.
    """
    engine_name = "alternating_pool"

    def __init__(
        self,
        config: node.NodeConfig,
        worker_id: int,
        awg_entries: List[Tuple[str, str]],
        socks_alive: List[str],
        socks_dead: List[str],
        socks_timeout: int = 12,
        alternate_every_request: bool = True,
        max_failover_tries: int = 3,
        first_pool: str = "awg",
    ) -> None:
        self.config = config
        self.worker_id = worker_id
        self.alternate_every_request = alternate_every_request
        self.max_failover_tries = max(1, int(max_failover_tries))
        self.awg_slots: List[ProxySlot] = []
        self.socks_slots: List[ProxySlot] = []
        self._awg_idx = 0
        self._socks_idx = 0
        self._preferred_pool = "socks" if first_pool == "socks" else "awg"

        slot_uid = worker_id * 100
        # 1. Создаём слоты AWG
        for label, purl in awg_entries:
            slot_uid += 1
            f = node.create_specific_fetcher(config.engine, config, worker_id=slot_uid, proxy=purl)
            self.awg_slots.append(ProxySlot(label=label, pool_type="awg", proxy_url=purl, fetcher=f))

        # 2. Создаём слоты внешних SOCKS5/HTTP (с ускоренным таймаутом socks_timeout!)
        socks_cfg = replace(config, request_timeout=max(6, int(socks_timeout)))
        s_num = 0
        for purl in socks_alive:
            s_num += 1
            slot_uid += 1
            f = node.create_specific_fetcher(socks_cfg.engine, socks_cfg, worker_id=slot_uid, proxy=purl)
            self.socks_slots.append(ProxySlot(label=f"socks#{s_num}", pool_type="socks", proxy_url=purl, fetcher=f))

        # Мёртвые по стартовому TCP-чеку не выкидываем навсегда, а сажаем на кулдаун 5 мин
        dead_until = time.monotonic() + 300.0
        for purl in socks_dead:
            s_num += 1
            slot_uid += 1
            f = node.create_specific_fetcher(socks_cfg.engine, socks_cfg, worker_id=slot_uid, proxy=purl)
            self.socks_slots.append(
                ProxySlot(
                    label=f"socks#{s_num}",
                    pool_type="socks",
                    proxy_url=purl,
                    fetcher=f,
                    cooldown_until=dead_until,
                    fail_count=1,
                )
            )

        logger.info(
            f"🔀 [Поток #{worker_id}][AlternatingPool] Готов: AWG={len(self.awg_slots)}, "
            f"SOCKS5={len(self.socks_slots)} (живых={len(socks_alive)}), "
            f"чередование={'ВКЛ' if alternate_every_request else 'ВЫКЛ'}, "
            f"failover={self.max_failover_tries} попыт."
        )

    def _next_ready_from_pool(self, pool_type: str, exclude: set, now: float) -> Optional[ProxySlot]:
        slots = self.awg_slots if pool_type == "awg" else self.socks_slots
        if not slots:
            return None
        start_idx = self._awg_idx if pool_type == "awg" else self._socks_idx
        n = len(slots)
        for offset in range(n):
            idx = (start_idx + offset) % n
            slot = slots[idx]
            if slot.label in exclude:
                continue
            if slot.cooldown_until <= now:
                if pool_type == "awg":
                    self._awg_idx = (idx + 1) % n
                else:
                    self._socks_idx = (idx + 1) % n
                return slot
        return None

    def _build_candidate_order(self) -> List[ProxySlot]:
        """Строит чередующуюся очередь слотов для текущего запроса: Pool1 -> Pool2 -> Pool1 -> ..."""
        now = time.monotonic()
        total = len(self.awg_slots) + len(self.socks_slots)
        if total == 0:
            return []

        max_n = min(total, self.max_failover_tries)
        chosen: List[ProxySlot] = []
        chosen_labels = set()

        pool_order = ["awg", "socks"] if self._preferred_pool == "awg" else ["socks", "awg"]
        turn = 0
        # 1. Сначала берём готовые (не на кулдауне) слоты, чередуя AWG и SOCKS5!
        while len(chosen) < max_n:
            p1 = pool_order[turn % 2]
            p2 = pool_order[(turn + 1) % 2]
            slot = self._next_ready_from_pool(p1, chosen_labels, now) or self._next_ready_from_pool(p2, chosen_labels, now)
            if slot is None:
                break
            chosen.append(slot)
            chosen_labels.add(slot.label)
            turn += 1

        # 2. Если ВСЕ слоты сейчас на кулдауне — берём те, чей кулдаун истекает раньше всех (AWG в приоритете при равенстве)
        if not chosen:
            all_slots = self.awg_slots + self.socks_slots
            all_slots_sorted = sorted(all_slots, key=lambda s: (s.cooldown_until, 0 if s.pool_type == "awg" else 1))
            chosen = all_slots_sorted[:max_n]

        return chosen

    def _flip_preferred_pool(self, last_pool: str) -> None:
        if not self.alternate_every_request:
            return
        if self.awg_slots and self.socks_slots:
            self._preferred_pool = "socks" if last_pool == "awg" else "awg"

    async def fetch(self, url: str, is_fast: bool = False, api_url: Optional[str] = None) -> node.FetchResult:
        candidates = self._build_candidate_order()
        if not candidates:
            return node.FetchResult(
                html="", status_code=500, final_url=url, engine=self.engine_name, elapsed_ms=0,
                error="Нет ни одного доступного AWG или SOCKS5 слота",
            )

        last_res: Optional[node.FetchResult] = None
        for attempt_idx, slot in enumerate(candidates, 1):
            res = await slot.fetcher.fetch(url, is_fast=is_fast, api_url=api_url)
            res.engine = f"{res.engine}@{slot.label}"
            state, is_blocked, reason = node.classify_avito_response(
                res.html, res.status_code, res.final_url, requested_url=url
            )
            last_res = res

            if not is_blocked:
                slot.fail_count = 0
                slot.cooldown_until = 0.0
                slot.ok_count += 1
                self._flip_preferred_pool(slot.pool_type)
                return res

            # Слот дал сбой -> ставим на умный кулдаун и сбрасываем сессию/TLS!
            slot.fail_count += 1
            if res.status_code == 500 or res.error:
                cd = min(600, 120 * slot.fail_count) if slot.pool_type == "socks" else min(300, 60 * slot.fail_count)
            elif state in ("ip_block", "captcha_429"):
                cd = min(600, 120 * slot.fail_count)
            else:  # pow_439 / прочее
                cd = min(240, 45 * slot.fail_count)

            slot.cooldown_until = time.monotonic() + cd
            await slot.fetcher.reset_session(hard=(slot.fail_count >= 2))

            if attempt_idx < len(candidates):
                nxt = candidates[attempt_idx]
                logger.warning(
                    f"⚡ [Поток #{self.worker_id}][Failover {attempt_idx}/{len(candidates)}] "
                    f"{slot.label} -> HTTP {res.status_code} ({state}, кулдаун {cd}с). "
                    f"Сразу переключаемся на {nxt.label}!"
                )
                await asyncio.sleep(0.4)

        assert last_res is not None
        # Даже после полного сбоя чередуем стартовый пул для следующего цикла
        self._flip_preferred_pool(candidates[-1].pool_type)
        return last_res

    async def reset_session(self, hard: bool = False) -> None:
        if hard:
            for s in self.awg_slots + self.socks_slots:
                await s.fetcher.reset_session(hard=True)

    async def close(self) -> None:
        for s in self.awg_slots + self.socks_slots:
            await s.fetcher.close()


# =====================================================================
# CONFIG, HEALTH SERVER & MAIN RUNNER
# =====================================================================

def build_config_from_env(pool_display_label: Optional[str] = None) -> node.NodeConfig:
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
    cfg.request_timeout = max(10, env_int("REQUEST_TIMEOUT", 25))
    cfg.max_ads_limit = max(1, env_int("MAX_ADS_LIMIT", 10))
    cfg.pow_wait_timeout = max(10, env_int("POW_WAIT_TIMEOUT", 25))

    cfg.enable_warmup = env_bool("ENABLE_WARMUP", False)
    cfg.use_mobile_api_fallback = env_bool("USE_MOBILE_API_FALLBACK", True)
    cfg.rotate_curl_profiles = env_bool("ROTATE_CURL_PROFILES", True)

    # Если активен SmartAlternatingFetcher, держим 1 строку-метку в cfg.proxies,
    # чтобы NodeRunner не пересоздавал пул и не терял память кулдаунов слотов.
    if pool_display_label:
        cfg.proxies = [pool_display_label]
    else:
        cfg.proxies = []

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
                    "awg_tunnels": meta["awg_count"],
                    "socks_proxies": meta["socks_count"],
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
    # 1. Поднимаем все AWG-туннели
    awg_manager = MultiAWGManager(
        base_port=env_int("AWG_SOCKS_PORT", 25344),
        max_tunnels=env_int("AWG_MAX_TUNNELS", 8),
    )
    awg_entries = await awg_manager.start_all()

    # 2. Загружаем и быстро проверяем обычные SOCKS5/HTTP прокси
    raw_socks = parse_proxies_env(os.getenv("PROXIES", "") or os.getenv("PROXY_URL", ""))
    socks_alive, socks_dead = await classify_external_proxies(raw_socks)

    use_smart_pool = bool(awg_entries or socks_alive or socks_dead)
    pool_label = (
        f"pool://AWG({len(awg_entries)})+SOCKS({len(socks_alive)}/{len(raw_socks)})"
        if use_smart_pool
        else None
    )

    cfg = build_config_from_env(pool_display_label=pool_label)

    # 3. Подключаем SmartAlternatingFetcher к NodeRunner
    orig_create_fetcher = node.create_fetcher
    if use_smart_pool:
        socks_timeout = env_int("SOCKS_TIMEOUT", 12)
        alt_every = env_bool("ALTERNATE_EVERY_REQUEST", True)
        max_tries = env_int("MAX_FAILOVER_TRIES", 3)
        first_pool = os.getenv("FIRST_POOL", "awg").strip().lower()

        def _pool_fetcher_factory(c: node.NodeConfig, worker_id: int = 0, proxy: Optional[str] = None):
            return SmartAlternatingFetcher(
                config=c,
                worker_id=worker_id,
                awg_entries=awg_entries,
                socks_alive=socks_alive,
                socks_dead=socks_dead,
                socks_timeout=socks_timeout,
                alternate_every_request=alt_every,
                max_failover_tries=max_tries,
                first_pool=first_pool,
            )

        node.create_fetcher = _pool_fetcher_factory  # type: ignore[assignment]
    else:
        logger.warning("⚠️ Ни AWG_CONF*, ни PROXIES не активны — работаем напрямую с IP контейнера.")

    statuses = node.get_installed_engines_status(cfg)
    avail = ", ".join(f"{k}={'OK' if ok else 'NO'}" for k, (ok, _) in statuses.items())
    logger.info(
        f"🚀 Старт облачной ноды | ID={cfg.node_id} | Движок={cfg.engine} | "
        f"AWG={len(awg_entries)} | SOCKS5={len(socks_alive)}/{len(raw_socks)} | "
        f"Задержка={cfg.min_delay}-{cfg.max_delay}с | Движки: {avail}"
    )

    health_server = None
    if http_port > 0:
        health_server = await start_health_server(
            http_port,
            {
                "node_id": cfg.node_id,
                "engine": cfg.engine,
                "awg_count": len(awg_entries),
                "socks_count": len(socks_alive),
            },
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
    awg_watch_task = asyncio.create_task(awg_manager.watchdog_loop(runner.stop_event)) if awg_entries else None
    watchdog_task = asyncio.create_task(_runtime_watchdog()) if max_runtime > 0 else None
    runner_task = asyncio.create_task(runner.run())

    try:
        await runner_task
    finally:
        node.create_fetcher = orig_create_fetcher  # type: ignore[assignment]
        hygiene_task.cancel()
        if awg_watch_task and not awg_watch_task.done():
            awg_watch_task.cancel()
        if watchdog_task and not watchdog_task.done():
            watchdog_task.cancel()
        if health_server is not None:
            health_server.close()
            await health_server.wait_closed()
        await awg_manager.stop_all()
        if hasattr(node, "_atexit_cleanup_all_profiles"):
            node._atexit_cleanup_all_profiles()
        logger.info("✅ Облачная нода корректно завершила работу.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Cloud runner v2 (Multi-AWG + SOCKS5 alternating pool)")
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
        help="Порт HTTP /health (на Railway подставляется из $PORT автоматически)",
    )
    args = parser.parse_args()
    asyncio.run(run_cloud_node(max_runtime=args.max_runtime, http_port=args.http_port))


if __name__ == "__main__":
    main()
