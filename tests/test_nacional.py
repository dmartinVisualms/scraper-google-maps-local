"""Rastreo nacional: división exacta, cobertura sin duplicados, tope de gasto y reanudación (sin red)."""
import asyncio
import json
import random

from src.engine_api import nacional as n


def test_cuadrantes_sin_huecos_ni_solapes():
    r = (-1.17, 41.45, -0.68, 41.93)
    hojas = [r]
    for _ in range(4):
        hojas = [q for h in hojas for q in n.cuadrantes(h)]
    azar = random.Random(1)
    for _ in range(500):
        x, y = azar.uniform(r[0], r[2]), azar.uniform(r[1], r[3])
        assert sum(o <= x < e and s <= y < no for o, s, e, no in hojas) == 1


def _db_con_puntos(tmp_path, puntos):
    db = n.abrir(str(tmp_path / "e.db"))
    pol = {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]]}
    db.execute("INSERT INTO municipio VALUES('A|P','Galicia','A','P',20000,?)", (json.dumps(pol),))

    async def ids(cat, rect):
        o, s, e, no = rect
        dentro = [i for i, (x, y) in puntos.items() if o <= x < e and s <= y < no][:60]
        return [dentro[k:k + 20] for k in range(0, len(dentro), 20)]
    return db, ids


def _puntos(total=300):
    azar = random.Random(2)
    return {f"t{i}": (azar.random() * .2, azar.random() * .2) for i in range(total)}


def test_medir_encuentra_todas_y_se_reanuda(tmp_path):
    pts = _puntos()
    db, ids = _db_con_puntos(tmp_path, pts)
    asyncio.run(n.medir(db, ["Galicia"], ids))
    vistas = {i for z in n.cargar_zonas(db).values() for p in z for i in p}
    assert vistas == set(pts)

    async def no_llamar(*_):
        raise AssertionError("repite una zona ya medida")
    asyncio.run(n.medir(db, ["Galicia"], no_llamar))


def _pagador(db, zonas, pts):
    llamadas = []

    def ficha(i):
        return {"id": i, "displayName": {"text": i}, "location": {"longitude": pts[i][0], "latitude": pts[i][1]}}

    async def pagina(z, token):
        k = int(token or 0)
        llamadas.append((z, k))
        return {"places": [ficha(i) for i in zonas[z][k]],
                "nextPageToken": str(k + 1) if k + 1 < len(zonas[z]) else None}

    async def detalle(i):
        llamadas.append(i)
        return ficha(i)
    return pagina, detalle, llamadas


def test_pagar_respeta_tope_reanuda_y_coincide_con_presupuesto(tmp_path, monkeypatch):
    monkeypatch.setattr(n, "GRATIS", 5)
    pts = _puntos()
    db, ids = _db_con_puntos(tmp_path, pts)
    asyncio.run(n.medir(db, ["Galicia"], ids))
    zonas = n.cargar_zonas(db)
    previsto = n.simular(zonas)
    pagina, detalle, llamadas = _pagador(db, zonas, pts)

    r = asyncio.run(n.pagar(db, zonas, pagina, detalle, 0.0))
    assert r["usd"] == 0 and len(llamadas) == 5
    r = asyncio.run(n.pagar(db, zonas, pagina, detalle, 0.10))
    assert r["usd"] <= 0.10 and "tope" in r["parada"]
    r = asyncio.run(n.pagar(db, zonas, pagina, detalle, 99))
    assert r["parada"] == "completo" and r["faltan"] == 0
    # cortar a media zona puede repetir como mucho sus páginas ya pedidas (2 cortes x 2)
    assert previsto["paginas"] <= r["uso_mes"]["pagina"] <= previsto["paginas"] + 4
    antes = len(llamadas)
    asyncio.run(n.pagar(db, zonas, pagina, detalle, 99))
    assert len(llamadas) == antes

    res = n.exportar(db, str(tmp_path / "sal"))
    assert res["tiendas"] == 300 and res["fuera_de_ambito"] == 0
    assert (tmp_path / "sal" / "todas.xlsx").exists()
    db.execute("INSERT INTO tienda VALUES('nueva',?,'A|P|ropa|0','x')",
               (json.dumps({"id": "nueva", "location": {"longitude": .1, "latitude": .1}}),))
    n.exportar(db, str(tmp_path / "sal2"))
    assert any(
        ln.startswith(",") and "nueva" in ln and ln.rstrip().endswith("ropa")
        for ln in (tmp_path / "sal2" / "todas.csv").read_text().splitlines())
    otra = n.exportar(db, str(tmp_path / "sal3"), ["Otra"])
    assert otra["tiendas"] == 0 and otra["de_otras_comunidades"] == 301


def test_mascaras():
    assert n.MASK_IDS == "places.id,nextPageToken"   # cualquier otro campo dejaría de ser gratis
    assert "nextPageToken" not in n.MASK_DETALLE and "websiteUri" in n.MASK_DETALLE
