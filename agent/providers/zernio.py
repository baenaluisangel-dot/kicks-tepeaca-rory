# agent/providers/zernio.py — Adaptador para Zernio
# Generado por AgentKit

"""
Zernio corre sobre la WhatsApp Cloud API de Meta: resuelve la conexion de la WhatsApp
Business Account, el inbox unificado y los webhooks firmados.

Documentacion: https://docs.zernio.com/platforms/whatsapp
"""

import hashlib
import hmac
import logging
import os

import httpx
from fastapi import Request

from agent.interactivo import texto_de_seleccion
from agent.anuncios import campos, extraer_anuncio
from agent.providers.base import MensajeEntrante, ProveedorWhatsApp

logger = logging.getLogger("agentkit")

def clave_tiktok(identificador: str) -> str:
    """
    Clave de conversacion de TikTok ("tt:" + id). Los ids de TikTok pueden medir ~64 caracteres y la
    columna `telefono` de la base solo acepta 50: si no cabe, se usa un hash corto y estable
    (el mismo id da siempre la misma clave).
    """
    if not identificador:
        return "tt:"
    if len(identificador) <= 40:
        return "tt:" + identificador
    return "tt:" + hashlib.sha1(identificador.encode("utf-8")).hexdigest()[:24]


BASE_URL_POR_DEFECTO = "https://zernio.com/api/v1"

# Lo que Rory ya mando en cada conversacion (huellas de texto), para distinguirlo de lo que
# escribe una persona del equipo desde la app. Solo en memoria: se pierde al reiniciar.
_ENVIADOS: dict[str, list[str]] = {}


def _huella(texto: str) -> str:
    return " ".join((texto or "").split()).lower()[:200]


def _ids_de_respuesta(respuesta) -> list[str]:
    """Saca el id (y el id de plataforma) del mensaje que Zernio acaba de aceptar."""
    if respuesta is None:
        return []
    try:
        cuerpo = respuesta.json()
    except Exception:  # noqa: BLE001 — respuesta sin JSON
        return []
    if not isinstance(cuerpo, dict):
        return []
    interior = cuerpo.get("message") if isinstance(cuerpo.get("message"), dict) else cuerpo
    return [str(v) for v in (interior.get("id"), interior.get("platformMessageId")) if v]


class ProveedorZernio(ProveedorWhatsApp):
    """Proveedor de WhatsApp usando Zernio."""

    def __init__(self):
        self.api_key = os.getenv("ZERNIO_API_KEY", "")
        self.webhook_secret = os.getenv("ZERNIO_WEBHOOK_SECRET", "")
        # Opcional: solo se usa para el chequeo de conexion al arrancar.
        # Para responder, el account_id sale del propio webhook.
        self.account_id = os.getenv("ZERNIO_ACCOUNT_ID", "")
        # Segunda cuenta de Zernio (opcional), por ejemplo para Facebook Messenger.
        # Cada cuenta tiene su propia API key y su propio secreto de webhook.
        self.api_key_2 = os.getenv("ZERNIO_API_KEY_2", "")
        self.webhook_secret_2 = os.getenv("ZERNIO_WEBHOOK_SECRET_2", "")
        # Ojo con el "or": os.getenv(clave, default) solo usa el default si la clave NO
        # existe. Como el .env trae "ZERNIO_BASE_URL=" vacia, os.getenv devuelve "" y el
        # default nunca se aplicaria. El "or" cubre los dos casos.
        self.base_url = (os.getenv("ZERNIO_BASE_URL") or BASE_URL_POR_DEFECTO).rstrip("/")

        if not self.api_key:
            logger.warning("ZERNIO_API_KEY no esta configurada: el agente no va a poder responder")
        if not self.webhook_secret:
            logger.warning(
                "ZERNIO_WEBHOOK_SECRET no esta configurado: los webhooks NO se verifican. "
                "Sirve para probar, pero no lo dejes asi en produccion."
            )

    # ── Recibir ──────────────────────────────────────────────────────────

    async def verificar_firma(self, request: Request) -> bool:
        """Compara el header X-Zernio-Signature contra el HMAC-SHA256 del cuerpo crudo."""
        if not self.webhook_secret:
            return True  # modo pruebas, ya se advirtio al arrancar

        firma_recibida = request.headers.get("X-Zernio-Signature") or request.headers.get(
            "X-Late-Signature"
        )
        if not firma_recibida:
            logger.warning("Llego un webhook sin firma X-Zernio-Signature: rechazado")
            return False

        cuerpo = await request.body()
        # Se prueba con el secreto de cada cuenta; el que coincida dice de cual viene.
        secretos = [(1, self.webhook_secret)]
        if self.webhook_secret_2:
            secretos.append((2, self.webhook_secret_2))

        for cuenta, secreto in secretos:
            if not secreto:
                continue
            firma_esperada = hmac.new(
                secreto.encode("utf-8"), cuerpo, hashlib.sha256
            ).hexdigest()
            # compare_digest sobre str exige ASCII puro; los headers pueden traer otros
            # bytes y eso tiraria TypeError (un 500 y siete reintentos del proveedor).
            try:
                if hmac.compare_digest(firma_esperada, firma_recibida):
                    request.state.zernio_cuenta = cuenta
                    return True
            except TypeError:
                logger.warning("La firma del webhook trae caracteres invalidos: rechazado")
                return False

        logger.warning("Firma de webhook invalida: rechazado")
        return False

    def _api_key(self, contexto: dict | None) -> str:
        """API key de la cuenta de Zernio de la que vino el mensaje."""
        if (contexto or {}).get("cuenta_zernio") == 2 and self.api_key_2:
            return self.api_key_2
        return self.api_key

    async def parsear_webhook(self, request: Request) -> list[MensajeEntrante]:
        """Normaliza el evento message.received de Zernio."""
        payload = await request.json()

        evento = payload.get("event")
        if evento == "comment.received":
            return self._parsear_comentario(payload, request)
        if evento == "message.sent":
            return self._parsear_enviado(payload, request)
        if evento != "message.received":
            # message.sent, message.delivered, message.read, etc. no se contestan
            logger.info(f"Evento ignorado: {evento}")
            return []

        mensaje = payload.get("message") or {}
        plataforma = mensaje.get("platform")
        if plataforma == "messenger":
            plataforma = "facebook"
        if plataforma not in ("whatsapp", "instagram", "facebook", "tiktok"):
            return []

        # Si otra app controla la conversacion (standby), no contestamos.
        if (payload.get("metadata") or {}).get("standby"):
            return []

        remitente = mensaje.get("sender") or {}
        texto = mensaje.get("text") or ""

        # Datos del anuncio de origen, si Zernio los manda (para distinguir campanas).
        # Diagnostico: se loguean solo los NOMBRES de los campos, no su contenido.
        referral = (
            mensaje.get("referral")
            or mensaje.get("adReferral")
            or (payload.get("metadata") or {}).get("referral")
            or ""
        )
        anuncio = extraer_anuncio(payload.get("metadata"))
        if anuncio:
            logger.info(
                f"Anuncio recibido ({plataforma}): id={anuncio['anuncio_id'] or 'sin id'} | "
                f"{campos(payload.get('metadata'))}"
            )

        if plataforma == "instagram":
            # Instagram no tiene telefono: el id del usuario, con prefijo para que
            # nunca choque con un numero de WhatsApp en el historial.
            telefono = "ig:" + (remitente.get("id") or "")
            if not texto.strip() and mensaje.get("attachments") and not anuncio:
                # Cuando llegan de un anuncio, Instagram manda primero el anuncio/reel
                # (sin texto) y luego el texto ("Quiero más información"). Contestar a
                # los dos duplica la respuesta, asi que lo que viene sin texto se ignora.
                logger.info("Mensaje de Instagram sin texto (adjunto/anuncio): se ignora")
                return []
        elif plataforma == "facebook":
            telefono = "fb:" + (remitente.get("id") or "")
            if not texto.strip() and not anuncio:
                logger.info("Mensaje de Facebook sin texto (adjunto): se ignora")
                return []
        elif plataforma == "tiktok":
            # TikTok tampoco da telefono. Solo se contesta texto: una imagen o un video
            # compartido llega sin texto y se ignora.
            telefono = clave_tiktok(remitente.get("contactId") or remitente.get("id") or "")
            logger.info(f"DM de TikTok: campos sender {sorted(remitente.keys())}")
            if not texto.strip():
                logger.info("Mensaje de TikTok sin texto (imagen, video o similar): se ignora")
                return []
        else:
            # phoneNumber viene en E.164 con "+". Desde abril de 2026 puede faltar
            # (los usuarios con username de WhatsApp no exponen su numero), asi que
            # caemos al identificador que Meta si garantiza.
            telefono = (remitente.get("phoneNumber") or "").lstrip("+")
            if not telefono:
                telefono = remitente.get("businessScopedUserId") or remitente.get("id") or ""

        cuenta = payload.get("account") or {}

        # El cliente toco una opcion de una lista o boton: el id viene en metadata
        meta_msg = mensaje.get("metadata") if isinstance(mensaje.get("metadata"), dict) else {}
        meta_pay = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
        interactive_id = meta_msg.get("interactiveId") or meta_pay.get("interactiveId") or ""
        if interactive_id or meta_msg.get("interactiveType") or meta_pay.get("interactiveType"):
            logger.info(
                f"Seleccion interactiva: tipo={meta_msg.get('interactiveType') or meta_pay.get('interactiveType')} "
                f"id={str(interactive_id)[:60]} texto_presente={'si' if texto.strip() else 'no'}"
            )
        seleccion = texto_de_seleccion(str(interactive_id))
        if seleccion:
            texto = seleccion

        # Nota de voz de WhatsApp: viene como adjunto de tipo "audio" (con o sin texto)
        audio_url = ""
        if plataforma == "whatsapp":
            for adj in mensaje.get("attachments") or []:
                if isinstance(adj, dict) and (adj.get("type") == "audio" or (adj.get("payload") or {}).get("voice")):
                    audio_url = adj.get("url") or ""
                    logger.info(f"Adjunto de audio: campos {sorted(adj.keys())} | payload {sorted((adj.get('payload') or {}).keys())}")
                    break

        return [
            MensajeEntrante(
                telefono=telefono,
                texto=texto,
                mensaje_id=mensaje.get("platformMessageId") or mensaje.get("id") or "",
                # Zernio marca la direccion: solo contestamos lo que entra
                es_propio=mensaje.get("direction") != "incoming",
                contexto={
                    "evento_id": payload.get("id", ""),
                    "conversation_id": mensaje.get("conversationId", ""),
                    "account_id": cuenta.get("accountId") or cuenta.get("id", ""),
                    "plataforma": plataforma,
                    "referral": str(referral)[:500],
                    "anuncio": anuncio,
                    "audio_url": audio_url,
                    "cuenta_zernio": getattr(request.state, "zernio_cuenta", 1),
                },
            )
        ]

    def _parsear_comentario(self, payload: dict, request: Request) -> list[MensajeEntrante]:
        """
        comment.received: alguien comento un video. Solo TikTok (los comentarios de Instagram
        y Facebook no los atiende Rory). Se marca con tipo="comentario" para que main.py los
        mande por el camino de los comentarios publicos y no por el de los mensajes directos.
        """
        comentario = payload.get("comment") or {}
        cuenta = payload.get("account") or {}
        plataforma = comentario.get("platform") or cuenta.get("platform")
        if plataforma != "tiktok":
            logger.info(f"Comentario de {plataforma} ignorado: solo se atiende TikTok")
            return []
        autor = comentario.get("author") or {}
        post = payload.get("post") or {}
        logger.info(
            f"Comentario de TikTok: campos comment {sorted(comentario.keys())} | "
            f"author {sorted(autor.keys())} | post {sorted(post.keys())}"
        )
        return [
            MensajeEntrante(
                telefono=clave_tiktok(autor.get("id") or ""),
                texto=comentario.get("text") or "",
                mensaje_id=comentario.get("id") or "",
                # isOwnAccount=True: lo escribio la cuenta del negocio (una respuesta de Rory)
                es_propio=autor.get("isOwnAccount") is True,
                contexto={
                    "evento_id": payload.get("id", ""),
                    "plataforma": "tiktok",
                    "tipo": "comentario",
                    "comment_id": comentario.get("id") or "",
                    # En TikTok el postId de la API es el id del video en la plataforma
                    "post_id": comentario.get("platformPostId") or post.get("platformPostId") or "",
                    "es_respuesta": bool(comentario.get("isReply")),
                    "autor_usuario": autor.get("username") or "",
                    "post_texto": (post.get("content") or "")[:300],
                    "es_anuncio": bool(comentario.get("ad")),
                    "account_id": cuenta.get("accountId") or cuenta.get("id", ""),
                    "cuenta_zernio": getattr(request.state, "zernio_cuenta", 1),
                },
            )
        ]

    async def responder_comentario(
        self, post_id: str, comment_id: str, mensaje: str, contexto: dict | None = None
    ) -> bool:
        """Contesta en publico un comentario de un video (POST /inbox/comments/{postId})."""
        contexto = contexto or {}
        account_id = contexto.get("account_id") or self.account_id
        api_key = self._api_key(contexto)
        if not api_key or not post_id or not account_id:
            logger.error("No se puede responder el comentario: faltan API key, post_id o account_id")
            return False
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        evento_id = contexto.get("evento_id")
        if evento_id:
            headers["Idempotency-Key"] = f"agentkit-c-{evento_id}"
        try:
            async with httpx.AsyncClient(timeout=30.0) as cliente:
                r = await cliente.post(
                    f"{self.base_url}/inbox/comments/{post_id}",
                    json={"accountId": account_id, "message": mensaje, "commentId": comment_id},
                    headers=headers,
                )
        except httpx.HTTPError as e:
            logger.error(f"Error de red respondiendo un comentario: {e}")
            return False
        if r.status_code in (200, 201):
            return True
        detalle = r.text[:300]
        try:
            cuerpo = r.json()
            detalle = f"{cuerpo.get('error')} (type={cuerpo.get('type')}, code={cuerpo.get('code')})"
        except ValueError:
            pass
        logger.error(f"Zernio rechazo la respuesta al comentario [{r.status_code}]: {detalle}")
        return False

    def _parsear_enviado(self, payload: dict, request: Request) -> list[MensajeEntrante]:
        """
        message.sent: un mensaje que sale de la cuenta del negocio. Sirve para que el
        equipo pueda pausar a Rory escribiendo en el chat. No se contesta nunca.
        """
        mensaje = payload.get("message") or {}
        plataforma = mensaje.get("platform")
        if plataforma == "messenger":
            plataforma = "facebook"
        if plataforma not in ("whatsapp", "instagram", "facebook", "tiktok"):
            return []
        # Lo que manda Rory por la API no cuenta como intervencion humana
        if mensaje.get("sentVia") == "api" or mensaje.get("source") == "cloud_api":
            return []
        # El destinatario viene en la conversacion, no en sender (sender es el negocio)
        conv = payload.get("conversation") or {}
        contacto = (
            conv.get("participantId") or conv.get("contactId")
            or (conv.get("participant") or {}).get("id")
            or (conv.get("contact") or {}).get("id") or ""
        )
        telefono_wa = (
            (conv.get("participant") or {}).get("phoneNumber")
            or (conv.get("contact") or {}).get("phoneNumber")
            or conv.get("participantPhone") or ""
        )
        if plataforma == "instagram":
            telefono = "ig:" + contacto
        elif plataforma == "facebook":
            telefono = "fb:" + contacto
        elif plataforma == "tiktok":
            telefono = clave_tiktok(contacto)
        else:
            telefono = str(telefono_wa).lstrip("+") or contacto
        logger.info(
            f"message.sent ({plataforma}) campos conversation: {sorted(conv.keys())} | "
            f"sentVia={mensaje.get('sentVia')} source={mensaje.get('source')} "
            f"destino_resuelto={'si' if telefono.strip(':') and telefono not in ('ig:', 'fb:') else 'no'}"
        )
        if telefono in ("", "ig:", "fb:", "tt:"):
            return []
        humano = mensaje.get("sentVia") == "human" or mensaje.get("source") == "whatsapp_business_app"
        # En TikTok no se sabe como marca Zernio lo que escribe una persona: todo lo que no sea
        # de la API (ya filtrado arriba) se toma como intervencion humana y pausa a Rory.
        humano = humano or plataforma == "tiktok"
        return [
            MensajeEntrante(
                telefono=telefono,
                texto=mensaje.get("text") or "",
                mensaje_id=mensaje.get("platformMessageId") or mensaje.get("id") or "",
                es_propio=True,
                contexto={
                    "evento_id": payload.get("id", ""),
                    "plataforma": plataforma,
                    "humano": humano,
                },
            )
        ]

    async def _recordar_envio(self, conversation_id: str, texto: str = "", respuesta=None) -> None:
        """
        Guarda lo que Rory acaba de mandar, para no confundirlo con el equipo escribiendo a mano.
        Del texto guarda una huella; de la respuesta de Zernio, el id del mensaje (asi se reconocen
        tambien los envios sin texto, como las fotos).
        """
        if not conversation_id:
            return
        marcas = [_huella(texto)] if texto else []
        for clave in _ids_de_respuesta(respuesta):
            marcas.append(f"id:{clave}")
        if not marcas:
            return
        if len(_ENVIADOS) > 500:
            _ENVIADOS.clear()
        guardadas = _ENVIADOS.setdefault(conversation_id, [])
        guardadas.extend(marcas)
        del guardadas[:-60]
        # Tambien a la base: la memoria se pierde al reiniciar y en TikTok es la unica forma
        # de distinguir los mensajes de Rory de los que escribe el equipo.
        try:
            from agent.memory import registrar_envios_rory

            await registrar_envios_rory(conversation_id, marcas)
        except Exception as e:  # noqa: BLE001 — nunca debe tumbar un envio
            logger.warning(f"No se pudieron anotar los envios de Rory: {type(e).__name__}")

    async def hubo_respuesta_humana(self, contexto: dict, desde) -> bool:
        """
        True si una persona del equipo escribio en la conversacion despues de `desde`
        (datetime UTC). Respaldo por si el webhook message.sent no llega: se consulta la
        API. Si no se puede saber, devuelve False (Rory contesta como siempre).
        """
        conversation_id = contexto.get("conversation_id")
        api_key = self._api_key(contexto)
        if not conversation_id or not api_key:
            return False
        try:
            async with httpx.AsyncClient(timeout=15.0) as cliente:
                r = await cliente.get(
                    f"{self.base_url}/inbox/conversations/{conversation_id}/messages",
                    params={"sortOrder": "desc", "limit": 15},
                    headers={"Authorization": f"Bearer {api_key}"},
                )
            if r.status_code != 200:
                logger.warning(f"No se pudo revisar la conversacion ({r.status_code})")
                return False
            datos = r.json()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"No se pudo revisar la conversacion: {type(e).__name__}")
            return False

        lista = datos if isinstance(datos, list) else (
            datos.get("messages") or datos.get("data") or []
        )
        if lista and not getattr(self, "_log_campos_lista", False):
            self._log_campos_lista = True
            logger.info(f"Campos de un mensaje de la lista de Zernio: {sorted(lista[0].keys())}")
        plataforma = (contexto.get("plataforma") or "").lower()
        enviados = set(_ENVIADOS.get(conversation_id, []))
        try:
            from agent.memory import marcas_enviadas_por_rory

            enviados |= await marcas_enviadas_por_rory(conversation_id)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"No se pudieron leer los envios de Rory: {type(e).__name__}")
        for m in lista:
            if not isinstance(m, dict) or m.get("direction") != "outgoing":
                continue
            if m.get("sentVia") == "api" or m.get("source") == "cloud_api":
                continue  # lo mando Rory
            # Nota de voz o foto del equipo: tambien es intervencion humana. Se distingue de lo que
            # manda Rory por el id que Zernio devolvio al enviarlo.
            texto_m = (m.get("text") or "").strip()
            ids_m = [f"id:{m[k]}" for k in ("id", "platformMessageId") if m.get(k)]
            if any(i in enviados for i in ids_m):
                continue  # lo mando Rory
            if texto_m and _huella(texto_m) in enviados:
                continue  # tambien lo mando Rory (respaldo por si falta la marca de la API)
            plat = (m.get("platform") or plataforma or "").lower()
            if not getattr(self, "_log_salida", False):
                self._log_salida = True
                logger.info(
                    f"Mensaje saliente que NO es de la API ({plat}): "
                    f"sentVia={m.get('sentVia')} source={m.get('source')}"
                )
            # En TikTok, Instagram y Facebook, Zernio no marca "human" lo que el equipo escribe desde
            # la app. Todo lo saliente que no salio de la API es, por descarte, una persona del equipo.
            humano = (
                m.get("sentVia") == "human"
                or m.get("source") == "whatsapp_business_app"
                or plat in ("tiktok", "instagram", "facebook", "messenger")
            )
            if not humano:
                continue
            marca = m.get("sentAt") or m.get("createdAt") or m.get("timestamp") or ""
            try:
                from datetime import datetime, timezone
                t = datetime.fromisoformat(str(marca).replace("Z", "+00:00"))
                if t.tzinfo is None:
                    t = t.replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            if t >= desde:
                return True
        return False

    # ── Enviar ───────────────────────────────────────────────────────────

    async def enviar_mensaje(
        self, telefono: str, mensaje: str, contexto: dict | None = None
    ) -> bool:
        """Responde dentro de la conversacion que abrio el cliente."""
        contexto = contexto or {}
        conversation_id = contexto.get("conversation_id")
        account_id = contexto.get("account_id") or self.account_id

        api_key = self._api_key(contexto)
        if not api_key:
            logger.error("No se puede enviar: falta ZERNIO_API_KEY")
            return False
        if not conversation_id or not account_id:
            logger.error(
                "No se puede enviar: el mensaje no trae conversation_id o account_id"
            )
            return False

        url = f"{self.base_url}/inbox/conversations/{conversation_id}/messages"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        # Si el webhook se reintenta, esta clave evita que Zernio mande la respuesta dos veces
        evento_id = contexto.get("evento_id")
        if evento_id:
            # La clave lleva un resumen del texto: si el evento se reprocesa (por ejemplo tras un reinicio
            # del servidor) y Claude redacta otra respuesta, Zernio la rechazaria con 422 por reusar la clave
            # en una peticion distinta. Con el mismo texto sigue protegiendo contra duplicados.
            huella = hashlib.sha1(mensaje.encode("utf-8")).hexdigest()[:10]
            headers["Idempotency-Key"] = f"agentkit-{evento_id}-{huella}"

        try:
            async with httpx.AsyncClient(timeout=30.0) as cliente:
                r = await cliente.post(
                    url,
                    json={"accountId": account_id, "message": mensaje},
                    headers=headers,
                )
        except httpx.HTTPError as e:
            logger.error(f"Error de red hablando con Zernio: {e}")
            return False

        if r.status_code == 200:
            await self._recordar_envio(conversation_id, mensaje, r)
            return True

        # Zernio responde {"error": ..., "type": ..., "code": ...}.
        # Loguear los tres ahorra muchisimo tiempo de diagnostico.
        detalle = r.text[:500]
        try:
            cuerpo = r.json()
            detalle = (
                f"{cuerpo.get('error')} "
                f"(type={cuerpo.get('type')}, code={cuerpo.get('code')})"
            )
        except ValueError:
            pass
        logger.error(
            f"Zernio rechazo el envio [{r.status_code}]: {detalle} "
            f"(cuenta_zernio={contexto.get('cuenta_zernio')}, "
            f"plataforma={contexto.get('plataforma')}, account_id={account_id}, "
            f"key_2_configurada={bool(self.api_key_2)})"
        )
        return False

    async def enviar_imagen(
        self, telefono: str, url: str, texto: str, contexto: dict | None = None
    ) -> bool:
        """
        Manda una imagen con pie de foto dentro de la conversacion.
        La URL tiene que ser publica y devolver el archivo (JPEG o PNG, maximo 5 MB).
        """
        contexto = contexto or {}
        conversation_id = contexto.get("conversation_id")
        account_id = contexto.get("account_id") or self.account_id

        api_key = self._api_key(contexto)
        if not api_key or not conversation_id or not account_id:
            logger.error("No se puede enviar la imagen: faltan API key, conversation_id o account_id")
            return False

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        evento_id = contexto.get("evento_id")
        if evento_id:
            # Una clave distinta por foto, para que no choque con la del texto ni con otras fotos
            # Se usa la ruta completa de la foto (ej: buzz-chico/01.jpg), no solo el nombre del
            # archivo: muchas fotos se llaman igual (01.jpg) y Zernio rechaza con 422 si la
            # misma clave se reutiliza con una solicitud distinta.
            ruta = url.split("/fotos/", 1)[-1].replace("/", "-")
            headers["Idempotency-Key"] = f"agentkit-{evento_id}-{ruta}"

        cuerpo = {
            "accountId": account_id,
            "message": texto,
            "attachmentUrl": url,
            "attachmentType": "image",
        }
        if contexto.get("plataforma") == "tiktok":
            # TikTok: un mensaje es texto O una imagen (JPG/PNG de hasta 3 MB), nunca los dos:
            # mandar los dos da 400 PLATFORM_LIMITATION. La imagen va sola.
            cuerpo.pop("message")
        try:
            async with httpx.AsyncClient(timeout=30.0) as cliente:
                r = await cliente.post(
                    f"{self.base_url}/inbox/conversations/{conversation_id}/messages",
                    json=cuerpo,
                    headers=headers,
                )
        except httpx.HTTPError as e:
            logger.error(f"Error de red mandando imagen a Zernio: {e}")
            return False

        if r.status_code == 200:
            await self._recordar_envio(conversation_id, texto, r)
            return True
        logger.error(f"Zernio rechazo la imagen [{r.status_code}]: {r.text[:500]}")
        return False

    async def enviar_lista(
        self, telefono: str, cuerpo: str, boton: str, filas: list[dict], contexto: dict | None = None
    ) -> bool:
        """Manda una lista interactiva de WhatsApp (menu con opciones, maximo 10)."""
        contexto = contexto or {}
        conversation_id = contexto.get("conversation_id")
        account_id = contexto.get("account_id") or self.account_id
        api_key = self._api_key(contexto)
        if not api_key or not conversation_id or not account_id:
            logger.error("No se puede enviar la lista: faltan API key, conversation_id o account_id")
            return False
        interactive = {
            "type": "list",
            "body": {"text": cuerpo[:1024]},
            "action": {
                "button": boton[:20],
                "sections": [{"title": "Opciones", "rows": [
                    {"id": f["id"][:200], "title": f["title"][:24], "description": (f.get("description") or "")[:72]}
                    for f in filas[:10]
                ]}],
            },
        }
        evento_id = contexto.get("evento_id")
        for incluir_message in (False, True):
            headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
            if evento_id:
                headers["Idempotency-Key"] = f"agentkit-{evento_id}-lista-{int(incluir_message)}"
            cuerpo_json = {"accountId": account_id, "interactive": interactive}
            if incluir_message:
                cuerpo_json["message"] = cuerpo[:1024]
            try:
                async with httpx.AsyncClient(timeout=30.0) as cliente:
                    r = await cliente.post(
                        f"{self.base_url}/inbox/conversations/{conversation_id}/messages",
                        json=cuerpo_json, headers=headers,
                    )
            except httpx.HTTPError as e:
                logger.error(f"Error de red mandando la lista a Zernio: {e}")
                return False
            if r.status_code == 200:
                await self._recordar_envio(conversation_id, "", r)
                return True
            logger.error(f"Zernio rechazo la lista (con message={incluir_message}) [{r.status_code}]: {r.text[:500]}")
        return False

    async def descargar_adjunto(self, url: str, contexto: dict | None = None) -> bytes | None:
        """Baja un adjunto entrante. Los de WhatsApp pasan por Zernio y piden la API key."""
        headers = {}
        if url.startswith(self.base_url) or "zernio.com" in url:
            api_key = self._api_key(contexto or {})
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
        try:
            async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as cliente:
                r = await cliente.get(url, headers=headers)
        except httpx.HTTPError as e:
            logger.error(f"No se pudo bajar el adjunto: {type(e).__name__}")
            return None
        if r.status_code != 200:
            logger.error(f"No se pudo bajar el adjunto [{r.status_code}]: {r.text[:200]}")
            return None
        return r.content

    async def enviar_audio(self, telefono: str, url: str, contexto: dict | None = None) -> bool:
        """Manda una nota de voz (OGG/Opus mono). Se intenta como nota de voz de WhatsApp y, si
        Zernio la rechaza, como audio normal."""
        contexto = contexto or {}
        conversation_id = contexto.get("conversation_id")
        account_id = contexto.get("account_id") or self.account_id
        api_key = self._api_key(contexto)
        if not api_key or not conversation_id or not account_id:
            logger.error("No se puede enviar el audio: faltan API key, conversation_id o account_id")
            return False
        for como_nota_de_voz in (True, False):
            headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
            evento_id = contexto.get("evento_id")
            if evento_id:
                headers["Idempotency-Key"] = f"agentkit-{evento_id}-audio-{url.rsplit('/', 1)[-1]}-{int(como_nota_de_voz)}"
            cuerpo = {"accountId": account_id, "message": "", "attachmentUrl": url, "attachmentType": "audio"}
            if como_nota_de_voz:
                cuerpo["voiceNote"] = True
            try:
                async with httpx.AsyncClient(timeout=60.0) as cliente:
                    r = await cliente.post(
                        f"{self.base_url}/inbox/conversations/{conversation_id}/messages",
                        json=cuerpo, headers=headers,
                    )
            except httpx.HTTPError as e:
                logger.error(f"Error de red mandando audio a Zernio: {e}")
                return False
            if r.status_code == 200:
                await self._recordar_envio(conversation_id, "", r)
                return True
            logger.error(f"Zernio rechazo el audio (voiceNote={como_nota_de_voz}) [{r.status_code}]: {r.text[:500]}")
        return False

    async def enviar_video(
        self, telefono: str, url: str, texto: str, contexto: dict | None = None
    ) -> bool:
        """Manda un video MP4 (H.264/AAC) con texto. La URL debe ser publica."""
        contexto = contexto or {}
        conversation_id = contexto.get("conversation_id")
        account_id = contexto.get("account_id") or self.account_id
        api_key = self._api_key(contexto)
        if not api_key or not conversation_id or not account_id:
            logger.error("No se puede enviar el video: faltan API key, conversation_id o account_id")
            return False
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        evento_id = contexto.get("evento_id")
        if evento_id:
            headers["Idempotency-Key"] = f"agentkit-{evento_id}-video-{url.rsplit('/', 1)[-1]}"
        try:
            async with httpx.AsyncClient(timeout=90.0) as cliente:
                r = await cliente.post(
                    f"{self.base_url}/inbox/conversations/{conversation_id}/messages",
                    json={"accountId": account_id, "message": texto, "attachmentUrl": url, "attachmentType": "video"},
                    headers=headers,
                )
        except httpx.HTTPError as e:
            logger.error(f"Error de red mandando video a Zernio: {e}")
            return False
        if r.status_code == 200:
            await self._recordar_envio(conversation_id, "", r)
            return True
        logger.error(f"Zernio rechazo el video [{r.status_code}]: {r.text[:500]}")
        return False

    async def enviar_documento(
        self, telefono: str, url: str, nombre_archivo: str, texto: str, contexto: dict | None = None
    ) -> bool:
        """Manda un documento (por ejemplo el catalogo en PDF). La URL debe ser publica."""
        contexto = contexto or {}
        conversation_id = contexto.get("conversation_id")
        account_id = contexto.get("account_id") or self.account_id

        api_key = self._api_key(contexto)
        if not api_key or not conversation_id or not account_id:
            logger.error("No se puede enviar el documento: faltan API key, conversation_id o account_id")
            return False

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        evento_id = contexto.get("evento_id")
        if evento_id:
            headers["Idempotency-Key"] = f"agentkit-{evento_id}-doc-{nombre_archivo}"

        try:
            async with httpx.AsyncClient(timeout=60.0) as cliente:
                r = await cliente.post(
                    f"{self.base_url}/inbox/conversations/{conversation_id}/messages",
                    json={
                        "accountId": account_id,
                        "message": texto,
                        "attachmentUrl": url,
                        "attachmentType": "file",
                        "attachmentName": nombre_archivo,
                    },
                    headers=headers,
                )
        except httpx.HTTPError as e:
            logger.error(f"Error de red mandando documento a Zernio: {e}")
            return False

        if r.status_code == 200:
            await self._recordar_envio(conversation_id, "", r)
            return True
        logger.error(f"Zernio rechazo el documento [{r.status_code}]: {r.text[:500]}")
        return False

    # ── Diagnostico ──────────────────────────────────────────────────────

    async def verificar_conexion(self) -> tuple[bool, str]:
        """
        Pregunta a Zernio el estado real del numero contra Meta.
        Es la via soportada para saber si el canal esta vivo.
        """
        if not self.api_key:
            return False, "Falta ZERNIO_API_KEY"
        if not self.account_id:
            return True, "ZERNIO_ACCOUNT_ID no configurado: se omite el chequeo del numero"

        try:
            async with httpx.AsyncClient(timeout=15.0) as cliente:
                r = await cliente.get(
                    f"{self.base_url}/whatsapp/number-info",
                    params={"accountId": self.account_id},
                    headers={"Authorization": f"Bearer {self.api_key}"},
                )
        except httpx.HTTPError as e:
            return False, f"No se pudo contactar a Zernio: {e}"

        if r.status_code != 200:
            return False, f"Zernio respondio {r.status_code}: {r.text[:200]}"

        telefono = r.json().get("phone") or {}
        return True, (
            f"Numero {telefono.get('display_phone_number', '?')} conectado "
            f"(calidad: {telefono.get('quality_rating', '?')})"
        )
