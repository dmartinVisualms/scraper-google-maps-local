import json

from src.analyzer.icp import marcas_ia
from src.analyzer.scoring import load_weights, score_encaje_multimarca


def test_solo_valen_las_que_estan_en_la_web_y_no_son_la_tienda():
    texto = "Trabajamos con Pitillos, Jhayber y Levi's. Calzado Mustango. Zapatos Dos Pies"
    citadas = ["Pitillos", "PITILLOS", "J'hayber", "Levi's", "Mustang", "Skechers", "Dos Pies"]
    assert marcas_ia.en_la_web(citadas, texto, "Dos Pies Zapatería") == ["Pitillos", "J'hayber", "Levi's"]


def test_sumar_no_repite():
    assert marcas_ia.sumar(["Jack Jones", "Xti"], ["Jack & Jones", "XTI", "Lois"]) == ["Jack Jones", "Xti", "Lois"]
    assert marcas_ia.sumar(["Xti"], None) == ["Xti"]


def test_respuesta():
    ok = {"structured_output": {"resultados": [{"id": 3, "marcas": ["Xti"]}]}}
    assert marcas_ia.parse_response(json.dumps(ok)) == {"3": ["Xti"]}
    assert marcas_ia.parse_response("") == {}
    assert marcas_ia.parse_response(json.dumps({"is_error": True, "result": "límite"})) == {}


def test_un_recuento_parcial_nunca_baja_la_puntuacion():
    w = load_weights()
    sin, _ = score_encaje_multimarca(None, 0, w)
    assert score_encaje_multimarca(1, 0, w)[0] < sin
    assert score_encaje_multimarca(1, 0, w, parcial=True)[0] == sin
    assert score_encaje_multimarca(8, 3, w, parcial=True)[0] == score_encaje_multimarca(8, 3, w)[0]
