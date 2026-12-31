from scripts.icp_agrupacion_ab import alrededor_de_direcciones, empresas, grupo, sin_repetidos, vendedores_repetidos

WEB = [["portada", "https://a.test", "x"]]


def _t(n, **k):
    return {"num_tiendas": n, "una_sola_empresa": True, "gran_cadena": False, "confianza": "alta", **k}


def _mk(coincide=None, url="https://www.miravia.es/shop/a/"):
    return {"veredicto": "x", "hallazgos": [{"coincide": coincide, "url": url, "marketplace": "Amazon.es", "vendedor": "Dorado"}] if coincide else []}


def test_criterios():
    assert [grupo(_t(n), _mk(), WEB)[0] for n in (1, 2, 3, 15, 16)] == ["Fuera", "B", "A", "A", "Fuera"]
    assert grupo(_t(5), _mk("cif"), WEB)[0] == "B"
    assert grupo(_t(5, gran_cadena=True), _mk(), WEB)[0] == "Fuera"


def test_lo_dudoso_se_revisa():
    for t, mk, web in ((_t(5), _mk("solo_nombre_parecido"), WEB), (_t(5, confianza="baja"), _mk(), WEB),
                       (_t(5), {}, WEB), (_t(5), _mk(), [["fallo", "https://a.test", "404"]])):
        g, motivos = grupo(t, mk, web)
        assert g == "Revisar" and motivos[-1] == "provisional: A"
    assert grupo(_t(2), _mk("solo_nombre_parecido"), WEB)[0] == "B"  # con dos tiendas es B en cualquier caso


def test_direcciones_seguidas_no_se_cortan():
    texto = "menú " * 200 + " ".join(f"TIENDA{i} Calle Mayor {i} 0300{i} Pueblo" + " horario" * 12 for i in range(9))
    out = alrededor_de_direcciones(texto, 9000)
    assert all(f"TIENDA{i} Calle Mayor {i}" in out for i in range(9)) and out.count("menú") < 20


def _fila(nombre, direccion, web, cif="", tipo_cif="", **k):
    return {"nombre": nombre, "direccion": direccion, "web": web, "web_analizada": "", "telefono": "", "municipio_origen": "",
            "cif_nif": cif, "cif_tipo": tipo_cif, "num_tiendas_web": "", "tipo_negocio": "multimarca", "prioridad": "P2",
            "provincia": "", "categoria": "", "email": "", "tecnologia": "", "marcas_detectadas": "", **k}


def test_une_por_cif_y_no_guarda_el_nif_de_personas():
    filas = [_fila("Uno", "C1", "a.test", "B1", "Empresa"), _fila("Dos", "C2", "b.test", "B1", "Empresa"),
             _fila("Tres", "C3", "c.test", "1Z", "Persona física"), _fila("Tres", "C4", "c.test", "1Z", "Persona física"),
             _fila("Sola", "C5", "d.test")]
    out = empresas(filas, [])
    assert [(c["webs"], c["cif"]) for c in out] == [(["a.test", "b.test"], "B1"), (["c.test"], "")]


def test_marketplaces_con_prueba_floja_o_de_otra_empresa():
    ficha = _mk("nombre_distintivo", "https://www.miravia.es/p/i1.html")
    assert grupo(_t(4), ficha, WEB)[0] == "Revisar" and grupo(_t(2), ficha, WEB)[0] == "B"
    uno = _mk("nombre_distintivo")
    rep = vendedores_repetidos({"a": uno, "b": uno})
    assert grupo(_t(4), uno, WEB)[0] == "B" and grupo(_t(4), sin_repetidos(uno, rep), WEB)[0] == "Revisar"
    assert grupo(_t(4), sin_repetidos(_mk("cif"), rep), WEB)[0] == "B"


def test_lo_que_no_es_moda_queda_fuera():
    assert grupo(_t(4), _mk(), WEB, "no moda", "Concesionario")[0] == "Fuera"
    assert grupo(_t(4), _mk(), WEB, "no moda", "Tienda de ropa")[0] == "Revisar"


def test_shopify_se_lee_del_archivo_y_no_en_directo(monkeypatch):
    import asyncio
    import scripts.icp_agrupacion_ab as ab

    async def todas_en_shopify(urls):
        return set(urls)

    async def directo(url):
        raise AssertionError("no se debe visitar Shopify")

    class Lector:
        async def fetcher(self, web):
            async def leer(url):
                if url == web:
                    return url, '<a href="/pages/tiendas">Tiendas</a>'
                return url, "Calle Mayor 1, 28001 Madrid"
            return leer, "20261201" if "si.es" in web else ""

    monkeypatch.setattr(ab, "en_shopify", todas_en_shopify)
    p = asyncio.run(ab.leer_web({"webs": ["si.es", "no.es"]}, directo, {}, 0, Lector()))
    assert [x[0] for x in p] == ["portada", "tiendas", "shopify"] and "Calle Mayor 1" in p[1][2]
