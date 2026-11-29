"""Piezas que Rory no promueve: agotadas de momento, reabasto la proxima semana."""
from agent import catalogo


def test_no_promover_es_agotado_aunque_haya_stock(monkeypatch):
    pid = "toy-story-duo-woody-y-buzz"
    monkeypatch.setitem(catalogo.PRODUCTOS[pid], "stock", 3)
    monkeypatch.setitem(catalogo.PRODUCTOS[pid], "comprometido", 0)
    assert catalogo.estado_stock(pid) == "agotado"
    assert catalogo.estado_paquete("Clásico + Rex") == "agotado"


def test_texto_stock_dice_reabasto_sin_fecha():
    t = catalogo.texto_stock("puebla")
    assert "SIN PROMOVER" in t and "proxima semana" in t
    assert "Tiro al Blanco" in t and "Dúo Woody y Buzz" in t
    assert "sin prometer dia exacto" in t
