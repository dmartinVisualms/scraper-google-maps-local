"""Lectura ampliada de webs dudosas (sin red)."""
import argparse
import asyncio

from src.analyzer import cli
from src.analyzer.icp import llm
from src.analyzer.icp.ampliar import MAX_TEXTO, texto_ampliado
from src.analyzer.icp.signals import Signals

PAGINAS = {
    "https://z.test/": '<a href="/nuestras-marcas">Marcas</a><a href="/mujer">Mujer</a><a href="/carrito">Ropa</a>'
                       '<img src="a.png" alt="Logo Gioseppo"><p>Zapater&iacute;a familiar</p>',
    "https://z.test/nuestras-marcas": '<a href="/marca/pikolinos">x</a><p>Trabajamos con Skechers</p>',
    "https://z.test/mujer": '<a href="/producto/bota-1">Bota</a>',
    "https://z.test/producto/bota-1": '<script type="application/ld+json">{"brand":{"name":"Refresh"}}</script>Bota negra',
}


def _lee(paginas, web="https://z.test/", previo="Título: Z"):
    pedidas = []

    async def fetch(url):
        pedidas.append(url)
        return url, paginas.get(url)
    return asyncio.run(texto_ampliado(web, fetch, previo, pausa=0)), pedidas


def test_reune_portada_imagenes_marcas_y_productos():
    texto, pedidas = _lee(PAGINAS)
    for dato in ("Título: Z", "Zapatería familiar", "Logo Gioseppo", "Pikolinos", "Skechers", "Refresh", "Bota negra"):
        assert dato in texto, dato
    assert "https://z.test/carrito" not in pedidas and len(pedidas) == len(set(pedidas)) == 4


def test_limita_paginas_y_texto_y_portada_caida_da_vacio():
    muchas = {"https://z.test/": "".join(f'<a href="/{p}-{i}">x</a>' for i in range(20) for p in
                                         ("marcas", "historia", "ropa")) + "".join(f'<a href="/producto/{i}">x</a>' for i in range(20))}
    for i in range(20):
        muchas.update({f"https://z.test/{p}": "palabra " * 5000 for p in
                       (f"marcas-{i}", f"historia-{i}", f"ropa-{i}", f"producto/{i}")})
    texto, pedidas = _lee(muchas)
    assert len(texto) <= MAX_TEXTO and len(pedidas) <= 10
    assert _lee({})[0] == ""


def _prepara(monkeypatch, tmp_path, textos, respuesta=0.9):
    webs = {h: {"signals": Signals(web=h, final_url="https://" + h, ok=True, sector_real="moda", texto="corto").to_dict(),
                "es_tienda": "No", "tecnologia": "-", "email": None, "cif_nif": "", "cif_tipo": "", "cif_url": ""}
            for h in ("a.test", "b.test")}
    vistos = []

    async def fase(hosts, *a, **k):
        return {h: webs[h] for h in hosts}

    async def ampliado(web, fetch, previo=""):
        return textos.get(web, "")

    async def ninguna(urls):
        return set()

    async def lote(casos, timeout_s=180):
        vistos.extend(c["texto"] for c in casos)
        return {c["id"]: llm.Clasificacion("multimarca", respuesta, ["x"], "llm") for c in casos} if respuesta else {}

    monkeypatch.setattr(cli, "_fase_webs", fase)
    monkeypatch.setattr(cli, "texto_ampliado", ampliado)
    monkeypatch.setattr(cli, "en_shopify", ninguna)
    monkeypatch.setattr(llm, "_run_batch", lote)
    monkeypatch.setattr(cli, "_CACHE_DIR", tmp_path)
    rows = [{"nombre": "Aaaaa", "direccion": "1", "web": "a.test"}, {"nombre": "Bbbbb", "direccion": "2", "web": "b.test"}]
    args = argparse.Namespace(brands_path="config/excluded_brands.json", refresh=False, llm=True, concurrency=4,
                              sin_shopify=False, archivo=False)
    return rows, args, vistos


def _guarda(tmp_path, **respuestas):
    c = cli.JsonCache(tmp_path / "llm.json")
    for h, (tipo, conf) in respuestas.items():
        c.put(f"web:{h}.test", {"tipo_negocio": tipo, "confianza": conf, "evidencias": ["antes"], "fuente": "llm"})
    c.save()


def test_solo_repasa_lo_no_decidido_y_no_lo_repite(monkeypatch, tmp_path):
    rows, args, vistos = _prepara(monkeypatch, tmp_path, {"https://a.test": "LARGO A", "https://b.test": "LARGO B"})
    _guarda(tmp_path, a=("dudoso", 0.3), b=("marca_propia", 0.9))
    r, _ = asyncio.run(cli.analyze(rows, args))
    assert vistos == ["LARGO A"] and [x["tipo_negocio"] for x in r] == ["multimarca", "marca_propia"]
    r, _ = asyncio.run(cli.analyze(rows, args))
    args.llm = False  # sin IA también se aprovecha lo guardado
    r2, _ = asyncio.run(cli.analyze(rows, args))
    assert len(vistos) == 1 and r[0]["tipo_negocio"] == r2[0]["tipo_negocio"] == "multimarca"


def test_si_no_se_puede_ampliar_vale_la_primera_lectura(monkeypatch, tmp_path):
    rows, args, vistos = _prepara(monkeypatch, tmp_path, {"https://a.test": "LARGO A"}, respuesta=None)
    _guarda(tmp_path, a=("dudoso", 0.2))
    r, _ = asyncio.run(cli.analyze(rows, args))
    assert sorted(vistos) == ["LARGO A", "corto"]  # b, nunca vista por la IA, va con el texto corto
    assert r[0]["tipo_negocio"] == "dudoso" and "LLM: antes" in r[0]["evidencias"]


def test_las_de_shopify_no_se_visitan(monkeypatch, tmp_path):
    rows, args, vistos = _prepara(monkeypatch, tmp_path, {"https://a.test": "LARGO A", "https://b.test": "LARGO B"})

    async def solo_a(urls):
        return {"https://a.test"}
    monkeypatch.setattr(cli, "en_shopify", solo_a)
    asyncio.run(cli.analyze(rows, args))
    assert sorted(vistos) == ["LARGO B", "corto"]
