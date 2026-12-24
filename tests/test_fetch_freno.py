import asyncio

from src.analyzer.icp.fetch import fetcher_con_freno


def _pide(fetch, errores, **kw):
    async def main():
        return await fetcher_con_freno(fetch, errores, intervalo=0.001, pausa=0.005, **kw)("https://t.test")
    return asyncio.run(main())


def test_429_espera_y_repite():
    errores, llamadas = {}, []

    async def fetch(url):
        llamadas.append(url)
        if len(llamadas) <= 2:
            errores[url] = "429"
            return url, None
        return url, "<html>"

    assert _pide(fetch, errores) == ("https://t.test", "<html>")
    assert len(llamadas) == 3 and not errores


def test_se_rinde_y_deja_anotado_el_429():
    errores = {}

    async def fetch(url):
        errores[url] = "429"
        return url, None

    assert _pide(fetch, errores, intentos=3) == ("https://t.test", None)
    assert errores == {"https://t.test": "429"}


def test_una_web_con_429_en_una_pagina_se_marca_para_repetir():
    from src.analyzer.cli import _analizar_web
    errores = {}

    async def fetch(url):
        if url.endswith("/aviso-legal"):
            errores[url] = "429"
            return url, None
        return url, '<title>Moda</title><a href="/aviso-legal">Aviso legal</a>'

    e = asyncio.run(_analizar_web("https://t.test/", fetch, errores))
    assert e["signals"]["ok"] and e["error"] == "429"


def test_deja_de_insistir_tras_varias_pausas():
    errores, n = {}, []

    async def fetch(url):
        n.append(url)
        errores[url] = "429"
        return url, None

    assert _pide(fetch, errores, intentos=50, max_pausas=2)[1] is None
    assert len(n) == 2


def test_control_antirrobots_cuenta_como_limite():
    errores = {}

    async def fetch(url):
        errores[url] = "403"
        return url, None

    assert _pide(fetch, errores, intentos=2)[1] is None
    assert errores == {"https://t.test": "429"}  # así no se reintenta con navegador
