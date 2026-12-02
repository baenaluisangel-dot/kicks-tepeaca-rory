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


# ── Segundo punto de cache: la conversacion ────────────────────────────────


def test_el_ultimo_mensaje_queda_marcado():
    """Es lo que hace que la 2a y 3a llamada del ciclo de herramientas sean baratas."""
    msgs = [{"role": "user", "content": "hola"}, {"role": "assistant", "content": "que tal"}]
    salida = brain._marcar_ultimo_mensaje(msgs)
    assert salida[-1]["content"][-1]["cache_control"]["type"] == "ephemeral"
    assert "cache_control" not in str(salida[0]["content"])


def test_no_se_toca_la_lista_original():
    msgs = [{"role": "user", "content": "hola"}]
    brain._marcar_ultimo_mensaje(msgs)
    assert msgs == [{"role": "user", "content": "hola"}]  # intacta


def test_marca_tambien_cuando_el_contenido_son_bloques():
    """En el ciclo de herramientas el ultimo mensaje trae tool_result, no texto."""
    msgs = [
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "x", "content": "ok"}],
        }
    ]
    salida = brain._marcar_ultimo_mensaje(msgs)
    assert salida[0]["content"][-1]["cache_control"] == {"type": "ephemeral"}


def test_sin_mensajes_no_truena():
    assert brain._marcar_ultimo_mensaje([]) == []


# ── Saludo sin pregunta: el atajo que evita la llamada ─────────────────────

SALUDOS = [
    "hola", "Hola!", "holaaa", "buenas", "buenas tardes", "buen dia", "buena tarde",
    "que tal", "hola buen dia", "buenas tardes info",
    "info", "informacion", "informes", "precio", "precios", "cuanto", "me interesa",
    "interesada", "disponible", "catalogo", "catálogo", "👋", "🤠🤠", "",
]

PREGUNTAS_DE_VERDAD = [
    "hola cuanto el woody",
    "cuanto cuesta el buzz con alas",
    "tienen paw patrol?",
    "precio del tiro al blanco",
    "me interesa el grave digger rc",
    "hola, tienen entregas en amalucan?",
    "quiero dos jessie",
    "a que hora entregan el martes",
    "el monster jam de 950 todavia hay",
    "buenas tardes, cuanto la barbie camper",
    "info de paw patrol",
    "catalogo de princesas",
]


def test_los_saludos_pelados_se_detectan():
    for t in SALUDOS:
        assert brain.es_saludo_sin_pregunta(t), f"deberia ser saludo pelado: {t!r}"


def test_una_pregunta_de_verdad_nunca_se_toma_por_saludo():
    """
    El falso positivo aqui es caro: un cliente que pregunta un precio se quedaria
    sin respuesta y solo recibiria el remate fijo.
    """
    for t in PREGUNTAS_DE_VERDAD:
        assert not brain.es_saludo_sin_pregunta(t), f"NO es saludo pelado: {t!r}"
