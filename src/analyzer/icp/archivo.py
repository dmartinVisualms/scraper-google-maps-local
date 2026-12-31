"""Lee webs desde Common Crawl (copias públicas y gratuitas de la web) en vez de visitarlas.

Sirve para las tiendas de Shopify: comparten un límite de peticiones y visitarlas en directo
llevaría días. Aquí no se hace ninguna petición a Shopify.

`Archivo.fetcher(web)` devuelve un fetcher como los de fetch.py, así que `extract_signals` y
`extraer_cif` funcionan igual. `/products.json` no está archivado: se reconstruye con el
fabricante («vendor») que aparece en varias fichas de producto.

Normas de Common Crawl (commoncrawl.org/faq): peticiones de una en una y muy por debajo de 10/s,
esperar 10 s ante un 503 y 24 h si bloquean la conexión (403). El 2026-12-24 nos bloquearon por
lanzar decenas a la vez: no subir el ritmo.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import zlib
from bisect import bisect_left
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

from src.analyzer.icp.fetch import MAX_HTML, Fetcher, FetchResult
from src.analyzer.icp.rules import norm

LOGGER = logging.getLogger(__name__)

DATOS = "https://data.commoncrawl.org/"
COLECCIONES = "https://index.commoncrawl.org/collinfo.json"
MAX_COLECCIONES = 4  # copias mensuales que se miran, de la más nueva a la más antigua
MAX_FICHAS = 6       # fichas de producto que se leen para saber las marcas
INTERVALO = 0.5      # segundos entre peticiones
_VENDOR_RE = re.compile(r'\\?"vendor\\?"\s*:\s*\\?"((?:[^"\\/]|\\u[0-9a-fA-F]{4}|\\/)+)\\?"')
_HOME = ("", "/es", "/es-es")
# «vendor» también sale en el aviso de cookies: la palabra «proveedor» traducida y los servicios de
# seguimiento. «Mi tienda» y «vendor-unknown» son lo que pone Shopify si el dueño no lo rellena.
_NO_MARCA = {norm(x) for x in (
    "Proveedor", "Proveedores", "Provider", "Vendor", "Vendors", "Supplier", "Fournisseur", "Anbieter", "Fornecedor", "Fornitore",
    "Aanbieder", "Leverancier", "Dostawca", "Udbyder", "Leverandør", "Leverantör", "Προμηθευτής", "Proveïdor", "Provedor",
    "Mi tienda", "My Store", "Unknown", "vendor-unknown", "Sin marca", "Shopify", "Google", "Facebook", "Meta", "Microsoft",
    "Klaviyo", "Pandectes", "Pinterest", "TikTok", "CloudFlare", "Teads", "Criteo", "Bing", "Bing Ads", "Amazon", "Hotjar",
    "HubSpot", "Gorgias", "Klarna", "Pushowl", "GrizzlyAppsSRL", "Boosterapps", "KiwiSizing", "Media.net", "wix", "YouTube",
    "Snapchat", "Vimeo", "Stripe", "PayPal", "LinkedIn", "Twitter", "Yahoo", "Taboola", "Outbrain", "Awin")}


def clave_surt(host: str) -> str:
    """'www.tienda.com' → 'com,tienda)/', el orden en que está el índice."""
    host = re.sub(r"^www\d*\.", "", host.lower())
    return ",".join(reversed(host.encode("idna").decode().split("."))) + ")/"


def _ruta(url: str) -> str:
    return unquote(urlparse(url).path).rstrip("/").lower()


def limpiar_vendors(marcas: List[str]) -> List[str]:
    """Quita lo que no es una marca y las repetidas con otra grafía («NIKE» y «Nike»)."""
    out: Dict[str, str] = {}
    for m in marcas:
        k = norm(m)
        if k and k not in _NO_MARCA:
            out.setdefault(k, m)
    return list(out.values())


def vendors(html: str) -> List[str]:
    out = []
    for v in _VENDOR_RE.findall(html or ""):
        try:
            v = json.loads(f'"{v}"').strip()
        except ValueError:
            continue
        if 1 < len(v) <= 60 and not re.search(r"[/<>]|\.js$", v):
            out.append(v)
    return limpiar_vendors(out)


def cuerpo_warc(datos: bytes) -> str:
    """HTML de un registro WARC comprimido: cabeceras WARC, cabeceras HTTP y cuerpo."""
    partes = zlib.decompress(datos, 31).split(b"\r\n\r\n", 2)
    return partes[2].decode("utf-8", errors="replace")[:MAX_HTML] if len(partes) == 3 else ""


class ArchivoBloqueado(RuntimeError):
    pass


class Archivo:
    def __init__(self, session, carpeta: Path, intervalo: float = INTERVALO, espera_503: float = 10) -> None:
        self.session, self.carpeta = session, carpeta
        self.intervalo, self.espera_503 = intervalo, espera_503
        self.colecciones: List[Tuple[str, List[bytes]]] = []  # (id, líneas de cluster.idx)
        self._turno = asyncio.Lock()
        self._ultima = 0.0

    async def abrir(self) -> None:
        """Descarga una sola vez los índices maestros (~110 MB cada uno) a `carpeta`."""
        ids = [c["id"] for c in json.loads(await self._pedir(COLECCIONES))][:MAX_COLECCIONES]
        self.carpeta.mkdir(parents=True, exist_ok=True)
        for i in ids:
            fichero = self.carpeta / f"{i}.idx"
            if not fichero.exists():
                LOGGER.info("Common Crawl: descargando el índice %s (~110 MB)", i)
                tmp = fichero.with_suffix(".tmp")
                tmp.write_bytes(await self._pedir(f"{DATOS}cc-index/collections/{i}/indexes/cluster.idx", segundos=900))
                tmp.replace(fichero)
            self.colecciones.append((i, fichero.read_bytes().splitlines()))

    async def _pedir(self, url: str, rango: Optional[Tuple[int, int]] = None, segundos: int = 60) -> bytes:
        import aiohttp
        cab = {"User-Agent": "web-archive-reader/1.0"}
        if rango:
            cab["Range"] = f"bytes={rango[0]}-{rango[0] + rango[1] - 1}"
        estado = ""
        for _ in range(5):
            async with self._turno:  # de una en una
                await asyncio.sleep(max(0.0, self._ultima + self.intervalo - time.monotonic()))
                self._ultima = time.monotonic()
                try:
                    async with self.session.get(url, headers=cab, timeout=aiohttp.ClientTimeout(total=segundos)) as r:
                        if r.status == (206 if rango else 200):
                            return await r.read()
                        estado = str(r.status)
                except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    estado = type(exc).__name__
                if estado in ("403", "429"):
                    raise ArchivoBloqueado(f"Common Crawl ha bloqueado esta conexión ({estado}). Espera 24 horas y "
                                           "vuelve a lanzar el análisis: seguirá donde estaba.")
                await asyncio.sleep(self.espera_503)
        raise RuntimeError(f"Common Crawl no responde ({estado}): {url}")

    async def _registros(self, coleccion: str, indice: List[bytes], clave: str) -> List[dict]:
        """Páginas de un dominio en una copia: se buscan sus bloques en el índice maestro y se leen."""
        k = clave.encode()
        i = bisect_left(indice, k)
        bloques = indice[max(0, i - 1):i]  # el dominio puede empezar a mitad del bloque anterior
        while i < len(indice) and indice[i].startswith(k) and len(bloques) < 4:
            bloques.append(indice[i])
            i += 1
        out = []
        for b in bloques:
            _, fichero, desde, largo = b.split(b"\t")[:4]
            url = f"{DATOS}cc-index/collections/{coleccion}/indexes/{fichero.decode()}"
            for linea in zlib.decompress(await self._pedir(url, (int(desde), int(largo))), 31).split(b"\n"):
                if linea.startswith(k):
                    _, fecha, datos = linea.split(b" ", 2)
                    out.append({**json.loads(datos), "fecha": fecha.decode()[:8]})
        return out

    async def paginas(self, host: str, seguir: bool = True) -> Dict[str, dict]:
        """{ruta: registro} de las páginas HTML archivadas, la copia más nueva de cada una."""
        out: Dict[str, dict] = {}
        destino: Optional[str] = None
        for coleccion, indice in self.colecciones:
            for r in await self._registros(coleccion, indice, clave_surt(host)):
                if r.get("status") == "200" and "html" in (r.get("mime-detected") or r.get("mime", "")):
                    u = urlparse(r["url"])
                    ruta = _ruta(r["url"])
                    if ruta.endswith("/collections/vendors"):
                        ruta += "?" + u.query  # cada marca es una página distinta
                    out.setdefault(ruta, r)
                elif r.get("redirect"):
                    h = urlparse(r["redirect"]).hostname or ""
                    if h and clave_surt(h) != clave_surt(host):
                        destino = destino or h
            if any(h in out for h in _HOME) and sum("/products/" in p for p in out) >= MAX_FICHAS:
                break
        if not out and destino and seguir:  # el dominio de Maps solo redirige a otro
            return await self.paginas(destino, seguir=False)
        return out

    async def _leer(self, registro: dict) -> str:
        return cuerpo_warc(await self._pedir(DATOS + registro["filename"],
                                             (int(registro["offset"]), int(registro["length"]))))

    async def _productos(self, paginas: Dict[str, dict]) -> str:
        marcas = [m for p in paginas if "/collections/vendors?" in p
                  for m in parse_qs(p.split("?", 1)[1]).get("q", [])]
        fichas = {p.rsplit("/", 1)[1]: r for p, r in sorted(paginas.items()) if "/products/" in p}
        lista = list(fichas.values())
        paso = max(1, len(lista) / MAX_FICHAS)
        elegidas = [lista[int(i * paso)] for i in range(min(MAX_FICHAS, len(lista)))]  # repartidas por el catálogo
        for r in elegidas:
            marcas += vendors(await self._leer(r))
        return json.dumps({"products": [{"vendor": m} for m in limpiar_vendors(marcas)]})

    async def fetcher(self, web: str) -> Tuple[Fetcher, str]:
        """(fetcher, fecha AAAAMMDD de la copia). Fecha vacía si la web no está archivada."""
        paginas = await self.paginas(urlparse(web).hostname or "")
        portada = next((paginas[h] for h in _HOME if h in paginas), None)
        if portada is None and paginas:  # cualquier página lleva el menú y el pie de la tienda
            portada = paginas[min(paginas, key=lambda p: ("/policies/" in p, "/blogs/" in p, "/products/" in p, len(p), p))]

        async def fetch(url: str) -> FetchResult:
            if url == web:
                return (portada["url"], await self._leer(portada)) if portada else (url, None)
            if urlparse(url).path == "/products.json":
                return url, await self._productos(paginas)
            r = paginas.get(_ruta(url))
            return (r["url"], await self._leer(r)) if r else (url, None)

        return fetch, portada["fecha"] if portada else ""
