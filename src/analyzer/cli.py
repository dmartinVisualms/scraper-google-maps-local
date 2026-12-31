"""Analizador ICP Multimarca.

Fases:
  0. Aparta los negocios sin web propia (pestaña «Sin web») y excluye las marcas guardadas.
  A. Visita cada web una vez (una por dominio) y extrae señales, tecnología, email y CIF/NIF.
     Las que fallan se reintentan con navegador.
  B. Clasifica el tipo de negocio con reglas.
  C. Solo con --llm: de cada web dudosa se leen más páginas (icp/ampliar.py) y el texto pasa
     por Claude Sonnet (claude -p, plan Team), en lotes.
     De los multimarca que decide la IA se cuentan también las marcas que cita y están en la web.
  D. Puerta: solo los multimarca se puntúan; el resto queda 'descartado' o 'revision'.
Las webs y las respuestas del LLM se guardan en cache/icp/: si se interrumpe, al relanzar
sigue donde estaba. No usa ninguna API de pago (Instagram y DataForSEO, desactivados).
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import logging
import sqlite3
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse

import openpyxl
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

from src.analyzer.brand_filter import is_excluded, load_brands
from src.analyzer.email_extract import extract_email_from_html, fictitious_email
from src.analyzer.fingerprint import detect_platform, is_shared_host, is_social_url
from src.analyzer.icp import llm, marcas_ia
from src.analyzer.icp.ampliar import texto_ampliado
from src.analyzer.icp.archivo import Archivo, ArchivoBloqueado
from src.analyzer.icp.fiscal import VACIO as SIN_CIF, extraer_cif
from src.analyzer.icp.fetch import USER_AGENT, en_shopify, fetcher_con_freno, make_live_fetcher
from src.analyzer.icp.rules import SIN_MARCAS, UMBRAL_LLM, Clasificacion, classify, load_marcas_config, norm
from src.analyzer.icp.signals import PROVINCIAS, Signals, extract_signals
from src.analyzer.icp.web_finder import browser_fetcher
from src.analyzer.scoring import (
    compute_score, coords_from_maps_url, count_stores_by_brand, load_avatares,
    load_eci_locations, load_weights, num_tiendas_for, _brand_key, _GENERIC_BRAND_WORDS,
)
from src.comunidad.dataset import get_poblacion_municipio
from src.utils.logging import setup_logging

LOGGER = logging.getLogger(__name__)

_ROOT = Path(__file__).resolve().parents[2]
_CACHE_DIR = _ROOT / "cache" / "icp"
_CLIENTES = _ROOT / "config" / "clientes_velfix.json"
_CADENAS = _ROOT / "config" / "cadenas.json"
NAVEGADOR_A_LA_VEZ = 8
CADENA_MIN = 8  # tiendas a partir de las cuales se etiqueta como CADENA (nunca P1)

# Columnas del CSV que se omiten en la pestaña "Análisis" (siguen en "Datos originales").
_ANALYSIS_DROP = {"rating", "source_query", "retrieved_at_utc", "maps_url", "lat", "lon"}

_TIPO_LABEL = {
    "multimarca": "Multimarca", "marca_propia": "Marca propia",
    "marca_propia_franquicia": "Marca propia con franquicias",
    "franquiciado_monomarca": "Franquiciado monomarca", "no_moda": "No moda",
    "dudoso": "Dudoso", "cliente_velfix": "Cliente de Velfix",
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Google Maps Scraper — Analizador ICP Multimarca")
    parser.add_argument("--csv-path", required=True, help="Ruta al CSV de entrada")
    parser.add_argument("--xlsx-path", default=None,
                        help="Ruta del XLSX de salida (por defecto, <csv>_analisis.xlsx)")
    parser.add_argument("--comunidad", action="append", default=[],
                        help="Analizar solo esta comunidad (columna «comunidad» del CSV). Se puede repetir")
    parser.add_argument("--concurrency", type=int, default=40, help="Webs a la vez")
    parser.add_argument("--brands-path", default="config/excluded_brands.json")
    parser.add_argument("--refresh", action="store_true", help="Ignorar la caché de webs y del LLM")
    parser.add_argument("--sin-shopify", action="store_true",
                        help="Dejar para otra ejecución las webs de Shopify (van muy despacio por su límite)")
    parser.add_argument("--archivo", action="store_true",
                        help="Leer las webs de Shopify de Common Crawl (copia pública) en vez de visitarlas")
    parser.add_argument("--llm", action="store_true",
                        help="Leer más páginas de los dudosos y pasarlos por Claude Sonnet; sin esto quedan en revisión")
    return parser


def _read_csv(csv_path: str) -> List[dict]:
    with open(csv_path, newline="", encoding="utf-8") as f:
        return [dict(r) for r in csv.DictReader(f)]


def _dedup_rows(rows: List[dict]) -> List[dict]:
    seen: set = set()
    out: List[dict] = []
    for row in rows:
        raw = "|".join(row.get(k, "").lower().strip() for k in ("nombre", "direccion", "telefono"))
        key = hashlib.sha1(raw.encode("utf-8")).hexdigest()
        if key not in seen:
            seen.add(key)
            out.append(row)
    return out


def _norm_web(web: str) -> str:
    web = (web or "").strip()
    if web and not web.startswith(("http://", "https://")):
        web = "https://" + web
    return web


def _host(web: str) -> str:
    return urlparse(web).netloc.lower().replace("www.", "")


def _clave_web(web: str) -> str:
    """Identifica la web: el dominio o, si lo comparten negocios sin relación, la URL entera."""
    if is_shared_host(web):
        return web.split("://", 1)[-1].replace("www.", "", 1).rstrip("/")
    return _host(web)


class JsonCache:
    """Caché JSON en disco. ponytail: un fichero por tipo, reescrito al guardar;
    pasar a SQLite si crece por encima de unas decenas de MB."""

    def __init__(self, path: Path, enabled: bool = True) -> None:
        self.path, self.enabled = path, enabled
        try:
            self.data: Dict[str, dict] = json.loads(path.read_text(encoding="utf-8")) if enabled else {}
        except (OSError, ValueError):
            self.data = {}

    def get(self, key: str) -> Optional[dict]:
        return self.data.get(key) if self.enabled else None

    def put(self, key: str, value: dict) -> None:
        self.data[key] = value

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)


class WebCache:
    """Caché de webs en SQLite: guardar no reescribe todo el fichero (son decenas de miles)."""

    def __init__(self, path: Path, enabled: bool = True) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.enabled = enabled
        self.db = sqlite3.connect(str(path))
        self.db.execute("CREATE TABLE IF NOT EXISTS web (clave TEXT PRIMARY KEY, datos TEXT NOT NULL)")

    def get(self, key: str) -> Optional[dict]:
        if not self.enabled:
            return None
        fila = self.db.execute("SELECT datos FROM web WHERE clave = ?", (key,)).fetchone()
        return json.loads(fila[0]) if fila else None

    def put(self, key: str, value: dict) -> None:
        self.db.execute("INSERT OR REPLACE INTO web VALUES (?, ?)", (key, json.dumps(value, ensure_ascii=False)))

    def delete(self, key: str) -> None:
        self.db.execute("DELETE FROM web WHERE clave = ?", (key,))

    def save(self) -> None:
        self.db.commit()


# Fallos que un navegador no arregla: el dominio no existe, rechaza la conexión o no hay página.
# Las de 429 no se fuerzan con el navegador: se repiten al relanzar el análisis.
_SIN_REMEDIO = {"dns", "404", "410", "429", "pendiente", "ClientConnectorError"}
MAX_FALLOS_SEGUIDOS = 100


class SinConexion(RuntimeError):
    pass


async def _analizar_web(web: str, fetch_base, errores: Dict[str, str]) -> dict:
    pedidas: List[str] = []

    async def fetch(url: str):
        pedidas.append(url)
        return await fetch_base(url)

    sig, html = await extract_signals(web, fetch)
    if html and is_social_url(sig.final_url):  # el dominio solo redirige a su Instagram, WhatsApp…
        sig, html = Signals(web=web, final_url=sig.final_url), None
    is_store, platform = detect_platform(html) if html else (False, None)
    return {
        "signals": sig.to_dict(),
        "es_tienda": ("Sí" if is_store else "No") if html else "-",
        "tecnologia": (platform or "-") if html else "-",
        "email": extract_email_from_html(html),
        **(await extraer_cif(html, sig.final_url, fetch)),
        # Un 429 en cualquiera de sus páginas deja los datos a medias: hay que repetirla.
        "error": "429" if any(errores.get(u) == "429" for u in pedidas) else "" if html else errores.get(web, ""),
    }


async def _fase_webs(hosts: Dict[str, str], cache: WebCache, concurrency: int = 40,
                     navegador: bool = True, sin_shopify: bool = False,
                     archivo: bool = False) -> Dict[str, dict]:
    """Para cada web: señales, plataforma, email y CIF. Las que fallan con aiohttp
    (403, tiempo agotado…) se reintentan una vez con Chromium."""
    import aiohttp

    out: Dict[str, dict] = {}
    for h in hosts:
        hit = cache.get(h)
        if hit is not None and (hit.get("error") != "429" or hit.get("navegador")):
            out[h] = hit
    pending = {h: w for h, w in hosts.items() if h not in out}
    LOGGER.info("Webs: %d distintas (%d en caché, %d por descargar)", len(hosts), len(out), len(pending))
    errores: Dict[str, str] = {}

    async def pasada_archivo(todo: Dict[str, str], session) -> None:
        """Shopify desde Common Crawl. Lo que no esté archivado queda «pendiente»."""
        if not todo:
            return
        lector = Archivo(session, _CACHE_DIR / "commoncrawl")
        n, t0 = 0, time.perf_counter()
        try:
            await lector.abrir()
            for i, (host, web) in enumerate(todo.items(), 1):
                try:
                    fetch, fecha = await lector.fetcher(web)
                    if fecha:
                        entry = await _analizar_web(web, fetch, {})
                        if entry["signals"]["ok"]:
                            entry.update(ts=int(time.time()), navegador=False, archivo=fecha, tecnologia="Shopify", es_tienda="Sí")
                            out[host] = entry
                            cache.put(host, entry)
                            n += 1
                except ArchivoBloqueado:
                    raise
                except Exception as exc:  # noqa: BLE001 — una copia rara no debe parar el resto
                    LOGGER.warning("Archivo: error con %s: %s", web, exc)
                if i % 25 == 0 or i == len(todo):
                    cache.save()
                    resto = (time.perf_counter() - t0) / i * (len(todo) - i)
                    LOGGER.info("Webs analizadas (archivo): %d/%d · %d encontradas · quedan ~%d min",
                                i, len(todo), n, round(resto / 60))
        except (ArchivoBloqueado, RuntimeError) as exc:
            LOGGER.warning("%s", exc)
        finally:
            cache.save()

    async def pasada(todo: Dict[str, str], fetch, n: int, etiqueta: str) -> None:
        done, t0 = 0, time.perf_counter()
        racha: List[str] = []
        cola = iter(todo.items())

        async def trabajador() -> None:
            nonlocal done
            for host, web in cola:
                try:
                    entry = await _analizar_web(web, fetch, errores)
                except Exception as exc:  # noqa: BLE001 — una web rara no debe parar el resto
                    LOGGER.warning("Error analizando %s: %s", web, exc)
                    entry = {"signals": Signals(web=web).to_dict(), "es_tienda": "-", "tecnologia": "-",
                             "email": None, **SIN_CIF, "error": "excepción"}
                entry.update(ts=int(time.time()), navegador=etiqueta == "navegador")
                out[host] = entry
                cache.put(host, entry)
                if entry["signals"]["ok"]:
                    racha.clear()
                elif entry["error"] != "429":
                    racha.append(host)
                    if len(racha) >= MAX_FALLOS_SEGUIDOS:
                        for h in racha:
                            cache.delete(h)
                        cache.save()
                        raise SinConexion(f"{len(racha)} webs seguidas sin respuesta: parece que no hay conexión. "
                                          "Lo anterior está guardado; vuelve a lanzar el análisis para seguir.")
                done += 1
                if done % 25 == 0 or done == len(todo):
                    cache.save()
                    resto = (time.perf_counter() - t0) / done * (len(todo) - done)
                    LOGGER.info("Webs analizadas (%s): %d/%d · quedan ~%d min", etiqueta, done, len(todo), round(resto / 60))

        tareas = [asyncio.create_task(trabajador()) for _ in range(min(n, len(todo)))]
        try:
            await asyncio.gather(*tareas)
        finally:
            for t in tareas:
                t.cancel()
            await asyncio.gather(*tareas, return_exceptions=True)
            cache.save()

    if pending:
        conn = aiohttp.TCPConnector(limit=concurrency * 2, ttl_dns_cache=300)
        async with aiohttp.ClientSession(headers={"User-Agent": USER_AGENT}, connector=conn) as session:
            normal = make_live_fetcher(session, errores=errores)
            lento = fetcher_con_freno(normal, errores)
            shopify = await en_shopify(pending.values())
            despacio = {h: w for h, w in pending.items()
                        if w in shopify or (cache.get(h) or {}).get("error") == "429"}
            LOGGER.info("Webs en Shopify: %d, %s", len(despacio), "se leen de Common Crawl" if archivo else
                        "quedan para otra ejecución" if sin_shopify else "se visitan despacio por su límite de peticiones")
            al_archivo: Dict[str, str] = {}
            if sin_shopify or archivo:  # sin guardar en la caché: otra ejecución las repite. Las leídas a medias (429) tampoco valen
                for h, w in despacio.items():
                    al_archivo[h] = w
                    out[h] = {"signals": Signals(web=w).to_dict(), "es_tienda": "-", "tecnologia": "Shopify",
                              "email": None, **SIN_CIF, "error": "pendiente", "navegador": False}
                pending = {h: w for h, w in pending.items() if h not in despacio}
                despacio = {}
            carriles = [asyncio.create_task(c) for c in (
                pasada({h: w for h, w in pending.items() if h not in despacio}, normal, concurrency, "http"),
                pasada(despacio, lento, 6, "Shopify"),
                pasada_archivo(al_archivo if archivo else {}, session))]
            try:
                await asyncio.gather(*carriles)
                # Las que no se reconocieron por su dirección y chocaron con un límite.
                if not (sin_shopify or archivo):
                    await pasada({h: w for h, w in pending.items() if out[h].get("error") == "429" and h not in despacio},
                                 lento, 6, "límite 429")
            finally:
                for c in carriles:
                    c.cancel()
                await asyncio.gather(*carriles, return_exceptions=True)
    fallidas = {h: hosts[h] for h in hosts
                if not out[h]["signals"].get("ok") and not out[h].get("navegador")
                and out[h].get("error") not in _SIN_REMEDIO and not is_social_url(out[h]["signals"].get("final_url", ""))}
    if navegador and fallidas:
        LOGGER.info("Webs: reintentando %d con navegador", len(fallidas))
        try:
            async with browser_fetcher(NAVEGADOR_A_LA_VEZ) as fetch:
                await pasada(fallidas, fetch, NAVEGADOR_A_LA_VEZ, "navegador")
        except SinConexion:
            raise
        except Exception as exc:  # noqa: BLE001 — sin Chromium el análisis sigue con lo que hay
            LOGGER.warning("Reintento con navegador no disponible: %s", exc)
    return out


def _webs_de_otro_local(kept: List[dict], webs: Dict[str, dict]) -> Dict[int, str]:
    """{índice: web} para locales cuya web no se pudo leer pero otro local de la cadena sí la tiene."""
    def legible(web: str) -> bool:
        return bool((webs.get(_clave_web(web)) or {}).get("signals", {}).get("ok"))

    def marca(row: dict) -> str:
        k = _brand_key(row.get("nombre", ""), row.get("municipio_origen") or "")
        return "" if not k or set(k.split()) <= _GENERIC_BRAND_WORDS else k

    por_marca: Dict[str, str] = {}
    for row in kept:
        web = _norm_web(row.get("web", ""))
        if marca(row) and legible(web):
            por_marca.setdefault(marca(row), web)
    return {i: por_marca[marca(row)] for i, row in enumerate(kept)
            if marca(row) in por_marca and not legible(_norm_web(row.get("web", "")))}


async def _fase_ampliar(claves: Dict[str, str], webs: Dict[str, dict], cache: WebCache, concurrency: int = 40) -> None:
    """Lee más páginas de las webs dudosas {clave: url} y guarda el texto en entry["ampliado"].
    Las de Shopify no se visitan (límite de peticiones) y las que fallan se quedan como estaban."""
    import aiohttp

    todo = {h: w for h, w in claves.items() if not webs[h].get("ampliado") and not webs[h].get("archivo")}
    if not todo:
        return
    shopify = await en_shopify(todo.values())
    todo = {h: w for h, w in todo.items() if w not in shopify}
    LOGGER.info("Lectura ampliada: %d webs dudosas (%d de Shopify no se visitan)", len(todo), len(shopify))
    cola, hechas, leidas, t0 = iter(todo.items()), 0, 0, time.perf_counter()
    errores: Dict[str, str] = {}
    conn = aiohttp.TCPConnector(limit=concurrency * 2, ttl_dns_cache=300)
    async with aiohttp.ClientSession(headers={"User-Agent": USER_AGENT}, connector=conn) as session:
        base = make_live_fetcher(session, errores=errores)

        async def trabajador() -> None:
            nonlocal hechas, leidas
            for host, web in cola:
                pedidas: List[str] = []

                async def fetch(url: str):
                    pedidas.append(url)
                    if any(errores.get(u) == "429" for u in pedidas):  # pide ir más despacio: no se insiste
                        return url, None
                    return await base(url)

                try:
                    texto = await asyncio.wait_for(texto_ampliado(web, fetch, webs[host]["signals"].get("texto", "")), 120)
                except Exception as exc:  # noqa: BLE001 — una web rara no debe parar el resto
                    LOGGER.warning("Lectura ampliada: error con %s: %s", web, type(exc).__name__)
                    texto = ""
                if texto:
                    webs[host]["ampliado"] = texto
                    cache.put(host, webs[host])
                    leidas += 1
                hechas += 1
                if hechas % 100 == 0 or hechas == len(todo):
                    cache.save()
                    resto = (time.perf_counter() - t0) / hechas * (len(todo) - hechas)
                    LOGGER.info("Lectura ampliada: %d/%d · %d leídas · quedan ~%d min",
                                hechas, len(todo), leidas, round(resto / 60))

        try:
            await asyncio.gather(*(trabajador() for _ in range(min(concurrency, len(todo)))))
        finally:
            cache.save()


async def _fase_marcas_ia(items: List[dict], webs: Dict[str, dict], cache: JsonCache, pedir: bool) -> None:
    """Deja en it["marcas_ia"] las marcas que la IA cita en sus evidencias y que están en el texto que leyó.
    Solo para los multimarca que decidió la IA; sin `pedir` (--llm) se usa lo que haya en la caché."""
    def citas(it: dict) -> str:
        return " | ".join(it["llm"].evidencias)

    decididos = [it for it in items if it["clas"].tipo_negocio == "multimarca" and it["clas"].fuente == "llm"]
    casos: Dict[str, dict] = {}
    for it in decididos:
        it["clave_marcas"] = f"marcas:{it['host']}"
        hit = cache.get(it["clave_marcas"])
        if not hit or hit["citas"] != citas(it):  # otra respuesta de la IA: otras marcas
            casos.setdefault(it["clave_marcas"], {"id": str(len(casos)), "nombre": it["nombre"],
                                                  "evidencias": it["llm"].evidencias, "citas": citas(it)})
    if casos and pedir:
        LOGGER.info("Marcas citadas por la IA: %d webs", len(casos))
        por_id = {c["id"]: k for k, c in casos.items()}

        def guardar(lote: Dict[str, List[str]]) -> None:
            for cid, marcas in lote.items():
                if cid in por_id:
                    cache.put(por_id[cid], {"citas": casos[por_id[cid]]["citas"], "marcas": marcas})
            cache.save()

        await llm.extraer_marcas(list(casos.values()), al_terminar_lote=guardar)
    for it in decididos:
        hit = cache.data.get(it["clave_marcas"])
        if hit and hit["citas"] == citas(it):
            texto = f"{it['sig'].texto} {webs[it['host']].get('ampliado', '')}"
            it["marcas_ia"] = marcas_ia.en_la_web(hit["marcas"], texto, it["nombre"])


def _fabricantes(sig: Signals) -> str:
    """Los fabricantes del catálogo de Shopify, que no salen en el texto de la web, explicados para la IA."""
    if not sig.marcas or "/products.json" not in sig.marcas_url:
        return ""
    return (f"[Campo «fabricante» de una muestra de su catálogo: {', '.join(sig.marcas[:25])}. Lo escribe el dueño: pueden ser marcas "
            "de terceros, colecciones o categorías propias, o el nombre de la tienda, que Shopify pone por defecto y no prueba nada.]")


def _signals_from(entry: Optional[dict]) -> Optional[Signals]:
    if not entry:
        return None
    return Signals(**entry["signals"])


def _cadenas() -> List[str]:
    try:
        return [norm(c).replace(" ", "") for c in json.loads(_CADENAS.read_text(encoding="utf-8"))["cadenas"]]
    except (OSError, ValueError, KeyError):
        return []


def _clientes() -> List[str]:
    try:
        return [norm(c).replace(" ", "") for c in json.loads(_CLIENTES.read_text(encoding="utf-8"))["clientes"]]
    except (OSError, ValueError, KeyError):
        return []


def _es_cliente(nombre: str, clientes: List[str]) -> bool:
    plano = norm(nombre).replace(" ", "")
    return any(c and c in plano for c in clientes)


def _etiqueta_cadena(n_tiendas: int, nombre: str, cadenas: List[str]) -> str:
    """Cadenas de 8+ tiendas (o de la lista): pueden ser objetivo aunque no sean P1 o salgan descartadas."""
    if n_tiendas >= CADENA_MIN:
        return f"CADENA ({n_tiendas} tiendas)"
    plano = norm(nombre).replace(" ", "")
    return "CADENA (config/cadenas.json)" if any(c and c in plano for c in cadenas) else ""


async def analyze(rows: List[dict], args: argparse.Namespace,
                  todas: Optional[List[dict]] = None) -> Tuple[List[dict], List[dict]]:
    """Devuelve (filas de Análisis, filas de «Sin web»). `todas`: el CSV completo cuando `rows`
    es solo una parte, para contar bien las tiendas de cada cadena."""
    brands = load_brands(args.brands_path)
    clientes = _clientes()
    cadenas = _cadenas()
    marcas_cfg = load_marcas_config()
    tipicas = {norm(x) for x in marcas_cfg.get("multimarca_tipicas", [])}
    weights, avatares, eci = load_weights(), load_avatares(), load_eci_locations()
    brand_counts = count_stores_by_brand(todas or rows, name_field="nombre")
    metrics = {"filtered": 0, "analyzed": 0, "stores": 0, "errors": 0, "noweb": 0}

    # Filtro de marcas excluidas (cadenas y competidores): no entran en el análisis.
    kept, sin_web = [], []
    for row in rows:
        nombre = row.get("nombre", "")
        web = _norm_web(row.get("web", ""))
        if is_excluded(nombre, brands):
            metrics["filtered"] += 1
            LOGGER.info("[filtrado] %s", nombre)
        elif not web or is_social_url(web):
            metrics["noweb"] += 1
            n = num_tiendas_for(nombre, brand_counts, (row.get("municipio_origen") or "").strip())
            sin_web.append({**row, "motivo": "solo redes, WhatsApp o directorio" if web else "sin web",
                            "etiqueta": _etiqueta_cadena(n, nombre, cadenas),
                            "ya_cliente": "Sí" if _es_cliente(nombre, clientes) else ""})
        else:
            kept.append(row)
    _emit_stats(metrics)
    LOGGER.info("Sin web propia: %d apartados en la pestaña «Sin web»", len(sin_web))

    # ── A. Webs ──
    hosts: Dict[str, str] = {}
    for row in kept:
        web = _norm_web(row.get("web", ""))
        k = _clave_web(web)
        if k not in hosts or len(web) < len(hosts[k]):  # la URL más corta: la portada mejor que una ficha
            hosts[k] = web
    web_cache = WebCache(_CACHE_DIR / "webs.db", enabled=not args.refresh)
    webs = await _fase_webs(hosts, web_cache, args.concurrency, sin_shopify=args.sin_shopify,
                            archivo=args.archivo)
    llm_cache = JsonCache(_CACHE_DIR / "llm.json", enabled=not args.refresh)
    otro_local = _webs_de_otro_local(kept, webs)

    # ── B. Reglas ──
    items = []
    for i, row in enumerate(kept):
        nombre = row.get("nombre", "")
        municipio = (row.get("municipio_origen") or "").strip()
        web = otro_local.get(i) or _norm_web(row.get("web", ""))
        host = _clave_web(web)
        entry = webs[host]
        sig = _signals_from(entry)
        motivo_cliente = "está en config/clientes_velfix.json" if _es_cliente(nombre, clientes) else ""
        if not motivo_cliente and entry.get("tecnologia") == "Velfix":
            motivo_cliente = "su web está hecha con Velfix (Meigasoft)"
        # Los clientes se clasifican igual que el resto; al final se marcan «Ya cliente» con 0 puntos.
        clas = classify(sig, nombre, marcas_cfg, n_tiendas_dataset=num_tiendas_for(nombre, brand_counts, municipio))
        items.append({"i": i, "row": row, "nombre": nombre, "municipio": municipio, "web": web,
                      "web_fuente": "otro local" if i in otro_local else "maps",
                      "host": host, "entry": entry, "sig": sig, "clas": clas, "cliente": motivo_cliente})

    # ── C. LLM para dudosos ──
    dudosos = [it for it in items if it["clas"].tipo_negocio != "cliente_velfix"
               and it["clas"].confianza < UMBRAL_LLM
               and it["sig"] is not None and it["sig"].ok]  # sin datos: queda en revisión
    # Lo que ya se decidió con la primera lectura vale; del resto se leen más páginas.
    sin_decidir = [it for it in dudosos if not llm.decide(llm_cache.get(f"web:{it['host']}"))]
    if args.llm:
        await _fase_ampliar({it["host"]: it["sig"].final_url or it["web"] for it in sin_decidir}, webs, web_cache, args.concurrency)
    ampliables = {it["host"] for it in sin_decidir if webs[it["host"]].get("ampliado")}
    casos, by_id = [], {}
    for it in dudosos:
        key = it["llm_key"] = f"web:{it['host']}"
        texto = it["sig"].texto
        if it["host"] in ampliables and (args.llm or llm_cache.get(f"web+:{it['host']}")):
            key = it["llm_key"] = f"web+:{it['host']}"
            texto = webs[it["host"]]["ampliado"]
        fabricantes = _fabricantes(it["sig"])
        if fabricantes and not llm.decide(llm_cache.get(key)) and (args.llm or llm_cache.get(f"webv:{it['host']}")):
            key = it["llm_key"] = f"webv:{it['host']}"
            texto = f"{fabricantes} {texto}"
        hit = llm_cache.get(key)
        if hit:
            it["llm"] = Clasificacion(**hit)
        elif key not in by_id:
            by_id[key] = str(len(by_id))
            casos.append({"id": by_id[key], "nombre": it["nombre"], "municipio": it["municipio"],
                          "categoria": it["row"].get("categoria", ""), "web": it["web"], "texto": texto})
    if casos and not args.llm:
        LOGGER.info("LLM desactivado: %d webs dudosas quedan en revisión (relanza con --llm para clasificarlas)", len(casos))
    elif casos:
        LOGGER.info("LLM: %d negocios dudosos a Claude Sonnet en %d lotes", len(casos), -(-len(casos) // llm.BATCH))
        id_to_key = {v: k for k, v in by_id.items()}

        def guardar(lote: Dict[str, Clasificacion]) -> None:
            for cid, cl in lote.items():
                if cid in id_to_key:
                    llm_cache.put(id_to_key[cid], cl.to_dict())
            llm_cache.save()

        if not await llm.classify_with_llm(casos, al_terminar_lote=guardar):
            LOGGER.warning("LLM sin respuestas: ¿sesión de 'claude' caducada? Ejecuta 'claude auth login'. Los dudosos quedan en revisión.")
    for it in items:
        if "llm_key" in it and "llm" not in it:
            # Si el lote ampliado falló, vale lo que se dijo con la primera lectura.
            hit = llm_cache.data.get(it["llm_key"]) or llm_cache.get(f"web:{it['host']}")
            if hit:
                it["llm"] = Clasificacion(**hit)
        if it.get("llm"):
            it["clas"] = llm.merge(it["clas"], it["llm"])
    await _fase_marcas_ia(items, webs, llm_cache, args.llm)

    # ── D. Puerta + scoring ──
    out = []
    for it in items:
        row, sig, entry, c = it["row"], it["sig"], it["entry"] or {}, it["clas"]
        nombre, municipio = it["nombre"], it["municipio"]
        es_tienda, tecnologia = entry.get("es_tienda", "-"), entry.get("tecnologia", "-")
        if es_tienda == "Sí":
            metrics["stores"] += 1
        if it["web"] and it["host"] and not (sig and sig.ok):
            metrics["errors"] += 1

        marcas = [m for m in (sig.marcas if sig else []) if norm(m) not in norm(nombre)]
        n_web = len(marcas)
        marcas = marcas_ia.sumar(marcas, it.get("marcas_ia"))
        parcial = len(marcas) > n_web
        if parcial:  # ya no es cierto: las nombra en el texto
            c.evidencias = [e for e in c.evidencias if e != SIN_MARCAS]
        n_tip = sum(1 for m in marcas if norm(m) in tipicas)
        n_tiendas_web = sig.num_tiendas_web if sig else None
        n_tiendas_total = n_tiendas_web if n_tiendas_web else num_tiendas_for(nombre, brand_counts, municipio)
        etiqueta_especial = _etiqueta_cadena(n_tiendas_total, nombre, cadenas)
        evid_txt = "; ".join(c.evidencias)
        base = {k: v for k, v in row.items()}
        fila = {
            **base,
            "es_tienda": es_tienda, "tecnologia": tecnologia,
            "cif_nif": entry.get("cif_nif", ""), "cif_tipo": entry.get("cif_tipo", ""), "cif_url": entry.get("cif_url", ""),
            "web_error": entry.get("error", ""),
            "web_analizada": it["web"] if it["web_fuente"] != "maps" else "", "web_fuente": f"copia archivada {entry['archivo']}" if entry.get("archivo") else it["web_fuente"],
            "tipo_negocio": c.tipo_negocio, "etiqueta": etiqueta_especial,
            "confianza": round(c.confianza, 2), "evidencias": evid_txt,
            "num_marcas": len(marcas) if sig else "", "marcas_detectadas": ", ".join(marcas[:40]),
            "marcas_fuente": ("catálogo + IA" if n_web else "IA (mínimo)") if parcial else "catálogo" if marcas else "",
            "num_tiendas_web": n_tiendas_web if n_tiendas_web is not None else "",
            "provincias_tiendas": ", ".join(PROVINCIAS.get(p, p) for p in (sig.provincias if sig else [])),
            "sector_real": sig.sector_real if sig and sig.ok else "",
            "subsector": sig.subsector if sig and sig.ok else "",
            "publico": ", ".join(sig.publico) if sig and sig.ok else "",
        }
        etiqueta = _TIPO_LABEL.get(c.tipo_negocio, c.tipo_negocio)
        principal = c.evidencias[0] if c.evidencias else ""

        if c.tipo_negocio != "multimarca":
            revision = c.tipo_negocio == "dudoso"
            fila.update(motivo_descarte="" if revision else c.tipo_negocio,
                        revisar_manual="Sí" if revision else "",
                        prioridad="revision" if revision else "descartado", puntuacion="",
                        justificacion=f"{etiqueta} — {principal}")
        else:
            lat, lon = None, None
            if (row.get("lat") or "").strip() and (row.get("lon") or "").strip():
                try:
                    lat, lon = float(row["lat"]), float(row["lon"])
                except ValueError:
                    lat, lon = None, None
            if lat is None:
                lat, lon = coords_from_maps_url(row.get("maps_url", ""))
            n_tiendas = n_tiendas_web if n_tiendas_web else num_tiendas_for(nombre, brand_counts, municipio)
            if es_tienda == "Sí":
                madurez = "ecommerce_funcional"
            else:  # web sin venta online, o que no cargó
                madurez = "solo_redes_sociales" if sig and sig.ok else "web_no_accesible"
            ctx = {
                "lat": lat, "lon": lon,
                "poblacion": (get_poblacion_municipio(municipio) if municipio else None) or 0,
                "num_tiendas": n_tiendas, "madurez": madurez,
                "tecnologia": tecnologia if tecnologia not in ("", "-") else None,
                "num_marcas": len(marcas) if marcas else None, "n_tipicas": n_tip, "marcas_parcial": parcial,
            }
            score = compute_score(ctx, eci_locations=eci, avatares=avatares, weights=weights)
            prioridad = score["prioridad"]
            nota = ""
            if etiqueta_especial and prioridad == "P1":
                prioridad, nota = "P2", " | cadena: como máximo P2"
            fila.update(motivo_descarte="", revisar_manual="",
                        prioridad=prioridad, puntuacion=score["puntuacion_total"],
                        justificacion=f"{etiqueta} — {principal} | {score['justificacion']}{nota}")
        # Ya cliente: sigue en las listas, con 0 puntos (interés nulo para captación).
        fila["prioridad_sin_cliente"] = fila["prioridad"] if it["cliente"] else ""
        if it["cliente"]:
            fila.update(prioridad="Ya cliente", puntuacion=0, revisar_manual="",
                        justificacion=f"Ya cliente ({it['cliente']}) — sin serlo sería {fila['prioridad_sin_cliente']}")
        fila["email"] = entry.get("email") or fictitious_email(nombre)
        out.append(fila)
        metrics["analyzed"] += 1
        LOGGER.info("[analizado] %s | %s (%.2f, %s) → %s %s", nombre, c.tipo_negocio, c.confianza, c.fuente,
                    fila["prioridad"], fila["puntuacion"])
    _emit_stats(metrics)

    tipos: Dict[str, int] = {}
    prios: Dict[str, int] = {}
    for f in out:
        tipos[f["tipo_negocio"]] = tipos.get(f["tipo_negocio"], 0) + 1
        prios[str(f["prioridad"])] = prios.get(str(f["prioridad"]), 0) + 1
    LOGGER.info("ICP tipos: %s", json.dumps(tipos, ensure_ascii=False))
    LOGGER.info("ICP prioridades: %s", json.dumps(prios, ensure_ascii=False))
    con_cif = sum(1 for e in webs.values() if e.get("cif_nif"))
    legibles = sum(1 for e in webs.values() if e["signals"].get("ok"))
    LOGGER.info("CIF/NIF: %d webs de %d legibles (%d visitadas)", con_cif, legibles, len(webs))
    return out, sin_web


def _celda(v):
    """Excel no admite caracteres de control, y un texto que empieza por «=» sería una fórmula."""
    if not isinstance(v, str):
        return v
    v = ILLEGAL_CHARACTERS_RE.sub("", v)
    return f"'{v}" if v.startswith("=") else v


def write_xlsx(path: str, rows: List[dict], analysis_rows: List[dict], sin_web: Optional[List[dict]] = None) -> None:
    wb = openpyxl.Workbook(write_only=True)
    for titulo, filas, quitar in (("Datos originales", rows, set()), ("Análisis", analysis_rows, _ANALYSIS_DROP),
                                  ("Sin web", sin_web, _ANALYSIS_DROP)):
        if filas is None:
            continue
        ws = wb.create_sheet(titulo)
        if filas:
            headers = [h for h in filas[0] if h not in quitar]
            ws.append(headers)
            for row in filas:
                ws.append([_celda(row.get(h, "")) for h in headers])
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)


async def _run(args: argparse.Namespace) -> None:
    start = time.perf_counter()
    rows = _dedup_rows(_read_csv(args.csv_path))
    LOGGER.info("Registros en CSV: %d", len(rows))
    todas = rows
    if args.comunidad:
        pedidas = {norm(c) for c in args.comunidad}
        rows = [r for r in todas if norm(r.get("comunidad", "")) in pedidas]
        LOGGER.info("Comunidad %s: %d registros", ", ".join(args.comunidad), len(rows))
        if not rows:
            raise SystemExit("Ningún registro de esa comunidad en el CSV")
    analysis_rows, sin_web = await analyze(rows, args, todas)
    # No es <csv>.xlsx: junto a todas.csv ya hay un todas.xlsx que es la entrega nacional.
    csv_path = Path(args.csv_path)
    xlsx = args.xlsx_path or str(csv_path.with_name(csv_path.stem + "_analisis.xlsx"))
    write_xlsx(xlsx, rows, analysis_rows, sin_web)
    LOGGER.info("XLSX guardado: %s", xlsx)
    LOGGER.info("── Resumen análisis ── total=%d analizados=%d elapsed_s=%.1f",
                len(rows), len(analysis_rows), time.perf_counter() - start)


def _emit_stats(metrics: dict) -> None:
    LOGGER.info(
        "ASTATS filtered=%d analyzed=%d stores=%d errors=%d noweb=%d",
        metrics["filtered"], metrics["analyzed"], metrics["stores"], metrics["errors"], metrics["noweb"],
    )


def main() -> None:
    setup_logging()
    try:
        asyncio.run(_run(build_parser().parse_args()))
    except SinConexion as exc:
        LOGGER.error("%s", exc)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
