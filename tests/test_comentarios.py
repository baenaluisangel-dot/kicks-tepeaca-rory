"""Quien contesta los comentarios de TikTok: Ollama, un Claude barato o nadie."""
import asyncio

from agent import comentarios


def test_prompt_chico_con_precios_y_agotados(monkeypatch):
    monkeypatch.setenv("STOCK_COMPLETO", "0")
    from agent import catalogo
    sin_promover = {"toy-story-tiro-al-blanco-peluche"}
    monkeypatch.setattr(catalogo, "NO_PROMOVER", sin_promover)
    monkeypatch.setattr(comentarios, "NO_PROMOVER", sin_promover)
    t = comentarios.prompt_comentarios()
    assert len(t) < 3000  # el prompt completo de Rory pasa de 35,000 caracteres
    assert "Jessie" in t and "$840" in t
    inicio, _, agotadas = t.partition("Agotadas de momento:")
    assert "Tiro al Blanco" in agotadas and "Tiro al Blanco" not in inicio.split("Piezas Toy Story")[1]


def _correr(monkeypatch, ollama, claude, env):
    for k in ("OLLAMA_URL", "MODELO_COMENTARIOS"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    llamadas = []

    async def o(s, e):
        llamadas.append("ollama"); return ollama

    async def c(s, e, m):
        llamadas.append(f"claude:{m}"); return claude

    monkeypatch.setattr(comentarios, "_con_ollama", o)
    monkeypatch.setattr(comentarios, "_con_claude", c)
    return asyncio.run(comentarios.generar_comentario("@a", "", "precio?")), llamadas


def test_con_ollama_no_toca_claude(monkeypatch):
    r, ll = _correr(monkeypatch, "Hola", "caro", {"OLLAMA_URL": "http://x"})
    assert r == "Hola" and ll == ["ollama"]


def test_ollama_caido_sin_respaldo_no_responde(monkeypatch):
    r, ll = _correr(monkeypatch, None, "caro", {"OLLAMA_URL": "http://x"})
    assert r is None and ll == ["ollama"]


def test_ollama_caido_con_respaldo_barato(monkeypatch):
    r, ll = _correr(monkeypatch, None, "ok", {"OLLAMA_URL": "http://x", "MODELO_COMENTARIOS": "claude-haiku-5-5"})
    assert r == "ok" and ll == ["ollama", "claude:claude-haiku-5-5"]


def test_sin_ollama_usa_el_modelo_barato(monkeypatch):
    r, ll = _correr(monkeypatch, "x", "ok", {"MODELO_COMENTARIOS": "claude-haiku-5-5"})
    assert ll == ["claude:claude-haiku-5-5"]
