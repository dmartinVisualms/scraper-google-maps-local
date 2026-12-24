from __future__ import annotations

import json
import re
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import List, Optional, Pattern, Tuple


def load_brands(path: str) -> List[str]:
    """Lee la lista de marcas excluidas desde un fichero JSON."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return [str(b) for b in data.get("brands", [])]


def _plano(texto: str) -> str:
    """Minúsculas, sin tildes y con un solo tipo de apóstrofo. Conserva ñ y ç: «Mariña» no es «Marina»."""
    out = []
    for c in unicodedata.normalize("NFC", texto.lower()):
        out.append(c if c in "ñç" else "".join(x for x in unicodedata.normalize("NFD", c) if not unicodedata.combining(x)))
    return re.sub("[’´`]", "'", "".join(out))


@lru_cache(maxsize=8)
def _patron(brands: Tuple[str, ...]) -> Optional[Pattern]:
    limpias = [re.escape(_plano(b.strip())) for b in brands if b.strip()]
    return re.compile(rf"(?<!\w)(?:{'|'.join(limpias)})(?!\w)") if limpias else None


def is_excluded(name: str, brands: List[str]) -> bool:
    """True si el nombre contiene alguna marca como palabra completa, sin distinguir
    mayúsculas ni tildes: «Zara» excluye «ZARA Home» pero no «Moda Zaragoza»."""
    patron = _patron(tuple(brands))
    return bool(patron and patron.search(_plano(name)))
