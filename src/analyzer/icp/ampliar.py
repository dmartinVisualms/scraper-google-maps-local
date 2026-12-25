"""Segunda lectura de una web dudosa, para darle a la IA más texto con el que decidir.

La primera lectura solo guarda título, descripción, menú y marcas enlazadas. Aquí se recogen
el texto de la portada, los nombres de sus imágenes (muchas tiendas ponen las marcas como
logotipos) y hasta 9 páginas más: marcas, información, categorías y productos.
Probado el 2026-12-25 con 50 dudosas: Sonnet decide 14; con el texto de antes, 2.
"""
from __future__ import annotations

import asyncio
import html as html_lib
import re
from typing import List, Tuple
from urllib.parse import urlparse

from src.analyzer.fingerprint import is_social_url
from src.analyzer.icp.fetch import Fetcher
from src.analyzer.icp.signals import _JSONLD_BRAND_RE, _brands_from_links, enlaces, visible_text

MAX_TEXTO = 10_000
PAUSA = 0.5  # segundos entre páginas de una misma web

_MARCA = re.compile(r"\b(marcas|brands|marques|firmas|fabricantes|manufacturers)\b", re.I)
_INFO = re.compile(r"(nosotros|nosaltres|quienes|qui-som|about|historia|empresa|conocenos|servicios|faq|aviso-legal)", re.I)
_CATEGORIA = re.compile(r"(categor|collection|coleccion|catalog|tienda|shop|mujer|hombre|moda|ropa|calzado|zapat|"
                        r"novedades|productos)", re.I)
_PRODUCTO = re.compile(r"/(product|producto|productos|products|p|shop|tienda|articulo)/[^/]+|\d+-[a-z-]+\.html$", re.I)
_NO = re.compile(r"(cart|carrito|login|account|cuenta|privacidad|cookies|wishlist|devoluc|envio|contact)", re.I)
_ALT = re.compile(r'<img\b[^>]*?\balt=["\']([^"\']{3,60})', re.I)
_TOPE = {"portada": 2200, "marcas": 1500, "informacion": 1000, "categoria": 900, "producto": 600}
_CON_IMAGENES = {"portada", "marcas"}


def _texto(html: str) -> str:
    return re.sub(r"\s+", " ", html_lib.unescape(visible_text(html))).strip()


def _imagenes(html: str) -> str:
    alts = [re.sub(r"\s+", " ", html_lib.unescape(a)).strip() for a in _ALT.findall(html)]
    return ", ".join(list(dict.fromkeys(a for a in alts if a))[:40])[:700]


async def texto_ampliado(web: str, fetch: Fetcher, previo: str = "", pausa: float = PAUSA) -> str:
    """Texto para la IA: `previo` (el de la primera lectura) más el de las páginas leídas.
    Vacío si la portada no se puede leer."""
    paginas: List[Tuple[str, str, str]] = []
    vistas = set()

    async def leer(url: str, tipo: str):
        if url in vistas:
            return url, None
        if vistas and pausa:
            await asyncio.sleep(pausa)
        vistas.add(url)
        final, html = await fetch(url)
        if html:
            paginas.append((tipo, final, html))
        return final, html

    final, portada = await leer(web, "portada")
    if not portada or is_social_url(final):
        return ""
    links = enlaces(portada, final)

    def elegir(rx, n: int, por_texto: bool = True) -> List[str]:
        cand = [(len(ruta), url) for url, ruta, texto in links if url not in vistas and not _NO.search(ruta)
                and (rx.search(ruta) or (por_texto and rx.search(texto)))]
        return [url for _, url in sorted(cand)[:n]]

    for url in elegir(_MARCA, 2):
        await leer(url, "marcas")
    for url in elegir(_INFO, 2):
        await leer(url, "informacion")
    for url in elegir(_CATEGORIA, 2):
        fin, html = await leer(url, "categoria")
        if html:
            conocidas = {u for u, _, _ in links}
            links += [x for x in enlaces(html, fin) if x[0] not in conocidas]
    for url in elegir(_PRODUCTO, 3, por_texto=False):
        await leer(url, "producto")

    marcas = set()
    for _, url, html in paginas:
        marcas |= _brands_from_links(enlaces(html, url))
        marcas |= {(a or b).strip() for a, b in _JSONLD_BRAND_RE.findall(html)}
    marcas = {m for m in marcas if 1 < len(m) <= 60 and m.lower() != "wix"}  # Wix se anota a sí misma como marca

    partes = [previo] if previo else []
    if marcas:
        partes.append("Marcas en enlaces y datos de producto: " + ", ".join(sorted(marcas)[:80]))
    for tipo, url, html in paginas:
        imagenes = _imagenes(html) if tipo in _CON_IMAGENES else ""
        partes.append(f"[Página de {tipo}: {urlparse(url).path}] {_texto(html)[:_TOPE[tipo]]}"
                      + (f" | Imágenes: {imagenes}" if imagenes else ""))
    return "\n".join(partes)[:MAX_TEXTO]
