"""Citas de entrega a domicilio: ubicacion, ruta y que no se amontonen."""
import asyncio
import os
import tempfile

os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{os.path.join(tempfile.mkdtemp(), 'c.db')}"
os.environ["CITAS_DIAS"] = "2026-12-01"

from agent import citas  # noqa: E402
from agent.memory import inicializar_db  # noqa: E402

AMALUCAN = citas.ZONAS["amalucan"]
CENTRO = citas.ZONAS["centro"]
ANGELOPOLIS = citas.ZONAS["angelopolis"]
INI, FIN, SERV = 9 * 60 + 30, 20 * 60, 15


def _cita(minuto, punto):
    return {"minuto": minuto, "lat": punto[0], "lon": punto[1]}


def test_la_siguiente_cita_no_se_amontona_con_la_de_amalucan():
    # Amalucan a las 9:30: otra en Amalucan o lejos no puede ir antes de servicio + trayecto
    existentes = [_cita(INI, AMALUCAN)]
    for destino in (AMALUCAN, CENTRO, ANGELOPOLIS):
        primera = min(citas.proponer(existentes, destino, INI, FIN, SERV, maximo=100))
        assert primera >= INI + SERV + citas.viaje_min(AMALUCAN, destino)
    # y de Amalucan a Angelopolis tarda bastante mas que de Amalucan a Amalucan
    assert citas.viaje_min(AMALUCAN, ANGELOPOLIS) > citas.viaje_min(AMALUCAN, AMALUCAN) + 10


def test_ningun_horario_propuesto_choca_con_las_citas_existentes():
    existentes = [_cita(INI, AMALUCAN), _cita(11 * 60, ANGELOPOLIS), _cita(14 * 60, CENTRO)]
    for punto in (AMALUCAN, CENTRO, ANGELOPOLIS):
        for t in citas.proponer(existentes, punto, INI, FIN, SERV, maximo=1000):
            for c in existentes:
                pc = (c["lat"], c["lon"])
                a, b = sorted([(c["minuto"], pc), (t, punto)], key=lambda x: x[0])
                assert a[0] + SERV + citas.viaje_min(a[1], b[1]) <= b[0]


def test_prefiere_horarios_que_se_acoplan_a_la_ruta():
    # ya hay una cita en Angelopolis a las 11:00: la nueva en Angelopolis debe quedar pegada, no en Amalucan-hora
    existentes = [_cita(11 * 60, ANGELOPOLIS), _cita(11 * 60 + 30, AMALUCAN)]
    opciones = citas.proponer(existentes, ANGELOPOLIS, INI, FIN, SERV)
    assert opciones and all(isinstance(o, int) for o in opciones)
    # la opcion mas cercana en tiempo a la cita de Angelopolis existe entre las propuestas
    assert any(abs(o - 11 * 60) <= 60 for o in opciones)


def test_no_propone_fuera_de_la_ventana_del_dia():
    for t in citas.proponer([], CENTRO, INI, FIN, SERV, maximo=1000):
        assert INI <= t <= FIN - SERV


def test_pin_de_google_maps_y_zona():
    assert citas.coordenadas_en_texto("https://maps.google.com/?q=18.980471,-98.308922") == (18.980471, -98.308922)
    assert citas.coordenadas_en_texto("https://www.google.com/maps/place/X/@19.0414,-98.2063,17z") == (19.0414, -98.2063)
    assert citas.zona_conocida("Estoy en Amalucan por el mercado")[0] == "amalucan"
    assert citas.zona_conocida("vivo en San Andrés Cholula")[0] == "san andres cholula"
    assert citas.zona_conocida("me ubico en Tokio") is None


def test_fuera_del_circulo_cercano():
    texmelucan = (19.2800, -98.4300)
    assert citas.fuera_de_rango(texmelucan, 22)
    assert not citas.fuera_de_rango(AMALUCAN, 22)


def test_horarios_y_agendar_sin_dobles_reservas():
    async def flujo():
        await inicializar_db()
        ok, txt = await citas.horarios("2026-12-01", "Amalucan", "2026-11-30", 600)
        assert ok and "9:30 AM" in txt
        ok1, _, m1 = await citas.agendar("2026-12-01", "09:30", "Amalucan", "Ana", "tt:1", "Jessie", "2026-11-30", 600)
        assert ok1 and m1 == INI
        # el mismo hueco ya no esta libre
        ok2, txt2, _ = await citas.agendar("2026-12-01", "09:30", "Amalucan", "Beto", "tt:2", "Rex", "2026-11-30", 600)
        assert not ok2 and "ya no está libre" in txt2
        # 10 min despues tampoco (se amontona)
        ok3, _, _ = await citas.agendar("2026-12-01", "09:45", "Amalucan", "Beto", "tt:2", "Rex", "2026-11-30", 600)
        assert not ok3
        # un dia sin citas abiertas y una ubicacion fuera de rango se rechazan
        assert not (await citas.horarios("2026-12-02", "Amalucan", "2026-11-30", 600))[0]
        fuera = await citas.horarios("2026-12-01", "https://maps.google.com/?q=19.28,-98.43", "2026-11-30", 600)
        assert not fuera[0] and "fuera del círculo" in fuera[1]
        # hoy: los horarios empiezan 30 minutos despues de ahora
        await citas.horarios("2026-12-01", "centro", "2026-12-01", 14 * 60)
    asyncio.run(flujo())


def test_agendar_en_paralelo_solo_deja_pasar_uno():
    async def flujo():
        await inicializar_db()
        r = await asyncio.gather(*[
            citas.agendar("2026-12-01", "16:00", "centro", f"c{i}", f"tt:{i}", "Rex", "2026-11-30", 600)
            for i in range(5)
        ])
        assert sum(1 for ok, _, _ in r if ok) == 1
    asyncio.run(flujo())


def test_ubicacion_desconocida_no_traba_la_venta(monkeypatch):
    """Una direccion rara de Puebla se agenda igual, con punto aproximado."""
    import asyncio

    from agent import citas

    async def sin_internet(_texto):  # el geocodificador no contesta
        return None

    monkeypatch.setattr(citas, "geocodificar", sin_internet)
    punto = asyncio.run(citas.resolver_ubicacion("por la cerrada de los pinos, atras del oxxo"))
    assert punto is not None
    assert punto[2] == citas.ETIQUETA_APROX


def test_colonia_conocida_resuelve_sin_internet():
    from agent import citas

    z = citas.zona_conocida("C. Miguel López Pérez S/N, INFONAVIT Manuel Rivera Anaya, 72309 Puebla")
    assert z and z[0] == "manuel rivera anaya"


def test_otro_municipio_no_se_agenda():
    import asyncio

    from agent import citas

    assert asyncio.run(citas.resolver_ubicacion("vivo en San Martín Texmelucan")) is None


def test_prompt_prohibe_pedir_la_ubicacion_dos_veces(monkeypatch):
    from agent import brain

    monkeypatch.setenv("CITAS_DIAS", "2026-12-01")
    t = brain.bloque_tiktok()
    assert "PROHIBIDO pedir la ubicacion dos veces" in t


def test_saludo_segun_la_hora(monkeypatch):
    from datetime import datetime, timedelta, timezone

    from agent import calendario

    def a_las(h):
        return lambda: datetime(2026, 12, 1, h, 0, tzinfo=timezone(timedelta(hours=-6)))

    for hora, esperado in ((9, "buen día"), (15, "buenas tardes"), (23, "buenas noches")):
        monkeypatch.setattr(calendario, "ahora_mx", a_las(hora))
        assert calendario.saludo_del_dia() == esperado


def test_oferta_de_entrega_anuncia_el_proximo_dia(monkeypatch):
    from agent import citas

    monkeypatch.setenv("CITAS_DIAS", "2026-12-01")
    texto = citas.texto_oferta_entrega("2026-11-29")  # domingo, la ruta es el martes
    assert "El martes 1 de diciembre reanudamos entregas" in texto
    assert "toda la ciudad de Puebla" in texto


def test_oferta_de_entrega_el_dia_de_la_ruta(monkeypatch):
    from agent import citas

    monkeypatch.setenv("CITAS_DIAS", "2026-12-01")
    texto = citas.texto_oferta_entrega("2026-12-01", 10 * 60)  # martes a las 10 AM
    assert texto.startswith("Hoy estamos entregando")


def test_oferta_no_dice_hoy_si_ya_cerro(monkeypatch):
    """A las 9 de la noche del dia de ruta ya no se ofrece entrega para hoy."""
    from agent import citas

    monkeypatch.setenv("CITAS_DIAS", "2026-12-01,2026-12-02")
    texto = citas.texto_oferta_entrega("2026-12-01", 21 * 60)
    assert "Hoy estamos entregando" not in texto
    assert "miércoles 2 de diciembre" in texto


def test_sin_dias_abiertos_no_hay_oferta(monkeypatch):
    from agent import citas

    monkeypatch.setenv("CITAS_DIAS", "")
    assert citas.texto_oferta_entrega("2026-11-29") == ""


def test_enviar_al_cliente_sin_contexto_no_truena(monkeypatch):
    """Si no tenemos la conversación guardada, se avisa claro en vez de reventar."""
    import asyncio

    from agent import panel

    async def sin_contexto(_tel):
        return None

    monkeypatch.setattr(panel, "contexto_de", sin_contexto)
    ok, detalle = asyncio.run(panel.enviar_al_cliente("tt:xxx", "Hola"))
    assert ok is False
    assert "conversación" in detalle


def test_enviar_al_cliente_exige_texto():
    import asyncio

    from agent import panel

    ok, detalle = asyncio.run(panel.enviar_al_cliente("tt:xxx", "   "))
    assert ok is False and "mensaje" in detalle


def test_mensaje_para_pedir_numero_usa_el_nombre():
    from agent import panel

    assert "Gloria" in panel.PEDIR_NUMERO.format(coma_nombre=", Gloria")
    assert "número de celular o WhatsApp" in panel.PEDIR_NUMERO.format(coma_nombre="")
