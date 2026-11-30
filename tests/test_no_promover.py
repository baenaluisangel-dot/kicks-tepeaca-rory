"""Piezas que Rory no promueve (NO_PROMOVER) y el modo de stock completo."""
from agent import catalogo

PIDS = {"toy-story-duo-woody-y-buzz", "toy-story-tiro-al-blanco-peluche"}


def _sin_stock_completo(monkeypatch):
    monkeypatch.setenv("STOCK_COMPLETO", "0")
    monkeypatch.setattr(catalogo, "NO_PROMOVER", set(PIDS))


def test_no_promover_es_agotado_aunque_haya_stock(monkeypatch):
    _sin_stock_completo(monkeypatch)
    pid = "toy-story-duo-woody-y-buzz"
    monkeypatch.setitem(catalogo.PRODUCTOS[pid], "stock", 3)
    monkeypatch.setitem(catalogo.PRODUCTOS[pid], "comprometido", 0)
    assert catalogo.estado_stock(pid) == "agotado"
    assert catalogo.estado_paquete("Clásico + Rex") == "agotado"


def test_texto_stock_dice_reabasto_sin_fecha(monkeypatch):
    _sin_stock_completo(monkeypatch)
    t = catalogo.texto_stock("puebla")
    assert "SIN PROMOVER" in t and "proxima semana" in t
    assert "Tiro al Blanco" in t and "Dúo Woody y Buzz" in t
    assert "sin prometer dia exacto" in t


def test_stock_completo_da_todo_como_disponible(monkeypatch):
    monkeypatch.setenv("STOCK_COMPLETO", "1")
    for pid in catalogo.PRODUCTOS:
        monkeypatch.setitem(catalogo.PRODUCTOS[pid], "stock", 0)
        assert catalogo.estado_stock(pid) == "ok"
    assert "AGOTADOS" not in catalogo.texto_stock("puebla")


def test_nada_en_no_promover_tras_el_restock():
    assert catalogo.NO_PROMOVER == set()
