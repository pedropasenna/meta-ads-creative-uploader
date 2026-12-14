"""Compliance no modo PC: a fila anota as transições, o coordenador as manda ao Supabase."""

from __future__ import annotations

import logging

from falsos import erro_meta
from test_modo_pc import VpsDireta, agora, coord, fila, pc, supa_falso, trabalhar  # noqa: F401 - fixtures
from test_processador import JPG, MP4, PASTA, entrega_com_idiomas


def uma_imagem(falsos, fid="IMGESP0001", nome="ESP-X.jpg"):
    falsos.pasta("PASTA00001", nome="Entrega")
    falsos.arquivo(fid, nome, "image/jpeg", JPG, "PASTA00001")


def um_video(falsos, status="processing"):
    falsos.pasta("PASTA00001", nome="Entrega")
    falsos.arquivo("VIDESP0001", "ESP-VIDEO.mp4", "video/mp4", MP4, "PASTA00001")
    falsos.status_video = status


def test_registra_cada_transicao(coord, pc, supa_falso, falsos):
    entrega_com_idiomas(falsos)
    pid = supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    # a montagem do lote: uma chamada só, os 5 em 'fila' (o sem idioma espera decisão e não entra)
    assert [i["status"] for i in supa_falso.arquivos[0]["_itens"]] == ["fila"] * 5
    assert supa_falso.arquivos[0]["_pedido_id"] == pid
    assert {i["link_pasta"] for i in supa_falso.arquivos[0]["_itens"]} == {PASTA}

    trabalhar(pc)  # /v1/enviado (vídeo) e /v1/concluir 'subiu' (imagens e vídeo pronto)
    assert len(supa_falso.arquivos) == 1  # a API não chama o Supabase: quem chama é o laço do coordenador
    coord.uma_vez()
    t = supa_falso.transicoes()
    assert t["ESPIMG0001"] == ["fila", "subindo", "enviado", "enviado"]  # evento ao vivo + rede de segurança do fechamento
    # subindo (o PC baixa e envia) e processando (a Meta tem o vídeo) são etapas separadas na tela
    assert t["FRAVID0001"] == ["fila", "subindo", "processando", "enviado", "enviado"]
    img = supa_falso.ultimo("ESPIMG0001")
    assert img["meta_id"].startswith("hash-ESP") and img["upado_em"] and img["tipo"] == "imagem"
    assert img["conta"] == "USD 05" and img["pendencia_id"] is None
    vid = supa_falso.ultimo("FRAVID0001")
    assert (vid["meta_id"], vid["tipo"]) == ("v1", "video") and vid["upado_em"]
    andando = [i for i in supa_falso.itens_de_arquivos() if i["status"] == "processando"][0]
    assert andando["meta_id"] == "v1" and andando["upado_em"]  # na biblioteca: o relógio corre (20261118130000)
    assert all(c["_pedido_id"] == pid for c in supa_falso.arquivos)
    assert supa_falso.concluidos[pid][0] == "concluido"


def test_falha_vira_erro(coord, pc, supa_falso, falsos):
    entrega_com_idiomas(falsos)
    falsos.falhas_meta_imagem["ING-THE-MECHANIC-C1G4.jpg"] = erro_meta(400, "Invalid image", 100)
    supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    trabalhar(pc)
    coord.uma_vez()
    erro = supa_falso.ultimo("INGIMG0001")
    assert erro["status"] == "erro" and erro["etapa"] == "enviar" and "Invalid image" in erro["detalhe"]
    assert erro["conta"] == "USD 02" and erro["upado_em"] is None


def test_video_recusado_pela_meta_vira_erro(coord, pc, supa_falso, falsos):
    um_video(falsos, "error")
    supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    trabalhar(pc)
    coord.uma_vez()
    assert supa_falso.transicoes()["VIDESP0001"][:4] == ["fila", "subindo", "processando", "erro"]
    assert supa_falso.ultimo("VIDESP0001")["etapa"] == "processar_meta"


def test_prazo_vencido_fica_processando(coord, pc, supa_falso, falsos):
    um_video(falsos)
    supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    [job] = pc.vps.pegar(1)
    pc.fazer(job)
    pc.conferir()  # ainda no prazo: nada novo
    antes = pc._agora
    pc._agora = lambda: antes() + 3600  # passou do espera_video_s
    pc.conferir()
    coord.uma_vez()
    assert set(supa_falso.transicoes()["VIDESP0001"]) == {"fila", "subindo", "processando"}
    assert supa_falso.ultimo("VIDESP0001")["status"] == "processando"


def test_cancelado_antes_de_pegar_registra_cancelado(coord, pc, supa_falso, falsos):
    entrega_com_idiomas(falsos)
    pid = supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    supa_falso.cancelar(pid)
    coord.uma_vez()
    t = supa_falso.transicoes()
    assert len(t) == 5 and all(v[:2] == ["fila", "cancelado"] for v in t.values())
    assert supa_falso.ultimo("ESPIMG0001")["detalhe"] == "cancelado na tela"


def test_video_ja_enviado_quando_cancela_fica_processando(coord, pc, supa_falso, falsos):
    um_video(falsos)
    pid = supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    trabalhar(pc)
    supa_falso.cancelar(pid)
    coord.uma_vez()
    assert supa_falso.ultimo("VIDESP0001")["status"] == "processando"
    assert "cancelado" not in supa_falso.transicoes()["VIDESP0001"]


def test_pc_terminando_job_cancelado_registra_o_envio(coord, pc, supa_falso, falsos):
    uma_imagem(falsos)
    pid = supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    [job] = pc.vps.pegar(1)
    supa_falso.cancelar(pid)
    coord.uma_vez()
    pc.fazer(job)  # o PC não sabia do cancelamento e subiu
    coord.uma_vez()
    # o fechamento do pedido (cancelado) vem antes de o PC terminar; o envio tardio é o último a chegar
    assert supa_falso.transicoes()["IMGESP0001"] == ["fila", "subindo", "cancelado", "cancelado", "enviado"]
    assert supa_falso.ultimo("IMGESP0001")["meta_id"] == "hash-ESP-X.jpg"


def test_mesmo_arquivo_em_dois_pedidos_vira_ja_estava(coord, pc, supa_falso, falsos):
    uma_imagem(falsos)
    supa_falso.pedido(f"/criativos {PASTA}")
    p2 = supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    coord.uma_vez()
    trabalhar(pc)
    trabalhar(pc)  # o segundo vira "já estava" ao ser pego
    coord.uma_vez()
    do_p2 = [i for c in supa_falso.arquivos if c["_pedido_id"] == p2 for i in c["_itens"]]
    assert [i["status"] for i in do_p2][:2] == ["fila", "ja_estava"]
    assert do_p2[1]["meta_id"] == "hash-ESP-X.jpg" and do_p2[1]["upado_em"].endswith("+00:00")


def test_pegar_marca_subindo_e_posse_perdida_volta_para_fila(fila, coord, supa_falso, falsos, agora):
    uma_imagem(falsos)
    supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    vps = VpsDireta(fila)
    vps.pegar(1)
    coord.uma_vez()
    assert supa_falso.ultimo("IMGESP0001")["status"] == "subindo"
    agora.t += 601  # o PC sumiu: o job volta para a fila e outro PC pega
    fila.pegar("outro", 0)
    coord.uma_vez()
    assert supa_falso.transicoes()["IMGESP0001"] == ["fila", "subindo", "fila"]


def test_video_ja_enviado_que_volta_so_para_conferir_nao_vira_subindo(fila, coord, pc, supa_falso, falsos, agora):
    um_video(falsos)
    supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    [job] = pc.vps.pegar(1)
    pc.fazer(job)  # enviado: a Meta processa
    coord.uma_vez()
    assert supa_falso.ultimo("VIDESP0001")["status"] == "processando"
    agora.t += 601  # o PC caiu antes de conferir
    assert [j["meta_id"] for j in VpsDireta(fila).pegar(1)] == ["v1"]
    coord.uma_vez()
    assert supa_falso.ultimo("VIDESP0001")["status"] == "processando"


def test_job_que_nunca_termina_vira_erro(fila, coord, supa_falso, falsos, agora):
    uma_imagem(falsos)
    supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    vps = VpsDireta(fila)
    for _ in range(fila.max_tentativas):
        vps.pegar(1)
        agora.t += 601
    vps.pegar(1)
    coord.uma_vez()
    erro = supa_falso.ultimo("IMGESP0001")
    assert erro["status"] == "erro" and erro["etapa"] == "interno" and "4 tentativas" in erro["detalhe"]


def test_pendencia_decidida_leva_pendencia_id(coord, pc, supa_falso, falsos):
    entrega_com_idiomas(falsos)
    supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    trabalhar(pc)
    coord.uma_vez()
    supa_falso.arquivos.clear()
    p = supa_falso.decidir("SEMIDI0001", "USD 01")
    coord.uma_vez()
    trabalhar(pc)
    coord.uma_vez()
    assert supa_falso.transicoes()["SEMIDI0001"][:3] == ["fila", "subindo", "enviado"]
    assert all(c["_pedido_id"] is None for c in supa_falso.arquivos)
    assert all(i["pendencia_id"] == p["id"] and i["conta"] == "USD 01" for i in supa_falso.itens_de_arquivos())
    assert supa_falso.ultimo("SEMIDI0001")["link_pasta"] == PASTA


def test_fechamento_refaz_o_que_o_evento_perdeu(coord, pc, supa_falso, falsos, fila):
    uma_imagem(falsos)
    pid = supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    trabalhar(pc)
    fila.eventos()  # o serviço reiniciou: os eventos em memória se perderam
    supa_falso.arquivos.clear()
    coord.uma_vez()  # fecha o lote
    assert supa_falso.concluidos[pid][0] == "concluido"
    [item] = supa_falso.itens_de_arquivos()
    assert item["status"] == "enviado" and item["meta_id"] == "hash-ESP-X.jpg" and item["upado_em"]


def test_sem_rpc_de_compliance_segue_normal(coord, pc, supa_falso, falsos, caplog):
    entrega_com_idiomas(falsos)
    supa_falso.sem_rpc_de_compliance = True
    pid = supa_falso.pedido(f"/criativos {PASTA}")
    with caplog.at_level(logging.WARNING):
        coord.uma_vez()
        trabalhar(pc)
        coord.uma_vez()
    assert supa_falso.concluidos[pid][0] == "concluido" and len(falsos.imagens) == 4
    assert len([r for r in caplog.records if "criativos_registrar_arquivos ainda não existe" in r.getMessage()]) == 1
