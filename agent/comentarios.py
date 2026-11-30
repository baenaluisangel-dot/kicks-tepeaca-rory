# agent/comentarios.py — Respuestas a comentarios publicos de TikTok

"""
Los comentarios son muchos y cada respuesta es una sola frase, asi que NO se usa el prompt
completo de Rory (unas 10,000 tokens por llamada): se arma uno chico, solo con los precios
de Toy Story y las reglas del canal. Eso por si solo baja el costo unas 10 veces.

Quien contesta se elige con variables de entorno (de mas barato a mas caro):
  OLLAMA_URL + OLLAMA_MODELO   modelo local (Ollama), costo cero. Necesita la computadora
                               prendida y una URL publica (tunel) hacia Ollama.
  MODELO_COMENTARIOS           un modelo de Claude, ej. claude-haiku-5-5
  (nada)                       el mismo modelo de Rory (ANTHROPIC_MODEL)

Si Ollama no contesta, se usa MODELO_COMENTARIOS si esta puesto; si no, el comentario se
deja sin respuesta (nunca se cae al modelo caro sin que el dueno lo haya pedido).
"""

import logging
import os

import httpx

from agent.catalogo import NO_PROMOVER, PRODUCTOS, estado_stock

logger = logging.getLogger("agentkit")

REGLAS = """Eres Rory, del equipo de Kicks. Contestas EN PUBLICO un comentario en un video de TikTok donde mostramos juguetes originales Disney Toy Story que entregamos en Puebla.

Reglas:
- UNA sola frase, maximo 140 caracteres, sin saltos de linea ni markdown, maximo 1 emoji. En español.
- Si preguntan el precio de una pieza, dalo (solo de la lista de abajo) y cierra invitando a escribirnos por mensaje. Ejemplo: "Jessie cuesta $840, escribenos por mensaje y te ayudamos".
- Si preguntan donde, cuando o como comprar: "Escribenos por mensaje y te damos los puntos de entrega en Puebla".
- Si piden una pieza agotada: di que esta agotada de momento y que esperamos reabasto la proxima semana, sin dia exacto.
- Si no sabes algo, no inventes: invita a escribir por mensaje.
- NUNCA confirmes existencias ni apartes. No des telefonos, enlaces ni otras cuentas.
- Un halago o un comentario sin pregunta: agradece corto e invita a escribir por mensaje si quieren comprar.
- Insultos, spam, ofertas de otros o algo que no se puede contestar bien: responde solo la palabra SKIP.
- Responde solo con el texto del comentario (o SKIP), nada mas."""


def _nombre(pid: str) -> str:
    return PRODUCTOS[pid]["nombre"]


def prompt_comentarios() -> str:
    """Reglas + precios de Toy Story. Se arma en cada uso para que el stock este al dia."""
    toy = [pid for pid, p in PRODUCTOS.items() if p.get("categoria") == "Toy Story"]
    hay = [f"- {_nombre(i)}: ${PRODUCTOS[i]['precio']:,}" for i in toy if estado_stock(i) != "agotado"]
    no_hay = sorted(
        _nombre(i) for i in toy if estado_stock(i) == "agotado" or i in NO_PROMOVER
    )
    texto = REGLAS + "\n\nPiezas Toy Story y precio de lista:\n" + "\n".join(hay)
    if no_hay:
        texto += "\n\nAgotadas de momento: " + "; ".join(no_hay) + "."
    return texto


def _entrada(usuario: str, video: str, comentario: str) -> str:
    return (f"[Video: {video}]\n" if video else "") + f"Comentario de {usuario}: {comentario}"


async def _con_ollama(sistema: str, entrada: str) -> str | None:
    url = (os.getenv("OLLAMA_URL") or "").strip().rstrip("/")
    modelo = (os.getenv("OLLAMA_MODELO") or "gemma3").strip()
    token = (os.getenv("OLLAMA_TOKEN") or "").strip()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        async with httpx.AsyncClient(timeout=90.0) as c:
            r = await c.post(
                f"{url}/api/chat",
                headers=headers,
                json={
                    "model": modelo,
                    "stream": False,
                    "messages": [{"role": "system", "content": sistema},
                                 {"role": "user", "content": entrada}],
                    "options": {"temperature": 0.3, "num_predict": 100},
                },
            )
        if r.status_code != 200:
            logger.error(f"Ollama respondio {r.status_code}: {r.text[:200]}")
            return None
        return ((r.json().get("message") or {}).get("content") or "").strip() or None
    except (httpx.HTTPError, ValueError) as e:
        logger.error(f"No se pudo hablar con Ollama ({url}): {e}")
        return None


async def _con_claude(sistema: str, entrada: str, modelo: str) -> str | None:
    from agent.brain import client, MODELO  # import tardio: brain carga el .env y el cliente
    try:
        r = await client.messages.create(
            model=modelo or MODELO,
            max_tokens=200,
            system=sistema,
            messages=[{"role": "user", "content": entrada}],
        )
    except Exception as e:  # noqa: BLE001
        logger.error(f"Error llamando a Claude para un comentario: {e}")
        return None
    partes = [b.text for b in r.content if b.type == "text"]
    return "\n".join(p for p in partes if p).strip() or None


def usa_ollama() -> bool:
    return bool((os.getenv("OLLAMA_URL") or "").strip())


async def generar_comentario(usuario: str, video: str, comentario: str) -> str | None:
    """Devuelve el texto a publicar, "SKIP", o None si no se pudo generar."""
    sistema, entrada = prompt_comentarios(), _entrada(usuario, video, comentario)
    barato = (os.getenv("MODELO_COMENTARIOS") or "").strip()
    if usa_ollama():
        texto = await _con_ollama(sistema, entrada)
        if texto:
            return texto
        if not barato:
            return None
        logger.warning("Ollama no contesto: se usa MODELO_COMENTARIOS")
    return await _con_claude(sistema, entrada, barato)
