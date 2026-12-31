import asyncio
import gzip
import json

import pytest

from src.analyzer.cli import _analizar_web
from src.analyzer.icp.archivo import Archivo, ArchivoBloqueado, clave_surt, vendors

PAGINAS = {
    "https://tienda.com/": '<title>Tienda</title><script src="https://cdn.shopify.com/x.js"></script>'
                           '<a href="/pages/aviso-legal">Aviso legal</a> ropa',
    "https://tienda.com/pages/aviso-legal": "CIF: A28017895",
    "https://tienda.com/products/a": '{"vendor":"Levi\\u0027s"}',
    "https://tienda.com/products/b": '{"vendor":"Ecoalf"} {"vendor":"/cdn/x.js"}',
}


class Resp:
    def __init__(self, status, datos=b""):
        self.status, self.datos = status, datos

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def read(self):
        return self.datos


class Sesion:
    """Common Crawl de mentira: collinfo, un cluster.idx de dos bloques, un cdx y un warc."""

    def __init__(self, estados=()):
        self.estados, self.activas, self.max_activas = list(estados), 0, 0
        warc, lineas = b"", [b'com,aaa)/ 20261201000000 {"url":"https://aaa.com/","status":"200","mime":"text/html"}']
        for url, html in PAGINAS.items():
            reg = gzip.compress(b"WARC/1.0\r\n\r\nHTTP/1.1 200\r\n\r\n" + html.encode())
            datos = {"url": url, "status": "200", "mime": "text/html", "filename": "w.gz",
                     "offset": str(len(warc)), "length": str(len(reg))}
            lineas.append(b"com,tienda)" + url[18:].encode() + b" 20261201000000 " + json.dumps(datos).encode())
            warc += reg
        cdx = gzip.compress(b"\n".join(lineas))
        self.ficheros = {"collinfo.json": b'[{"id":"CC-1"}]', "w.gz": warc, "cdx-0.gz": cdx,
                         "cluster.idx": b"com,aaa)/ 2026\tcdx-0.gz\t0\t%d\t1\norg,zzz)/ 2026\tcdx-0.gz\t0\t%d\t2" % (len(cdx), len(cdx))}

    def get(self, url, headers=None, timeout=None):
        if self.estados:
            return Resp(self.estados.pop(0))
        d = self.ficheros[url.rsplit("/", 1)[1]]
        if (headers or {}).get("Range"):
            a, b = headers["Range"][6:].split("-")
            return Resp(206, d[int(a):int(b) + 1])
        return Resp(200, d)


def _lee(web, tmp_path, estados=()):
    async def main():
        a = Archivo(Sesion(estados), tmp_path, intervalo=0, espera_503=0)
        await a.abrir()
        fetch, fecha = await a.fetcher(web)
        return (await _analizar_web(web, fetch, {}) if fecha else None), fecha
    return asyncio.run(main())


def test_lee_portada_marcas_y_cif_del_archivo(tmp_path):
    e, fecha = _lee("https://www.tienda.com", tmp_path)
    assert fecha == "20261201" and e["signals"]["ok"]
    assert e["signals"]["marcas"] == ["Ecoalf", "Levi's"]
    assert e["cif_nif"] == "A28017895"


def test_web_no_archivada(tmp_path):
    assert _lee("https://otra.com", tmp_path) == (None, "")


def test_503_espera_y_repite_pero_403_se_detiene(tmp_path):
    assert _lee("https://tienda.com", tmp_path, [503, 503])[1]
    with pytest.raises(ArchivoBloqueado):
        _lee("https://tienda.com", tmp_path, [403])


def test_clave_y_vendors():
    assert clave_surt("www.tienda.com") == "com,tienda)/"
    assert vendors(r'\"vendor\":\"Nike\" "vendor":"Nike"') == ["Nike"]


def test_el_aviso_de_cookies_y_las_repetidas_no_son_marcas():
    html = "".join('{"vendor":"%s"}' % v for v in
                   ("Proveedor", "Προμηθευτής", "Facebook", "Mi tienda", "vendor-unknown", "NIKE", "Nike", "Proveedor:"))
    assert vendors(html) == ["NIKE"]


@pytest.mark.parametrize("marcas,tipo,segura", [
    (["Teen", "Básicos", "Downtown", "Tricot", "Boy Chic"], "multimarca", False),  # colecciones propias
    (["Nike", "Básicos", "Downtown", "Tricot", "Boy Chic"], "multimarca", True),
    (["Lolitas"], "marca_propia", False),  # Shopify pone el nombre de la tienda si no se rellena
])
def test_el_fabricante_de_shopify_sin_apoyo_lo_confirma_la_ia(marcas, tipo, segura):
    from src.analyzer.icp.rules import UMBRAL_LLM, classify
    from src.analyzer.icp.signals import Signals
    sig = Signals(web="https://x.es", ok=True, marcas=marcas, marcas_url="https://x.es/products.json?limit=250",
                  sector_real="moda")
    c = classify(sig, "Lolitas", {"multimarca_tipicas": ["nike"]})
    assert c.tipo_negocio == tipo and (c.confianza >= UMBRAL_LLM) == segura
