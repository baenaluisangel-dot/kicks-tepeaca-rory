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
