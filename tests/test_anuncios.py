"""Varredura de anúncios: ids do criativo, leitura paginada da Meta e registro no Supabase."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from falsos import erro_meta
from test_servico import SupabaseFalso, servico, supa_falso  # noqa: F401 - fixtures
from upload_meta import anuncios
from upload_meta.anuncios import Agenda, Andamento, anuncio_para_item, ids_do_criativo, ponto_de_partida, varrer
from upload_meta.meta import CAMPOS_DO_ANUNCIO, CODIGOS_DE_LIMITE, ESPERA_LIMITE_S, ErroDaMeta, LimiteDaMeta, Meta
from upload_meta.supabase import ComplianceIndisponivel, Supabase

AGORA = datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc)
CONTAS = {"USD 01": "act_111", "USD 02": "act_222"}


# --- ids_do_criativo ---------------------------------------------------------------------------------

def test_criativo_simples_de_video():
    assert ids_do_criativo({"video_id": "V1", "id": "c1"}) == (["V1"], [])


def test_criativo_simples_de_imagem():
    assert ids_do_criativo({"image_hash": "H1"}) == ([], ["H1"])


def test_video_data_leva_o_video_e_a_miniatura():
    c = {"object_story_spec": {"page_id": "1", "video_data": {"video_id": "V2", "image_hash": "HT"}}}
    assert ids_do_criativo(c) == (["V2"], ["HT"])


def test_link_data_de_imagem_unica():
    assert ids_do_criativo({"object_story_spec": {"link_data": {"image_hash": "H9", "link": "x"}}}) == ([], ["H9"])


def test_carrossel_child_attachments():
    c = {"object_story_spec": {"link_data": {"image_hash": "CAPA", "child_attachments": [
        {"image_hash": "H1", "link": "a"}, {"video_id": "V1", "image_hash": "H2"}, {"image_hash": "H1"}, {}]}}}
    assert ids_do_criativo(c) == (["V1"], ["CAPA", "H1", "H2"])  # sem repetir, na ordem em que aparecem


def test_asset_feed_spec_dinamico():
    c = {"asset_feed_spec": {"videos": [{"video_id": "V1", "thumbnail_hash": "x"}, {"video_id": "V2"}],
                             "images": [{"hash": "H1"}, {"hash": "H2"}], "bodies": [{"text": "oi"}]}}
    assert ids_do_criativo(c) == (["V1", "V2"], ["H1", "H2"])


def test_todas_as_fontes_juntas_sem_repetir():
    c = {"video_id": "V1", "image_hash": "H1",
         "object_story_spec": {"video_data": {"video_id": "V1", "image_hash": "H2"},
                               "link_data": {"child_attachments": [{"video_id": "V3"}]}},
         "asset_feed_spec": {"videos": [{"video_id": "V3"}, {"video_id": "V4"}], "images": [{"hash": "H1"}]}}
    assert ids_do_criativo(c) == (["V1", "V3", "V4"], ["H1", "H2"])


@pytest.mark.parametrize("c", [None, {}, {"video_id": None}, {"object_story_spec": "lixo"},
                               {"asset_feed_spec": {"videos": "x", "images": [None, "y"]}}])
def test_criativo_vazio_ou_estranho_nao_quebra(c):
    assert ids_do_criativo(c) == ([], [])


def test_anuncio_para_item_segue_o_contrato():
    ad = {"id": 123, "name": "AD 1", "adset_id": "S1", "campaign_id": "C1", "effective_status": "ACTIVE",
          "created_time": "2026-11-01T10:00:00+0000", "updated_time": "2026-11-17T10:00:00+0000",
          "creative": {"video_id": "V1", "id": "cr"}}
    assert anuncio_para_item(ad) == {
        "ad_id": "123", "ad_name": "AD 1", "adset_id": "S1", "campaign_id": "C1", "effective_status": "ACTIVE",
        "created_time": "2026-11-01T10:00:00+00:00", "updated_time": "2026-11-17T10:00:00+00:00",
        "video_ids": ["V1"], "image_hashes": []}
    vazio = anuncio_para_item({"id": "9"})
    assert vazio["ad_name"] is None and vazio["created_time"] is None and vazio["video_ids"] == []


def test_ponto_de_partida():
    assert ponto_de_partida(None, AGORA) == anuncios.INICIO_DO_HISTORICO
    assert ponto_de_partida("2026-11-18T10:00:00+00:00", AGORA) == AGORA.replace(hour=9)
    assert ponto_de_partida("2026-11-18T10:00:00Z", AGORA) == AGORA.replace(hour=9)
    assert ponto_de_partida("2026-11-18T10:00:00", AGORA) == AGORA.replace(hour=9)  # sem fuso: UTC
    assert ponto_de_partida("2027-01-01T00:00:00+00:00", AGORA) == AGORA.replace(hour=11)  # futuro: vale agora
    assert ponto_de_partida("lixo", AGORA) == anuncios.INICIO_DO_HISTORICO


# --- Meta: /ads paginado -----------------------------------------------------------------------------

def ad(n: int, **extra) -> dict:
    return {"id": f"ad{n}", "name": f"AD {n}", "adset_id": "S", "campaign_id": "C", "effective_status": "ACTIVE",
            "created_time": "2026-11-01T10:00:00+0000", "updated_time": "2026-11-17T10:00:00+0000",
            "creative": {"video_id": f"V{n}"}, **extra}


class GraphFalso:
    """GET /{act}/ads com paginação por paging.next (cursor `after` = posição na lista)."""

    def __init__(self, por_pagina: int = 2):
        self.ads: dict[str, list[dict]] = {}
        self.respostas: dict[str, list[httpx.Response]] = {}  # act -> respostas forçadas, uma por pedido
        self.por_pagina = por_pagina
        self.pedidos: list[httpx.Request] = []

    def cliente(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.tratar))

    def tratar(self, req: httpx.Request) -> httpx.Response:
        self.pedidos.append(req)
        act = req.url.path.strip("/").split("/")[1]
        assert req.url.path.endswith("/ads") and req.url.params["access_token"] == "meta-tk"
        if self.respostas.get(act):
            return self.respostas[act].pop(0)
        lista = self.ads.get(act, [])
        if "ACTIVE" in (req.url.params.get("effective_status") or ""):
            lista = [a for a in lista if a.get("effective_status") == "ACTIVE"]
        ini = int(req.url.params.get("after") or 0)
        fim = ini + self.por_pagina
        corpo = {"data": lista[ini:fim]}
        if fim < len(lista):
            corpo["paging"] = {"next": str(req.url.copy_merge_params({"after": str(fim)}))}
        return httpx.Response(200, json=corpo)

    def pedidos_da(self, act: str) -> list[httpx.Request]:
        return [p for p in self.pedidos if f"/{act}/ads" in p.url.path]


@pytest.fixture
def graph():
    return GraphFalso()


@pytest.fixture
def meta(graph, relogio):
    with graph.cliente() as http:
        yield Meta(http, "meta-tk", relogio=relogio, dormir=relogio.dormir)


def test_listar_anuncios_segue_o_paging_next(meta, graph):
    graph.ads["act_111"] = [ad(i) for i in range(5)]
    assert [a["id"] for a in meta.listar_anuncios("act_111", None)] == [f"ad{i}" for i in range(5)]
    assert len(graph.pedidos) == 3  # 2 + 2 + 1
    p = graph.pedidos[0].url.params
    assert p["limit"] == "100" and "filtering" not in p and "effective_status" not in p
    assert p["fields"] == CAMPOS_DO_ANUNCIO and "object_story_spec{video_data{video_id" in p["fields"]
    assert graph.pedidos[1].url.params["after"] == "2" and graph.pedidos[1].url.params["limit"] == "100"


def test_listar_anuncios_com_desde_filtra_por_updated_time(meta, graph):
    graph.ads["act_111"] = [ad(1)]
    desde = datetime(2026, 11, 18, 9, 30, tzinfo=timezone.utc)
    list(meta.listar_anuncios("act_111", desde))
    filtro = json.loads(graph.pedidos[0].url.params["filtering"])
    assert filtro == [{"field": "updated_time", "operator": "GREATER_THAN", "value": int(desde.timestamp())}]
    assert isinstance(filtro[0]["value"], int)


def test_listar_anuncios_conta_sem_anuncio(meta, graph):
    assert list(meta.listar_anuncios("act_111", None)) == []


@pytest.mark.parametrize("codigo", sorted(CODIGOS_DE_LIMITE))
def test_limite_da_meta_espera_e_desiste(meta, graph, relogio, codigo):
    graph.respostas["act_111"] = [erro_meta(400, "Calls limit", codigo)]
    with pytest.raises(LimiteDaMeta):
        list(meta.listar_anuncios("act_111", None))
    assert relogio.sonos[-1] == ESPERA_LIMITE_S


def test_outro_erro_da_meta_nao_espera(meta, graph, relogio):
    graph.respostas["act_111"] = [erro_meta(400, "Invalid OAuth", 190)]
    relogio.sonos.clear()
    with pytest.raises(ErroDaMeta) as e:
        list(meta.listar_anuncios("act_111", None))
    assert not isinstance(e.value, LimiteDaMeta) and relogio.sonos == []


# --- varrer ------------------------------------------------------------------------------------------

def supa_de(falso: SupabaseFalso, relogio):
    http = httpx.Client(transport=httpx.MockTransport(falso.tratar))
    return Supabase(http, "https://x.supabase.co", "service", dormir=relogio.dormir)


@pytest.fixture
def supa(supa_falso, relogio):
    s = supa_de(supa_falso, relogio)
    yield s
    s._http.close()


def test_primeira_varredura_parte_do_inicio_do_historico_e_manda_em_lotes_de_200(meta, graph, supa, supa_falso):
    graph.por_pagina = 200
    graph.ads["act_111"] = [ad(i, effective_status="PAUSED") for i in range(450)]
    r = varrer(meta, supa, {"USD 01": "act_111"}, AGORA)
    assert r == {"USD 01": "completa"}
    filtro = json.loads(graph.pedidos[0].url.params["filtering"])  # nunca varrida: só desde 14/11
    assert filtro[0]["value"] == int(anuncios.INICIO_DO_HISTORICO.timestamp())
    assert len(supa_falso.anuncios["USD 01"]) == 450
    lotes = [len(c[1]["_itens"]) for c in supa_falso.chamadas if c[0] == "criativos_registrar_anuncios"]
    assert lotes == [200, 200, 50]
    item = supa_falso.anuncios["USD 01"][0]
    assert item["ad_id"] == "ad0" and item["video_ids"] == ["V0"] and item["image_hashes"] == []


def test_desde_e_a_ultima_varredura_menos_1h(meta, graph, supa, supa_falso):
    supa_falso.varreduras["USD 01"] = "2026-11-18T10:00:00+00:00"
    graph.ads["act_111"] = [ad(1)]
    varrer(meta, supa, {"USD 01": "act_111"}, AGORA)
    filtro = json.loads(graph.pedidos[0].url.params["filtering"])
    assert filtro[0]["value"] == int(datetime(2026, 11, 18, 9, 0, tzinfo=timezone.utc).timestamp())


def test_incremental_tambem_le_todos_os_ativos_sem_filtro_de_data(meta, graph, supa, supa_falso):
    # Saiu da revisão para ACTIVE sem mudar o updated_time: só a passada dos ativos o vê.
    supa_falso.varreduras["USD 01"] = "2026-11-18T10:00:00+00:00"
    graph.ads["act_111"] = [ad(1), ad(2, effective_status="PAUSED"), ad(3)]
    assert varrer(meta, supa, {"USD 01": "act_111"}, AGORA) == {"USD 01": "completa"}
    ativos = [p for p in graph.pedidos if "effective_status" in p.url.params]
    assert ativos and all(json.loads(p.url.params["effective_status"]) == ["ACTIVE"] for p in ativos)
    assert all("filtering" not in p.url.params for p in ativos)
    assert {"ad1", "ad3"} <= {i["ad_id"] for i in supa_falso.anuncios["USD 01"]}


def test_primeira_varredura_tambem_le_todos_os_ativos(meta, graph, supa, supa_falso):
    # Ativo antigo (updated_time antes de 14/11) só aparece na passada dos ativos.
    graph.ads["act_111"] = [ad(1)]
    varrer(meta, supa, {"USD 01": "act_111"}, AGORA)
    assert [p for p in graph.pedidos if "effective_status" in p.url.params]


def ativos_lidos(graph: "GraphFalso") -> int:
    return len([p for p in graph.pedidos if "effective_status" in p.url.params])


def test_passada_dos_ativos_pela_metade_continua_na_proxima_volta(meta, graph, supa, supa_falso):
    supa_falso.varreduras["USD 01"] = "2026-11-18T10:00:00+00:00"
    graph.ads["act_111"] = [ad(i) for i in range(5)]  # por_pagina=2: 3 páginas de ativos
    estado: dict[str, Andamento] = {}
    # 1 página por volta: a incremental (que o falso não filtra) e depois os ativos, aos poucos.
    situacoes: list[str] = []
    while "completa" not in situacoes and len(situacoes) < 10:
        situacoes.append(varrer(meta, supa, {"USD 01": "act_111"}, AGORA, estado=estado, max_paginas=1)["USD 01"])
    # 3 páginas da incremental + 3 dos ativos, 1 por volta (a 3ª incremental e a 1ª dos ativos na mesma volta).
    assert situacoes == ["parcial"] * 4 + ["completa"]
    assert ativos_lidos(graph) == 3
    assert {f"ad{i}" for i in range(5)} <= {i["ad_id"] for i in supa_falso.anuncios["USD 01"]}


def test_conta_sem_anuncio_novo_nao_chama_registrar(meta, graph, supa, supa_falso):
    varrer(meta, supa, {"USD 01": "act_111"}, AGORA)
    assert not [c for c in supa_falso.chamadas if c[0] == "criativos_registrar_anuncios"]


def test_erro_numa_conta_nao_para_a_outra(meta, graph, supa, supa_falso, caplog):
    graph.respostas["act_111"] = [erro_meta(400, "Calls limit", 17)]
    graph.ads["act_222"] = [ad(1), ad(2)]
    with caplog.at_level(logging.WARNING):
        r = varrer(meta, supa, CONTAS, AGORA)
    assert r == {"USD 01": "falhou", "USD 02": "completa"}
    assert "USD 01" not in supa_falso.anuncios and len(supa_falso.anuncios["USD 02"]) == 2
    assert any("anúncios USD 01" in x.getMessage() for x in caplog.records)


def test_erro_inesperado_numa_conta_nao_para_a_outra(meta, graph, supa, supa_falso, monkeypatch):
    original = meta.pagina_de_anuncios

    def quebra(act, desde, proxima=None, so_ativos=False):
        if act == "act_111":
            raise RuntimeError("bug")
        return original(act, desde, proxima, so_ativos=so_ativos)
    monkeypatch.setattr(meta, "pagina_de_anuncios", quebra)
    graph.ads["act_222"] = [ad(1)]
    assert varrer(meta, supa, CONTAS, AGORA) == {"USD 01": "falhou", "USD 02": "completa"}
    assert len(supa_falso.anuncios["USD 02"]) == 1


def test_rpc_de_compliance_ausente_pula_a_conta_e_avisa_uma_vez(meta, graph, supa, supa_falso, caplog):
    supa_falso.sem_rpc_de_compliance = True
    graph.ads["act_111"] = [ad(1)]
    with caplog.at_level(logging.WARNING):
        assert varrer(meta, supa, CONTAS, AGORA) == {"USD 01": "falhou", "USD 02": "falhou"}
        varrer(meta, supa, CONTAS, AGORA)
    assert graph.pedidos == []  # sem saber o ponto de partida, nem lê a Meta
    assert len([r for r in caplog.records if "criativos_ultima_varredura ainda não existe" in r.getMessage()]) == 1


def test_erro_5xx_na_rpc_de_anuncios_so_loga(meta, graph, supa, supa_falso, caplog):
    graph.ads["act_111"] = [ad(1)]
    original = supa_falso.tratar

    def tratar(req):
        if req.url.path.endswith("criativos_registrar_anuncios"):
            return httpx.Response(500, json={"message": "boom"})
        return original(req)
    supa._http = httpx.Client(transport=httpx.MockTransport(tratar))
    with caplog.at_level(logging.WARNING):
        assert varrer(meta, supa, {"USD 01": "act_111"}, AGORA) == {"USD 01": "falhou"}
    assert any("criativos_registrar_anuncios" in r.getMessage() for r in caplog.records)


def test_teto_de_paginas_guarda_o_que_leu_e_so_registra_no_fim(meta, graph, supa, supa_falso):
    graph.ads["act_111"] = [ad(i, effective_status="PAUSED") for i in range(7)]  # 4 páginas de 2
    estado: dict[str, Andamento] = {}
    contas = {"USD 01": "act_111"}
    assert varrer(meta, supa, contas, AGORA, estado=estado, max_paginas=2) == {"USD 01": "parcial"}
    assert "USD 01" not in supa_falso.anuncios  # nada registrado: o ponto de partida do banco não avança
    assert len(estado["USD 01"].itens) == 4 and len(graph.pedidos) == 2
    assert varrer(meta, supa, contas, AGORA, estado=estado, max_paginas=2) == {"USD 01": "completa"}
    assert [a["ad_id"] for a in supa_falso.anuncios["USD 01"]] == [f"ad{i}" for i in range(7)]
    # retomou da página 3, sem reler as duas primeiras; +1 da passada dos ativos (vazia)
    assert estado == {} and len(graph.pedidos) == 5
    ultima_ligacao = [c for c in supa_falso.chamadas if c[0] == "criativos_ultima_varredura"]
    assert len(ultima_ligacao) == 1  # o ponto de partida é fixado no começo da varredura


def test_registro_que_falha_no_meio_guarda_o_resto(meta, graph, supa, supa_falso):
    graph.por_pagina = 200
    graph.ads["act_111"] = [ad(i, effective_status="PAUSED") for i in range(450)]
    estado: dict[str, Andamento] = {}
    original = supa_falso.tratar
    banco_fora = {"depois_do_primeiro_lote": True}

    def tratar(req):
        if (req.url.path.endswith("criativos_registrar_anuncios") and banco_fora["depois_do_primeiro_lote"]
                and supa_falso.anuncios.get("USD 01")):
            return httpx.Response(500, json={"message": "boom"})  # o Supabase caiu depois do 1º lote
        return original(req)
    supa._http = httpx.Client(transport=httpx.MockTransport(tratar))
    assert varrer(meta, supa, {"USD 01": "act_111"}, AGORA, estado=estado) == {"USD 01": "falhou"}
    assert len(supa_falso.anuncios["USD 01"]) == 200 and len(estado["USD 01"].itens) == 250
    banco_fora["depois_do_primeiro_lote"] = False
    assert varrer(meta, supa, {"USD 01": "act_111"}, AGORA, estado=estado) == {"USD 01": "completa"}
    # as 3 páginas da primeira leitura + 1 da passada dos ativos (vazia); a retomada não relê a Meta
    assert len(supa_falso.anuncios["USD 01"]) == 450 and len(graph.pedidos) == 4


def test_cursor_que_nunca_funciona_e_abandonado(meta, graph, supa, supa_falso):
    graph.ads["act_111"] = [ad(i) for i in range(6)]
    estado: dict[str, Andamento] = {}
    contas = {"USD 01": "act_111"}
    varrer(meta, supa, contas, AGORA, estado=estado, max_paginas=1)
    for _ in range(anuncios.MAX_FALHAS_NA_LEITURA):
        graph.respostas["act_111"] = [erro_meta(400, "cursor inválido", 100)]
        assert varrer(meta, supa, contas, AGORA, estado=estado, max_paginas=1) == {"USD 01": "falhou"}
    assert estado == {}  # recomeça do ponto do banco na próxima


# --- Agenda e laço -----------------------------------------------------------------------------------

class MetaDeBrinquedo:
    def __init__(self, paginas: int = 1):
        self.paginas, self.chamadas = paginas, 0

    def pagina_de_anuncios(self, act, desde, proxima=None, so_ativos=False):
        if so_ativos:
            return [], None
        self.chamadas += 1
        n = int(proxima or 0) + 1
        return [ad(n)], (str(n) if n < self.paginas else None)


class Tempo:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_agenda_respeita_o_intervalo(supa, supa_falso):
    tempo, meta_ = Tempo(), MetaDeBrinquedo()
    ag = Agenda(meta_, supa, {"USD 01": "act_111"}, 1800, relogio=tempo, atraso_inicial_s=30, agora=lambda: AGORA)
    assert ag.rodar_se_for_hora() is False  # arranque: espera o atraso inicial
    tempo.t += 30
    assert ag.rodar_se_for_hora() is True and meta_.chamadas == 1
    tempo.t += 1799
    assert ag.rodar_se_for_hora() is False and meta_.chamadas == 1
    tempo.t += 1
    assert ag.rodar_se_for_hora() is True and meta_.chamadas == 2


def test_agenda_desligada_com_intervalo_zero(supa):
    tempo, meta_ = Tempo(), MetaDeBrinquedo()
    ag = Agenda(meta_, supa, {"USD 01": "act_111"}, 0, relogio=tempo, atraso_inicial_s=0, agora=lambda: AGORA)
    tempo.t += 10 ** 6
    assert ag.ligada is False and ag.rodar_se_for_hora() is False and meta_.chamadas == 0


def test_varredura_pela_metade_volta_em_um_minuto_e_conclui(supa, supa_falso):
    tempo, meta_ = Tempo(), MetaDeBrinquedo(paginas=3)
    ag = Agenda(meta_, supa, {"USD 01": "act_111"}, 1800, relogio=tempo, atraso_inicial_s=0, max_paginas=2,
                agora=lambda: AGORA)
    assert ag.rodar_se_for_hora() is True and meta_.chamadas == 2
    tempo.t += 59
    assert ag.rodar_se_for_hora() is False
    tempo.t += 1
    assert ag.rodar_se_for_hora() is True and meta_.chamadas == 3
    assert len(supa_falso.anuncios["USD 01"]) == 3
    tempo.t += 1799  # concluída: agora vale o intervalo inteiro
    assert ag.rodar_se_for_hora() is False


def test_conta_que_falha_espera_o_intervalo_todo(supa, supa_falso):
    supa_falso.sem_rpc_de_compliance = True
    tempo = Tempo()
    ag = Agenda(MetaDeBrinquedo(), supa, {"USD 01": "act_111"}, 1800, relogio=tempo, atraso_inicial_s=0,
                agora=lambda: AGORA)
    assert ag.rodar_se_for_hora() is True
    tempo.t += 600
    assert ag.rodar_se_for_hora() is False  # sem martelar o banco a cada minuto


def test_laco_varre_entre_passadas_e_nao_morre_se_a_varredura_quebra(servico, supa_falso, relogio):
    chamadas = []

    class AgendaQuebrada:
        def rodar_se_for_hora(self):
            chamadas.append(1)
            if len(chamadas) == 1:
                raise RuntimeError("bug na varredura")
            if len(chamadas) == 3:
                servico.parar = True
            return False
    servico.anuncios = AgendaQuebrada()
    servico.rodar()
    assert len(chamadas) == 3  # a primeira quebrou e o laço seguiu


def test_servico_sem_agenda_nao_varre(servico):
    assert servico.anuncios is None
    servico._varrer_anuncios()  # não faz nada


# --- config ------------------------------------------------------------------------------------------

BASE = {"META_TOKEN": "t", "META_CONTAS": '{"USD 01": "act_1"}', "GOOGLE_OAUTH_CLIENT_ID": "c",
        "GOOGLE_OAUTH_CLIENT_SECRET": "s", "GOOGLE_OAUTH_REFRESH_TOKEN": "r"}


def test_config_do_intervalo_da_varredura():
    from upload_meta.config import Config, ConfigInvalida
    assert Config.do_ambiente(BASE).anuncios_intervalo_s == 1800
    assert Config.do_ambiente(BASE | {"ANUNCIOS_INTERVALO_S": ""}).anuncios_intervalo_s == 1800
    assert Config.do_ambiente(BASE | {"ANUNCIOS_INTERVALO_S": "600"}).anuncios_intervalo_s == 600
    assert Config.do_ambiente(BASE | {"ANUNCIOS_INTERVALO_S": "0"}).anuncios_intervalo_s == 0  # desliga
    with pytest.raises(ConfigInvalida, match="ANUNCIOS_INTERVALO_S"):
        Config.do_ambiente(BASE | {"ANUNCIOS_INTERVALO_S": "-5"})
    with pytest.raises(ConfigInvalida, match="ANUNCIOS_INTERVALO_S"):
        Config.do_ambiente(BASE | {"ANUNCIOS_INTERVALO_S": "meia hora"})


# --- Supabase ----------------------------------------------------------------------------------------

def test_supabase_ultima_varredura_e_registrar_anuncios(supa, supa_falso):
    assert supa.ultima_varredura("USD 01") is None
    supa_falso.varreduras["USD 01"] = "2026-11-18T10:00:00+00:00"
    assert supa.ultima_varredura("USD 01") == "2026-11-18T10:00:00+00:00"
    assert supa.registrar_anuncios("USD 01", [anuncio_para_item(ad(1))]) == 1
    assert supa_falso.chamadas[-1][0] == "criativos_registrar_anuncios"
    assert supa_falso.chamadas[-1][1]["_conta"] == "USD 01"


def test_supabase_ultima_varredura_sem_rpc_levanta_compliance_indisponivel(supa, supa_falso):
    supa_falso.sem_rpc_de_compliance = True
    with pytest.raises(ComplianceIndisponivel):
        supa.ultima_varredura("USD 01")
    assert supa.registrar_arquivos("p1", [{"x": 1}]) == 0  # este nunca levanta
    assert supa.registrar_arquivos("p1", []) == 0  # lote vazio nem chama


def test_thread_da_varredura_chama_a_agenda_e_sobrevive_a_erro():
    import threading

    from upload_meta.servico import _varredura

    parar = threading.Event()

    class AgendaQueQuebra:
        def __init__(self):
            self.chamadas = 0

        def rodar_se_for_hora(self):
            self.chamadas += 1
            if self.chamadas == 1:
                raise RuntimeError("boom")
            parar.set()

    ag = AgendaQueQuebra()
    _varredura(parar, ag, espera_s=0)
    assert ag.chamadas == 2  # o erro da primeira volta não matou a thread
