"""TikTok: mensajes directos y comentarios publicos."""
import asyncio
import os
import tempfile
from types import SimpleNamespace

os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{os.path.join(tempfile.mkdtemp(), 't.db')}"

from agent import main  # noqa: E402
from agent.providers.base import MensajeEntrante  # noqa: E402
from agent.providers.zernio import ProveedorZernio  # noqa: E402

REQ = SimpleNamespace(state=SimpleNamespace(zernio_cuenta=1))


def _comentario(**cambios):
    c = {
        "id": "evt1", "event": "comment.received",
        "comment": {"id": "c1", "platformPostId": "v123", "platform": "tiktok",
                    "text": "cuanto cuesta Jessie?", "isReply": False,
                    "author": {"id": "u9", "username": "ana", "isOwnAccount": False}},
        "post": {"platformPostId": "v123", "content": "Entrega en Amalucan"},
        "account": {"accountId": "acc1", "platform": "tiktok"},
    }
    c["comment"].update(cambios)
    return c


def test_parsea_comentario_de_tiktok():
    msg, = ProveedorZernio()._parsear_comentario(_comentario(), REQ)
    assert msg.telefono == "tt:u9" and msg.texto == "cuanto cuesta Jessie?"
    assert msg.contexto["tipo"] == "comentario" and msg.contexto["post_id"] == "v123"
    assert msg.contexto["comment_id"] == "c1" and msg.contexto["account_id"] == "acc1"
    assert not msg.es_propio


def test_comentario_propio_o_de_otra_plataforma():
    p = ProveedorZernio()
    propio, = p._parsear_comentario(_comentario(author={"id": "me", "isOwnAccount": True}), REQ)
    assert propio.es_propio
    assert p._parsear_comentario(_comentario(platform="instagram") | {"account": {"platform": "instagram"}}, REQ) == []


def test_dm_de_tiktok_usa_prefijo_y_se_ignora_sin_texto():
    p = ProveedorZernio()

    class R:
        state = SimpleNamespace(zernio_cuenta=1)

        def __init__(self, texto):
            self.t = texto

        async def json(self):
            return {"id": "e", "event": "message.received", "account": {"accountId": "a"},
                    "message": {"platform": "tiktok", "direction": "incoming", "text": self.t,
                                "conversationId": "cv", "sender": {"id": "u7"}}}

    ok = asyncio.run(p.parsear_webhook(R("hola")))
    assert ok[0].telefono == "tt:u7" and ok[0].contexto["plataforma"] == "tiktok"
    assert asyncio.run(p.parsear_webhook(R(""))) == []


def test_recorta_a_150_sin_partir_palabras():
    largo = "Jessie cuesta $840 y es original Disney " * 10
    r = main._recortar_comentario(largo)
    assert len(r) <= 150 and "\n" not in r and not r.endswith(" ")
    assert main._recortar_comentario("Hola\n  que tal") == "Hola que tal"


def test_no_contesta_respuestas_propias_ni_vacios():
    def msg(**kw):
        ctx = {"tipo": "comentario", "evento_id": "x", "post_id": "v", "comment_id": "c", **kw.pop("ctx", {})}
        return MensajeEntrante(telefono="tt:1", texto=kw.get("texto", "hola"), mensaje_id="c",
                               es_propio=kw.get("es_propio", False), contexto=ctx)
    run = lambda m: asyncio.run(main._aceptar_comentario(m))  # noqa: E731
    assert run(msg(es_propio=True)) is False
    assert run(msg(ctx={"es_respuesta": True})) is False
    assert run(msg(texto="   ")) is False


def test_prompt_de_tiktok_cambia_con_ruta_en_vivo(monkeypatch):
    from agent import brain

    monkeypatch.delenv("TIKTOK_RUTA_VIVO", raising=False)
    monkeypatch.setenv("CITAS_DIAS", "")
    normal = brain.bloque_tiktok()
    assert "ENTREGANDO EN PUEBLA" not in normal and "hoy no estamos en ruta" in normal

    monkeypatch.setenv("TIKTOK_RUTA_VIVO", "1")
    vivo = brain.bloque_tiktok()
    assert "ENTREGANDO EN PUEBLA" in vivo and "URGENTE:" in vivo
    # nunca debe prometer hora ni inventar urgencia
    assert "NO prometas una hora" in vivo and "No inventes urgencia" in vivo
    # el tono siempre es el del equipo, corto y sin presentarse como asistente
    assert "plural" in vivo and "no te presentes como asistente virtual" in vivo


def test_id_largo_de_tiktok_cabe_en_la_base():
    from agent.providers.zernio import clave_tiktok

    largo = "+ZME6I3/T1QdfuEjZhscqKv1liqtXxv9yFM3mxeIDZxzg6pgGH2oI2x+7/F7xYH8"
    k = clave_tiktok(largo)
    assert len(k) <= 50 and k.startswith("tt:")
    assert k == clave_tiktok(largo)  # estable: la misma persona, la misma conversacion
    assert clave_tiktok("6b0cf4407baf404f3c98f005") == "tt:6b0cf4407baf404f3c98f005"
    assert clave_tiktok("") == "tt:"


def test_foto_en_tiktok_va_sola_sin_texto(monkeypatch):
    """TikTok: texto o imagen, nunca los dos (400 PLATFORM_LIMITATION)."""
    import httpx

    enviados = []

    class Cliente:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, json=None, headers=None):
            enviados.append(json)
            return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(httpx, "AsyncClient", Cliente)
    monkeypatch.setenv("ZERNIO_API_KEY", "sk_x")
    prov = ProveedorZernio()
    ctx = {"conversation_id": "c1", "account_id": "a1", "plataforma": "tiktok", "evento_id": "e1"}
    assert asyncio.run(prov.enviar_imagen("tt:1", "https://x/fotos/a/01.jpg", "Jessie $840", ctx))
    assert "message" not in enviados[-1] and enviados[-1]["attachmentType"] == "image"

    # en otros canales la foto sigue llevando su pie de foto
    ctx["plataforma"] = "instagram"
    assert asyncio.run(prov.enviar_imagen("ig:1", "https://x/fotos/a/01.jpg", "Jessie $840", ctx))
    assert enviados[-1]["message"] == "Jessie $840"


def test_ninguna_foto_pasa_de_3_mb():
    import pathlib

    grandes = [p for p in pathlib.Path("static/fotos").rglob("*") if p.suffix.lower() in (".jpg", ".jpeg", ".png")
               and p.stat().st_size > 3 * 1024 * 1024]
    assert not grandes, f"TikTok rechaza imagenes de mas de 3 MB: {grandes[:3]}"


def test_tiktok_no_manda_audio_ni_enlace_de_audio(monkeypatch):
    monkeypatch.setattr(main, "url_audio", lambda a: f"https://rory.example/audios/{a}")

    class Prov:
        def __init__(self): self.audios, self.textos = [], []
        async def enviar_audio(self, t, u, c): self.audios.append(u); return False
        async def enviar_mensaje(self, t, m, c): self.textos.append(m); return True

    monkeypatch.delenv("TIKTOK_AUDIO", raising=False)
    p = Prov()
    assert asyncio.run(main.audio_bienvenida_tiktok(p, "tt:1", {})) == ""
    assert not p.audios and not p.textos  # ni intento nativo ni enlace
    # si se prende a proposito y TikTok lo rechaza, tampoco hay enlace de respaldo
    monkeypatch.setenv("TIKTOK_AUDIO", "1")
    assert asyncio.run(main.audio_bienvenida_tiktok(p, "tt:1", {})) == "" and not p.textos


def test_enlace_extra_no_reusa_la_clave_de_la_respuesta():
    """Regresion: el enlace del audio usaba la misma Idempotency-Key que la respuesta -> 422 y el cliente sin respuesta."""
    ctx = {"evento_id": "evt-1", "conversation_id": "c"}
    nuevo = main.contexto_con_clave(ctx, "audio")
    assert nuevo["evento_id"] == "evt-1-audio" and ctx["evento_id"] == "evt-1"  # no muta el original
    assert main.contexto_con_clave({}, "x") == {}


def test_prompt_tiktok_manda_catalogo_y_precios_sin_pedirlo():
    from agent import brain

    t = brain.bloque_tiktok()
    assert "enviar_catalogo" in t and "Nunca escribas links" in t
    assert "Alien 350" in t and "SIN precios" in t and "NUNCA expliques ni cites" in t


def test_clave_idempotencia_cambia_con_el_texto(monkeypatch):
    """Mismo evento con otro texto no debe reusar la clave (Zernio devolveria 422)."""
    import asyncio

    import httpx

    from agent.providers import zernio

    claves = []

    class Falso:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, json=None, headers=None):
            claves.append(headers.get("Idempotency-Key"))
            return httpx.Response(200, json={})

    monkeypatch.setattr(zernio.httpx, "AsyncClient", Falso)
    monkeypatch.setenv("ZERNIO_API_KEY", "sk_test")
    prov = zernio.ProveedorZernio()
    ctx = {"evento_id": "e1", "conversation_id": "c1", "account_id": "a1"}

    async def correr():
        await prov.enviar_mensaje("t", "hola", ctx)
        await prov.enviar_mensaje("t", "hola", ctx)
        await prov.enviar_mensaje("t", "hola, aqui el catalogo", ctx)

    asyncio.run(correr())
    assert claves[0] == claves[1]
    assert claves[0] != claves[2]


def test_prompt_tiktok_zonas_de_entrega(monkeypatch):
    """Al preguntar por zonas: cualquier parte de Puebla, sin lista de puntos fijos."""
    from agent import brain

    monkeypatch.setenv("CITAS_DIAS", "2026-12-01")
    texto = brain.bloque_tiktok()
    assert "cualquier parte de Puebla" in texto
    assert "NO listes puntos fijos" in texto
    assert "ver_horarios_ruta" in texto


def _lista_zernio(monkeypatch, mensajes):
    """Finge la respuesta de Zernio al listar los mensajes de una conversacion."""
    import httpx

    from agent.providers import zernio

    class Falso:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, url, params=None, headers=None):
            return httpx.Response(200, json=mensajes)
        async def post(self, url, json=None, headers=None):
            return httpx.Response(200, json={})

    monkeypatch.setattr(zernio.httpx, "AsyncClient", Falso)
    monkeypatch.setenv("ZERNIO_API_KEY", "sk_test")
    return zernio


def test_tiktok_mensaje_a_mano_del_equipo_pausa_a_rory(monkeypatch):
    """Zernio no marca 'human' en TikTok: lo saliente que no es de la API es del equipo."""
    import asyncio
    from datetime import datetime, timedelta, timezone

    ahora = datetime.now(timezone.utc)
    zernio = _lista_zernio(monkeypatch, [{
        "direction": "outgoing", "platform": "tiktok", "sentVia": "inbox",
        "text": "Te comparto catalogo https://drive.google.com/file/d/xxx/view",
        "sentAt": ahora.isoformat(),
    }])
    prov = zernio.ProveedorZernio()
    ctx = {"conversation_id": "c1", "plataforma": "tiktok"}
    assert asyncio.run(prov.hubo_respuesta_humana(ctx, ahora - timedelta(minutes=5))) is True


def test_rory_no_se_pausa_a_si_mismo(monkeypatch):
    """Lo que manda Rory (por la API o ya registrado) nunca cuenta como una persona."""
    import asyncio
    from datetime import datetime, timedelta, timezone

    ahora = datetime.now(timezone.utc)
    zernio = _lista_zernio(monkeypatch, [
        {"direction": "outgoing", "platform": "tiktok", "sentVia": "api",
         "text": "Va, ¿cuál pieza te late?", "sentAt": ahora.isoformat()},
        {"direction": "outgoing", "platform": "tiktok", "sentVia": "inbox",
         "text": "Te comparto el catálogo 👇", "sentAt": ahora.isoformat()},
    ])
    prov = zernio.ProveedorZernio()
    ctx = {"conversation_id": "c2", "plataforma": "tiktok"}
    # El segundo lo mando Rory: queda registrado al enviarlo
    asyncio.run(prov.enviar_mensaje("t", "Te comparto el catálogo 👇", {**ctx, "account_id": "a1"}))
    assert asyncio.run(prov.hubo_respuesta_humana(ctx, ahora - timedelta(minutes=5))) is False


def test_mensaje_del_equipo_viejo_no_pausa(monkeypatch):
    """Solo cuenta lo que el equipo escribio despues del mensaje del cliente."""
    import asyncio
    from datetime import datetime, timedelta, timezone

    ahora = datetime.now(timezone.utc)
    zernio = _lista_zernio(monkeypatch, [{
        "direction": "outgoing", "platform": "tiktok", "sentVia": "inbox",
        "text": "hola", "sentAt": (ahora - timedelta(hours=3)).isoformat(),
    }])
    prov = zernio.ProveedorZernio()
    ctx = {"conversation_id": "c3", "plataforma": "tiktok"}
    assert asyncio.run(prov.hubo_respuesta_humana(ctx, ahora - timedelta(minutes=5))) is False


def test_nota_de_voz_del_equipo_pausa_a_rory(monkeypatch):
    """Una nota de voz del equipo no trae texto, pero igual es una persona escribiendo."""
    import asyncio
    from datetime import datetime, timedelta, timezone

    ahora = datetime.now(timezone.utc)
    zernio = _lista_zernio(monkeypatch, [{
        "direction": "outgoing", "platform": "tiktok", "sentVia": "inbox",
        "id": "msg-nota-voz", "text": "", "sentAt": ahora.isoformat(),
    }])
    prov = zernio.ProveedorZernio()
    ctx = {"conversation_id": "c4", "plataforma": "tiktok"}
    assert asyncio.run(prov.hubo_respuesta_humana(ctx, ahora - timedelta(minutes=5))) is True


def test_foto_que_mando_rory_no_pausa(monkeypatch):
    """Las fotos de Rory tampoco traen texto: se reconocen por el id que devolvio Zernio."""
    import asyncio
    from datetime import datetime, timedelta, timezone

    ahora = datetime.now(timezone.utc)
    zernio = _lista_zernio(monkeypatch, [{
        "direction": "outgoing", "platform": "tiktok", "sentVia": "inbox",
        "id": "msg-foto-rory", "text": "", "sentAt": ahora.isoformat(),
    }])
    prov = zernio.ProveedorZernio()
    ctx = {"conversation_id": "c5", "plataforma": "tiktok"}

    class RespuestaFalsa:
        @staticmethod
        def json():
            return {"message": {"id": "msg-foto-rory"}}

    asyncio.run(prov._recordar_envio("c5", "", RespuestaFalsa))
    assert asyncio.run(prov.hubo_respuesta_humana(ctx, ahora - timedelta(minutes=5))) is False


def test_los_envios_de_rory_sobreviven_al_reinicio(monkeypatch):
    """Tras un reinicio la memoria queda vacia: las marcas se leen de la base."""
    import asyncio
    from datetime import datetime, timedelta, timezone

    ahora = datetime.now(timezone.utc)
    zernio = _lista_zernio(monkeypatch, [{
        "direction": "outgoing", "platform": "tiktok", "sentVia": None,
        "id": "msg-de-rory", "text": "Te comparto el catálogo 👇",
        "sentAt": ahora.isoformat(),
    }])
    monkeypatch.setattr(zernio, "_ENVIADOS", {})  # como despues de reiniciar

    async def guardadas(_conversacion):
        return {"id:msg-de-rory"}

    import agent.memory as memoria

    monkeypatch.setattr(memoria, "marcas_enviadas_por_rory", guardadas)
    prov = zernio.ProveedorZernio()
    ctx = {"conversation_id": "c6", "plataforma": "tiktok"}
    assert asyncio.run(prov.hubo_respuesta_humana(ctx, ahora - timedelta(minutes=5))) is False
def test_limpiar_meta_quita_el_razonamiento():
    from agent import brain

    crudo = (
        'Según las instrucciones del canal TikTok, cuando el cliente solo dice "gracias" a algo que no se ve '
        "en el historial, no hay que preguntar de nuevo.\n\nCon gusto 🤠 Los más pedidos: Alien 350. ¿Cuál te gusta?"
    )
    assert brain.limpiar_meta(crudo) == "Con gusto 🤠 Los más pedidos: Alien 350. ¿Cuál te gusta?"
    assert brain.limpiar_meta("Según las instrucciones del canal, hay que dar precios.") == ""
    assert brain.limpiar_meta("Te llevamos el Buzz hoy, ¿me mandas tu ubicación?") != ""


def test_es_solo_acuse():
    from agent import brain

    for t in ("Muchas gracias", "gracias!", "Ok", "buenas noches", "Listo"):
        assert brain.es_solo_acuse(t), t
    for t in ("Gracias, cuánto cuesta el Buzz", "hola cuánto cuesta el combo", ""):
        assert not brain.es_solo_acuse(t), t
def test_prompt_tiktok_prohibe_decir_sin_descuento():
    from agent import brain

    texto = brain.bloque_tiktok()
    assert "PROHIBIDO decir o insinuar" in texto
    assert "nunca menciones la palabra descuento" in texto


def test_prompt_tiktok_exige_respuestas_cortas_y_directas():
    """Las reglas de brevedad y los ejemplos tienen que estar en el prompt."""
    from agent import brain

    t = brain.bloque_tiktok()
    assert "COMO CONTESTAR" in t
    assert "MAXIMO 2 frases" in t
    assert "NUNCA respondas una pregunta con otra pregunta" in t
    assert "ASI SI:" in t and "ASI NO" in t
    # El ejemplo de lo que NO hay que hacer: preguntar cual Buzz en vez de dar el precio
    assert "¿Te refieres al Buzz con alas" in t
    # Si nombran una pieza, no se recita el catalogo
    assert "Si nombro una pieza, contesta solo el precio de esa." in t


def test_prompt_no_junta_dos_piezas_en_un_precio():
    """'Jessie y Woody 840' se entiende como las dos por 840: cada pieza lleva su precio."""
    from agent import brain

    t = brain.bloque_tiktok()
    assert "Jessie 840, Woody 840" in t
    assert "Un precio por pieza, siempre" in t


def test_prompt_prohibe_presentarse():
    """Nada de 'Soy Rory del equipo de Kicks' ni '¿Te interesa algún modelo?'."""
    import yaml

    from agent import brain

    t = brain.bloque_tiktok()
    assert "PROHIBIDO presentarte" in t

    with open("config/prompts.yaml", encoding="utf-8") as f:
        general = yaml.safe_load(f)["system_prompt"]
    assert "NUNCA te presentes" in general
    assert "preséntate y pregunta qué quiere ver" not in general


def test_ningun_saludo_se_presenta_como_rory():
    """Los textos de saludo del prompt no deben presentar a Rory."""
    import yaml

    with open("config/prompts.yaml", encoding="utf-8") as f:
        general = yaml.safe_load(f)["system_prompt"]
    # Solo puede aparecer dentro de la prohibición, no como saludo a usar
    for linea in general.split("\n"):
        if "Soy Rory" in linea:
            assert "NUNCA te presentes" in linea, f"saludo con presentación: {linea[:90]}"


def test_prompt_exige_una_sola_pregunta_y_cortar_ahi():
    from agent import brain

    t = brain.bloque_tiktok()
    assert "UNA sola pregunta por mensaje" in t
    assert "Deja que el cliente conteste" in t
    assert "sobra todo lo que va despues de \"¿Te agendo?\"" in t


def test_lineas_nuevas_en_el_catalogo_y_con_foto():
    """Los 21 productos nuevos deben tener precio, foto en disco y aparecer en la lista del prompt."""
    import json
    import pathlib

    import yaml

    cat = {p["id"]: p for p in json.load(open("config/catalogo.json", encoding="utf-8"))}
    general = yaml.safe_load(open("config/prompts.yaml", encoding="utf-8"))["system_prompt"]

    esperados = {
        "paw-patrol-skye-helicoptero": 470,
        "paw-patrol-rubble-bulldozer": 290,
        "paw-patrol-carrera-torre-rescate": 560,
        "monster-jam-grave-digger-rc": 950,
        "monster-jam-mini-megalodon": 170,
        "monster-jam-mini-grave-digger": 170,
        "princesas-disney-ariel": 590,
        "baby-alive-baby-grows-up": 1350,
    }
    for pid, precio in esperados.items():
        p = cat[pid]
        assert p["precio"] == precio, pid
        assert p["fotos"], pid
        assert pathlib.Path("static/fotos") / p["fotos"][0], pid
        assert pathlib.Path("static/fotos", p["fotos"][0]).is_file(), f"falta la foto de {pid}"
        assert f"[{pid}]" in general, f"{pid} no está en la lista de precios del prompt"


def test_prompt_tiktok_sabe_de_las_lineas_nuevas():
    from agent import brain

    t = brain.bloque_tiktok()
    assert "LINEAS NUEVAS" in t
    assert "Paw Patrol, Monster Jam, Princesas Disney, Baby Alive" in t
    assert 'enviar_catalogo "nuevos"' in t or '\\"nuevos\\"' in t or '"nuevos"' in t
def test_bloque_proximos_vacio_si_no_hay_lanzamiento(monkeypatch):
    from agent import brain

    monkeypatch.delenv("PROXIMOS_PRODUCTOS", raising=False)
    assert brain.bloque_proximos() == ""


def test_bloque_proximos_evita_decir_que_no_lo_manejamos(monkeypatch):
    from agent import brain

    monkeypatch.setenv("PROXIMOS_PRODUCTOS", "Paw Patrol (Patrulla Canina), Bluey")
    assert brain.productos_en_camino() == ["Paw Patrol (Patrulla Canina)", "Bluey"]
    t = brain.bloque_proximos()
    assert "Paw Patrol" in t and "Bluey" in t
    assert "NO digas que no lo manejamos" in t
    assert "NO inventes precios" in t
    assert "en un momento le mandamos mensaje con los precios" in t
    assert "avisar_equipo" in t


def test_los_tres_catalogos(monkeypatch):
    """El saludo y 'quiero ver todo' mandan Toy Story, general y Paw Patrol/Monster Jam."""
    from agent import catalogo

    monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "rory-production.up.railway.app")
    monkeypatch.setenv("TIKTOK_CATALOGO_URL", "https://drive.google.com/file/d/toystory/view")
    monkeypatch.setenv("CATALOGO_NUEVOS_URL", "https://drive.google.com/file/d/nuevos/view")
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)

    etiquetas = [e for e, _ in catalogo.enlaces_catalogos()]
    assert etiquetas == ["Toy Story", "Juguetes en general", "Paw Patrol y Monster Jam"]

    texto = catalogo.texto_catalogos()
    assert texto.count("\n") == 2  # tres renglones
    assert "Toy Story: https://drive.google.com/file/d/toystory/view" in texto
    assert "Paw Patrol y Monster Jam: https://drive.google.com/file/d/nuevos/view" in texto


def test_catalogo_sin_url_configurada_se_omite(monkeypatch):
    from agent import catalogo

    monkeypatch.delenv("RAILWAY_PUBLIC_DOMAIN", raising=False)
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("CATALOGO_NUEVOS_URL", raising=False)
    monkeypatch.setenv("TIKTOK_CATALOGO_URL", "https://drive.google.com/file/d/toystory/view")
    assert [e for e, _ in catalogo.enlaces_catalogos()] == ["Toy Story"]


def test_prompt_explica_los_tres_catalogos():
    from agent import brain

    t = brain.bloque_tiktok()
    assert "TRES CATALOGOS" in t
    assert "enviar_catalogo SIN tipo" in t
