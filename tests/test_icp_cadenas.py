"""Etiqueta CADENA: 8+ tiendas o en config/cadenas.json (sin red: filas sin web)."""
import argparse
import asyncio

from src.analyzer.cli import analyze


def _args():
    return argparse.Namespace(brands_path="config/excluded_brands.json", refresh=False,
                              llm=False, concurrency=4, sin_shopify=False, archivo=False)


def test_etiqueta_cadena_por_recuento_y_por_lista():
    rows = [{"nombre": "Moda Zeta", "municipio_origen": f"Pueblo{i}", "direccion": f"calle {i}", "web": ""}
            for i in range(9)]
    rows += [{"nombre": "Courir", "municipio_origen": "Vigo", "direccion": "x", "web": ""},
             {"nombre": "Tienda Única", "municipio_origen": "Lugo", "direccion": "y", "web": ""}]
    analisis, out = asyncio.run(analyze(rows, _args()))
    assert analisis == []  # sin web: no se analizan, van a su pestaña
    by = {r["nombre"]: r for r in out}
    assert by["Moda Zeta"]["etiqueta"] == "CADENA (9 tiendas)"
    assert by["Courir"]["etiqueta"].startswith("CADENA")
    assert by["Tienda Única"]["etiqueta"] == ""
    assert {r["motivo"] for r in out} == {"sin web"}


def test_agrupar_cadenas_une_variantes():
    from scripts.icp_rescore_report import agrupar_cadenas
    r = lambda n, m, w="": {"nombre": n, "municipio_origen": m, "web": w}
    rows = [r("Muchas Noia", "Noia", "http://bit.ly/3olfSTb"), r("Muchas Burela", "Burela", "http://bit.ly/3olfSTb"),
            r("Merkal Calzados", "Lugo", "https://www.merkal.com/"), r("MERKAL CALZADOS", "Vigo", "http://merkal.com/"),
            r("Merkal Calzados S.L.", "Ourense"), r("Miss Tic", "Lugo"), r("Miss-tic Xinzo", "Xinzo de Limia"),
            r("Calzados", "Lugo"), r("Calzados", "Vigo")]
    tam = sorted(len(g) for g in agrupar_cadenas(rows))
    assert tam == [1, 1, 2, 2, 3], tam  # 'Calzados' genérico no une


def _entrada(web, **signals):
    from src.analyzer.icp.signals import Signals
    return {"signals": Signals(web=web, final_url=web, ok=True, **signals).to_dict(), "es_tienda": "Sí",
            "tecnologia": "Shopify", "email": None, "cif_nif": "B12345674", "cif_tipo": "Empresa", "cif_url": web}


def _analiza(monkeypatch, rows, webs):
    from src.analyzer import cli

    async def falsa(hosts, cache, concurrency, sin_shopify, archivo):
        falsa.hosts = hosts
        return {h: webs[h] for h in hosts}

    monkeypatch.setattr(cli, "_fase_webs", falsa)
    return asyncio.run(analyze(rows, _args())) + (falsa.hosts,)


def test_cliente_por_nombre_queda_ya_cliente_con_0_puntos(monkeypatch):
    rows = [{"nombre": "Lolitamoda Noia", "municipio_origen": "Noia", "direccion": "z", "web": "lolita.test"},
            {"nombre": "Lolitamoda Boiro", "municipio_origen": "Boiro", "direccion": "z", "web": ""}]
    analisis, sin_web, _ = _analiza(monkeypatch, rows, {"lolita.test": _entrada("https://lolita.test")})
    r = analisis[0]
    assert r["prioridad"] == "Ya cliente" and r["puntuacion"] == 0 and r["prioridad_sin_cliente"]
    assert r["cif_nif"] == "B12345674" and "instagram" not in r
    assert sin_web[0]["ya_cliente"] == "Sí"


def test_cada_dominio_una_vez_salvo_los_compartidos(monkeypatch):
    rows = [{"nombre": n, "direccion": n, "web": w} for n, w in (
        ("Uno", "https://cadena.test/tiendas/uno"), ("Dos", "http://www.cadena.test/"),
        ("Tres", "https://sites.google.com/view/tres"), ("Cuatro", "https://sites.google.com/view/cuatro"),
        ("Cinco", "https://wa.me/34600000000"), ("Seis", "https://linktr.ee/seis"))]
    claves = ["cadena.test", "sites.google.com/view/tres", "sites.google.com/view/cuatro"]
    analisis, sin_web, hosts = _analiza(monkeypatch, rows, {c: _entrada("https://" + c) for c in claves})
    assert sorted(hosts) == sorted(claves) and hosts["cadena.test"] == "http://www.cadena.test/"
    assert len(analisis) == 4
    assert [r["nombre"] for r in sin_web] == ["Cinco", "Seis"]


def test_llm_solo_con_su_opcion_y_guarda_cada_lote(monkeypatch, tmp_path):
    from src.analyzer import cli
    from src.analyzer.icp import llm
    llamadas = []

    async def lote(casos, timeout_s=180):
        llamadas.append(len(casos))
        return {c["id"]: llm.Clasificacion("multimarca", 0.9, ["Vende Xti y Lois"], "llm") for c in casos}

    async def marcas(casos):
        return {c["id"]: ["Xti", "Lois"] for c in casos}

    async def sin_ampliar(*a):
        pass

    monkeypatch.setattr(cli, "_fase_ampliar", sin_ampliar)
    monkeypatch.setattr(llm, "_run_batch", lote)
    monkeypatch.setattr(llm, "_run_marcas", marcas)
    monkeypatch.setattr(cli, "_CACHE_DIR", tmp_path)
    webs = {f"t{i}.test": _entrada(f"https://t{i}.test", sector_real="moda", texto="Calzado Xti") for i in range(12)}
    rows = [{"nombre": "abcdefghijkl"[i] * 5, "direccion": str(i), "web": f"t{i}.test"} for i in range(12)]
    analisis, _, _ = _analiza(monkeypatch, rows, webs)
    assert not llamadas and {r["prioridad"] for r in analisis} == {"revision"}
    args = _args()
    args.llm = True
    analisis, _ = asyncio.run(analyze(rows, args))
    assert sorted(llamadas) == [2, 10] and {r["tipo_negocio"] for r in analisis} == {"multimarca"}
    assert {(r["marcas_detectadas"], r["marcas_fuente"]) for r in analisis} == {("Xti", "IA (mínimo)")}
    assert not any("no nombra ninguna marca" in r["evidencias"] for r in analisis)
    assert len(cli.JsonCache(tmp_path / "llm.json").data) == 24  # respuesta y marcas de cada web


def test_sin_shopify_deja_esas_webs_pendientes_sin_cachear(monkeypatch, tmp_path):
    from src.analyzer import cli

    async def todas(urls):
        return set(urls)

    monkeypatch.setattr(cli, "en_shopify", todas)
    cache = cli.WebCache(tmp_path / "w.db")
    out = asyncio.run(cli._fase_webs({"a.test": "https://a.test"}, cache, sin_shopify=True))
    assert out["a.test"]["error"] == "pendiente" and cache.get("a.test") is None


def test_shopify_leida_a_medias_queda_pendiente(monkeypatch, tmp_path):
    from src.analyzer import cli
    from src.analyzer.icp.signals import Signals

    async def todas(urls):
        return set(urls)
    monkeypatch.setattr(cli, "en_shopify", todas)
    cache = cli.WebCache(tmp_path / "webs.db")
    cache.put("a.test", {"signals": Signals(web="https://a.test", ok=True).to_dict(), "error": "429"})
    out = asyncio.run(cli._fase_webs({"a.test": "https://a.test"}, cache, sin_shopify=True))
    assert out["a.test"]["error"] == "pendiente" and not out["a.test"]["signals"]["ok"]


def test_llm_se_detiene_si_no_responde(monkeypatch):
    from src.analyzer.icp import llm
    n = []

    async def vacio(casos, timeout_s=180):
        n.append(1)
        return {}

    monkeypatch.setattr(llm, "_run_batch", vacio)
    assert asyncio.run(llm.classify_with_llm([{"id": str(i)} for i in range(300)])) == {}
    assert llm.MAX_LOTES_FALLIDOS <= len(n) <= llm.MAX_LOTES_FALLIDOS + 2  # los que ya estaban en marcha
