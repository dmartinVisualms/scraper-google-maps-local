import asyncio

from src.analyzer.icp.fiscal import buscar_ids, cif_valido, extraer_cif, ids_en_html, nif_valido


def test_digitos_de_control():
    assert cif_valido("B", "1234567", "4") and not cif_valido("B", "1234567", "5")
    assert cif_valido("A", "2801792", "") is False
    assert cif_valido("Q", "2813014", "D") and not cif_valido("Q", "2813014", "4")
    assert nif_valido("12345678", "Z") and not nif_valido("12345678", "A")
    assert nif_valido("X1234567", "L")


def test_formatos_y_etiqueta():
    for t in ("CIF: B12345674", "C.I.F. B-12345674", "NIF B-12.345.674", "VAT ESB12345674"):
        assert buscar_ids(t) == [("B12345674", "Empresa")], t
    assert buscar_ids("DNI 12.345.678-Z") == [("12345678Z", "Persona física")]
    assert buscar_ids("pedido 12345678Z") == []  # persona física sin etiqueta: no se acepta
    assert buscar_ids("NIF B12345675") == []
    assert buscar_ids("Agencia Española de Protección de Datos, CIF Q2813014D") == []


def test_prefiere_el_que_lleva_etiqueta():
    assert buscar_ids("ref B12345674 " + "x " * 40 + "CIF A58818501")[0][0] == "A58818501"


def test_json_ld():
    assert ids_en_html('<script type="application/ld+json">{"vatID": "ESB12345674"}</script>') == [("B12345674", "Empresa")]


def _fetch(paginas, pedidas):
    async def fetch(url):
        pedidas.append(url)
        return url, paginas.get(url)
    return fetch


def test_busca_en_el_aviso_legal_y_para():
    portada = '<a href="/privacidad">Privacidad</a><a href="/aviso-legal">Aviso legal</a>'
    pedidas = []
    r = asyncio.run(extraer_cif(portada, "https://t.test/", _fetch({"https://t.test/aviso-legal": "NIF: B12345674"}, pedidas)))
    assert r == {"cif_nif": "B12345674", "cif_tipo": "Empresa", "cif_url": "https://t.test/aviso-legal"}
    assert pedidas == ["https://t.test/aviso-legal"]


def test_como_mucho_tres_paginas():
    portada = "".join(f'<a href="/{x}">{x}</a>' for x in ("aviso-legal", "privacidad", "condiciones", "cookies", "contacto"))
    pedidas = []
    r = asyncio.run(extraer_cif(portada, "https://t.test/", _fetch({}, pedidas)))
    assert r["cif_nif"] == "" and len(pedidas) == 3


def test_cif_del_proveedor_de_la_web_no_cuenta():
    from src.analyzer.icp.fiscal import buscar_ids
    assert buscar_ids("CIF: B10448579") == []
