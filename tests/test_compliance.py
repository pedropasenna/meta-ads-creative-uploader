"""Compliance no modo vps: cada transição do arquivo vira item de criativos_registrar_arquivos."""

from __future__ import annotations

import logging

from falsos import erro_meta
from test_processador import JPG, MP4, PASTA, entrega_com_idiomas
from test_servico import SupabaseFalso, servico, supa_falso  # noqa: F401 - fixtures


def test_imagem_e_video_passam_por_fila_e_ficam_enviados(servico, supa_falso, falsos):
    entrega_com_idiomas(falsos)
    pid = supa_falso.pedido(f"/criativos {PASTA}")
    servico.uma_vez()
    t = supa_falso.transicoes()
    assert t["ESPIMG0001"] == ["fila", "enviado"]            # imagem não processa: já fica enviada
    assert t["FRAVID0001"] == ["fila", "processando", "enviado"]  # vídeo: a Meta confirmou pronto
    assert set(t) == {"ESPIMG0001", "FRAVID0001", "INGIMG0001", "PASING0001", "ALEIMG0001"}  # pendências ficam de fora
    assert all(c["_pedido_id"] == pid for c in supa_falso.arquivos)

    img = supa_falso.ultimo("ESPIMG0001")
    assert img == {"link_pasta": PASTA, "arquivo_drive_id": "ESPIMG0001", "nome": "ESP-EL-MECANICO-C1G4-COPY-JOAOXYZ064.jpg",
                   "tipo": "imagem", "conta": "USD 05", "status": "enviado",
                   "meta_id": "hash-ESP-EL-MECANICO-C1G4-COPY-JOAOXYZ064.jpg", "etapa": None, "detalhe": None,
                   "upado_em": img["upado_em"], "pendencia_id": None}
    assert img["upado_em"].endswith("+00:00")
    vid = supa_falso.ultimo("FRAVID0001")
    assert (vid["tipo"], vid["conta"], vid["meta_id"]) == ("video", "USD 04", "v1") and vid["upado_em"]
    processando = [i for i in supa_falso.itens_de_arquivos() if i["status"] == "processando"][0]
    assert processando["meta_id"] == "v1" and processando["upado_em"]  # na biblioteca: o relógio corre (20261118130000)
    assert supa_falso.ultimo("INGIMG0001")["conta"] == "USD 02"
    assert supa_falso.ultimo("ALEIMG0001")["conta"] == "USD 04"


def test_a_fila_vai_num_lote_so_por_pedido(servico, supa_falso, falsos):
    entrega_com_idiomas(falsos)
    supa_falso.pedido(f"/criativos {PASTA}")
    servico.uma_vez()
    primeiro = supa_falso.arquivos[0]["_itens"]
    assert [i["status"] for i in primeiro] == ["fila"] * 5  # sem uma chamada por arquivo na montagem do lote


def test_arquivo_que_ja_estava_leva_o_meta_id_e_a_data_do_sqlite(servico, supa_falso, falsos, banco):
    entrega_com_idiomas(falsos)
    supa_falso.pedido(f"/criativos {PASTA}")
    servico.uma_vez()
    linha = banco.ja_enviado("USD 05", "ESPIMG0001", None)
    supa_falso.arquivos.clear()
    pid2 = supa_falso.pedido(f"/criativos {PASTA}")
    servico.uma_vez()
    t = supa_falso.transicoes()
    assert len(t) == 5 and all(v == ["ja_estava"] for v in t.values())
    item = supa_falso.ultimo("ESPIMG0001")
    assert item["status"] == "ja_estava" and item["meta_id"] == linha["meta_id"]
    assert item["upado_em"] == linha["enviado_em"].replace(" ", "T") + "+00:00"
    assert all(c["_pedido_id"] == pid2 for c in supa_falso.arquivos)


def test_falha_no_envio_vira_erro_com_etapa_e_detalhe(servico, supa_falso, falsos):
    entrega_com_idiomas(falsos)
    falsos.falhas_meta_imagem["ING-THE-MECHANIC-C1G4.jpg"] = erro_meta(400, "Invalid image", 100)
    supa_falso.pedido(f"/criativos {PASTA}")
    servico.uma_vez()
    assert supa_falso.transicoes()["INGIMG0001"] == ["fila", "erro"]
    erro = supa_falso.ultimo("INGIMG0001")
    assert erro["etapa"] == "enviar" and "Invalid image" in erro["detalhe"] and erro["meta_id"] is None
    assert erro["upado_em"] is None


def test_formato_recusado_vira_erro_de_validacao(servico, supa_falso, falsos):
    falsos.pasta("PASTA00001", nome="Entrega")
    falsos.arquivo("WEBP000001", "ESP-capa.webp", "image/webp", b"RIFF", "PASTA00001")
    supa_falso.pedido(f"/criativos {PASTA}")
    servico.uma_vez()
    assert supa_falso.transicoes() == {"WEBP000001": ["erro"]}
    item = supa_falso.ultimo("WEBP000001")
    assert (item["etapa"], item["tipo"], item["conta"]) == ("validar", "imagem", "USD 05")


def test_video_recusado_pela_meta_vira_erro_de_processamento(servico, supa_falso, falsos):
    falsos.pasta("PASTA00001", nome="Entrega")
    falsos.arquivo("VIDESP0001", "ESP-VIDEO.mp4", "video/mp4", MP4, "PASTA00001")
    falsos.status_video = "error"
    supa_falso.pedido(f"/criativos {PASTA}")
    servico.uma_vez()
    assert supa_falso.transicoes()["VIDESP0001"] == ["fila", "processando", "erro"]
    erro = supa_falso.ultimo("VIDESP0001")
    assert erro["etapa"] == "processar_meta" and "falhou no processamento" in erro["detalhe"]


def test_prazo_vencido_deixa_o_video_processando(servico, supa_falso, falsos):
    falsos.pasta("PASTA00001", nome="Entrega")
    falsos.arquivo("VIDESP0001", "ESP-VIDEO.mp4", "video/mp4", MP4, "PASTA00001")
    falsos.status_video = "processing"
    supa_falso.pedido(f"/criativos {PASTA}")
    servico.uma_vez()
    assert supa_falso.transicoes()["VIDESP0001"] == ["fila", "processando"]


def test_pendencia_decidida_sobe_com_pendencia_id_e_sem_pedido(servico, supa_falso, falsos):
    entrega_com_idiomas(falsos)
    supa_falso.pedido(f"/criativos {PASTA}")
    servico.uma_vez()
    supa_falso.arquivos.clear()
    p = supa_falso.decidir("SEMIDI0001", "USD 02")
    servico.uma_vez()
    assert supa_falso.transicoes() == {"SEMIDI0001": ["fila", "enviado"]}
    assert all(c["_pedido_id"] is None for c in supa_falso.arquivos)
    assert all(i["pendencia_id"] == p["id"] and i["conta"] == "USD 02" for i in supa_falso.itens_de_arquivos())
    assert supa_falso.ultimo("SEMIDI0001")["link_pasta"] == PASTA


def test_pendencia_que_falha_registra_erro(servico, supa_falso, falsos):
    entrega_com_idiomas(falsos)
    supa_falso.pedido(f"/criativos {PASTA}")
    servico.uma_vez()
    supa_falso.arquivos.clear()
    falsos.falhas_meta_imagem["EL-MECANICO-v3.jpg"] = erro_meta(400, "Invalid image", 100)
    supa_falso.decidir("SEMIDI0001", "USD 01")
    servico.uma_vez()
    assert supa_falso.transicoes() == {"SEMIDI0001": ["fila", "erro"]}


def test_rpc_inexistente_nao_derruba_o_upload_e_avisa_uma_vez(servico, supa_falso, falsos, caplog):
    entrega_com_idiomas(falsos)
    supa_falso.sem_rpc_de_compliance = True
    pid = supa_falso.pedido(f"/criativos {PASTA}")
    with caplog.at_level(logging.WARNING):
        assert servico.uma_vez() is True
        supa_falso.pedido(f"/criativos {PASTA}")
        servico.uma_vez()
    assert supa_falso.concluidos[pid][0] == "concluido" and "5 de 5 na biblioteca" in supa_falso.concluidos[pid][1]
    assert len(falsos.imagens) == 4 and len(falsos.videos) == 1
    avisos = [r for r in caplog.records if "criativos_registrar_arquivos ainda não existe" in r.getMessage()]
    assert len(avisos) == 1  # uma vez só, mesmo com vários lotes


def test_outro_erro_da_rpc_so_vira_warning(servico, supa_falso, falsos, caplog):
    entrega_com_idiomas(falsos)
    supa_falso.erro_de_compliance = 500
    pid = supa_falso.pedido(f"/criativos {PASTA}")
    with caplog.at_level(logging.WARNING):
        servico.uma_vez()
    assert supa_falso.concluidos[pid][0] == "concluido" and len(falsos.imagens) == 4
    assert any("compliance:" in r.getMessage() and "500" in r.getMessage() for r in caplog.records)


def test_supabase_quebrado_de_vez_nao_derruba_o_upload(servico, supa_falso, falsos, monkeypatch):
    entrega_com_idiomas(falsos)

    def explode(*_a, **_k):
        raise RuntimeError("bug no registro")
    monkeypatch.setattr(servico.supa, "registrar_arquivos", explode)
    pid = supa_falso.pedido(f"/criativos {PASTA}")
    servico.uma_vez()
    assert supa_falso.concluidos[pid][0] == "concluido" and len(falsos.imagens) == 4


def test_unitarios_do_item():
    import pytest

    from upload_meta.compliance import iso_do_sqlite, item, tipo_do_mime
    assert iso_do_sqlite("2026-11-14 13:32:00") == "2026-11-14T13:32:00+00:00"
    assert iso_do_sqlite(None) is None and iso_do_sqlite("lixo") is None
    assert (tipo_do_mime("image/webp"), tipo_do_mime("video/mp4")) == ("imagem", "video")
    with pytest.raises(ValueError):
        item(link_pasta="l", arquivo_drive_id="a", nome="n", tipo="video", conta="USD 01", status="voando")
