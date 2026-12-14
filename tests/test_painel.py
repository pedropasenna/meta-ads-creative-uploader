"""O andamento que o PC mostra no painel (andamento.py): fase, porcentagem, velocidade, quem pediu."""

import httpx

from test_modo_pc import agora, coord, fila, pc, supa_falso  # noqa: F401 - fixtures
from test_processador import JPG, MP4, PASTA
from upload_meta.andamento import Painel, iniciar_servidor


def test_painel_mostra_fase_porcentagem_velocidade_e_quem_pediu(coord, pc, supa_falso, falsos):  # noqa: F811
    relogio = {"t": 100.0}
    pc.painel = Painel(relogio=lambda: relogio["t"])
    falsos.pasta("PASTA00001", nome="Entrega")
    falsos.arquivo("VIDESP0001", "ESP-VIDEO.mp4", "video/mp4", MP4, "PASTA00001")
    supa_falso.pedido(f"/criativos {PASTA}")
    supa_falso.pedidos[0]["recebida_em"] = "2026-11-17T13:00:00+00:00"
    coord.uma_vez()
    [job] = pc.vps.pegar(1)
    assert job["pedido"] == {"origem": "pedido", "autor": "Gui", "em": 1794920400.0}

    p = pc.painel
    p.comecou(job)
    p.fase(job["id"], "baixando")
    relogio["t"] += 2
    p.progresso(job["id"], 13)
    [a] = p.estado()["ativos"]
    assert (a["fase"], a["porcentagem"], a["velocidade"], a["resta_s"], a["autor"]) == ("baixando", 50.0, 6, 2, "Gui")
    relogio["t"] += 2
    p.fase(job["id"], "enviando")
    p.terminou(job["id"], "subiu")
    e = p.estado()
    assert e["ativos"] == [] and e["recentes"][0]["fase"] == "subiu" and e["recentes"][0]["baixou_s"] == 4.0
    assert e["contadores"]["subiram"] == 1


def test_painel_no_executor_e_no_http(coord, pc, supa_falso, falsos):  # noqa: F811
    falsos.pasta("PASTA00001", nome="Entrega")
    falsos.arquivo("IMGESP0001", "ESP-X.jpg", "image/jpeg", JPG, "PASTA00001")
    falsos.arquivo("VIDESP0001", "ESP-VIDEO.mp4", "video/mp4", MP4, "PASTA00001")
    falsos.status_video = "processing"
    supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    for j in pc.vps.pegar(5):
        pc.fazer(j)
    srv = iniciar_servidor(pc.painel, 0)
    try:
        e = httpx.get(f"http://127.0.0.1:{srv.server_address[1]}/estado").json()
    finally:
        srv.shutdown()
    assert [a["fase"] for a in e["ativos"]] == ["processando"]
    assert [r["nome"] for r in e["recentes"]] == ["ESP-X.jpg"]
