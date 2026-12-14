"""Parar o serviço do PC não pode esperar o upload em andamento (17/11/2026: o Windows ficava em StopPending
e o instalador não conseguia ligar a cópia nova)."""

import threading
import time

from test_modo_pc import agora, coord, fila, pc, supa_falso  # noqa: F401 - fixtures
from test_processador import JPG, PASTA


def test_parar_nao_espera_o_arquivo_no_meio(coord, pc, supa_falso, falsos):  # noqa: F811
    falsos.pasta("PASTA00001", nome="Entrega")
    falsos.arquivo("IMGESP0001", "ESP-X.jpg", "image/jpeg", JPG, "PASTA00001")
    supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()

    comecou, solta = threading.Event(), threading.Event()

    def fazer_lento(job):  # um vídeo grande subindo
        comecou.set()
        solta.wait(30)

    pc.fazer = fazer_lento
    parar = threading.Event()
    t = threading.Thread(target=pc.rodar, args=(parar, 0.02), daemon=True)
    t.start()
    try:
        assert comecou.wait(5)
        inicio = time.time()
        parar.set()
        t.join(5)
        assert not t.is_alive() and time.time() - inicio < 3
    finally:
        solta.set()
