"""
El cache de prompt es lo que evita volver a pagar las ~15,000 tokens de
instrucciones de Rory en cada mensaje. Si algo de esto se rompe, el gasto de la
API se multiplica sin que nadie se entere hasta que llega el recibo.
"""

import os

os.environ.setdefault("ANTHROPIC_API_KEY", "sk-ant-test")

from agent import brain  # noqa: E402

ESTATICO = "INSTRUCCIONES FIJAS " * 200
DINAMICO = "\n\nAGENDA DE HOY: 3 lugares libres"


def test_el_bloque_fijo_va_marcado_para_cachear():
    bloques = brain._armar_system(ESTATICO, DINAMICO)
    assert isinstance(bloques, list)
    assert bloques[0]["cache_control"]["type"] == "ephemeral"


def test_lo_que_cambia_va_fuera_del_cache():
    """
    La agenda cambia a cada rato. Si quedara dentro del bloque cacheado, cada
    mensaje generaria un cache nuevo y no se ahorraria nada.
    """
    bloques = brain._armar_system(ESTATICO, DINAMICO)
    assert "AGENDA" not in bloques[0]["text"]
    assert "cache_control" not in bloques[-1]
    assert "AGENDA" in bloques[-1]["text"]


def test_rory_lee_exactamente_lo_mismo_que_antes():
    """Partir el prompt es para cobrar menos, no para cambiar lo que Rory sabe."""
    bloques = brain._armar_system(ESTATICO, DINAMICO)
    assert "".join(b["text"] for b in bloques) == ESTATICO + DINAMICO


def test_sin_dinamico_no_se_manda_bloque_vacio():
    bloques = brain._armar_system(ESTATICO, "")
    assert len(bloques) == 1


def test_apagar_el_cache_lo_deja_como_estaba():
    original = brain.USAR_CACHE
    brain.USAR_CACHE = False
    try:
        armado = brain._armar_system(ESTATICO, DINAMICO)
        assert armado == ESTATICO + DINAMICO  # texto plano, igual que siempre
    finally:
        brain.USAR_CACHE = original


def test_solo_se_apaga_el_cache_por_un_error_del_cache():
    """
    Un 529 de sobrecarga que mencione la palabra no debe apagar el cache para
    todo el proceso: eso nos dejaria pagando completo el resto del dia.
    """

    class Error(Exception):
        def __init__(self, status, texto):
            super().__init__(texto)
            self.status_code = status

    assert brain._es_error_de_cache(Error(400, "invalid cache_control block"))
    assert not brain._es_error_de_cache(Error(529, "overloaded, cache_control"))
    assert not brain._es_error_de_cache(Error(400, "credit balance too low"))
