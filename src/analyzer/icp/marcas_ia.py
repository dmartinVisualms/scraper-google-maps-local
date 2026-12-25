"""Marcas de terceros que la IA cita como prueba y que aparecen literalmente en la web.

El recuento de `signals.py` solo ve marcas en enlaces y datos de producto; muchas webs las
nombran en el texto. La IA cita algunas en sus evidencias («Vende Xti, Mustang y Lois»):
Sonnet separa los nombres de esas frases y aquí solo valen los que están en el texto que
leyó, porque a veces parafrasea. Son una muestra, no el catálogo: cuentan como mínimo.
"""
from __future__ import annotations

import json
from typing import Dict, List, Optional

from src.analyzer.icp.rules import _is_own_name, norm

BATCH = 40  # son frases cortas

SCHEMA = {
    "type": "object",
    "properties": {
        "resultados": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"id": {"type": "string"},
                               "marcas": {"type": "array", "items": {"type": "string"}}},
                "required": ["id", "marcas"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["resultados"],
    "additionalProperties": False,
}

INSTRUCCIONES = """De cada tienda recibes unas frases sobre lo que vende. Extrae los nombres de marcas comerciales de terceros que esas frases dicen que vende.

- Copia solo el nombre de la marca, tal como está escrito: de «Sudadera Silbon Summer», «Silbon».
- No incluyas la marca propia ni el nombre de la tienda, marcas que las frases digan que no vende, municipios, categorías de producto, secciones del menú, clubes, licencias de personajes ni plataformas web.
- No añadas marcas que no estén en las frases. Si no hay ninguna, devuelve la lista vacía.

Devuelve un resultado por cada id."""


def build_prompt(casos: List[dict]) -> str:
    return "\n\n".join(f'<tienda id="{c["id"]}" nombre="{c["nombre"]}">\n' + "\n".join(c["evidencias"]) + "\n</tienda>"
                       for c in casos)


def parse_response(stdout: str) -> Dict[str, List[str]]:
    try:
        data = json.loads(stdout)
    except ValueError:
        return {}
    if data.get("is_error") or not data.get("structured_output"):
        return {}
    return {str(r["id"]): [str(m) for m in r.get("marcas", [])] for r in data["structured_output"].get("resultados", [])}


def _clave(marca: str) -> str:
    return norm(marca).replace(" ", "")


def en_la_web(marcas: List[str], texto: str, nombre: str) -> List[str]:
    """Las que están como palabras completas en el texto de la web y no son el nombre de la tienda."""
    plano = f" {norm(texto)} "
    palabras = plano.split()
    juntas = {"".join(palabras[i:i + n]) for n in (1, 2, 3) for i in range(len(palabras) - n + 1)}
    out, vistas = [], set()
    for m in marcas:
        k = _clave(m)
        # Con 6 letras o más se admite otra separación: «J'hayber» y «Jhayber».
        esta = f" {norm(m)} " in plano or (len(k) >= 6 and k in juntas)
        if len(k) > 1 and k not in vistas and esta and not _is_own_name(m, nombre):
            vistas.add(k)
            out.append(m.strip())
    return out


def sumar(contadas: List[str], citadas: Optional[List[str]]) -> List[str]:
    """Une las contadas en el catálogo y las citadas por la IA sin repetir."""
    ya = {_clave(m) for m in contadas}
    return contadas + [m for m in citadas or [] if _clave(m) not in ya]
