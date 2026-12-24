"""Rastreo por varias comunidades con Places API: primero mide gratis, después paga lo mínimo.

    python -m src.engine_api.nacional medir        --db out/nacional/estado.db   # 0 $
    python -m src.engine_api.nacional presupuesto  --db out/nacional/estado.db   # sin red
    python -m src.engine_api.nacional pagar        --db ... --max-usd 100        # GASTA DINERO
    python -m src.engine_api.nacional exportar     --db ... --salida out/nacional

- medir: solo pide `places.id` (SKU «Essentials IDs Only», gratis e ilimitado). Cada municipio es su
  rectángulo; si una zona devuelve >= UMBRAL resultados se parte en 4 cuadrantes exactos (Google
  devuelve 60 como máximo) y se saltan los que no tocan el polígono municipal.
- pagar: cubre cada tienda una sola vez, aunque salga en varias zonas o categorías. Cada respuesta se
  guarda al llegar, así que se puede cortar y reanudar sin volver a pagar.
"""
from __future__ import annotations

import argparse
import asyncio
import heapq
import json
import logging
import sqlite3
import time
import urllib.parse
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

import aiohttp

from src.comunidad.dataset import list_comunidades, load_municipios
from src.engine_api.client import ENDPOINT, FIELD_MASK
from src.engine_api.errors import FatalHTTPError, RetryableHTTPError
from src.engine_api.mapper import map_place
from src.engine_api.secrets import resolve_api_key
from src.geo.nominatim import NOMINATIM_URL, USER_AGENT
from src.pipeline.export_csv import export_csv
from src.utils.logging import setup_logging
from src.utils.retry import retry_async

LOGGER = logging.getLogger("src.engine_api.nacional")

EXCLUIDAS = ("Comunidad de Madrid", "Cataluña", "Canarias", "Islas Baleares")
CATEGORIAS = {
    "ropa": ("tiendas de ropa", "clothing_store"),
    "calzado": ("zapaterías", "shoe_store"),
    "deporte": ("tiendas de deportes", "sporting_goods_store"),
    "infantil": ("tiendas de moda infantil", "clothing_store"),
}
# Municipios que OpenStreetMap solo reconoce por su nombre oficial.
OFICIALES = {
    "El Grove": "O Grove", "La Estrada": "A Estrada", "Noya": "Noia", "Rianjo": "Rianxo", "Órdenes": "Ordes",
    "Villagarcía de Arosa": "Vilagarcía de Arousa", "Villanueva de Arosa": "Vilanova de Arousa",
    "Zumaya": "Zumaia", "Esparraguera": "Esparreguera", "Las Franquesas del Vallés": "Les Franqueses del Vallès",
    "Llinás del Vallés": "Llinars del Vallès", "Molins de Rey": "Molins de Rei", "Mollerusa": "Mollerussa",
    "San Andrés de Llavaneras": "Sant Andreu de Llavaneres", "San Andrés de la Barca": "Sant Andreu de la Barca",
    "San Juan de Torruella": "Sant Joan de Vilatorrada", "San Vicente de Castellet": "Sant Vicenç de Castellet",
    "Santa Margarita de Montbuy": "Santa Margarida de Montbui",
    "Santa Perpetua de Moguda": "Santa Perpètua de Mogoda", "Vilaseca": "Vila-seca",
}
UMBRAL = 40          # con 3 páginas (60) está llena; desde 2 se divide por prudencia: medir es gratis
MAX_NIVEL = 14
POR_SEGUNDO = 9.0    # la cuota por defecto de Text Search es 600/minuto
USD_PAGINA, USD_DETALLE, GRATIS = 0.035, 0.020, 1000  # Enterprise; 1.000 gratis/mes por cada SKU
MASK_IDS = "places.id,nextPageToken"
MASK_PAGO = "places.id," + FIELD_MASK
MASK_DETALLE = ",".join(c[len("places."):] for c in MASK_PAGO.split(",") if c.startswith("places."))

Rect = Tuple[float, float, float, float]  # oeste, sur, este, norte


def cuadrantes(r: Rect) -> List[Rect]:
    """Parte en 4 sin huecos ni solapes: los cuadrantes comparten exactamente el punto medio."""
    o, s, e, n = r
    x, y = (o + e) / 2, (s + n) / 2
    return [(o, s, x, y), (x, s, e, y), (o, y, x, n), (x, y, e, n)]


def abrir(path: str) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS municipio(clave TEXT PRIMARY KEY, comunidad TEXT, nombre TEXT,
            provincia TEXT, poblacion INT, poligono TEXT);
        CREATE TABLE IF NOT EXISTS zona(id TEXT PRIMARY KEY, clave TEXT, cat TEXT, nivel INT, rect TEXT,
            paginas TEXT);
        CREATE TABLE IF NOT EXISTS tienda(id TEXT PRIMARY KEY, datos TEXT, consulta TEXT, cuando TEXT);
        CREATE TABLE IF NOT EXISTS pago(cuando TEXT, mes TEXT, sku TEXT, ref TEXT);
        CREATE TABLE IF NOT EXISTS intento(ref TEXT PRIMARY KEY);
    """)
    return db


class Ritmo:
    """Reparte las peticiones para no pasar de la cuota por minuto."""

    def __init__(self, por_segundo: float) -> None:
        self.paso, self.turno = 1 / por_segundo, 0.0

    async def esperar(self) -> None:
        ahora = time.monotonic()
        self.turno = max(self.turno + self.paso, ahora)
        await asyncio.sleep(self.turno - ahora)


async def _json(sesion, metodo: str, url: str, mask: str, key: str, ritmo: Ritmo, body=None) -> dict:
    async def intento():
        await ritmo.esperar()
        async with sesion.request(metodo, url, json=body,
                                  headers={"X-Goog-Api-Key": key, "X-Goog-FieldMask": mask}) as r:
            if r.status == 429 or r.status >= 500:
                raise RetryableHTTPError(r.status)
            datos = await r.json()
            if r.status >= 400:
                raise FatalHTTPError(r.status, datos)
            return datos
    try:
        return await intento()
    except FatalHTTPError:
        raise
    except Exception:  # noqa: BLE001 — red, 429 o 5xx: Google no los cobra
        return await retry_async(intento, attempts=5, base_delay=2.0)


def cuerpo(cat: str, rect: Rect, token: Optional[str]) -> dict:
    texto, tipo = CATEGORIAS[cat]
    o, s, e, n = rect
    b = {"textQuery": texto, "languageCode": "es", "regionCode": "ES", "pageSize": 20,
         "includedType": tipo, "strictTypeFiltering": True,
         "locationRestriction": {"rectangle": {"low": {"latitude": s, "longitude": o},
                                               "high": {"latitude": n, "longitude": e}}}}
    if token:
        b["pageToken"] = token
    return b


# ── Medición gratuita ──────────────────────────────────────────────────────

async def cargar_municipios(db, comunidades: Iterable[str], min_pob: int) -> None:
    """Guarda el polígono municipal de cada municipio (Nominatim, 1 petición por segundo)."""
    from shapely.geometry import shape

    hechos = {c for (c,) in db.execute("SELECT clave FROM municipio")}
    faltan = [(com, m) for com in comunidades for m in load_municipios(com, min_pob)
              if f"{m['nombre']}|{m['provincia']}" not in hechos]
    if faltan:
        LOGGER.info("Polígonos: %d por descargar", len(faltan))
    async with aiohttp.ClientSession(headers={"User-Agent": USER_AGENT, "Accept-Language": "es"}) as ses:
        for i, (com, m) in enumerate(faltan, 1):
            q = urllib.parse.urlencode({"q": f"{OFICIALES.get(m['nombre'], m['nombre'])}, {m['provincia']}, España", "format": "json",
                                        "polygon_geojson": 1, "limit": 5, "countrycodes": "es"})

            async def pedir():
                async with ses.get(f"{NOMINATIM_URL}?{q}", timeout=aiohttp.ClientTimeout(total=30)) as r:
                    r.raise_for_status()
                    return await r.json()

            res = await retry_async(pedir, attempts=4, base_delay=3)
            pol = next((x["geojson"] for x in res
                        if x.get("class") == "boundary" and x.get("type") == "administrative"
                        and x["geojson"]["type"] in ("Polygon", "MultiPolygon")
                        and x.get("addresstype") not in ("province", "state", "county", "state_district")), None)
            if pol is None or not shape(pol).is_valid and shape(pol).buffer(0).is_empty:
                LOGGER.warning("SIN POLÍGONO: %s (%s)", m["nombre"], m["provincia"])
            else:
                db.execute("INSERT OR REPLACE INTO municipio VALUES(?,?,?,?,?,?)",
                           (f"{m['nombre']}|{m['provincia']}", com, m["nombre"], m["provincia"],
                            int(m["poblacion"]), json.dumps(pol)))
                db.commit()
            if i % 50 == 0 or i == len(faltan):
                LOGGER.info("Polígonos: %d/%d", i, len(faltan))
            await asyncio.sleep(1.0)


async def medir(db, comunidades: Iterable[str], pedir_ids, hilos: int = 40) -> None:
    """Recorre el árbol de zonas. `pedir_ids(cat, rect)` devuelve una lista de páginas de ids."""
    from shapely.geometry import box, shape
    from shapely.prepared import prep

    marcas = ",".join("?" * len(list(comunidades)))
    munis = db.execute(f"SELECT clave, poligono FROM municipio WHERE comunidad IN ({marcas}) ORDER BY clave",
                       list(comunidades)).fetchall()
    ya = {i: json.loads(p) for i, p in db.execute("SELECT id, paginas FROM zona")}
    cola: asyncio.Queue = asyncio.Queue()
    formas = {}
    for clave, pol in munis:
        forma = shape(json.loads(pol)).buffer(0)
        formas[clave] = prep(forma)
        for cat in CATEGORIAS:
            cola.put_nowait((clave, cat, "0", forma.bounds))
    hechas = 0
    errores: List[Exception] = []

    async def obrero() -> None:
        nonlocal hechas
        while True:
            clave, cat, ruta, rect = await cola.get()
            try:
                zid = f"{clave}|{cat}|{ruta}"
                if errores:
                    continue
                if zid in ya:
                    paginas = ya[zid]
                else:
                    paginas = await pedir_ids(cat, rect)
                    db.execute("INSERT OR REPLACE INTO zona VALUES(?,?,?,?,?,?)",
                               (zid, clave, cat, len(ruta) - 1, json.dumps(rect), json.dumps(paginas)))
                    hechas += 1
                    if hechas % 500 == 0:
                        db.commit()
                        LOGGER.info("Zonas medidas: %d (en cola: %d)", hechas, cola.qsize())
                if sum(map(len, paginas)) >= UMBRAL and len(ruta) <= MAX_NIVEL:
                    for n, hijo in enumerate(cuadrantes(rect)):
                        if formas[clave].intersects(box(*hijo)):
                            cola.put_nowait((clave, cat, ruta + str(n), hijo))
            except Exception as exc:  # noqa: BLE001 — se para todo; lo medido queda guardado
                errores.append(exc)
            finally:
                cola.task_done()

    obreros = [asyncio.create_task(obrero()) for _ in range(hilos)]
    await cola.join()
    for o in obreros:
        o.cancel()
    db.commit()
    if errores:
        raise errores[0]
    LOGGER.info("Medición terminada: %d zonas nuevas", hechas)


# ── Plan de pago: cubrir todas las tiendas con el menor gasto ──────────────

def cargar_zonas(db, comunidades: Optional[Iterable[str]] = None) -> Dict[str, List[List[str]]]:
    com = set(comunidades or [])
    return {i: json.loads(p) for i, p, c in db.execute(
        "SELECT z.id, z.paginas, m.comunidad FROM zona z JOIN municipio m USING(clave)")
        if p != "[]" and (not com or c in com)}


class Plan:
    """Elige siempre la consulta con más tiendas nuevas por página (voraz, con cola perezosa)."""

    def __init__(self, zonas: Dict[str, List[List[str]]], cubiertas: Iterable[str] = (),
                 intentadas: Iterable[str] = ()) -> None:
        self.zonas = zonas
        usadas = set(intentadas)
        self.faltan: Set[str] = {i for z in zonas.values() for p in z for i in p} - set(cubiertas)
        self.cola = [(-self._mejor(z)[0], z) for z in zonas if z not in usadas]
        heapq.heapify(self.cola)

    def _mejor(self, z: str) -> Tuple[float, int]:
        mejor, nuevas = (0.0, 0), set()
        for n, pagina in enumerate(self.zonas[z], 1):
            nuevas |= self.faltan.intersection(pagina)
            mejor = max(mejor, (len(nuevas) / n, n))
        return mejor

    def siguiente(self) -> Optional[Tuple[str, int]]:
        """(zona, nº de páginas) o None cuando ya sale más barato pedir las tiendas sueltas."""
        while self.cola:
            _, z = heapq.heappop(self.cola)
            ratio, n = self._mejor(z)
            if ratio * USD_DETALLE <= USD_PAGINA:
                continue
            if self.cola and -self.cola[0][0] > ratio:
                heapq.heappush(self.cola, (-ratio, z))
                continue
            return z, n
        return None

    def cubrir(self, ids: Iterable[str]) -> None:
        self.faltan.difference_update(ids)


def simular(zonas, cubiertas=(), intentadas=()) -> Dict[str, int]:
    plan = Plan(zonas, cubiertas, intentadas)
    total, paginas = len(plan.faltan), 0
    while True:
        paso = plan.siguiente()
        if paso is None:
            return {"tiendas": total, "paginas": paginas, "detalles": len(plan.faltan)}
        z, n = paso
        paginas += n
        plan.cubrir(i for p in zonas[z][:n] for i in p)


def coste(paginas: int, detalles: int, meses: int = 1) -> float:
    libre = GRATIS * meses
    return round(max(0, paginas - libre) * USD_PAGINA + max(0, detalles - libre) * USD_DETALLE, 2)


# ── Pago ───────────────────────────────────────────────────────────────────

def _gastado(db) -> Tuple[float, Counter]:
    """USD de todos los meses de este rastreo y uso del mes actual por SKU."""
    usd, mes = 0.0, datetime.now(timezone.utc).strftime("%Y-%m")
    actual: Counter = Counter()
    for m, sku, n in db.execute("SELECT mes, sku, COUNT(*) FROM pago GROUP BY mes, sku"):
        usd += max(0, n - GRATIS) * (USD_PAGINA if sku == "pagina" else USD_DETALLE)
        if m == mes:
            actual[sku] = n
    return usd, actual


async def pagar(db, zonas, pedir_pagina, pedir_detalle, max_usd: float, solo_gratis: bool = False) -> dict:
    """Una petición cada vez: antes de cada una se comprueba el tope y después se guarda."""
    cubiertas = {i for (i,) in db.execute("SELECT id FROM tienda")}
    intentadas = {r for (r,) in db.execute("SELECT ref FROM intento")}
    plan = Plan(zonas, cubiertas, intentadas)
    usd, uso = _gastado(db)
    parada = ""

    def permitido(sku: str) -> bool:
        nonlocal parada
        precio = 0.0 if uso[sku] < GRATIS else (USD_PAGINA if sku == "pagina" else USD_DETALLE)
        if solo_gratis and precio:
            parada = "cuota gratis agotada"
        elif usd + precio > max_usd + 1e-9:
            parada = f"tope de {max_usd:.2f} $ alcanzado"
        return not parada

    def anotar(sku: str, ref: str, lugares: List[dict], consulta: str) -> None:
        nonlocal usd
        ahora = datetime.now(timezone.utc)
        if uso[sku] >= GRATIS:
            usd += USD_PAGINA if sku == "pagina" else USD_DETALLE
        uso[sku] += 1
        db.execute("INSERT INTO pago VALUES(?,?,?,?)", (ahora.isoformat(), ahora.strftime("%Y-%m"), sku, ref))
        for p in lugares:
            db.execute("INSERT OR IGNORE INTO tienda VALUES(?,?,?,?)",
                       (p["id"], json.dumps(p, ensure_ascii=False), consulta, ahora.strftime("%Y-%m-%dT%H:%M:%SZ")))
        db.commit()
        plan.cubrir(p["id"] for p in lugares)
        if sum(uso.values()) % 100 == 0:
            LOGGER.info("Pagado: %d páginas + %d detalles este mes | %.2f $ | faltan %d tiendas",
                        uso["pagina"], uso["detalle"], usd, len(plan.faltan))

    while not parada:
        paso = plan.siguiente()
        if paso is None:
            break
        z, n = paso
        token = None
        for num in range(n):
            if not permitido("pagina"):
                break
            datos = await pedir_pagina(z, token)
            anotar("pagina", f"{z}#{num}", datos.get("places") or [], z)
            token = datos.get("nextPageToken")
            if not token:
                break
        if not parada:
            db.execute("INSERT OR IGNORE INTO intento VALUES(?)", (z,))
            db.commit()
    pend_paginas = bool(parada)
    for i in sorted(plan.faltan) if not pend_paginas else []:
        if f"d:{i}" in intentadas:
            continue
        if not permitido("detalle"):
            break
        try:
            datos = await pedir_detalle(i)
        except FatalHTTPError as exc:
            if exc.status != 404:   # 404: la ficha ya no existe
                raise
            datos = None
        anotar("detalle", i, [datos] if datos else [], "detalle")
        db.execute("INSERT OR IGNORE INTO intento VALUES(?)", (f"d:{i}",))
        db.commit()
    return {"usd": round(usd, 2), "uso_mes": dict(uso), "faltan": len(plan.faltan), "parada": parada or "completo"}


# ── Exportación ────────────────────────────────────────────────────────────

def exportar(db, salida: str, comunidades: Optional[Iterable[str]] = None) -> Dict[str, int]:
    """Un CSV por comunidad y categoría, más un CSV y un Excel únicos sin duplicados.
    Con `comunidades` se dejan para después las tiendas ya pagadas de otras (zonas fronterizas)."""
    import csv

    from shapely.geometry import Point, shape
    from shapely.strtree import STRtree

    munis = db.execute("SELECT clave, comunidad, nombre, provincia, poligono FROM municipio").fetchall()
    formas = [shape(json.loads(m[4])).buffer(0) for m in munis]
    arbol = STRtree(formas)
    cats: Dict[str, Set[str]] = {}
    for cat, paginas in db.execute("SELECT cat, paginas FROM zona"):
        for p in json.loads(paginas):
            for i in p:
                cats.setdefault(i, set()).add(cat)
    grupos: Dict[Tuple[str, str], list] = {}
    todas, fuera, otras = [], 0, 0
    for i, datos, consulta, cuando in db.execute("SELECT id, datos, consulta, cuando FROM tienda ORDER BY id"):
        p = json.loads(datos)
        loc = p.get("location") or {}
        punto = Point(loc.get("longitude", 0), loc.get("latitude", 0))
        k = next((int(j) for j in arbol.query(punto) if formas[int(j)].covers(punto)), None)
        if k is None:   # el rectángulo sobresale del municipio: cae en uno fuera del ámbito
            fuera += 1
            continue
        _, com, nombre, prov, _ = munis[k]
        if comunidades and com not in comunidades:
            otras += 1
            continue
        r = map_place(p, source_query=consulta, municipio_origen=nombre, retrieved_at_utc=cuando)
        # Google puede devolver al pagar una tienda que no salió al medir: vale la categoría de esa consulta.
        suyas = cats.get(i) or set(consulta.split("|")[2:3])
        orden = [c for c in CATEGORIAS if c in suyas]
        for c in orden:
            grupos.setdefault((com, c), []).append(r)
        todas.append({**r.to_dict(), "place_id": i, "provincia": prov, "comunidad": com,
                      "categorias_busqueda": ", ".join(orden)})
    base = Path(salida)
    for (com, c), rs in grupos.items():
        carpeta = base / com
        carpeta.mkdir(parents=True, exist_ok=True)
        export_csv(str(carpeta / f"{c}.csv"), rs)
    if todas:
        with open(base / "todas.csv", "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(todas[0]))
            w.writeheader()
            w.writerows(todas)
        tengo = {i for (i,) in db.execute("SELECT id FROM tienda")}
        # Las fichas ya pedidas que Google dio por inexistentes (404) no están pendientes.
        tengo |= {r[2:] for (r,) in db.execute("SELECT ref FROM intento WHERE ref LIKE 'd:%'")}
        estimadas, vistas = {}, set()
        for c in sorted({m[1] for m in munis}, key=lambda c: ORDEN.index(c) if c in ORDEN else 99):
            ids = {i for z in cargar_zonas(db, [c]).values() for pag in z for i in pag} - vistas
            vistas |= ids   # las de zonas fronterizas cuentan solo en la primera comunidad
            estimadas[c] = (len(ids), len(ids - tengo))
        _excel(base / "todas.xlsx", todas, estimadas, dict(Counter(m[1] for m in munis)), fuera)
    return {"tiendas": len(todas), "fuera_de_ambito": fuera, "de_otras_comunidades": otras,
            "ficheros": len(grupos)}


COLUMNAS = [  # clave, título, ancho, descripción para la pestaña de criterios
    ("nombre", "Nombre", 34, "Nombre del negocio en Google Maps."),
    ("categorias_busqueda", "Categorías buscadas", 22, "En cuáles de nuestras búsquedas apareció: ropa, calzado, deporte o infantil. Puede haber varias."),
    ("categoria", "Categoría de Google", 24, "Categoría principal que Google asigna al negocio."),
    ("municipio_origen", "Municipio", 24, "Municipio en el que está la tienda, según sus coordenadas."),
    ("provincia", "Provincia", 16, "Provincia del municipio."),
    ("direccion", "Dirección", 48, "Dirección completa según Google."),
    ("telefono", "Teléfono", 15, "Teléfono según Google. Vacío si no lo publica."),
    ("web", "Web", 36, "Web según Google. Puede ser un perfil de red social."),
    ("rating", "Valoración", 11, "Nota media de las reseñas, de 1 a 5."),
    ("maps_url", "Google Maps", 36, "Enlace a la ficha."),
    ("lat", "Latitud", 12, "Coordenada."),
    ("lon", "Longitud", 12, "Coordenada."),
    ("place_id", "ID de Google", 30, "Identificador único de la ficha. Es la clave para evitar duplicados."),
    ("retrieved_at_utc", "Fecha de descarga (UTC)", 22, "Momento en que se descargó la ficha."),
]
ORDEN = ["Galicia", "Principado de Asturias", "Castilla y León", "Castilla-La Mancha", "La Rioja", "Extremadura",
         "Andalucía", "Aragón", "Cantabria", "Navarra", "Región de Murcia", "Comunidad Valenciana", "País Vasco",
         "Cataluña", "Comunidad de Madrid"]


def _criterios(municipios: int, fuera: int) -> List[Tuple[str, str]]:
    return [
        ("Objetivo", "Obtener el listado de tiendas de ropa, calzado, deporte y moda infantil de España, por comunidades."),
        ("Fuente", "Google Maps, mediante su API oficial (Places API, búsqueda por texto y detalle de ficha)."),
        ("Comunidades", "15: todas menos Baleares y Canarias. Ceuta y Melilla tampoco están incluidas."),
        ("Orden de descarga", ", ".join(ORDEN) + "."),
        ("Municipios", f"Los de 10.000 habitantes o más: {municipios} en total."),
        *((f"Búsqueda: {c}", f"Texto «{t}», limitado al tipo de Google «{g}».") for c, (t, g) in CATEGORIAS.items()),
        ("Sinónimos", "Se hace una sola búsqueda por categoría. No se han buscado sinónimos."),
        ("División por zonas", f"Google devuelve 60 resultados como máximo por búsqueda. Cuando una zona devuelve {UMBRAL} o más, "
                               "se divide en cuatro rectángulos iguales, sin huecos ni solapes, y se repite hasta que ninguno llega a esa cifra."),
        ("Duplicados", "Cada tienda aparece una sola vez, identificada por su ID de Google. Dos locales de una misma cadena son dos tiendas."),
        ("Asignación de municipio", "Por las coordenadas de la tienda y los límites municipales de OpenStreetMap."),
        ("Tiendas descartadas", f"Las que caen fuera de los municipios incluidos, por estar en municipios vecinos: {fuera} hasta ahora."),
        ("Filtros no aplicados", "No se ha hecho ningún análisis ni limpieza. Hay cadenas, franquicias y algún negocio que no es de moda, "
                                 "como guarderías, joyerías o tiendas de bicicletas."),
        ("Límites de los datos", "Google puede no mostrar alguna tienda, y hay fichas desactualizadas o sin teléfono ni web."),
        ("Estimación por comunidad", "La columna «Tiendas estimadas» sale de una medición previa del 23 de diciembre de 2026. Incluye tiendas "
                                     "de municipios vecinos que después se descartan, por eso suele ser algo mayor que la cifra final."),
        *((f"Columna: {t}", d) for _, t, _, d in COLUMNAS),
    ]


def _excel(path: Path, filas: List[dict], estimadas: Dict[str, Tuple[int, int]], municipios: Dict[str, int],
           fuera: int) -> None:
    """Resumen + criterios + una pestaña por comunidad. `estimadas`: {comunidad: (medidas, pendientes)}."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    fuente, negrita = Font(name="Arial", size=10), Font(name="Arial", size=10, bold=True)
    relleno = PatternFill("solid", fgColor="FDE9D9")

    def cabecera(ws, fila: int, titulos: List[str], anchos: List[int]) -> None:
        for n, (t, a) in enumerate(zip(titulos, anchos), 1):
            c = ws.cell(fila, n, t)
            c.font, c.fill, c.alignment = negrita, relleno, Alignment(wrap_text=True, vertical="center")
            ws.column_dimensions[get_column_letter(n)].width = a

    por_com: Dict[str, List[dict]] = {}
    for f in filas:
        por_com.setdefault(f["comunidad"], []).append(f)
    wb = Workbook()
    res = wb.active
    res.title = "Resumen"
    res["A1"] = "Rastreo de tiendas de toda España por comunidades"
    res["A1"].font = Font(name="Arial", size=14, bold=True)
    res["A2"] = ("Una tienda puede estar en varias categorías, así que la suma de categorías supera al número de tiendas. "
                 f"Actualizado el {datetime.now().strftime('%d/%m/%Y')}.")
    res["A2"].font = fuente
    cabecera(res, 4, ["Comunidad", "Estado", "Municipios", "Tiendas estimadas", "Tiendas descargadas", "Pendientes",
                      "Ropa", "Calzado", "Deporte", "Infantil", "Con teléfono", "Con web", "% con teléfono", "% con web"],
             [26, 14, 12, 12, 13, 12, 10, 10, 10, 10, 12, 10, 12, 10])
    letra = {k: get_column_letter(n) for n, (k, *_) in enumerate(COLUMNAS, 1)}
    f0 = 5
    for n, com in enumerate([c for c in ORDEN if c in estimadas], f0):
        medidas, pend = estimadas[com]
        hay = com in por_com
        # INDIRECT: la fórmula sobrevive cuando se sustituye la pestaña de la comunidad
        col = lambda k: f"INDIRECT(\"'\"&$A{n}&\"'!{letra[k]}:{letra[k]}\")"  # noqa: E731
        fila = [com, ("Parcial" if pend else "Completa") if hay else "Pendiente", municipios[com], medidas]
        if hay:
            fila += [f"=COUNTA({col('nombre')})-1", pend]
            fila += [f"=COUNTIF({col('categorias_busqueda')},\"*{c}*\")" for c in CATEGORIAS]
            fila += [f"=COUNTA({col('telefono')})-1", f"=COUNTA({col('web')})-1", f"=K{n}/E{n}", f"=L{n}/E{n}"]
        for m, v in enumerate(fila, 1):
            c = res.cell(n, m, v)
            c.font = fuente
            c.number_format = "0%" if m > 12 else "#,##0"
    ult = res.max_row
    for m in range(1, 15):
        L = get_column_letter(m)
        v = {1: "Total", 2: None, 13: f"=IF(E{ult + 1}=0,0,K{ult + 1}/E{ult + 1})",
             14: f"=IF(E{ult + 1}=0,0,L{ult + 1}/E{ult + 1})"}.get(m, f"=SUM({L}{f0}:{L}{ult})")
        c = res.cell(ult + 1, m, v)
        c.font, c.fill, c.number_format = negrita, relleno, "0%" if m > 12 else "#,##0"
    res.freeze_panes = "B5"

    cri = wb.create_sheet("Criterios")
    cabecera(cri, 1, ["Apartado", "Criterio"], [32, 110])
    for n, (a, b) in enumerate(_criterios(sum(municipios.values()), fuera), 2):
        cri.cell(n, 1, a).font, cri.cell(n, 2, b).font = negrita, fuente
        for m in (1, 2):
            cri.cell(n, m).alignment = Alignment(wrap_text=True, vertical="top")
    cri.freeze_panes = "A2"

    for com in [c for c in ORDEN if c in por_com]:
        ws = wb.create_sheet(com)
        cabecera(ws, 1, [t for _, t, _, _ in COLUMNAS], [a for _, _, a, _ in COLUMNAS])
        for n, f in enumerate(sorted(por_com[com], key=lambda f: (f["provincia"], f["municipio_origen"], f["nombre"])), 2):
            for m, (k, *_) in enumerate(COLUMNAS, 1):
                v = f[k] or None
                if v and k in ("rating", "lat", "lon"):
                    v = float(v)
                c = ws.cell(n, m, v)
                c.font = fuente
                if isinstance(v, str) and v.startswith("="):
                    c.data_type = "s"   # un nombre que empieza por "=" no es una fórmula
        ws.freeze_panes = "B2"
        ws.auto_filter.ref = ws.dimensions
    wb.save(path)


# ── CLI ────────────────────────────────────────────────────────────────────

async def _main(a: argparse.Namespace) -> None:
    comunidades = a.comunidad or [c for c in list_comunidades() if c not in EXCLUIDAS]
    db = abrir(a.db)
    key = resolve_api_key()
    ritmo = Ritmo(POR_SEGUNDO)
    if a.accion in ("medir", "pagar") and not key:
        raise SystemExit("Falta GOOGLE_MAPS_API_KEY en .env")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as ses:
        if a.accion == "medir":
            async def pedir_ids(cat, rect):
                paginas, token = [], None
                for _ in range(3):
                    d = await _json(ses, "POST", ENDPOINT, MASK_IDS, key, ritmo, cuerpo(cat, rect, token))
                    ids = [p["id"] for p in d.get("places") or []]
                    token = d.get("nextPageToken")
                    if ids:
                        paginas.append(ids)
                    if not token or not ids:
                        break
                return paginas

            # Los límites (1/s) se bajan a la vez que se miden las comunidades que ya los tienen.
            listas: asyncio.Queue = asyncio.Queue()

            async def limites():
                for c in comunidades:
                    await cargar_municipios(db, [c], a.min_poblacion)
                    listas.put_nowait(c)

            async def mediciones():
                for _ in comunidades:
                    c = await listas.get()
                    LOGGER.info("Midiendo %s", c)
                    await medir(db, [c], pedir_ids)

            await asyncio.gather(limites(), mediciones())
        elif a.accion == "presupuesto":
            LOGGER.info("%-24s %8s %8s %8s %12s", "", "tiendas", "páginas", "detalles", "sin cuota")
            for c in comunidades:
                s = simular(cargar_zonas(db, [c]))
                LOGGER.info("%-24s %8d %8d %8d %10.2f $", c, s["tiendas"], s["paginas"], s["detalles"],
                            coste(s["paginas"], s["detalles"], 0))
            hechas = [i for (i,) in db.execute("SELECT id FROM tienda")]
            s = simular(cargar_zonas(db, comunidades), hechas, [r for (r,) in db.execute("SELECT ref FROM intento")])
            LOGGER.info("TOTAL %s | en 1 mes: %.2f $ | en 2 meses: %.2f $", s,
                        coste(s["paginas"], s["detalles"]), coste(s["paginas"], s["detalles"], 2))
        elif a.accion == "pagar":
            rects = {i: (c, json.loads(r)) for i, c, r in db.execute("SELECT id, cat, rect FROM zona")}

            async def pedir_pagina(z, token):
                return await _json(ses, "POST", ENDPOINT, MASK_PAGO, key, ritmo, cuerpo(*rects[z], token))

            async def pedir_detalle(i):
                url = f"https://places.googleapis.com/v1/places/{i}?languageCode=es&regionCode=ES"
                return await _json(ses, "GET", url, MASK_DETALLE, key, ritmo)

            LOGGER.info("Resultado: %s", await pagar(db, cargar_zonas(db, comunidades), pedir_pagina,
                                                    pedir_detalle, a.max_usd, a.solo_gratis))
        else:
            LOGGER.info("Exportado: %s", exportar(db, a.salida, a.comunidad))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("accion", choices=["medir", "presupuesto", "pagar", "exportar"])
    p.add_argument("--db", default="out/nacional/estado.db")
    p.add_argument("--comunidad", action="append", help="Repetible. Por defecto, todas menos las excluidas")
    p.add_argument("--min-poblacion", type=int, default=10000)
    p.add_argument("--max-usd", type=float, default=0.0, help="Tope TOTAL del rastreo, sumando todos los meses")
    p.add_argument("--solo-gratis", action="store_true", help="Parar al agotar la cuota gratis del mes")
    p.add_argument("--salida", default="out/nacional")
    a = p.parse_args()
    setup_logging()
    asyncio.run(_main(a))


if __name__ == "__main__":
    main()
