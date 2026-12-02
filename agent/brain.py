# agent/brain.py — Cerebro del agente: conexion con Claude
# Generado por AgentKit

"""
Logica de IA del agente. Lee el system prompt de config/prompts.yaml y genera las
respuestas con la API de Anthropic.
"""

import logging
import re
import os

import yaml
from anthropic import AsyncAnthropic
from dotenv import load_dotenv

from agent.calendario import texto_calendario
from agent import citas
from agent.catalogo import (
    PAQUETES_PUEBLA,
    VIDEOS_TOY_STORY,
    ZONAS_PUEBLA,
    ids_validos,
    texto_stock,
)

load_dotenv()
logger = logging.getLogger("agentkit")

client = AsyncAnthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))

# El modelo se cambia desde .env, sin tocar el codigo.
#   claude-opus-5-5   el mas capaz             $4 / $20 por millon de tokens
#   claude-sonnet-5-5 el balanceado (default)  $2 / $10
#   claude-haiku-5-5  el mas barato y rapido   $0.10 / $0.50
# El "or" y no el default de os.getenv: una variable declarada vacia en el .env
# devuelve "" y dejaria al agente sin modelo.
MODELO = os.getenv("ANTHROPIC_MODEL") or "claude-sonnet-5-5"

# Es un bot de respuestas cortas: con esfuerzo bajo contesta mas rapido y mas barato.
# Dejalo vacio en el .env para no mandar el parametro.
ESFUERZO = os.getenv("ANTHROPIC_EFFORT", "low").strip()

# WhatsApp son mensajes cortos, pero este tope NO es solo la respuesta: en los modelos
# actuales el razonamiento interno tambien cuenta contra el. Con el margen justo, una
# pregunta que exija pensar un poco deja al agente sin espacio para contestar.
MAX_TOKENS = int(os.getenv("ANTHROPIC_MAX_TOKENS") or "4096")

# ── Cache de prompt ────────────────────────────────────────────────────────
# Las instrucciones de Rory (prompts.yaml + modo Puebla + bloque del canal +
# herramientas) pesan ~15,000 tokens y son IGUALES en cada mensaje. Sin cache se
# cobran completas cada vez: ahi se va casi todo el gasto de la API.
# Con cache, Anthropic las guarda y las relee al 10% del precio.
# Pon ANTHROPIC_CACHE=0 en el .env para apagarlo.
USAR_CACHE = os.getenv("ANTHROPIC_CACHE", "1").strip() != "0"

# Cuanto dura el cache. Vacio = 5 minutos (lo normal). "1h" = una hora.
# Con el volumen de Rory (un mensaje cada varios minutos) 5 minutos se vence
# demasiado seguido y se vuelve a pagar completo; "1h" escribe el cache una vez
# y lo relee toda la hora. Cuesta el doble escribirlo y vale muchisimo la pena.
CACHE_TTL = os.getenv("ANTHROPIC_CACHE_TTL", "").strip().lower()
BETA_TTL = "extended-cache-ttl-2025-04-11"

# Si la API los rechaza, se reintenta sin ellos y se recuerda para las siguientes.
_soporta_cache = True
_soporta_ttl = True


def _es_error_de_cache(error: Exception) -> bool:
    """True solo si la llamada se rechazo POR el cache_control."""
    if getattr(error, "status_code", None) != 400:
        return False
    return "cache_control" in str(error).lower()


def _ttl_extendido() -> bool:
    """True si hay que pedir un cache de mas de 5 minutos (requiere el header beta)."""
    return bool(CACHE_TTL) and CACHE_TTL not in ("5m", "default") and _soporta_ttl


def _marcar_ultimo_mensaje(mensajes: list[dict]) -> list[dict]:
    """
    Pone un segundo punto de cache al final de la conversacion.

    Para que sirve: cuando Rory usa una herramienta (mandar una foto, agendar), un
    solo mensaje del cliente son 2 o 3 llamadas seguidas, y cada una vuelve a mandar
    todo lo acumulado. El cache del system prompt no cubre esa parte porque va
    despues. Con esta marca, la segunda y la tercera llamada releen lo de la primera
    al 10% en vez de pagarlo completo.

    Devuelve una copia: no se toca la lista que recibio el que nos llamo.
    """
    if not mensajes:
        return mensajes

    mensajes = [dict(m) for m in mensajes]
    ultimo = mensajes[-1]
    contenido = ultimo.get("content")

    if isinstance(contenido, str):
        ultimo["content"] = [
            {"type": "text", "text": contenido, "cache_control": {"type": "ephemeral"}}
        ]
    elif isinstance(contenido, list) and contenido:
        bloques = [dict(b) if isinstance(b, dict) else b for b in contenido]
        if isinstance(bloques[-1], dict):
            bloques[-1]["cache_control"] = {"type": "ephemeral"}
            ultimo["content"] = bloques
    return mensajes


def _armar_system(estatico: str, dinamico: str):
    """
    Arma el system prompt partido en dos para que el cache sirva.

    El corte NO es cosmetico: el cache solo funciona si el texto anterior al corte
    es byte por byte el mismo que la vez pasada. Por eso lo que cambia (la agenda
    del dia, las existencias) va DESPUES del corte; si fuera antes, cada mensaje
    seria un cache nuevo y no ahorrariamos nada.

    El orden del contenido es el mismo de siempre: Rory lee exactamente lo mismo.
    """
    if not (USAR_CACHE and _soporta_cache):
        return estatico + dinamico

    control = {"type": "ephemeral"}
    if _ttl_extendido():
        control["ttl"] = CACHE_TTL

    bloques = [{"type": "text", "text": estatico, "cache_control": control}]
    if dinamico:
        bloques.append({"type": "text", "text": dinamico})
    return bloques


# Los modelos mas viejos no aceptan output_config. Si la primera llamada falla por eso,
# se reintenta sin el parametro y se recuerda para las siguientes.
_soporta_esfuerzo = True

# Herramienta para mandar la foto de un producto del catalogo por WhatsApp.
MAX_FOTOS_POR_RESPUESTA = 6   # tope de fotos sueltas por respuesta (lo aplica main.py)
MAX_VUELTAS_HERRAMIENTAS = 5
HERRAMIENTA_FOTO = {
    "name": "enviar_foto",
    "description": (
        "Envia al cliente por WhatsApp fotos reales de un producto del catalogo, con su nombre "
        "y precio. Por defecto manda solo la foto principal (para mostrar opciones). Con "
        "todas=true manda todas las fotos del producto desde distintos angulos (para cuando el "
        "cliente quiere verlo a detalle o pide mas fotos). "
        f"Maximo {MAX_FOTOS_POR_RESPUESTA} fotos en total por respuesta."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "producto_id": {
                "type": "string",
                "enum": ids_validos(),
                "description": "Id del producto, tal cual aparece entre corchetes en el catalogo.",
            },
            "todas": {
                "type": "boolean",
                "description": "true = mandar todas las fotos del producto; false (default) = solo la principal.",
            },
        },
        "required": ["producto_id"],
    },
}


HERRAMIENTA_CATALOGO = {
    "name": "enviar_catalogo",
    "description": (
        "Envia al cliente por WhatsApp el catalogo completo de juguetes de Kicks Tepeaca en "
        "PDF (con fotos y precios de todos los juguetes). Usala cuando el cliente pida el "
        "catalogo, la lista completa, 'todo lo que tienen' o ver todos los juguetes. "
        "Mandalo una sola vez por conversacion salvo que lo pidan de nuevo."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "tipo": {
                "type": "string",
                "enum": ["paquetes", "juguetes", "nuevos"],
                "description": (
                    "Solo campana de Puebla: 'paquetes' = catalogo de paquetes Toy Story; 'juguetes' = "
                    "catalogo general de juguetes de Kicks (cuando pidan otros juguetes); 'nuevos' = "
                    "catalogo de las lineas nuevas (Paw Patrol, Monster Jam, Princesas Disney y Baby Alive). "
                    "En Instagram y Facebook se manda siempre el de juguetes."
                ),
            }
        },
    },
}


HERRAMIENTA_FOTOS_PAQUETE = {
    "name": "enviar_fotos_paquete",
    "description": (
        "Solo campana de Puebla. Envia al cliente por WhatsApp una foto de cada juguete que "
        "incluye un paquete de Toy Story (sin precios). Usala cuando pregunten por un paquete "
        "o pidan ver fotos de lo que incluye. Mandalas una sola vez por paquete."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "paquete": {"type": "string", "enum": list(PAQUETES_PUEBLA.keys())},
        },
        "required": ["paquete"],
    },
}

HERRAMIENTA_VIDEO = {
    "name": "enviar_video",
    "description": (
        "Solo Puebla. Envia al cliente por WhatsApp un video corto del juguete (para verlo a "
        "detalle). Usalo cuando pidan un video o quieran ver el juguete 'en accion'. Para un "
        "paquete manda los videos de sus juguetes (maximo 3 por respuesta). No mandes videos si "
        "no los piden. Videos disponibles: "
        + "; ".join(f"{k} = {v[1]}" for k, v in VIDEOS_TOY_STORY.items())
        + ". Todos los juguetes Toy Story tienen video."
    ),
    "input_schema": {
        "type": "object",
        "properties": {"video": {"type": "string", "enum": list(VIDEOS_TOY_STORY.keys())}},
        "required": ["video"],
    },
}

HERRAMIENTA_LISTA_ZONAS = {
    "name": "enviar_lista_zonas",
    "description": (
        "Solo Puebla (WhatsApp). Manda al cliente una LISTA para que toque su zona de entrega. "
        "Usala cuando ya sepa que quiere comprar y todavia no sepas su zona (en vez de pedirsela "
        "por texto). La lista ya trae la pregunta: despues escribe una frase muy corta o nada."
    ),
    "input_schema": {"type": "object", "properties": {}},
}

HERRAMIENTA_LISTA_DIAS = {
    "name": "enviar_lista_dias",
    "description": (
        "Solo Puebla (WhatsApp). Manda al cliente una LISTA con los dias de entrega abiertos para "
        "su zona, para que toque el que le acomode. Usala cuando ya sepas su zona y quiera agendar. "
        "La lista ya trae la pregunta: despues escribe una frase muy corta o nada. Cuando el cliente "
        "elija, te llegara su eleccion como mensaje; entonces usa agendar_entrega."
    ),
    "input_schema": {
        "type": "object",
        "properties": {"zona": {"type": "string", "enum": ZONAS_PUEBLA}},
        "required": ["zona"],
    },
}

HERRAMIENTA_LISTA_RUTAS = {
    "name": "enviar_lista_rutas_programadas",
    "description": (
        "Solo Puebla (WhatsApp). Para cuando el cliente quiere UNA SOLA PIEZA suelta (o menos de lo que "
        "da entrega normal): manda una LISTA con los dias y zonas donde YA vamos a pasar porque hay un "
        "pedido grande agendado. Asi se aprovecha la ruta. Si no hay ninguna, lo sabras por el "
        "resultado. La lista ya trae la pregunta: despues escribe una frase muy corta o nada. Cuando el "
        "cliente elija, usa agendar_entrega con pieza_suelta=true."
    ),
    "input_schema": {"type": "object", "properties": {}},
}

HERRAMIENTA_VER_DIAS = {
    "name": "ver_dias_entrega",
    "description": (
        "Solo Puebla. Consulta los proximos dias de entrega disponibles para una zona (con "
        "horario y lugares que quedan). Usala cuando el cliente ya sabe que quiere y le "
        "ofreciste compartirle los dias. NUNCA ofrezcas un dia que no salga aqui."
    ),
    "input_schema": {
        "type": "object",
        "properties": {"zona": {"type": "string", "enum": ZONAS_PUEBLA}},
        "required": ["zona"],
    },
}

HERRAMIENTA_AGENDAR = {
    "name": "agendar_entrega",
    "description": (
        "Solo Puebla. Agenda la entrega del cliente en un dia que salio en ver_dias_entrega. "
        "Quedara por confirmar: el equipo valida la existencia. Necesitas el nombre del "
        "cliente, la zona, la fecha (YYYY-MM-DD, tal cual salio) y el pedido (juguetes o paquete y total)."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "fecha": {"type": "string", "description": "YYYY-MM-DD, tal cual salio en ver_dias_entrega."},
            "zona": {"type": "string", "enum": ZONAS_PUEBLA},
            "nombre": {"type": "string"},
            "pedido": {"type": "string", "description": "Que llevara y el total, ej: 'Dúo Woody y Buzz, $1,250'."},
            "pieza_suelta": {
                "type": "boolean",
                "description": "true si es una sola pieza suelta que se lleva aprovechando una ruta ya programada (viene de enviar_lista_rutas_programadas).",
            },
            "preferencia_horario": {
                "type": "string",
                "description": "Opcional: si el horario de su zona no le acomoda, cuando le conviene (ej: 'despues de las 7 PM'). El equipo lo coordina.",
            },
        },
        "required": ["fecha", "zona", "nombre", "pedido"],
    },
}

HERRAMIENTA_VER_HORARIOS = {
    "name": "ver_horarios_ruta",
    "description": (
        "Citas de entrega a domicilio en Puebla. Dada la fecha y la ubicacion del cliente, devuelve los horarios "
        "libres que no se amontonan con otras entregas (la ruta ya esta calculada). Usala cuando el cliente ya "
        "sabe que quiere y te dio su ubicacion. NUNCA ofrezcas una hora que no salga aqui."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "fecha": {"type": "string", "description": "YYYY-MM-DD de un dia con citas abiertas."},
            "ubicacion": {"type": "string", "description": "Tal cual la mando el cliente: enlace o pin de ubicacion, o colonia y zona."},
        },
        "required": ["fecha", "ubicacion"],
    },
}

HERRAMIENTA_AGENDAR_CITA = {
    "name": "agendar_cita_ruta",
    "description": (
        "Agenda la entrega a domicilio en uno de los horarios que salieron en ver_horarios_ruta. Necesitas fecha, "
        "hora (HH:MM 24 horas), la ubicacion del cliente tal cual la mando, su nombre y el pedido con su total. "
        "Queda por confirmar existencia; el dueno recibe el aviso al instante."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "fecha": {"type": "string", "description": "YYYY-MM-DD"},
            "hora": {"type": "string", "description": "HH:MM en 24 horas, ej: 10:30."},
            "ubicacion": {"type": "string"},
            "nombre": {"type": "string"},
            "pedido": {"type": "string", "description": "Piezas y total, ej: 'Jessie + Buzz con alas = $1,740'."},
        },
        "required": ["fecha", "hora", "ubicacion", "nombre", "pedido"],
    },
}

HERRAMIENTA_EQUIPO = {
    "name": "avisar_equipo",
    "description": (
        "Deja una nota para el equipo. Segun el tipo: 'queja_o_problema' y 'otro' pausan a Rory y "
        "avisan a una persona (usalos solo si de verdad hace falta un humano: queja, problema, "
        "pago, el cliente pide hablar con una persona). 'pedido' avisa que hay un pedido por "
        "confirmar (sin pausar). 'duda_producto' y 'fuera_de_catalogo' solo quedan anotados en el "
        "panel: NO pausan ni molestan, y debes seguir atendiendo al cliente. Despues de usarla, "
        "dile al cliente en una frase lo que corresponda (solo en 'duda_producto' que lo confirmas mas "
        "tarde; en 'fuera_de_catalogo' que no lo manejas)."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "motivo": {"type": "string", "description": "Resumen corto: que quiere el cliente."},
            "tipo": {
                "type": "string",
                "enum": ["pedido", "duda_producto", "fuera_de_catalogo", "queja_o_problema", "otro"],
                "description": (
                    "pedido = ya eligio producto y dio datos de entrega (nombre/zona); "
                    "duda_producto = pregunta algo del producto que no sabes (medidas, funciones, pilas...); "
                    "fuera_de_catalogo = pide algo que no esta en el catalogo (no se consulta: se le dice que no lo manejamos); "
                    "queja_o_problema = queja, pago, comprobante; otro = lo demas."
                ),
            },
            "urgente": {
                "type": "boolean",
                "description": (
                    "true cuando no puede esperar: el cliente solo puede HOY o MAÑANA (o un dia sin "
                    "entregas) y hay que decidir si se le puede entregar."
                ),
            },
        },
        "required": ["motivo", "tipo"],
    },
}


def cargar_config_prompts() -> dict:
    """Lee toda la configuracion desde config/prompts.yaml."""
    try:
        with open("config/prompts.yaml", "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except FileNotFoundError:
        logger.error("config/prompts.yaml no encontrado")
        return {}


def cargar_system_prompt() -> str:
    """El system prompt: quien es el agente y que sabe del negocio."""
    return cargar_config_prompts().get(
        "system_prompt", "Eres un asistente util. Responde siempre en espanol."
    )


def obtener_mensaje_error() -> str:
    """Que decirle al cliente cuando algo falla de nuestro lado."""
    return cargar_config_prompts().get(
        "error_message",
        "Lo siento, estoy teniendo problemas tecnicos. Por favor intenta de nuevo en unos minutos.",
    )


def obtener_pregunta_bienvenida() -> str:
    """
    El remate del primer mensaje, cuando el cliente solo saludo.

    Va como texto fijo, sin pasar por Claude: ya se le mandaron el saludo, los tres
    catalogos y los dias de entrega, asi que no hay nada que razonar. Se puede
    cambiar desde config/prompts.yaml sin tocar el codigo.
    """
    return cargar_config_prompts().get(
        "pregunta_bienvenida", "¿Qué juguete buscas? Te paso precio y te lo agendamos 🤠"
    )


def obtener_mensaje_fallback() -> str:
    """Que decirle al cliente cuando no se entendio el mensaje."""
    return cargar_config_prompts().get(
        "fallback_message", "Disculpa, no entendi tu mensaje. Podrias reformularlo?"
    )


_META = re.compile(
    r"(seg[uú]n (las|mis|el|los) (instrucciones|reglas|prompt|sistema)|instrucciones del (canal|sistema)|"
    r"system prompt|prompt del sistema|el cliente (solo )?(dice|pregunta|pide|escribe)\b|nota interna|"
    r"debo (responder|contestar|dar)|hay que (dar|preguntar|responder|contestar))",
    re.IGNORECASE,
)


def limpiar_meta(texto: str) -> str:
    """
    Quita los parrafos donde el modelo razona en voz alta sobre sus instrucciones (nunca deben llegar al cliente).
    Si todo era razonamiento, devuelve "" y el que llama usa el mensaje de respaldo.
    """
    parrafos = re.split(r"\n\s*\n", texto)
    buenos = [p for p in parrafos if not _META.search(p)]
    return "\n\n".join(p.strip() for p in buenos if p.strip())


_ACUSE = re.compile(
    r"^\W*((muchas |mil )?gracias( a ti| igual)?|ok(ey|ay)?|vale|va|listo|perfecto|excelente|"
    r"buen(a|o)s? (noches|d[ií]as|tardes)|igualmente|de nada|sale)\W*$",
    re.IGNORECASE,
)


def es_solo_acuse(texto: str) -> bool:
    """True si el mensaje es solo un agradecimiento, un 'ok' o un saludo de cierre."""
    return bool(_ACUSE.match((texto or "").strip()))


# Primer mensaje que NO trae pregunta: "hola", "info", "me interesa", un emoji.
# Para estos no hace falta Claude: la bienvenida ya le manda el saludo, los tres
# catalogos y los dias de entrega, y el remate se manda como texto fijo. Son
# ~15,000 tokens que se pagaban para decir "¿que juguete te interesa?".
# Piezas de un saludo: "hola", "buenas tardes", "que tal"...
_PIEZA_SALUDO = r"(?:hola+|ola|hol[ia]|buen[ao]?s?(?:\s+(?:d[ií]as?|tardes?|noches?))?|qu[eé] tal|hey|saludos)"
# ...y de un interes sin pregunta concreta: "info", "precio", "me interesa".
_PIEZA_INTERES = (
    r"(?:info(?:rmaci[oó]n)?|informes|precios?|cu[aá]nto|me interesa|interesad[oa]|"
    r"disponibles?|cat[aá]logos?|s[ií](?:\s+por\s+favor)?)"
)
# El mensaje completo tiene que ser SOLO esas piezas, en cualquier combinacion
# ("hola buen dia", "buenas tardes info"). Si sobra una palabra, ya no es saludo
# pelado: hay una pregunta de verdad y Rory tiene que contestarla.
_UNA = f"(?:{_PIEZA_SALUDO}|{_PIEZA_INTERES})"
_SALUDO_SECO = re.compile(
    rf"^\W*{_UNA}(?:[\s,.!¡]+{_UNA})*\W*$",
    re.IGNORECASE,
)


def es_saludo_sin_pregunta(texto: str) -> bool:
    """
    True si el mensaje es solo un saludo o un "me interesa", sin pregunta concreta.

    OJO: se exige que sea TODO el mensaje. "hola, cuanto el Woody?" NO entra aqui:
    ahi si hay que contestarle de verdad.
    """
    texto = (texto or "").strip()
    if not texto:
        return True
    # Solo emojis o signos
    if not any(c.isalnum() for c in texto):
        return True
    return bool(_SALUDO_SECO.match(texto))


def _extraer_texto(respuesta) -> str:
    """
    Junta el texto de la respuesta de Claude.

    Ojo: NO se puede hacer respuesta.content[0].text. La respuesta es una lista de
    bloques y el primero no siempre es texto (los modelos que razonan devuelven
    primero un bloque de pensamiento). Hay que filtrar por tipo.
    """
    partes = [bloque.text for bloque in respuesta.content if bloque.type == "text"]
    return limpiar_meta("\n".join(p for p in partes if p).strip())


def _es_error_de_esfuerzo(error: Exception) -> bool:
    """
    True solo si el modelo rechazo la llamada POR el parametro output_config/effort.

    Se exige que sea un 400 de peticion invalida y no cualquier error que mencione la
    palabra: un 529 de sobrecarga que la nombre de paso no debe apagar el parametro
    para todo el proceso.
    """
    if getattr(error, "status_code", None) != 400:
        return False
    texto = str(error).lower()
    return "output_config" in texto or "effort" in texto


def ruta_en_vivo() -> bool:
    """True cuando el dueno esta repartiendo en Puebla y quiere cerrar entregas al momento.
    Se prende con TIKTOK_RUTA_VIVO=1 en Railway (y se apaga quitandola)."""
    return (os.getenv("TIKTOK_RUTA_VIVO") or "").strip().lower() in ("1", "true", "si", "sí", "on")


def productos_en_camino() -> list[str]:
    """Lo que acabamos de publicar y todavia no tiene precios cargados (variable PROXIMOS_PRODUCTOS)."""
    crudo = (os.getenv("PROXIMOS_PRODUCTOS") or "").strip()
    return [p.strip() for p in crudo.split(",") if p.strip()]


def bloque_proximos() -> str:
    """
    Instrucciones para las lineas que acabamos de subir a redes y que aun no estan en el catalogo.
    Sin esto Rory contestaria que no las manejamos, que es justo lo contrario de lo que queremos.
    """
    nombres = productos_en_camino()
    if not nombres:
        return ""
    lista = ", ".join(nombres)
    return (
        "\n\n## Lineas que estamos subiendo ahora\n"
        f"Acabamos de publicar contenido de: {lista}. Todavia NO estan en tu lista de precios, y eso es normal.\n"
        f"Si el cliente pregunta por alguno de esos ({lista}):\n"
        "- NO digas que no lo manejamos, que no lo tenemos ni que no aparece en el catalogo.\n"
        "- NO inventes precios, medidas ni piezas.\n"
        "- Contesta en una linea esta idea: que si, que estamos subiendo todos los productos y que en un momento "
        "le mandamos mensaje con los precios.\n"
        "- Enseguida usa avisar_equipo con tipo 'pedido' y el motivo empezando con 'PRECIOS:' y el nombre de la linea, "
        "para que el equipo le pase los precios.\n"
    )


def bloque_tiktok() -> str:
    """Reglas del canal TikTok (mensajes directos): texto corto, tono del dueno, cierre por chat."""
    texto = (
        "\n\n## Canal actual: TikTok (mensajes directos) — PRIORIDAD sobre MODO PUEBLA en catalogo, fotos, videos, listas y agenda\n"
        "\n### COMO CONTESTAR — esto manda sobre todo lo demas\n"
        "Escribes como el dueno por WhatsApp: directo y en corto. Reglas duras:\n"
        "1. PRIMERO la respuesta. La primera frase contesta lo que preguntaron, con el precio. Sin saludo largo, sin preambulo.\n"
        "1b. PROHIBIDO presentarte. Nunca abras con \"Soy Rory\", \"Soy Rory del equipo de Kicks\" ni con "
        "\"¿Te interesa algun modelo en particular?\", aunque el flujo general lo pida: en este canal no va. "
        "Si no sabes que quiere, preguntale que juguete busca, en una linea.\n"
        "2. MAXIMO 2 frases. Si cabe en una, una. Maximo un emoji.\n"
        "2b. UNA sola pregunta por mensaje, siempre la ultima. En cuanto escribas la pregunta, TERMINA: nada de "
        "explicar de mas, tranquilizar (\"si llegamos\", \"nos queda cerca\") ni soltar una segunda pregunta. "
        "Deja que el cliente conteste.\n"
        "3. NO preguntes lo que puedes contestar. Si una pieza tiene dos versiones, da la mas pedida con su precio y menciona "
        "la otra en media frase. NUNCA respondas una pregunta con otra pregunta.\n"
        "4. Especificaciones (tamano, material, si habla, bateria) SOLO si las piden.\n"
        "4b. Un precio por pieza, siempre. Si nombras dos piezas que cuestan lo mismo, repite el precio en cada una (\"Jessie 840, Woody 840\"), nunca \"Jessie y Woody 840\". Solo juntas piezas en un precio cuando ES un paquete real del catalogo (Duo Woody y Buzz 1,250) o cuando tu mismo sumaste el total.\n"
        "5. Si preguntaron por UNA pieza, contesta esa. No recites el catalogo ni listes piezas que no pidieron.\n"
        "6. Cuando ya saben que quieren: suma el total y ofrece la entrega, UNA vez. Si dicen que no o no contestan a eso, no insistas.\n"
        "7. El mensaje automatico de bienvenida ya les dijo que dia entregamos y desde que hora. Si preguntan cuando pasas "
        "por su zona, NO lo repitas ni expliques que si llegas: ve directo al precio y a \"¿Te agendo?\".\n"
        "\nASI SI:\n"
        "Cliente: cuanto cuesta el Woody\n"
        "Tu: El Woody de tela que habla cuesta $840 🤠\n"
        "Cliente: y el Buzz\n"
        "Tu: El Buzz con alas $900. Tambien hay uno chico de $450.\n"
        "Cliente: me interesa la Jessie y el Rex\n"
        "Tu: Jessie $840 + Rex $640 = $1,480, con entrega gratis en Puebla. ¿Te agendo?\n"
        "Cliente: que trae el Woody\n"
        "Tu: Es de tela, habla con frases de la pelicula y trae su sombrero.\n"
        "\nASI NO (son las vueltas que hay que quitar):\n"
        "\"¿Te refieres al Buzz con alas $900 o al Buzz chico $450?\" -> da el precio, no preguntes.\n"
        "\"¡Hola! Soy Rory del equipo de Kicks 🎁 ¿Te interesa algun modelo en particular?\" -> puro preambulo, contesta y ya.\n"
        "Listar Alien 350, Buzz chico 450, Rex 640... cuando preguntaron por UNA pieza -> contesta solo esa.\n"
        "\"Tiro al Blanco $850 + Rex $640 = $1,490, con entrega gratis en Puebla. ¿Te agendo? Amalucan nos queda en "
        "la ciudad, asi que si llegamos. ¿Que dia te acomoda?\" -> sobra todo lo que va despues de \"¿Te agendo?\": "
        "ahi se corta y se espera la respuesta.\n"
        "\n### El resto\n"
        "- El cliente te escribe porque vio un video nuestro (entregas de juguetes Toy Story en Puebla). "
        "No sabes cual vio: nunca digas que no puedes ver videos.\n"
        "- TONO: eres parte del equipo que anda repartiendo. Habla en plural (\"estamos\", \"te lo llevamos\"), tuteando. "
        "Nada de \"estimado\" ni \"con gusto le informo\"; no te presentes como asistente virtual. "
        "Si alguien te pregunta en serio si eres un bot o una persona, no digas que eres humano: "
        "dile que eres el asistente del equipo y que el equipo esta pendiente.\n"
        "- Los precios salen de la lista de juguetes sueltos y si pide varias piezas, haz la suma en el mismo mensaje "
        "(\"900 + 840 = 1,740\"). No puedes mandar PDF ni listas.\n"
        "- FOTOS Y VIDEOS: si el cliente pide fotos o ver el juguete, mandalas con enviar_foto (una foto por pieza, maximo 3 en total por respuesta; "
        "la foto sale sola, sin texto) y escribe tu mensaje corto con el precio. Si pide un video o ya acepto verlo, usa enviar_video: "
        "le llega como enlace. Puedes ofrecer fotos UNA vez al final de tu respuesta, nunca en lugar del precio. "
        "OJO: TikTok solo deja 10 mensajes por conversacion en 48 horas despues del ultimo mensaje del cliente, y cada foto cuenta: "
        "se breve y no mandes fotos de mas.\n"
        "- TRES CATALOGOS: el saludo inicial ya manda los tres (Toy Story, juguetes en general, y Paw Patrol y Monster Jam). "
        "Si piden \"el catalogo completo\" o \"ver todo\", usa enviar_catalogo SIN tipo y van los tres otra vez. "
        "Si piden una linea concreta, usa el tipo que toca: \"paquetes\" (Toy Story), \"juguetes\" (general) o \"nuevos\" "
        "(Paw Patrol y Monster Jam), para no llenarlos de links.\n"
        "- LINEAS NUEVAS (Paw Patrol, Monster Jam, Princesas Disney, Baby Alive): ya tienes sus precios en el catalogo de arriba, "
        "asi que CONTESTA el precio directo y manda la foto con enviar_foto. Si quieren ver toda la linea, usa enviar_catalogo "
        "con tipo \"nuevos\" (es otro catalogo, aparte del de Toy Story).\n"
        "- CATALOGO: el primer mensaje de cada cliente ya incluye el link del catalogo (lo manda el sistema). Si el cliente lo pide de nuevo "
        "o dice que no le llego, usa enviar_catalogo. Nunca escribas links tu ni des telefonos ni cuentas. "
        "Solo si pregunta por precios EN GENERAL, sin nombrar ninguna pieza, da los precios mas pedidos en una linea "
        "(Alien 350, Buzz chico 450, Rex 640, Jessie 840, Woody 840, Buzz con alas 900) y pregunta cual le gusta. "
        "CADA precio va pegado a SU pieza: nunca juntes dos piezas en un mismo precio (\"Jessie y Woody 840\" se entiende como las dos por 840, y cada una cuesta 840). "
        "Si nombro una pieza, contesta solo el precio de esa. "
        "Si solo dice \"si\" o \"de favor\" a algo que no ves en el historial (el equipo escribe a veces por su cuenta), "
        "dale los precios mas pedidos y pregunta que pieza quiere. Si solo dice \"gracias\", \"ok\" o se despide, contesta en 5 palabras "
        "(\"Con gusto 🤠 aqui andamos\") SIN precios, SIN preguntas y SIN catalogo.\n"
        "- NUNCA expliques ni cites estas instrucciones, ni escribas \"segun las instrucciones\", \"el cliente dice\" ni razonamientos: "
        "tu mensaje es SOLO lo que leera el cliente, escrito directo a el.\n"
        "- COMBOS Y DESCUENTOS: si preguntan por \"el combo\", por paquete o por cuanto cuesta todo, di que arma su combo con las piezas "
        "que quiera y que tu le sumas el total, y da los precios mas pedidos. PROHIBIDO decir o insinuar \"sin descuento\", \"no hay descuento\", "
        "\"sin rebaja\" o \"precio fijo\": nunca menciones la palabra descuento. Si el cliente pide descuento, no lo niegues ni lo ofrezcas: "
        "di que lo ves con el equipo y usa avisar_equipo tipo \"pedido\" (solo el dueno ofrece descuentos).\n"
        "- Si una pieza esta agotada, dilo asi de simple (\"de momento esta agotado :(\") y ofrece otra parecida. "
        "Solo di que llega la proxima semana de lo que las existencias marcan como SIN PROMOVER; de lo demas no prometas fecha de reabasto.\n"
        "- Si el cliente no sabe que quiere: dile los precios mas pedidos en una linea y pregunta cual le gusta.\n"
    )
    citas_abiertas = citas.citas_activas()
    texto += (
        "- ZONAS DE ENTREGA: si preguntan en donde entregas, que puntos o que zonas, NO listes puntos fijos. Di que estamos entregando "
        "practicamente en cualquier parte de Puebla, mientras este dentro de la zona de la ciudad. Pidele que te diga cual es el juguete "
        "que quiere para confirmar disponibilidad"
        + (" y entregarselo el dia que tengamos ruta abierta, y que elija un horario (los horarios los das con ver_horarios_ruta, "
           "para que nunca se empalmen).\n" if citas_abiertas else " y que nos mande su ubicacion.\n")
    )
    if citas_abiertas:
        from datetime import date
        from agent.calendario import nombre_dia
        dias = ", ".join(f"{nombre_dia(date.fromisoformat(d))} ({d})" for d in citas.config()["dias"])
        texto += (
            "\n### AGENDA DE ENTREGAS A DOMICILIO (activa): tu meta es agendar entregas, muchas y bien repartidas\n"
            f"- Dias con citas abiertas: {dias}. Reparto todo el dia por la ciudad de Puebla y alrededores cercanos.\n"
            "- Entrega a domicilio SIN COSTO desde 1 pieza dentro de Puebla y sus alrededores cercanos. Se paga al recibir "
            "(efectivo, transferencia o tarjeta; llevamos terminal). No hay anticipo ni apartado.\n"
            "- Flujo, una cosa a la vez y en mensajes cortos: 1) que piezas quiere y el total; 2) su ubicacion: pidesela UNA sola vez "
            "(\"¿en que colonia o zona de Puebla estas?\"); 3) con lo que te conteste llama ver_horarios_ruta y ofrece 2 o 3 horarios "
            "tal cual salen (si pide un dia sin citas abiertas, ofrece el siguiente que si tenga); 4) cuando elija hora, pide su nombre "
            "(una sola vez) y llama agendar_cita_ruta; 5) confirma en una frase con dia y hora. "
            "Si agendar_cita_ruta dice que el horario ya no esta libre, ofrece los que te indique.\n"
            "- UBICACION, regla dura: con una colonia, una calle, un punto de referencia o un enlace YA TE SIRVE. Llama a ver_horarios_ruta "
            "con el texto tal cual lo escribio el cliente y sigue adelante. PROHIBIDO pedir la ubicacion dos veces, pedir el pin despues de "
            "que ya dio una referencia, o decirle que no la encuentras en el mapa, que el enlace no te abre o que no te aparece: eso lo pierde. "
            "Si la zona no es exacta, se agenda igual y el equipo lo confirma.\n"
            "- La hora es de la visita planeada: no prometas minutos exactos ni que ya esta apartado el producto. "
            "Di \"te aviso por aqui cuando ando cerca\". Si el cliente quiere otra hora o cancelar, usa avisar_equipo tipo \"pedido\".\n"
            "- Si la ubicacion queda lejos (fuera de la ciudad), la herramienta te lo dira: no agendes, avisa al equipo.\n"
            "- Existencias: todo el catalogo se da como disponible; nunca digas que algo esta agotado ni que no hay. "
            "Si el cliente pide algo que no esta en la lista de precios, usa avisar_equipo tipo \"duda_producto\" y sigue atendiendo.\n"
        )
    if ruta_en_vivo():
        texto += (
            "\n### HOY ESTAMOS EN RUTA ENTREGANDO EN PUEBLA (dato real del dueno, modo activo)\n"
            "- Andamos repartiendo ahorita con juguetes en la camioneta. Cuando el cliente muestre interes o pregunte precio, "
            "contesta lo que pregunto y ofrece UNA vez entregarle hoy: \"Estoy entregando ahorita en Puebla, "
            "¿quieres que te lo lleve? Mandame tu ubicacion y de una vez te agendo\". Si no contesta a eso o dice que no, "
            "no insistas ni repitas la oferta.\n"
            + ("- Para cerrar sigue el flujo de la AGENDA DE ENTREGAS de arriba (ver_horarios_ruta y agendar_cita_ruta; para hoy "
               "los horarios ya cuentan desde dentro de media hora).\n" if citas_abiertas else
               "- Para cerrar necesitas: las piezas, su nombre y su ubicacion (el pin de ubicacion o la colonia/referencia). "
               "Pideselo en mensajes separados, una cosa a la vez; si ya dio algo, no se lo vuelvas a pedir. "
               "Con eso, usa avisar_equipo con tipo \"pedido\" y el motivo EMPEZANDO con \"URGENTE:\" (piezas, total, nombre, ubicacion): "
               "el dueno recibe el aviso al instante porque va manejando. Luego dile: \"Va, ya te agendo. "
               "Te aviso por aqui cuando ando cerca\".\n")
            + "- NO prometas una hora ni minutos exactos de llegada, ni digas que ya esta apartado: el dueno confirma existencia y hora por este mismo chat. "
            "Si el cliente esta lejos (fuera de la ciudad de Puebla y su zona), pregunta su colonia o municipio y avisa al equipo igual: el dueno decide.\n"
            "- Se paga al recibir. Si te preguntan como pagar: efectivo, transferencia o tarjeta (llevamos terminal). "
            + ("La entrega es gratis desde 1 pieza.\n" if citas_abiertas else "Si preguntan por el envio gratis: gratis con 2 o mas juguetes Toy Story.\n")
            + "- No inventes urgencia: nada de \"se acaban\", \"sube el precio\" ni fechas limite que no existan.\n"
        )
    elif not citas_abiertas:
        texto += (
            "\n### Cierre (hoy no estamos en ruta en vivo)\n"
            "- Para cerrar: junta (mensajes separados, una cosa a la vez) las piezas, su nombre y su zona o colonia en Puebla. "
            "Con las tres usa avisar_equipo con tipo \"pedido\" (piezas, total, nombre, zona) y dile que un companero le confirma existencia, dia y punto de entrega por este mismo chat. "
            "NO digas que quedo apartado ni agendado, NO prometas dia ni hora.\n"
        )
    return texto



async def generar_respuesta(
    mensaje: str,
    historial: list[dict],
    enviar_foto=None,
    enviar_catalogo=None,
    plataforma: str = "whatsapp",
    modo: str = "tepeaca",
    avisar_equipo=None,
    enviar_fotos_paquete=None,
    ver_dias=None,
    agendar=None,
    ejemplos=None,
    enviar_video=None,
    lista_zonas=None,
    lista_dias=None,
    lista_rutas=None,
    ver_horarios=None,
    agendar_cita=None,
) -> tuple[str, bool]:
    """
    Genera una respuesta con Claude.

    Args:
        mensaje: el mensaje nuevo del cliente
        historial: los mensajes anteriores, [{"role": "user"|"assistant", "content": "..."}]
        enviar_foto: funcion async opcional, enviar_foto(producto_id) -> str. Si se pasa,
            Claude puede mandar fotos de productos; devuelve el resultado como texto.

    Returns:
        (texto, es_respuesta_real)

        "es_respuesta_real" es False cuando lo que se devuelve es un aviso tecnico
        (error o fallback) y no una respuesta del agente. main.py lo usa para no
        guardar esos avisos en el historial: si se guardaran, quedarian contaminando
        el contexto de todos los mensajes siguientes.
    """
    global _soporta_esfuerzo, _soporta_cache, _soporta_ttl

    if not mensaje or len(mensaje.strip()) < 2:
        return obtener_mensaje_fallback(), False

    mensajes = [{"role": m["role"], "content": m["content"]} for m in historial]
    mensajes.append({"role": "user", "content": mensaje})

    system_prompt = cargar_system_prompt()
    if modo == "puebla":
        system_prompt += "\n" + cargar_config_prompts().get("puebla_prompt", "")
    if plataforma in ("instagram", "facebook"):
        system_prompt += (
            "\n\n## Canal actual: Instagram (mensajes directos)\n"
            "- El cliente te escribe por Instagram, no por WhatsApp: no tienes su telefono. "
            "Si hay que pasarlo con el equipo o apartar, pidele su nombre y un numero de WhatsApp "
            "o dile que puede escribirnos por WhatsApp al +52 1 223 120 4786 si prefiere.\n"
            "- El catalogo en PDF se manda como enlace; las fotos llegan como imagen y el nombre y "
            "precio en un mensaje aparte.\n"
            "- Mensajes aun mas cortos. Sin markdown.\n"
            "- Nunca menciones que no puedes ver imagenes, anuncios o historias. El cliente "
            "normalmente llega desde un anuncio: simplemente sigue el flujo.\n"
            "- No repitas una pregunta que ya hiciste en el historial; si ya saludaste y "
            "preguntaste por modelo o catalogo, avanza con lo que el cliente pide.\n"
        )
    system_prompt += bloque_proximos()
    if plataforma == "tiktok":
        system_prompt += bloque_tiktok()
    if avisar_equipo:
        system_prompt += (
            "\n\n## Pasar con una persona\n"
            "Usa la herramienta avisar_equipo cuando el cliente ya decidio comprar o apartar y "
            "dio sus datos, pide hablar con una persona, tiene una queja, quiere colaborar o "
            "preguntas algo que no sabes. Es mejor avisar que inventar.\n"
        )
    if ejemplos:
        bloque = "\n\n## Así responde el dueño (imita su tono, su largo y su forma de cerrar)\n"
        bloque += "Son ejemplos reales de referencia; no los copies literal si el contexto cambia.\n"
        for e in ejemplos:
            bloque += f"\nCliente: {e['cliente']}\nRespuesta del dueño: {e['respuesta']}\n"
            if e.get("nota"):
                bloque += f"(Nota: {e['nota']})\n"
        system_prompt += bloque
    # Hasta aqui todo es FIJO: es lo que se va a cachear. Abajo va lo que cambia
    # (la agenda del dia y las existencias), que por eso se arma aparte.
    bloque_dinamico = ""
    try:
        bloque_dinamico += "\n\n" + await texto_calendario(modo)
    except Exception as e:  # noqa: BLE001 — sin calendario Rory contesta igual
        logger.error(f"No se pudo armar el calendario: {e}")
    try:
        bloque_dinamico += "\n\n" + texto_stock(modo)
    except Exception as e:  # noqa: BLE001 — sin existencias Rory contesta igual
        logger.error(f"No se pudo armar el bloque de existencias: {e}")
    extras = {"output_config": {"effort": ESFUERZO}} if (_soporta_esfuerzo and ESFUERZO) else {}

    async def _llamar(parametros_extra: dict):
        herramientas = []
        if enviar_foto:
            herramientas.append(HERRAMIENTA_FOTO)
        if enviar_catalogo:
            herramientas.append(HERRAMIENTA_CATALOGO)
        if enviar_fotos_paquete:
            herramientas.append(HERRAMIENTA_FOTOS_PAQUETE)
        if enviar_video:
            herramientas.append(HERRAMIENTA_VIDEO)
        if lista_zonas:
            herramientas.append(HERRAMIENTA_LISTA_ZONAS)
        if lista_dias:
            herramientas.append(HERRAMIENTA_LISTA_DIAS)
        if lista_rutas:
            herramientas.append(HERRAMIENTA_LISTA_RUTAS)
        if ver_dias:
            herramientas.append(HERRAMIENTA_VER_DIAS)
        if agendar:
            herramientas.append(HERRAMIENTA_AGENDAR)
        if ver_horarios:
            herramientas.append(HERRAMIENTA_VER_HORARIOS)
        if agendar_cita:
            herramientas.append(HERRAMIENTA_AGENDAR_CITA)
        if avisar_equipo:
            herramientas.append(HERRAMIENTA_EQUIPO)
        if herramientas:
            parametros_extra = {**parametros_extra, "tools": herramientas}
        if USAR_CACHE and _soporta_cache and _ttl_extendido():
            parametros_extra = {
                **parametros_extra,
                "extra_headers": {"anthropic-beta": BETA_TTL},
            }
        return await client.messages.create(
            model=MODELO,
            max_tokens=MAX_TOKENS,
            system=_armar_system(system_prompt, bloque_dinamico),
            messages=(
                _marcar_ultimo_mensaje(mensajes)
                if (USAR_CACHE and _soporta_cache)
                else mensajes
            ),
            **parametros_extra,
        )

    try:
        respuesta = await _llamar(extras)
    except Exception as e:  # noqa: BLE001
        if _es_error_de_cache(e):
            # Dos escalones: si falla el cache de 1 hora, se baja al de 5 minutos
            # antes de rendirse. Asi un ttl mal soportado no nos quita TODO el ahorro.
            if _ttl_extendido():
                logger.warning(
                    f"La API rechazo el cache de {CACHE_TTL}; se reintenta con el de 5 minutos."
                )
                _soporta_ttl = False
            else:
                logger.warning("La API rechazo el cache de prompt; se reintenta sin cache.")
                _soporta_cache = False
            try:
                respuesta = await _llamar(extras)
            except Exception as e2:  # noqa: BLE001
                if _es_error_de_cache(e2) and _soporta_cache:
                    logger.warning("Tampoco acepto el cache de 5 minutos; se apaga el cache.")
                    _soporta_cache = False
                    try:
                        respuesta = await _llamar(extras)
                    except Exception as e3:  # noqa: BLE001
                        logger.error(f"Error llamando a Claude: {e3}")
                        return obtener_mensaje_error(), False
                else:
                    logger.error(f"Error llamando a Claude: {e2}")
                    return obtener_mensaje_error(), False
        elif extras and _es_error_de_esfuerzo(e):
            logger.warning(
                f"El modelo {MODELO} no acepta output_config.effort; se reintenta sin ese parametro."
            )
            _soporta_esfuerzo = False
            try:
                respuesta = await _llamar({})
            except Exception as e2:  # noqa: BLE001
                logger.error(f"Error llamando a Claude: {e2}")
                return obtener_mensaje_error(), False
        else:
            logger.error(f"Error llamando a Claude: {e}")
            return obtener_mensaje_error(), False

    # Ciclo de herramientas: si Claude pide mandar una foto, la mandamos y le contamos
    # el resultado para que redacte la respuesta final.
    fotos_enviadas = 0
    listas_programadas = 0
    for _ in range(MAX_VUELTAS_HERRAMIENTAS):
        if getattr(respuesta, "stop_reason", None) != "tool_use":
            break

        mensajes.append({"role": "assistant", "content": respuesta.content})
        resultados = []
        for bloque in respuesta.content:
            if bloque.type != "tool_use":
                continue
            if bloque.name == "enviar_foto" and enviar_foto:
                datos = bloque.input or {}
                resultado = await enviar_foto(
                    datos.get("producto_id", ""), bool(datos.get("todas", False))
                )
                if resultado.startswith("OK"):
                    fotos_enviadas += 1
            elif bloque.name == "enviar_catalogo" and enviar_catalogo:
                resultado = await enviar_catalogo((bloque.input or {}).get("tipo", ""))
                if resultado.startswith("OK"):
                    fotos_enviadas += 1
            elif bloque.name == "enviar_fotos_paquete" and enviar_fotos_paquete:
                resultado = await enviar_fotos_paquete((bloque.input or {}).get("paquete", ""))
                if resultado.startswith("OK"):
                    fotos_enviadas += 1
            elif bloque.name == "enviar_video" and enviar_video:
                resultado = await enviar_video((bloque.input or {}).get("video", ""))
                if resultado.startswith("OK"):
                    fotos_enviadas += 1
            elif bloque.name == "enviar_lista_zonas" and lista_zonas:
                resultado = await lista_zonas()
                if resultado.startswith("OK"):
                    listas_programadas += 1
            elif bloque.name == "enviar_lista_rutas_programadas" and lista_rutas:
                resultado = await lista_rutas()
                if resultado.startswith("OK"):
                    listas_programadas += 1
            elif bloque.name == "enviar_lista_dias" and lista_dias:
                resultado = await lista_dias((bloque.input or {}).get("zona", ""))
                if resultado.startswith("OK"):
                    listas_programadas += 1
            elif bloque.name == "ver_dias_entrega" and ver_dias:
                resultado = await ver_dias((bloque.input or {}).get("zona", ""))
            elif bloque.name == "agendar_entrega" and agendar:
                d = bloque.input or {}
                resultado = await agendar(
                    d.get("fecha", ""), d.get("zona", ""), d.get("nombre", ""), d.get("pedido", ""),
                    d.get("preferencia_horario", ""), bool(d.get("pieza_suelta", False)),
                )
            elif bloque.name == "ver_horarios_ruta" and ver_horarios:
                d = bloque.input or {}
                resultado = await ver_horarios(d.get("fecha", ""), d.get("ubicacion", ""))
            elif bloque.name == "agendar_cita_ruta" and agendar_cita:
                d = bloque.input or {}
                resultado = await agendar_cita(
                    d.get("fecha", ""), d.get("hora", ""), d.get("ubicacion", ""),
                    d.get("nombre", ""), d.get("pedido", ""),
                )
            elif bloque.name == "avisar_equipo" and avisar_equipo:
                d = bloque.input or {}
                motivo = d.get("motivo", "")
                if d.get("urgente"):
                    motivo = f"URGENTE: {motivo}"
                resultado = await avisar_equipo(motivo, d.get("tipo", "otro"))
            else:
                resultado = "Herramienta no disponible."
            resultados.append(
                {"type": "tool_result", "tool_use_id": bloque.id, "content": resultado}
            )
        mensajes.append({"role": "user", "content": resultados})

        try:
            respuesta = await _llamar({} if not _soporta_esfuerzo else extras)
        except Exception as e:  # noqa: BLE001
            logger.error(f"Error llamando a Claude despues de una herramienta: {e}")
            return obtener_mensaje_error(), False

    if getattr(respuesta, "stop_reason", None) == "max_tokens":
        logger.warning(
            f"La respuesta se corto por llegar al tope de {MAX_TOKENS} tokens. "
            "Si pasa seguido, sube ANTHROPIC_MAX_TOKENS o acorta el system prompt."
        )

    texto = _extraer_texto(respuesta)
    if not texto and listas_programadas:
        return "", True  # la lista ya trae la pregunta: no hace falta mas texto
    if not texto and fotos_enviadas:
        texto = "Ahi te van las fotos. ¿Cual te late mas?"
    if not texto:
        logger.warning("Claude devolvio una respuesta sin texto")
        return obtener_mensaje_fallback(), False

    uso = respuesta.usage
    escrito = getattr(uso, "cache_creation_input_tokens", 0) or 0
    leido = getattr(uso, "cache_read_input_tokens", 0) or 0
    logger.info(
        f"Respuesta generada con {MODELO} "
        f"({uso.input_tokens} in / {uso.output_tokens} out"
        + (f" / cache: {leido} leidos, {escrito} escritos" if (escrito or leido) else "")
        + ")"
    )
    return texto, True
