"""CIF/NIF del titular de una web: portada (pie) y, si no está, como mucho 3 páginas legales.

Solo se aceptan números con dígito o letra de control válidos. Un NIF/NIE de persona física
exige además una etiqueta cerca («NIF», «DNI»…), porque 1 de cada 23 números al azar pasa el control.
OJO: el NIF de un autónomo es un dato personal (RGPD).
"""
from __future__ import annotations

import html as html_lib
import re
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse

from src.analyzer.icp.fetch import Fetcher
from src.analyzer.icp.signals import enlaces, visible_text

MAX_PAGINAS = 3
VACIO = {"cif_nif": "", "cif_tipo": "", "cif_url": ""}

# Por orden de preferencia; se visita como mucho una página de cada grupo.
_LEGALES = [re.compile(p, re.I) for p in (
    r"aviso.?legal|legal.?notice|av[ií]s.?legal|nota.?legal|informaci[oó]n?.?legal|lege.?ohar",
    r"privacidad|privacy|privacitat|privacidade|pribatutasun|protecci[oó]n.?de.?datos|rgpd",
    r"t[eé]rminos|condiciones|condicions|condici[oó]ns|terms",
    r"legal|cookies|contact",
)]
_SEP = r"[\s.\-]{0,2}"
_CIF_RE = re.compile(
    rf"(?<![A-Z0-9])(?:ES[\s\-]?)?([ABCDEFGHJNPQRSUVW]){_SEP}(\d{{2}})[\s.]?(\d{{3}})[\s.]?(\d{{2}})[\s\-]?([0-9A-J])(?![A-Z0-9])", re.I)
_NIF_RE = re.compile(
    r"(?<![A-Z0-9])(?:ES[\s\-]?)?(?:([XYZ])[\s.\-]?(\d{7})|(\d{1,2}[\s.]?\d{3}[\s.]?\d{3}))[\s.\-]{0,3}([A-HJ-NP-TV-Z])(?![A-Z0-9])", re.I)
_ETIQUETA_RE = re.compile(r"\b(?:C\.?\s?I\.?\s?F|N\.?\s?I\.?\s?F|D\.?\s?N\.?\s?I|N\.?\s?I\.?\s?E|VAT|identificaci[oó]n fiscal|identificaci[oó] fiscal)\b", re.I)
_JSONLD_RE = re.compile(r'"(?:vatID|taxID)"\s*:\s*"([^"]{8,20})"')
# Números que aparecen en muchas webs y no son del titular.
_AJENOS = {
    "Q2813014D",  # Agencia Española de Protección de Datos
    "B10448579",  # Portal de tu Ciudad: hace las webs de varias tiendas
}


def cif_valido(letra: str, digitos: str, control: str) -> bool:
    letra, control = letra.upper(), control.upper()
    suma = sum(int(d) for d in digitos[1::2]) + sum(sum(map(int, str(2 * int(d)))) for d in digitos[0::2])
    k = (10 - suma % 10) % 10
    if letra in "ABEH":
        return control == str(k)
    if letra in "NPQRSW":
        return control == "JABCDEFGHI"[k]
    return control in (str(k), "JABCDEFGHI"[k])


def nif_valido(numero: str, letra: str) -> bool:
    """`numero`: 8 dígitos (DNI) o X/Y/Z + 7 dígitos (NIE)."""
    n = numero.upper().translate(str.maketrans("XYZ", "012"))
    return len(n) == 8 and n.isdigit() and "TRWAGMYFPDXBNJZSQVHLCKE"[int(n) % 23] == letra.upper()


def buscar_ids(texto: str) -> List[Tuple[str, str]]:
    """[(número, 'Empresa' | 'Persona física')], primero los que llevan etiqueta delante."""
    con, sin = [], []
    for m in _CIF_RE.finditer(texto):
        letra, digitos, control = m[1], m[2] + m[3] + m[4], m[5]
        num = (letra + digitos + control).upper()
        if cif_valido(letra, digitos, control) and num not in _AJENOS:
            etiquetado = _ETIQUETA_RE.search(texto, max(0, m.start() - 60), m.start())
            (con if etiquetado else sin).append((m.start(), num, "Empresa"))
    for m in _NIF_RE.finditer(texto):
        num = (m[1] or "").upper() + re.sub(r"\D", "", m[2] or m[3])
        if nif_valido(num, m[4]) and _ETIQUETA_RE.search(texto, max(0, m.start() - 60), m.start()):
            con.append((m.start(), num + m[4].upper(), "Persona física"))
    return list(dict.fromkeys((n, t) for _, n, t in sorted(con) + sorted(sin)))


def ids_en_html(html: Optional[str]) -> List[Tuple[str, str]]:
    if not html:
        return []
    datos = " ".join(f"NIF {v} ;" for v in _JSONLD_RE.findall(html))
    return buscar_ids(f"{html_lib.unescape(visible_text(html))} ; {datos}")


async def extraer_cif(html: Optional[str], url: str, fetch: Fetcher) -> Dict[str, str]:
    """Busca en la portada ya descargada y después en las páginas legales enlazadas."""
    ids = ids_en_html(html)
    if ids:
        return {"cif_nif": ids[0][0], "cif_tipo": ids[0][1], "cif_url": url}
    if not html:
        return dict(VACIO)
    links = enlaces(html, url)
    vistas: List[str] = []
    for rx in _LEGALES:
        if len(vistas) >= MAX_PAGINAS:
            break
        cands = [u for u, path, texto in links if u not in vistas and rx.search(f"{path} {texto}")]
        if cands:
            vistas.append(min(cands, key=len))
        elif rx is _LEGALES[-1] and not vistas:  # sin ningún enlace legal: la ruta más habitual
            p = urlparse(url)
            vistas.append(f"{p.scheme}://{p.netloc}/aviso-legal")
        else:
            continue
        final, pagina = await fetch(vistas[-1])
        ids = ids_en_html(pagina)
        if ids:
            return {"cif_nif": ids[0][0], "cif_tipo": ids[0][1], "cif_url": final}
    return dict(VACIO)
