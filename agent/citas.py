# agent/citas.py — Citas de entrega a domicilio con ruta
# Generado por AgentKit

"""
Agenda de entregas a domicilio en Puebla pensada para un repartidor que va en camioneta:

- Cada cita se ubica en el mapa (pin de Google Maps, o la zona/colonia si es conocida).
- Entre una cita y la siguiente tiene que alcanzar el tiempo de la entrega mas el trayecto,
  asi nunca se amontonan (ej: Amalucan a las 9:30, la siguiente hasta ~45 min despues).
- Se ofrecen primero los horarios que menos desvian la ruta (citas cercanas juntas).
- Fuera del circulo cercano a la ciudad de Puebla no se agenda: lo decide el dueno.

El tiempo de viaje es una estimacion (distancia en linea recta x 1.4 a ~30 km/h + 8 min
de estacionar), no una consulta a Google Maps: sirve para no amontonar, no para prometer minutos.

Configuracion por variables de entorno (todas opcionales):
  CITAS_DIAS      fechas con citas abiertas, separadas por coma (default 2026-12-01)
  CITAS_INICIO    primera hora del dia, HH:MM (default 09:30)
  CITAS_FIN       hora en que termina el reparto, HH:MM (default 20:00)
  CITAS_SERVICIO  minutos que toma cada entrega (default 15)
  CITAS_RADIO_KM  radio maximo desde el centro de Puebla (default 22)
"""

import asyncio
import logging
import math
import os
import re
import unicodedata
from datetime import datetime, timezone

import httpx
from sqlalchemy import DateTime, Float, Integer, String, Text, select
from sqlalchemy.orm import Mapped, mapped_column

from agent.memory import Base, async_session, ahora

logger = logging.getLogger("agentkit")

CENTRO = (19.0436, -98.1981)  # Zocalo de Puebla

# Coordenadas aproximadas (+-1 km) de las zonas donde mas se entrega. Si el cliente manda
# su pin, se usa el pin y esta tabla no importa.
ZONAS = {
    "centro": (19.0436, -98.1981),
    "zocalo": (19.0436, -98.1981),
    "angelopolis": (19.0235, -98.2400),
    "estrella de puebla": (19.0235, -98.2400),
    "cu": (18.9996, -98.2028),
    "ciudad universitaria": (18.9996, -98.2028),
    "buap": (18.9996, -98.2028),
    "capu": (19.0722, -98.1709),
    "amalucan": (19.0900, -98.1600),
    "valsequillo": (18.9900, -98.1800),
    "amozoc": (19.0378, -98.0452),
    "cholula": (19.0540, -98.2960),
    "san andres cholula": (19.0540, -98.2960),
    "san pedro cholula": (19.0494, -98.3035),
    "manuel rivera anaya": (19.0330, -98.1480),
    "la margarita": (19.0380, -98.1420),
    "bosques de san sebastian": (19.0700, -98.1520),
    "la paz": (19.0510, -98.2280),
    "huexotitla": (19.0330, -98.2070),
    "san manuel": (19.0010, -98.1960),
    "san baltazar campeche": (19.0230, -98.2010),
    "zavaleta": (19.0470, -98.2520),
    "los fuertes": (19.0600, -98.1790),
    "la libertad": (19.0660, -98.2050),
    "san jeronimo caleras": (19.1000, -98.2100),
    "villa frontera": (19.0820, -98.1900),
    "san ramon": (19.0750, -98.2230),
    "agua santa": (19.0080, -98.2290),
    "lomas de angelopolis": (18.9800, -98.2700),
    "atlixcayotl": (19.0100, -98.2500),
    "san francisco totimehuacan": (18.9600, -98.1790),
    "momoxpan": (19.0650, -98.2700),
    "plaza dorada": (19.0330, -98.2120),
    "parque puebla": (19.0250, -98.2420),
    "las animas": (19.0280, -98.2250),
    "xonaca": (19.0500, -98.1790),
    "analco": (19.0420, -98.1900),
    "el carmen": (19.0390, -98.1960),
}

# Municipios y ciudades que NO son la ciudad de Puebla: si el cliente nombra uno, no se agenda a ciegas.
FUERA = (
    "texmelucan", "tlaxcala", "atlixco", "tehuacan", "huejotzingo", "tepeaca", "acatzingo",
    "huauchinango", "teziutlan", "izucar", "zacatlan", "libres", "oriental", "chignahuapan",
    "apizaco", "cuautlancingo", "huejotzingo", "san salvador el seco", "ciudad serdan",
)

# Punto de respaldo cuando no se pudo ubicar nada: el centro, para no trabar la venta.
ETIQUETA_APROX = "ubicación aproximada (el equipo confirma)"

_cache_geo: dict[str, tuple[float, float] | None] = {}

_candado = asyncio.Lock()


class CitaRuta(Base):
    """Una entrega a domicilio agendada para un dia y una hora."""

    __tablename__ = "citas_ruta"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    fecha: Mapped[str] = mapped_column(String(10), index=True)  # YYYY-MM-DD
    minuto: Mapped[int] = mapped_column(Integer)  # minutos desde las 00:00
    lat: Mapped[float] = mapped_column(Float)
    lon: Mapped[float] = mapped_column(Float)
    ubicacion: Mapped[str] = mapped_column(Text, default="")
    nombre: Mapped[str] = mapped_column(String(100), default="")
    canal: Mapped[str] = mapped_column(String(100), default="")
    pedido: Mapped[str] = mapped_column(Text, default="")
    creado: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=ahora)


# ── Configuracion ─────────────────────────────────────────────────────────

def _minutos(hhmm: str, defecto: str) -> int:
    try:
        h, m = (hhmm or defecto).strip().split(":")
        return int(h) * 60 + int(m)
    except ValueError:
        h, m = defecto.split(":")
        return int(h) * 60 + int(m)


def config() -> dict:
    dias = (os.getenv("CITAS_DIAS") if os.getenv("CITAS_DIAS") is not None else "2026-12-01")
    return {
        "dias": [d.strip() for d in dias.split(",") if d.strip()],
        "inicio": _minutos(os.getenv("CITAS_INICIO", ""), "09:30"),
        "fin": _minutos(os.getenv("CITAS_FIN", ""), "20:00"),
        "servicio": int(os.getenv("CITAS_SERVICIO") or "15"),
        "radio_km": float(os.getenv("CITAS_RADIO_KM") or "22"),
    }


def citas_activas() -> bool:
    return bool(config()["dias"])


def hora_bonita(minuto: int) -> str:
    h, m = divmod(minuto, 60)
    sufijo = "AM" if h < 12 else "PM"
    h12 = h % 12 or 12
    return f"{h12}:{m:02d} {sufijo}"


# ── Ubicacion ─────────────────────────────────────────────────────────────

def _sin_acentos(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s.lower()) if unicodedata.category(c) != "Mn")


def _valida(lat: float, lon: float) -> bool:
    return 17.0 <= lat <= 21.0 and -100.0 <= lon <= -96.0


_PATRONES_COORD = [
    re.compile(r"[?&](?:q|ll|query|destination)=(-?\d+\.\d+)[,%2C]+\s*(-?\d+\.\d+)"),
    re.compile(r"@(-?\d+\.\d+),(-?\d+\.\d+)"),
    re.compile(r"!3d(-?\d+\.\d+)!4d(-?\d+\.\d+)"),
]


def coordenadas_en_texto(texto: str) -> tuple[float, float] | None:
    """Saca latitud y longitud de un enlace de Google Maps (o de 'lat, lon' escritos tal cual)."""
    for patron in _PATRONES_COORD:
        for m in patron.finditer(texto):
            lat, lon = float(m.group(1)), float(m.group(2))
            if _valida(lat, lon):
                return lat, lon
    suelto = re.search(r"(-?\d{1,2}\.\d{3,})\s*,\s*(-?\d{2,3}\.\d{3,})", texto)
    if suelto and _valida(float(suelto.group(1)), float(suelto.group(2))):
        return float(suelto.group(1)), float(suelto.group(2))
    return None


def zona_conocida(texto: str) -> tuple[str, tuple[float, float]] | None:
    t = _sin_acentos(texto)
    # primero los nombres largos ("san andres cholula" antes que "cholula")
    for nombre in sorted(ZONAS, key=len, reverse=True):
        if re.search(rf"\b{re.escape(nombre)}\b", t):
            return nombre, ZONAS[nombre]
    return None


async def resolver_ubicacion(texto: str) -> tuple[float, float, str] | None:
    """
    Convierte lo que mando el cliente en un punto (lat, lon, etiqueta). Orden: coordenadas en
    el texto, enlace corto de Google Maps (se sigue la redireccion) y por ultimo una zona conocida.
    """
    c = coordenadas_en_texto(texto)
    if c:
        return c[0], c[1], "pin de ubicación"

    for url in re.findall(r"https?://\S+", texto):
        if "goo.gl" in url or "maps" in url:
            try:
                async with httpx.AsyncClient(timeout=6.0, follow_redirects=True) as cliente:
                    r = await cliente.get(url.rstrip(").,"))
                c = coordenadas_en_texto(str(r.url)) or coordenadas_en_texto(r.text[:20000])
                if c:
                    return c[0], c[1], "pin de ubicación"
            except httpx.HTTPError as e:
                logger.warning(f"No se pudo abrir el enlace de ubicación: {e}")

    z = zona_conocida(texto)
    if z:
        return z[1][0], z[1][1], z[0]

    g = await geocodificar(texto)
    if g:
        return g[0], g[1], "dirección del cliente"

    # Ultimo recurso: NO se traba la venta pidiendo la ubicacion otra vez. Se agenda con un punto
    # aproximado (el centro) y el equipo ve la direccion tal cual la escribio el cliente en el aviso.
    if menciona_fuera(texto):
        return None
    logger.info(f"Ubicación no resuelta, se agenda como aproximada: {texto[:120]}")
    return CENTRO[0], CENTRO[1], ETIQUETA_APROX


def menciona_fuera(texto: str) -> bool:
    """True si el cliente nombro un municipio que no es la ciudad de Puebla."""
    t = _sin_acentos(texto).lower()
    return any(re.search(rf"\b{re.escape(n)}\b", t) for n in FUERA)


async def geocodificar(texto: str) -> tuple[float, float] | None:
    """
    Busca la direccion en OpenStreetMap (Nominatim). Es lo que resuelve las colonias que no estan
    en la tabla de arriba. Si no contesta o no encuentra nada, devuelve None y se usa el respaldo.
    """
    consulta = " ".join(texto.split())[:200]
    if not consulta:
        return None
    if consulta in _cache_geo:
        return _cache_geo[consulta]

    resultado = None
    try:
        async with httpx.AsyncClient(timeout=8.0) as cliente:
            r = await cliente.get(
                "https://nominatim.openstreetmap.org/search",
                params={"q": f"{consulta}, Puebla, México", "format": "json", "limit": 1,
                        "countrycodes": "mx"},
                headers={"User-Agent": "kicks-rory/1.0 (agente de entregas)"},
            )
        if r.status_code == 200:
            datos = r.json()
            if datos:
                resultado = (float(datos[0]["lat"]), float(datos[0]["lon"]))
    except (httpx.HTTPError, ValueError, KeyError, IndexError) as e:
        logger.warning(f"No se pudo geocodificar la dirección: {e}")
        return None  # fallo temporal: no se cachea

    _cache_geo[consulta] = resultado
    return resultado


# ── Ruta ──────────────────────────────────────────────────────────────────

def distancia_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Distancia en linea recta (haversine)."""
    r = 6371.0
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    dp, dl = p2 - p1, math.radians(b[1] - a[1])
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def viaje_min(a: tuple[float, float], b: tuple[float, float]) -> int:
    """Minutos de trayecto estimados entre dos puntos de la ciudad."""
    km_carretera = distancia_km(a, b) * 1.4
    return round(8 + km_carretera / 30 * 60)


def fuera_de_rango(punto: tuple[float, float], radio_km: float) -> bool:
    return distancia_km(CENTRO, punto) > radio_km


def proponer(citas: list[dict], punto: tuple[float, float], inicio: int, fin: int,
             servicio: int, desde: int | None = None, maximo: int = 3) -> list[int]:
    """
    Horarios (minutos desde las 00:00) en los que cabe una cita nueva en `punto` sin amontonarse.

    `citas` son las ya agendadas ({"minuto", "lat", "lon"}). Un horario es valido si, contra
    CADA cita existente, hay tiempo de servicio + trayecto entre las dos. De los validos se
    eligen los que menos desvian la ruta (citas cercanas se juntan) y se devuelven por hora.
    """
    minimo = max(inicio, desde or 0)
    minimo = -(-minimo // 15) * 15  # sube al siguiente cuarto de hora
    existentes = sorted(citas, key=lambda c: c["minuto"])
    candidatos: list[tuple[int, int]] = []
    for t in range(minimo, fin - servicio + 1, 15):
        valido = True
        for c in existentes:
            pc = (c["lat"], c["lon"])
            tr = viaje_min(pc, punto)
            if c["minuto"] <= t:
                if c["minuto"] + servicio + tr > t:
                    valido = False
                    break
            elif t + servicio + tr > c["minuto"]:
                valido = False
                break
        if not valido:
            continue
        antes = [c for c in existentes if c["minuto"] <= t]
        despues = [c for c in existentes if c["minuto"] > t]
        ant = (antes[-1]["lat"], antes[-1]["lon"]) if antes else None
        sig = (despues[0]["lat"], despues[0]["lon"]) if despues else None
        desvio = 0
        if ant:
            desvio += viaje_min(ant, punto)
        if sig:
            desvio += viaje_min(punto, sig)
        if ant and sig:
            desvio -= viaje_min(ant, sig)
        candidatos.append((desvio, t))
    mejores = sorted(candidatos)[:maximo]
    return sorted(t for _, t in mejores)


# ── Base de datos ─────────────────────────────────────────────────────────

async def _citas_del_dia(fecha: str) -> list[dict]:
    async with async_session() as session:
        filas = (await session.execute(select(CitaRuta).where(CitaRuta.fecha == fecha))).scalars().all()
    return [{"minuto": f.minuto, "lat": f.lat, "lon": f.lon, "nombre": f.nombre, "ubicacion": f.ubicacion}
            for f in filas]


async def citas_del_dia(fecha: str) -> list[dict]:
    """Las entregas de un dia, completas y en orden de hora (para el panel)."""
    async with async_session() as session:
        filas = (
            await session.execute(
                select(CitaRuta).where(CitaRuta.fecha == fecha).order_by(CitaRuta.minuto)
            )
        ).scalars().all()
    return [
        {"minuto": f.minuto, "nombre": f.nombre, "ubicacion": f.ubicacion,
         "canal": f.canal, "pedido": f.pedido, "lat": f.lat, "lon": f.lon}
        for f in filas
    ]


def _validar_fecha(fecha: str, cfg: dict, hoy_iso: str) -> str | None:
    if fecha not in cfg["dias"]:
        abiertos = ", ".join(cfg["dias"]) or "ninguno"
        return (f"Ese día no tenemos citas abiertas (días con citas: {abiertos}). "
                "Dile al cliente que el equipo le confirma el día por este chat y usa avisar_equipo con tipo 'pedido'.")
    if fecha < hoy_iso:
        return "Esa fecha ya pasó."
    return None


def texto_oferta_entrega(hoy_iso: str = "", ahora_min: int | None = None) -> str:
    """
    El segundo mensaje del primer contacto: si hoy hay ruta, se ofrece entrega hoy mismo;
    si no, se anuncia el proximo dia con entregas abiertas. Vacio si no hay ninguno.
    """
    from datetime import date

    from agent.calendario import ahora_mx, nombre_dia

    cfg = config()
    dias = sorted(cfg["dias"])
    if not dias:
        return ""
    ahora = ahora_mx()
    hoy = hoy_iso or ahora.date().isoformat()
    minuto = ahora.hour * 60 + ahora.minute if ahora_min is None else ahora_min

    if hoy in dias and minuto < cfg["fin"]:
        return (
            "Hoy estamos entregando en toda la ciudad de Puebla. Si te interesa algún producto o paquete, "
            "avísanos y te lo pasamos a dejar hoy mismo."
        )

    futuros = [d for d in dias if d > hoy]
    if not futuros:
        return ""
    return (
        f"El {nombre_dia(date.fromisoformat(futuros[0]))} reanudamos entregas a partir de las "
        f"{hora_bonita(cfg['inicio'])} en toda la ciudad de Puebla. Si te interesa algún producto o paquete, "
        "avísanos y te lo entregamos ese mismo día."
    )


async def horarios(fecha: str, ubicacion: str, hoy_iso: str, ahora_min: int) -> tuple[bool, str]:
    """Opciones de horario para esa fecha y ubicacion. Retorna (ok, texto para Claude)."""
    cfg = config()
    error = _validar_fecha(fecha, cfg, hoy_iso)
    if error:
        return False, error

    punto = await resolver_ubicacion(ubicacion)
    if not punto:
        return False, ("Esa dirección no es de la ciudad de Puebla. No agendes tú: usa avisar_equipo con tipo "
                       "'pedido' (motivo empezando con URGENTE:) y dile que el equipo le confirma si llegamos.")
    lat, lon, etiqueta = punto
    if fuera_de_rango((lat, lon), cfg["radio_km"]):
        return False, ("Esa ubicación queda fuera del círculo cercano a la ciudad de Puebla. No agendes tú: usa "
                       "avisar_equipo con tipo 'pedido' (motivo empezando con URGENTE:) y dile que el equipo le confirma si llegamos.")

    desde = (ahora_min + 30) if fecha == hoy_iso else None
    citas = await _citas_del_dia(fecha)
    opciones = proponer(citas, (lat, lon), cfg["inicio"], cfg["fin"], cfg["servicio"], desde)
    if not opciones:
        return False, ("Ese día ya no hay horarios libres que no se amontonen. Ofrécele otro día con citas abiertas "
                       "o avisa al equipo con avisar_equipo tipo 'pedido'.")
    lista = ", ".join(hora_bonita(m) for m in opciones)
    return True, (f"Ubicación entendida ({etiqueta}). Horarios libres para {fecha}: {lista}. Ofrécele máximo 2 o 3 "
                  "y espera a que elija; no inventes otros horarios.")


async def agendar(fecha: str, hora: str, ubicacion: str, nombre: str, canal: str, pedido: str,
                  hoy_iso: str, ahora_min: int) -> tuple[bool, str, int | None]:
    """Guarda la cita si sigue cabiendo. Retorna (ok, texto para Claude, minuto)."""
    cfg = config()
    error = _validar_fecha(fecha, cfg, hoy_iso)
    if error:
        return False, error, None

    try:
        h, m = hora.strip().split(":")
        minuto = int(h) * 60 + int(m)
    except ValueError:
        return False, "Hora inválida: usa HH:MM en formato 24 horas, tal cual salió en los horarios.", None

    punto = await resolver_ubicacion(ubicacion)
    if not punto:
        return False, "Esa dirección no es de la ciudad de Puebla: usa avisar_equipo en vez de agendar.", None
    lat, lon, etiqueta = punto
    if fuera_de_rango((lat, lon), cfg["radio_km"]):
        return False, "Queda fuera del círculo cercano a Puebla: usa avisar_equipo en vez de agendar.", None

    async with _candado:  # dos chats a la vez no pueden tomar el mismo hueco
        citas = await _citas_del_dia(fecha)
        desde = (ahora_min + 30) if fecha == hoy_iso else None
        validos = proponer(citas, (lat, lon), cfg["inicio"], cfg["fin"], cfg["servicio"], desde, maximo=1000)
        if minuto not in validos:
            otros = proponer(citas, (lat, lon), cfg["inicio"], cfg["fin"], cfg["servicio"], desde)
            if not otros:
                return False, "Ya no hay horarios libres ese día. Avisa al equipo con avisar_equipo tipo 'pedido'.", None
            return False, ("Ese horario ya no está libre. Ofrécele estos: "
                           + ", ".join(hora_bonita(o) for o in otros)), None
        async with async_session() as session:
            session.add(CitaRuta(fecha=fecha, minuto=minuto, lat=lat, lon=lon, ubicacion=ubicacion[:500],
                                 nombre=nombre[:100], canal=canal[:100], pedido=pedido[:1000],
                                 creado=datetime.now(timezone.utc)))
            await session.commit()
    return True, f"OK: cita guardada para {fecha} a las {hora_bonita(minuto)} ({etiqueta}).", minuto
