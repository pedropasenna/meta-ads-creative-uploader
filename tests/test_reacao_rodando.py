"""Reação 🚀 no grupo de criativos quando o vídeo subiu na Meta e está rodando/ativo (compliance)."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

import httpx
import pytest

from test_servico import SupabaseFalso
from upload_meta.anuncios import Agenda
from upload_meta.banco import Banco
from upload_meta.compliance import (
    anuncio_ja_publicado,
    anuncio_rodando,
    arquivo_upload_concluido,
    conferir_e_reagir_rodando,
    entrega_pronta_para_reacao,
    selecionar_entregas_para_reagir,
)
from upload_meta.reacao import CANCELADO, OK, RODANDO
from upload_meta.supabase import ComplianceIndisponivel, Supabase

AGORA = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)


def _ad(
    ad_id: str = "ad_1",
    *,
    effective_status: str = "ACTIVE",
    campaign_id: str | None = "camp_1",
    adset_id: str | None = "adset_1",
    ativo_primeiro_em: str | None = "2026-11-28T10:00:00+00:00",
) -> dict:
    return {
        "ad_id": ad_id,
        "ad_name": f"AD {ad_id}",
        "campaign_id": campaign_id,
        "adset_id": adset_id,
        "effective_status": effective_status,
        "ativo_primeiro_em": ativo_primeiro_em,
    }


def _arquivo(
    drive_id: str = "VID001",
    *,
    nome: str = "ESP-VIDEO.mp4",
    tipo: str = "video",
    conta: str = "USD 01",
    status: str = "enviado",
    meta_id: str | None = "v100",
    upado: bool | None = True,
    anuncios: list[dict] | None = None,
    baixa: dict | None = None,
) -> dict:
    item: dict[str, Any] = {
        "arquivo_drive_id": drive_id,
        "nome": nome,
        "tipo": tipo,
        "conta": conta,
        "status": status,
        "meta_id": meta_id,
        "anuncios": [_ad()] if anuncios is None else anuncios,
        "baixa": baixa,
    }
    if upado is not None:
        item["upado"] = upado
    return item


def _entrega(
    *,
    task_id: str | None = "task-1",
    completed_at: str | None = "2026-11-27T18:00:00+00:00",
    grupo_jid: str = "120363000@g.us",
    mensagem_id: str = "MSG-1",
    instancia: str = "whatsapp-instance-default",
    autor_jid: str | None = "551199999@s.whatsapp.net",
    envio: dict | None = None,
    pedido_id: str | None = "ped-1",
    pedido_status: str = "concluido",
    pedido_reacao: str | None = OK,
    reacao_rodando_em: str | None = None,
    arquivos: list[dict] | None = None,
) -> dict:
    envio_final = (
        {
            "grupo_jid": grupo_jid,
            "mensagem_id": mensagem_id,
            "instancia": instancia,
            "autor_jid": autor_jid,
        }
        if envio is None
        else envio
    )
    return {
        "task_id": task_id,
        "titulo": "ESP - Criativo Teste",
        "completed_at": completed_at,
        "drive_id": "PASTA00001",
        "envio": envio_final,
        "pedido": (
            {"id": pedido_id, "status": pedido_status, "reacao": pedido_reacao}
            if pedido_id is not None
            else None
        ),
        "reacao_rodando_em": reacao_rodando_em,
        "arquivos": [_arquivo()] if arquivos is None else arquivos,
    }


@pytest.fixture
def supa_falso():
    return SupabaseFalso()


@pytest.fixture
def supa(supa_falso):
    with httpx.Client(transport=httpx.MockTransport(supa_falso.tratar)) as http:
        yield Supabase(http, "https://x.supabase.co", "service", dormir=lambda _: None)


# --- regras puras -----------------------------------------------------------------------------------


def test_anuncio_rodando_exige_active_e_vinculo_de_campanha_e_adset():
    assert anuncio_rodando(_ad()) is True
    assert anuncio_rodando(_ad(effective_status="active")) is True
    # Payload legado sem chaves campaign_id/adset_id continua funcionando
    assert anuncio_rodando({"ad_id": "ad_9", "effective_status": "ACTIVE"}) is True

    for status_nao_ativo in ("PAUSED", "CAMPAIGN_PAUSED", "ADSET_PAUSED", "PENDING_REVIEW",
                             "DISAPPROVED", "IN_PROCESS", "ARCHIVED", "DELETED", "UNKNOWN", ""):
        assert anuncio_rodando(_ad(effective_status=status_nao_ativo)) is False

    assert anuncio_rodando(_ad(ad_id="")) is False
    assert anuncio_rodando(_ad(campaign_id=None)) is False
    assert anuncio_rodando(_ad(campaign_id="")) is False
    assert anuncio_rodando(_ad(adset_id=None)) is False
    assert anuncio_rodando(_ad(adset_id="")) is False
    assert anuncio_rodando(None) is False


def test_anuncio_ja_publicado_reconhece_ativo_anterior():
    assert anuncio_ja_publicado(_ad(effective_status="PAUSED", ativo_primeiro_em="2026-11-27T10:00:00+00:00")) is True
    assert anuncio_ja_publicado(_ad(effective_status="PAUSED", ativo_primeiro_em=None)) is False
    assert anuncio_ja_publicado(_ad(effective_status="PAUSED", campaign_id=None)) is False


def test_arquivo_upload_concluido():
    assert arquivo_upload_concluido(_arquivo(status="enviado", meta_id="v1")) is True
    assert arquivo_upload_concluido(_arquivo(status="ja_estava", meta_id="v1")) is True
    assert arquivo_upload_concluido(_arquivo(status="processando", meta_id="v1", upado=True)) is True
    assert arquivo_upload_concluido(_arquivo(status="processando", meta_id="v1", upado=False)) is False
    assert arquivo_upload_concluido(_arquivo(status="enviado", meta_id=None)) is False
    assert arquivo_upload_concluido(_arquivo(status="enviado", meta_id="")) is False
    for st in ("fila", "subindo", "erro", "cancelado", "aguardando_conta", ""):
        assert arquivo_upload_concluido(_arquivo(status=st, meta_id="v1", upado=True)) is False


def test_entrega_pronta_para_reacao_fluxo_feliz_e_recusas():
    ok, ads = entrega_pronta_para_reacao(_entrega())
    assert ok is True and ads == ["ad_1"]

    # Sem ClickUp concluído
    assert entrega_pronta_para_reacao(_entrega(task_id=None)) == (False, [])
    assert entrega_pronta_para_reacao(_entrega(completed_at=None)) == (False, [])

    # Sem mensagem completa no WhatsApp
    assert entrega_pronta_para_reacao(_entrega(envio={})) == (False, [])
    assert entrega_pronta_para_reacao(_entrega(grupo_jid="")) == (False, [])
    assert entrega_pronta_para_reacao(_entrega(mensagem_id="")) == (False, [])
    assert entrega_pronta_para_reacao(_entrega(instancia="")) == (False, [])

    # Pedido cancelado ou já reagido com 🚀
    assert entrega_pronta_para_reacao(_entrega(pedido_status="cancelado")) == (False, [])
    assert entrega_pronta_para_reacao(_entrega(pedido_reacao=CANCELADO)) == (False, [])
    assert entrega_pronta_para_reacao(_entrega(pedido_reacao=RODANDO)) == (False, [])
    assert entrega_pronta_para_reacao(_entrega(reacao_rodando_em="2026-11-28T09:00:00+00:00")) == (False, [])

    # Pasta sem arquivos válidos
    assert entrega_pronta_para_reacao(_entrega(arquivos=[])) == (False, [])
    assert entrega_pronta_para_reacao(_entrega(arquivos=[_arquivo(status="descartado")])) == (False, [])

    # Upload concluído mas sem anúncio rodando (apenas ✅ na biblioteca, ou só pausado/reprovado/baixa manual)
    assert entrega_pronta_para_reacao(_entrega(arquivos=[_arquivo(anuncios=[])])) == (False, [])
    assert entrega_pronta_para_reacao(
        _entrega(arquivos=[_arquivo(anuncios=[_ad(effective_status="PAUSED")])])
    ) == (False, [])
    assert entrega_pronta_para_reacao(
        _entrega(arquivos=[_arquivo(anuncios=[], baixa={"motivo": "ja_subiu"})])
    ) == (False, [])


def test_entrega_com_multiplos_arquivos_exige_todos_validos_publicados_e_ao_menos_um_ativo():
    # 2 vídeos: 1 rodando e 1 ainda sem anúncio -> NÃO reage ainda
    ent_parcial = _entrega(arquivos=[
        _arquivo("V1", meta_id="m1", anuncios=[_ad("ad_1")]),
        _arquivo("V2", meta_id="m2", anuncios=[]),
    ])
    assert entrega_pronta_para_reacao(ent_parcial) == (False, [])

    # 2 vídeos: 1 rodando e 1 ainda subindo -> NÃO reage
    ent_subindo = _entrega(arquivos=[
        _arquivo("V1", meta_id="m1", anuncios=[_ad("ad_1")]),
        _arquivo("V2", status="subindo", meta_id="m2", anuncios=[_ad("ad_2")]),
    ])
    assert entrega_pronta_para_reacao(ent_subindo) == (False, [])

    # 2 vídeos: ambos ativos + 1 arquivo descartado -> REAGE com os dois ad_ids
    ent_todos = _entrega(arquivos=[
        _arquivo("V1", meta_id="m1", anuncios=[_ad("ad_1")]),
        _arquivo("V2", meta_id="m2", anuncios=[_ad("ad_2")]),
        _arquivo("IMG3", status="descartado", meta_id=None, anuncios=[]),
    ])
    assert entrega_pronta_para_reacao(ent_todos) == (True, ["ad_1", "ad_2"])

    # 2 vídeos: V1 já rodou ontem e hoje está pausado, V2 está ACTIVE agora -> REAGE (entrega publicada + rodando)
    ent_mista = _entrega(arquivos=[
        _arquivo("V1", meta_id="m1", anuncios=[_ad("ad_1", effective_status="PAUSED",
                                                   ativo_primeiro_em="2026-11-27T12:00:00+00:00")]),
        _arquivo("V2", meta_id="m2", anuncios=[_ad("ad_2", effective_status="ACTIVE")]),
    ])
    assert entrega_pronta_para_reacao(ent_mista) == (True, ["ad_2"])


def test_selecionar_agrupa_por_mensagem_e_espera_todos_os_cards_da_mesma_mensagem():
    # Mesma mensagem com 2 cards: só 1 pronto -> não dispara ainda
    e1 = _entrega(task_id="t1", mensagem_id="MSG-DUP", arquivos=[_arquivo("V1", anuncios=[_ad("ad_1")])])
    e2_pendente = _entrega(task_id="t2", mensagem_id="MSG-DUP", arquivos=[_arquivo("V2", anuncios=[])])
    assert selecionar_entregas_para_reagir([e1, e2_pendente]) == []

    # Quando os 2 cards da mesma mensagem estão prontos -> dispara UMA única reação com os 2 task_ids e 2 ad_ids
    e2_pronto = _entrega(task_id="t2", mensagem_id="MSG-DUP", arquivos=[_arquivo("V2", anuncios=[_ad("ad_2")])])
    selecionadas = selecionar_entregas_para_reagir([e1, e2_pronto])
    assert len(selecionadas) == 1
    assert selecionadas[0].mensagem_id == "MSG-DUP"
    assert selecionadas[0].task_ids == ("t1", "t2")
    assert selecionadas[0].ad_ids == ("ad_1", "ad_2")


# --- persistência SQLite ----------------------------------------------------------------------------


def test_persistencia_e_idempotencia_no_sqlite_entre_reinicios(tmp_path):
    caminho = str(tmp_path / "reacoes.sqlite")
    b1 = Banco(caminho)
    assert b1.ja_reagiu("g@g.us", "M1", RODANDO) is False
    assert b1.registrar_reacao(
        grupo_jid="g@g.us", mensagem_id="M1", reacao=RODANDO,
        instancia="inst1", pedido_id="ped-1", task_ids=("t1",), ad_ids=("ad_1", "ad_2"),
    ) is True
    # Segunda gravação é no-op (idempotente)
    assert b1.registrar_reacao(
        grupo_jid="g@g.us", mensagem_id="M1", reacao=RODANDO,
        instancia="inst1", pedido_id="ped-1", task_ids=("t1",), ad_ids=("ad_1",),
    ) is False
    assert b1.ja_reagiu("g@g.us", "M1", RODANDO) is True
    assert b1.ja_reagiu("g@g.us", "M1", OK) is False  # reação diferente é independente
    b1.fechar()

    # Reabrir o banco em disco mantém o histórico salvo
    b2 = Banco(caminho)
    try:
        assert b2.ja_reagiu("g@g.us", "M1", RODANDO) is True
        linha = b2.reacao_enviada("g@g.us", "M1", RODANDO)
        assert linha is not None
        assert linha["instancia"] == "inst1"
        assert linha["pedido_id"] == "ped-1"
        assert json.loads(linha["task_ids"]) == ["t1"]
        assert json.loads(linha["ad_ids"]) == ["ad_1", "ad_2"]
    finally:
        b2.fechar()


# --- conferência + disparo via Supabase -------------------------------------------------------------


def test_conferir_e_reagir_dispara_foguete_e_nao_repete(supa, supa_falso, banco):
    supa_falso.entregas_compliance = [
        _entrega(task_id="t-pronto", mensagem_id="MSG-1", pedido_id="ped-1",
                 arquivos=[_arquivo("V1", anuncios=[_ad("ad_10")])]),
        _entrega(task_id="t-so-upado", mensagem_id="MSG-2", pedido_id="ped-2",
                 arquivos=[_arquivo("V2", anuncios=[])]),
        _entrega(task_id="t-pausado", mensagem_id="MSG-3", pedido_id="ped-3",
                 arquivos=[_arquivo("V3", anuncios=[_ad("ad_30", effective_status="PAUSED")])]),
    ]

    assert conferir_e_reagir_rodando(supa, banco) == 1
    assert len(supa_falso.reacoes_publicadas) == 1
    enviada = supa_falso.reacoes_publicadas[0]
    assert enviada == {
        "_grupo_jid": "120363000@g.us",
        "_mensagem_id": "MSG-1",
        "_instancia": "whatsapp-instance-default",
        "_autor_jid": "551199999@s.whatsapp.net",
        "_reacao": RODANDO,
        "_pedido_id": "ped-1",
        "_task_ids": ["t-pronto"],
        "_ad_ids": ["ad_10"],
    }
    assert banco.ja_reagiu("120363000@g.us", "MSG-1", RODANDO) is True
    assert banco.ja_reagiu("120363000@g.us", "MSG-2", RODANDO) is False

    # Segunda chamada com o mesmo retorno do banco: bloqueada localmente, nem chama criativos_reagir_publicado
    chamadas_antes = len(supa_falso.chamadas)
    assert conferir_e_reagir_rodando(supa, banco) == 0
    novas_rpcs = [nome for nome, _ in supa_falso.chamadas[chamadas_antes:]]
    assert novas_rpcs == ["criativos_compliance_entregas"]
    assert len(supa_falso.reacoes_publicadas) == 1


def test_idempotencia_remota_salva_no_sqlite_sem_contar_novo_disparo(supa, supa_falso, banco):
    # Simula banco local recriado do zero enquanto o Supabase já tinha registrado a reação antes
    supa_falso.reacoes_publicadas_chaves.add(("120363000@g.us", "MSG-JA", RODANDO))
    supa_falso.entregas_compliance = [_entrega(task_id="t1", mensagem_id="MSG-JA")]

    assert conferir_e_reagir_rodando(supa, banco) == 0
    assert supa_falso.reacoes_publicadas == []
    # Mesmo assim o SQLite local memoriza para não ficar consultando a RPC de reação toda volta
    assert banco.ja_reagiu("120363000@g.us", "MSG-JA", RODANDO) is True


def test_erro_ao_enfileirar_nao_marca_como_enviada_e_tenta_de_novo_depois(supa, supa_falso, banco):
    supa_falso.entregas_compliance = [_entrega(task_id="t1", mensagem_id="MSG-RETRY")]
    supa_falso.erro_de_reacao_rodando = 500

    assert conferir_e_reagir_rodando(supa, banco) == 0
    assert banco.ja_reagiu("120363000@g.us", "MSG-RETRY", RODANDO) is False

    # Na volta seguinte o Supabase volta ao normal e a reação é disparada e persistida
    supa_falso.erro_de_reacao_rodando = None
    assert conferir_e_reagir_rodando(supa, banco) == 1
    assert banco.ja_reagiu("120363000@g.us", "MSG-RETRY", RODANDO) is True


def test_rpc_ausente_avisa_uma_vez_e_nao_quebra(supa, supa_falso, banco, caplog):
    supa_falso.sem_rpc_de_reacao_rodando = True
    with caplog.at_level(logging.WARNING):
        assert conferir_e_reagir_rodando(supa, banco) == 0
        assert conferir_e_reagir_rodando(supa, banco) == 0
    avisos = [r for r in caplog.records if "criativos_compliance_entregas ainda não existe" in r.getMessage()]
    assert len(avisos) == 1
    with pytest.raises(ComplianceIndisponivel):
        supa.compliance_entregas()


# --- integração automática na Agenda de anúncios ----------------------------------------------------


class _Tempo:
    def __init__(self):
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class _MetaPaginada:
    def __init__(self, paginas: int = 1):
        self.paginas = paginas

    def pagina_de_anuncios(self, act, desde, proxima=None, *, so_ativos=False):
        if so_ativos:
            return ([{"id": "ad_ativo", "effective_status": "ACTIVE", "campaign_id": "c1", "adset_id": "s1",
                      "creative": {"video_id": "v100"}}], None)
        idx = int(proxima) if proxima else 0
        prox = str(idx + 1) if idx + 1 < self.paginas else None
        return ([{"id": f"ad_{idx}", "effective_status": "ACTIVE", "campaign_id": "c1", "adset_id": "s1",
                  "creative": {"video_id": "v100"}}], prox)


def test_agenda_dispara_reacao_automaticamente_apos_varredura_completa(supa, supa_falso, banco):
    supa_falso.entregas_compliance = [_entrega(task_id="t-auto", mensagem_id="MSG-AUTO")]
    tempo = _Tempo()
    # 3 páginas com max_paginas=2 -> 1ª volta é parcial (não dispara ainda), 2ª volta conclui (dispara 🚀)
    ag = Agenda(
        _MetaPaginada(paginas=3),
        supa,
        {"USD 01": "act_111"},
        1800,
        relogio=tempo,
        atraso_inicial_s=0,
        max_paginas=2,
        agora=lambda: AGORA,
        banco=banco,
    )
    assert ag.rodar_se_for_hora() is True
    assert supa_falso.reacoes_publicadas == []  # parcial: ainda não gravou os anúncios da conta

    tempo.t += 60
    assert ag.rodar_se_for_hora() is True
    assert len(supa_falso.reacoes_publicadas) == 1
    assert supa_falso.reacoes_publicadas[0]["_mensagem_id"] == "MSG-AUTO"
    assert supa_falso.reacoes_publicadas[0]["_reacao"] == RODANDO

    # Próxima varredura completa não duplica a reação
    tempo.t += 1800
    assert ag.rodar_se_for_hora() is True
    assert len(supa_falso.reacoes_publicadas) == 1


def test_falha_na_conferencia_da_reacao_nao_derruba_agenda(supa, supa_falso, banco, monkeypatch):
    def explode(*_a, **_k):
        raise RuntimeError("falha inesperada na conferência")

    monkeypatch.setattr("upload_meta.anuncios.conferir_e_reagir_rodando", explode)
    tempo = _Tempo()
    ag = Agenda(
        _MetaPaginada(paginas=1),
        supa,
        {"USD 01": "act_111"},
        1800,
        relogio=tempo,
        atraso_inicial_s=0,
        agora=lambda: AGORA,
        banco=banco,
    )
    assert ag.rodar_se_for_hora() is True
    assert len(supa_falso.anuncios["USD 01"]) >= 1  # varredura dos anúncios completou normalmente
