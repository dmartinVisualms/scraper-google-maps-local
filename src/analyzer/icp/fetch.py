"""Descarga de páginas para la clasificación ICP, con grabación/reproducción para tests.

Un *fetcher* es una función async `fetch(url) -> (url_final, html | None)`.
- `make_live_fetcher(session)`: descarga real con aiohttp.
- `Recorder(fetcher)`: envuelve otro fetcher y guarda todo lo descargado.
- `make_replay_fetcher(path)`: reproduce lo grabado, sin red (tests).
"""
from __future__ import annotations

import asyncio
import gzip
import json
import logging
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Awaitable, Callable, Dict, Iterable, Optional, Set, Tuple
from urllib.parse import urlparse

LOGGER = logging.getLogger(__name__)

FetchResult = Tuple[str, Optional[str]]
Fetcher = Callable[[str], Awaitable[FetchResult]]

# UA de navegador: varias webs de tiendas devuelven 403 a UAs de bot.
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130 Safari/537.36"
)


MAX_HTML = 2_000_000  # caracteres; más allá no hay señales y las expresiones regulares se atascan


def make_live_fetcher(session, timeout_s: int = 15, errores: Optional[Dict[str, str]] = None) -> Fetcher:
    """`errores`: si se pasa, anota {url: motivo} ('dns', '404', 'TimeoutError'…) de cada fallo."""
    import aiohttp

    def anota(url: str, motivo: str) -> None:
        if errores is not None:
            errores[url] = motivo

    async def fetch(url: str, reintento: bool = False) -> FetchResult:
        try:
            async with session.get(
                url, ssl=False, allow_redirects=True,
                timeout=aiohttp.ClientTimeout(total=timeout_s),
            ) as resp:
                final = str(resp.url)
                ctype = resp.headers.get("content-type", "")
                if resp.status >= 400 or not ("html" in ctype or "json" in ctype):
                    anota(url, str(resp.status) if resp.status >= 400 else f"tipo {ctype[:40]}")
                    return final, None
                texto = await resp.text(errors="replace")
                return final, texto if "json" in ctype else texto[:MAX_HTML]
        except Exception as exc:  # noqa: BLE001 — una web caída no debe parar el análisis
            dns = isinstance(getattr(exc, "os_error", None), socket.gaierror)
            if dns and not reintento:  # con muchas consultas a la vez el DNS falla a ratos
                await asyncio.sleep(1)
                return await fetch(url, True)
            anota(url, "dns" if dns else type(exc).__name__)
            return url, None

    return fetch


RED_SHOPIFY = "23.227.38."


async def en_shopify(urls: Iterable[str]) -> Set[str]:
    """URLs cuyo dominio apunta a los servidores de Shopify. Todas sus tiendas comparten un
    límite de peticiones por IP: hay que visitarlas despacio o responden 429."""
    loop = asyncio.get_running_loop()

    def ip(url: str) -> str:
        try:
            return socket.gethostbyname(urlparse(url).hostname or "")
        except (OSError, UnicodeError, ValueError):
            return ""

    urls = list(urls)
    with ThreadPoolExecutor(64) as pool:
        ips = await asyncio.gather(*(loop.run_in_executor(pool, ip, u) for u in urls))
    return {u for u, i in zip(urls, ips) if i.startswith(RED_SHOPIFY)}


def fetcher_con_freno(fetch: Fetcher, errores: Dict[str, str], intervalo: float = 1.0,
                      pausa: float = 60.0, intentos: int = 6, max_pausas: int = 8) -> Fetcher:
    """Una petición cada `intervalo` s entre todas las tareas. Ante un 429 para todas durante
    `pausa` s (el doble si se repite), va más despacio y repite la petición.
    Tras `max_pausas` pausas seguidas sin éxito deja de insistir (todo queda como 429)."""
    turno = asyncio.Lock()
    estado = {"siguiente": 0.0, "intervalo": intervalo, "pausa": pausa, "bloqueado_hasta": 0.0, "pausas": 0}

    async def lento(url: str) -> FetchResult:
        res: FetchResult = (url, None)
        for _ in range(intentos):
            if estado["pausas"] >= max_pausas:
                errores[url] = "429"
                return url, None
            async with turno:
                espera = max(estado["siguiente"], estado["bloqueado_hasta"]) - time.monotonic()
                if espera > 0:
                    await asyncio.sleep(espera)
                estado["siguiente"] = time.monotonic() + estado["intervalo"]
            salida = time.monotonic()
            errores.pop(url, None)
            res = await fetch(url)
            if errores.get(url) == "403":  # Shopify pasa del 429 a un control antirrobots: no se fuerza
                errores[url] = "429"
            if errores.get(url) != "429":
                if res[1] is not None:
                    estado.update(pausa=pausa, pausas=0)
                return res
            if salida >= estado["bloqueado_hasta"]:  # solo el primero de una tanda alarga la pausa
                estado["bloqueado_hasta"] = time.monotonic() + estado["pausa"]
                LOGGER.info("Demasiadas peticiones (429): pausa de %.0f s", estado["pausa"])
                estado["pausas"] += 1
                estado["pausa"] = min(estado["pausa"] * 2, 600)
                estado["intervalo"] = min(estado["intervalo"] * 1.25, 5)
        return res

    return lento


class Recorder:
    def __init__(self, fetcher: Fetcher) -> None:
        self._fetcher = fetcher
        self.pages: Dict[str, list] = {}

    async def __call__(self, url: str) -> FetchResult:
        final, html = await self._fetcher(url)
        self.pages[url] = [final, html]
        return final, html

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(path, "wt", encoding="utf-8") as fh:
            json.dump(self.pages, fh, ensure_ascii=False)


def make_replay_fetcher(path: Path) -> Fetcher:
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        pages: Dict[str, list] = json.load(fh)

    async def fetch(url: str) -> FetchResult:
        final, html = pages.get(url, [url, None])
        return final, html

    return fetch
