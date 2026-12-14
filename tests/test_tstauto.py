"""Automação dos testes tstauto (tstauto.py), com Meta, dash e clickup falsos."""

from datetime import datetime, timedelta, timezone

from upload_meta.meta import ErroDaMeta, LimiteDaMeta
from upload_meta.supabase import ErroDoSupabase
from upload_meta.tstauto import (
    APOSENTADOS_PADRAO, Anuncio, AutomacaoTestes, BIDS_PADRAO, Campanha, Conjunto, MetaTestes,
    _extrair_variacao_do_detalhe, _filtrar_tracking_specs, acao_do_conjunto, aplicar_variacao_texto, checkouts,
    compras, escolher_variacao_texto, extrair_link_da_campanha, inicio_do_conjunto, ler_aposentados, ler_data,
    linha_diaria_do_bid, montar_criativo_para_bid, nome_conjunto_com_bid, proximo_nome_conjunto_aposentados,
    texto_do_relatorio, thru_plays, views_3s,
)

AGORA = datetime(2026, 12, 2, 12, 30, tzinfo=timezone.utc)  # 09:30 em Brasília
BIDS = {"USD 01": {"ESP": [("VOLUME", "BID_VOL"), ("VALOR", "BID_VAL")]}}


def conj(horas: float, vendas: float = 0, valor: float = 0, gasto: float = 20, trava: int = 2000,
         status: str = "ACTIVE", **kw) -> Conjunto:
    base = dict(adset_id=kw.pop("adset_id", "S1"), nome=kw.pop("nome", "CONJ"), conta="USD 01", campanha_id="C1",
                campanha_nome="Esp-Mundo-X tstauto", idioma="ESP", criado_em=AGORA - timedelta(hours=horas),
                status=status, efetivo=status, trava_centavos=trava, vendas=vendas, valor=valor, gasto=gasto)
    return Conjunto(**{**base, **kw})


# ── regras puras ──────────────────────────────────────────────────────────────────────────────────

def test_idade_conta_do_inicio_agendado():
    # Caso real de 01/12/2026: criado às 17h40 de 30/11, com início agendado para 9h de 01/12.
    s = {"created_time": "2026-11-30T17:40:44-0300", "start_time": "2026-12-01T09:00:00-0300"}
    assert inicio_do_conjunto(s) == ler_data("2026-12-01T09:00:00-0300")
    # Início no passado (antes da criação, ou sem agendamento): vale a criação.
    assert inicio_do_conjunto({"created_time": "2026-11-30T17:40:44-0300",
                               "start_time": "2026-11-30T10:00:00-0300"}) == ler_data("2026-11-30T17:40:44-0300")
    assert inicio_do_conjunto({"created_time": "2026-11-30T17:40:44-0300"}) == ler_data("2026-11-30T17:40:44-0300")
    assert inicio_do_conjunto({"start_time": "2026-12-01T09:00:00-0300"}) is None


def test_regras_24h_e_48h():
    assert acao_do_conjunto(conj(10), AGORA) is None                           # menos de 24h: nada
    assert acao_do_conjunto(conj(30), AGORA) == "tirar_trava_24h"              # 24-48h sem venda
    assert acao_do_conjunto(conj(30, vendas=1, valor=30), AGORA) is None       # 24-48h com venda: espera
    assert acao_do_conjunto(conj(30, trava=0), AGORA) is None                  # já sem trava
    assert acao_do_conjunto(conj(50), AGORA) == "pausar_48h"                   # 48h sem venda
    assert acao_do_conjunto(conj(50, status="PAUSED"), AGORA) is None          # já pausado
    assert acao_do_conjunto(conj(50, vendas=2, valor=10), AGORA) == "tirar_trava_48h"
    assert acao_do_conjunto(conj(50, vendas=2, valor=10, trava=0), AGORA) is None


def test_compra_nao_soma_os_tipos_repetidos():
    acoes = [{"action_type": "offsite_conversion.fb_pixel_purchase", "value": "3"},
             {"action_type": "purchase", "value": "3"}, {"action_type": "omni_purchase", "value": "3"}]
    assert compras(acoes) == 3
    assert compras([{"action_type": "link_click", "value": "9"}]) == 0


def test_variacao_texto_link_e_data_da_meta():
    assert ler_data("2026-11-30T15:15:36-0300") == datetime(2026, 11, 30, 18, 15, 36, tzinfo=timezone.utc)
    # Link extraído do nome real das campanhas de Bid em inglês (e None quando não há link)
    assert extrair_link_da_campanha(
        "++++++US-V1-ANTIGA · --US--BidRoas-Ing-USA-U-N-I-C-A  https://start.example.com/ing-eua  VALOR NOVA  ROAS 0,82"
    ) == "https://start.example.com/ing-eua"
    assert extrair_link_da_campanha(
        "--PH-ZA--BidRoas-Ing-MundoComQuar-U-N-I-C-A ROAS 0,82 OUTROS PAISES https://start.example.com/ingles-face-pb"
    ) == "https://start.example.com/ingles-face-pb"
    assert extrair_link_da_campanha("--WW--BidRoas-Ing-MUNDAO-U-N-I-C-A VOLUME REAL ROAS 0,77") is None

    # Texto que termina com "." -> 1ª opção apaga o ".", 2ª coloca "..", 3ª "!"
    c1, r1, t1 = escolher_variacao_texto(["Quien espera, se queda atrás.", "Empieza hoy."], set(), set())
    assert (c1, r1) == ("sem_ponto", "sem ponto")
    assert t1 == ["Quien espera, se queda atrás", "Empieza hoy"]
    c2, r2, t2 = escolher_variacao_texto(["Quien espera, se queda atrás."], set(), {r1})
    assert (c2, r2, t2) == ("ponto", ".", ["Quien espera, se queda atrás.."])
    c3, r3, t3 = escolher_variacao_texto(["Quien espera, se queda atrás."], set(), {r1, r2})
    assert (c3, r3, t3) == ("exclamacao", "!", ["Quien espera, se queda atrás!"])

    # Texto de FRA terminando em emoji ("🚀"): pula sem_ponto (não mudaria) e cai em "." e depois "!"
    cf1, rf1, tf1 = escolher_variacao_texto(["En seulement 28 jours. 🚀"], set(), set())
    assert (cf1, rf1, tf1) == ("ponto", ".", ["En seulement 28 jours. 🚀."])
    cf2, rf2, tf2 = escolher_variacao_texto(["En seulement 28 jours. 🚀"], set(), {rf1})
    assert (cf2, rf2, tf2) == ("exclamacao", "!", ["En seulement 28 jours. 🚀!"])

    # Destinos padrão de ING incluem as 5 Bids ativas
    assert len(BIDS_PADRAO["USD 02"]["ING"]) == 5


def test_montar_criativo_para_bid_troca_texto_link_e_limpa_image_url():
    criativo = {
        "object_story_spec": {
            "page_id": "990000000000019",
            "instagram_user_id": "99000000000000020",
            "video_data": {
                "video_id": "999",
                "image_hash": "hash123",
                "image_url": "https://fb.example/thumb.jpg",
                "call_to_action": {"type": "SEE_DETAILS", "value": {"link": "https://start.example.com/offer-ing"}},
            },
        },
        "asset_feed_spec": {
            "bodies": [{"text": "Start today."}, {"text": "Learn AI?"}],
            "titles": [{"text": "Master AI"}],
            "optimization_type": "DEGREES_OF_FREEDOM",
        },
        "degrees_of_freedom_spec": {"creative_features_spec": {"text_optimizations": {"enroll_status": "OPT_OUT"}}},
        "url_tags": "utm_source=fb",
    }
    payload, rotulo = montar_criativo_para_bid(
        criativo, nome_anuncio="ING-AD", textos_usados=set(), variacoes_usadas={"sem ponto"},
        link_destino="https://start.example.com/ing-eua",
    )
    assert rotulo == "."
    assert payload["object_story_spec"]["video_data"]["call_to_action"]["value"]["link"] == "https://start.example.com/ing-eua"
    assert "image_url" not in payload["object_story_spec"]["video_data"]
    assert payload["asset_feed_spec"]["bodies"] == [{"text": "Start today.."}, {"text": "Learn AI?."}]
    assert payload["degrees_of_freedom_spec"]["creative_features_spec"]["text_optimizations"]["enroll_status"] == "OPT_OUT"
    assert payload["url_tags"] == "utm_source=fb"
    # Não mutou o criativo original
    assert criativo["object_story_spec"]["video_data"]["call_to_action"]["value"]["link"] == "https://start.example.com/offer-ing"

    # Tracking specs remove referências ao dark post original e mantém o pixel
    limpo = _filtrar_tracking_specs([
        {"action.type": ["offsite_conversion"], "fb_pixel": ["990000000000026"]},
        {"action.type": ["post_engagement"], "page": ["1"], "post": ["2"]},
        {"action.type": ["link_click"], "post": ["2"], "post.wall": ["1"]},
    ])
    assert limpo == [{"action.type": ["offsite_conversion"], "fb_pixel": ["990000000000026"]}]
    assert aplicar_variacao_texto("Ola.", "sem_ponto") == "Ola"


def test_bid_e_lista():
    assert conj(50, vendas=6, valor=25, gasto=20).bom_para_bid
    assert not conj(50, vendas=5, valor=100, gasto=20).bom_para_bid
    assert not conj(50, vendas=6, valor=19.9, gasto=20).bom_para_bid
    assert not conj(50, vendas=2, valor=30, gasto=20).na_lista
    assert conj(50, vendas=3, valor=30, gasto=20).na_lista
    # Crivo do Bid (anúncio): 6+ vendas e ROAS >= 1,0
    assert Anuncio("A1", "AD", "ACTIVE", "ACTIVE", vendas=6, valor=60.0, gasto=60.0).bom_para_bid  # ROAS == 1,0 entra
    assert Anuncio("A1", "AD", "ACTIVE", "ACTIVE", vendas=6, valor=70.0, gasto=50.0).bom_para_bid
    assert Anuncio("A1", "AD", "ACTIVE", "ACTIVE", vendas=6, valor=47.4, gasto=0).bom_para_bid
    assert not Anuncio("A1", "AD", "ACTIVE", "ACTIVE", vendas=5, valor=100.0, gasto=10.0).bom_para_bid  # 5 vendas não entra
    assert not Anuncio("A1", "AD", "ACTIVE", "ACTIVE", vendas=6, valor=59.9, gasto=60.0).bom_para_bid  # ROAS < 1,0 não entra
    assert not Anuncio("A1", "AD", "ACTIVE", "ACTIVE", vendas=0, valor=0, gasto=3.0).bom_para_bid
    assert not Anuncio("A1", "AD", "ACTIVE", "DISAPPROVED", vendas=6, valor=90.0, gasto=20.0).ativo
    assert not Anuncio("A1", "AD", "PAUSED", "PAUSED", vendas=6, valor=90.0, gasto=20.0).ativo
    # Crivo pausa manual 72h (conjunto): 72h+, ativo, ROAS < 0,75
    assert not conj(71.9, vendas=2, valor=10, gasto=20).precisa_pausa_72h(AGORA)
    assert conj(72.0, vendas=2, valor=14.8, gasto=20).precisa_pausa_72h(AGORA)   # ROAS 0,74
    assert not conj(72.0, vendas=2, valor=15.0, gasto=20).precisa_pausa_72h(AGORA)  # ROAS 0,75 não pausa
    assert not conj(72.0, vendas=2, valor=10, gasto=20, status="PAUSED").precisa_pausa_72h(AGORA)
    assert not conj(72.0, vendas=2, valor=10, gasto=0).precisa_pausa_72h(AGORA)  # sem gasto não dispara


# ── a rodada, com falsos ──────────────────────────────────────────────────────────────────────────

class MetaFalsa:
    def __init__(self):
        self.campanhas_ = {"act_1": [{"id": "C1", "name": "Esp-Mundo-X-Senna tstauto"}]}
        self.conjuntos_ = []
        self.anuncios_ = []
        self.insights_ = []
        self.insights_anuncios_ = []
        self.insights_campanhas_: list[dict] = []
        self.status_anuncios_: list[dict] = []
        self.insights_diarios_: list[dict] = []
        self.chamadas: list[tuple] = []
        self.campanhas_destino: dict[str, str] = {
            "BID_VOL": "----BidRoas-Esp-Mundo-U-N-I-C-A VOLUME",
            "BID_VAL": "++----BidRoas-Esp-Mundo-U-N-I-C-A VALOR",
        }
        self.textos_destino: dict[str, set[str]] = {
            "BID_VOL": {"Texto principal do teste"},  # "sem ponto" já existe lá
            "BID_VAL": set(),
        }
        self.anuncios_completos: dict[str, dict] = {
            "AD1": {
                "id": "AD1", "name": "ESP-ANUNCIO", "account_id": "1", "conversion_domain": "start.example.com",
                "tracking_specs": [
                    {"action.type": ["offsite_conversion"], "fb_pixel": ["990000000000026"]},
                    {"action.type": ["post_engagement"], "page": ["990000000000025"], "post": ["1487"]},
                ],
                "creative": {
                    "id": "CR1",
                    "object_story_spec": {
                        "page_id": "990000000000025",
                        "instagram_user_id": "99000000000000020",
                        "video_data": {
                            "video_id": "V1", "image_hash": "H1", "image_url": "https://fb/thumb",
                            "call_to_action": {"type": "SEE_DETAILS",
                                               "value": {"link": "https://start.example.com/offer-esp"}},
                        },
                    },
                    "asset_feed_spec": {
                        "bodies": [{"text": "Texto principal do teste."}, {"text": "Segunda opção."}],
                        "titles": [{"text": "Título"}],
                        "optimization_type": "DEGREES_OF_FREEDOM",
                    },
                },
            }
        }
        self.falhar_copia = False
        self.falhar_renomear = False
        self.falhar_deletar = False
        self.campanhas_info: dict[str, dict] = {
            "CAMP_APOS_ESP": {"id": "CAMP_APOS_ESP", "name": "*******Esp-Mundo-Aposentados-MAE", "effective_status": "ACTIVE"},
            "CAMP_APOS_ING": {"id": "CAMP_APOS_ING", "name": "*******WW-Ing-Mundo-Aposentados-MAE", "effective_status": "ACTIVE"},
        }
        self.conjuntos_aposentados: dict[str, list[dict]] = {
            "CAMP_APOS_ESP": [
                {"id": "APOS_SET_1", "name": "WorldWide-Mundo-Esp-Vencedoras 2", "status": "ACTIVE",
                 "effective_status": "ACTIVE", "created_time": "2026-11-27T10:00:00+00:00"},
            ],
            "CAMP_APOS_ING": [
                {"id": "APOS_ING_1", "name": "Ing-Mundo - PODCAST — Cópia 4", "status": "ACTIVE",
                 "effective_status": "ACTIVE", "created_time": "2026-12-01T10:00:00+00:00"},
            ],
        }
        self.ativos_por_conjunto: dict[str, int] = {"APOS_SET_1": 12, "APOS_ING_1": 38}
        self.existentes_em_campanha: dict[tuple[str, str], dict] = {}
        self._seq_clone = 0

    def campanhas(self, act, tag):
        return self.campanhas_.get(act, [])

    def conjuntos(self, act, ids):
        return self.conjuntos_

    def anuncios(self, act, ids):
        return self.anuncios_

    def insights(self, act, ids):
        return self.insights_

    def insights_anuncios(self, act, ids):
        return self.insights_anuncios_

    def insights_campanhas(self, act, ids):
        return self.insights_campanhas_

    def status_anuncios(self, act, ad_ids):
        self.chamadas.append(("status_anuncios", act, list(ad_ids)))
        return [a for a in self.status_anuncios_ if str(a.get("id")) in set(ad_ids)]

    def insights_diarios_anuncios(self, act, ad_ids, *, desde=None, ate=None):
        self.chamadas.append(("insights_diarios", act, list(ad_ids), desde, ate))
        alvo = set(ad_ids)
        return [r for r in self.insights_diarios_ if str(r.get("ad_id")) in alvo]

    def conjunto(self, adset_id):
        for s in self.conjuntos_:
            if str(s.get("id")) == str(adset_id):
                return {"id": s["id"], "name": s.get("name"), "effective_status": s.get("effective_status", "ACTIVE")}
        return {"id": adset_id, "name": f"conj {adset_id}",
                "campaign": {"name": self.campanhas_destino.get(adset_id, f"BidRoas {adset_id}")}}

    def anuncio_completo(self, ad_id):
        if ad_id not in self.anuncios_completos:
            raise ErroDaMeta(f"Meta: anúncio {ad_id} não encontrado")
        return self.anuncios_completos[ad_id]

    def textos_no_conjunto(self, adset_id, nome):
        return set(self.textos_destino.get(adset_id, set()))

    def tirar_trava(self, adset_id):
        self.chamadas.append(("tirar_trava", adset_id))

    def pausar(self, adset_id):
        self.chamadas.append(("pausar", adset_id))

    def pausar_campanha(self, campaign_id):
        self.chamadas.append(("pausar_campanha", campaign_id))

    def deletar_anuncio(self, ad_id):
        if self.falhar_deletar:
            raise ErroDaMeta("Meta: erro temporário ao deletar")
        self.chamadas.append(("deletar_anuncio", ad_id))

    def campanha(self, campaign_id):
        return self.campanhas_info.get(campaign_id, {"id": campaign_id, "name": f"Camp {campaign_id}"})

    def conjuntos_da_campanha(self, campaign_id):
        return list(self.conjuntos_aposentados.get(campaign_id, []))

    def contar_anuncios_ativos_no_conjunto(self, adset_id):
        return self.ativos_por_conjunto.get(adset_id, 0)

    def anuncio_existente_na_campanha(self, campaign_id, nome):
        return self.existentes_em_campanha.get((campaign_id, nome))

    def clonar_conjunto(self, adset_id, campaign_id, novo_nome):
        self._seq_clone += 1
        novo_id = f"CLONE_{self._seq_clone}"
        self.chamadas.append(("clonar_conjunto", adset_id, campaign_id, novo_nome))
        self.conjuntos_aposentados.setdefault(campaign_id, []).append({
            "id": novo_id, "name": novo_nome, "status": "ACTIVE",
            "effective_status": "ACTIVE", "created_time": "2026-12-10T10:00:00+00:00",
        })
        self.ativos_por_conjunto[novo_id] = 0
        return novo_id

    def renomear_conjunto(self, adset_id, nome):
        if self.falhar_renomear:
            raise ErroDaMeta("Meta: sem permissão para renomear")
        self.chamadas.append(("renomear_conjunto", adset_id, nome))
        for s in self.conjuntos_:
            if str(s.get("id")) == str(adset_id):
                s["name"] = nome

    def criar_anuncio_no_bid(self, account_id, destino, nome, payload_criativo, *,
                             tracking_specs=None, conversion_domain=None):
        if self.falhar_copia:
            raise ErroDaMeta("Meta: não deu")
        self.chamadas.append(("criar_bid", account_id, destino, nome, payload_criativo, tracking_specs, conversion_domain))
        bodies = ((payload_criativo.get("asset_feed_spec") or {}).get("bodies") or [])
        if bodies:
            self.textos_destino.setdefault(destino, set()).add(bodies[0]["text"])
        return f"NOVO-{destino}"


class PainelFalso:
    def __init__(self):
        self.acoes: list[dict] = []
        self.conjuntos: list[dict] = []
        self.campanhas: dict[str, dict] = {}
        self.pausas: list[dict] = []
        self.aposentados: list[dict] = []
        self.bids: list[dict] = []
        self.bids_diario: dict[tuple[str, str], dict] = {}
        self.relatorios: dict = {}
        self.estados: list[dict] = []

    def acoes_feitas(self, simulado):
        return {(a["adset_id"], a["acao"]) for a in self.acoes if a["simulado"] == simulado}

    def gravar_acao(self, linha):
        if (linha["adset_id"], linha["acao"]) not in self.acoes_feitas(linha["simulado"]):
            self.acoes.append(linha)

    def acoes_desde(self, desde, simulado):
        return [a for a in self.acoes if a["simulado"] == simulado]

    def gravar_conjuntos(self, linhas):
        self.conjuntos = linhas

    def atualizar_nome_conjunto(self, adset_id, nome):
        for c in self.conjuntos:
            if c.get("adset_id") == adset_id:
                c["adset_nome"] = nome

    def marcar_conjunto_pausado(self, adset_id):
        for c in self.conjuntos:
            if c.get("adset_id") == adset_id:
                c["status"] = "PAUSED"
                c["efetivo"] = "PAUSED"

    def marcar_conjuntos_campanha_pausada(self, campanha_id):
        for c in self.conjuntos:
            if c.get("campanha_id") == campanha_id and c.get("status") == "ACTIVE":
                c["efetivo"] = "CAMPAIGN_PAUSED"

    def bids_aguardando(self):
        return {b["origem_ad_id"]: b.get("conta") or "" for b in self.bids if b["status"] == "aguardando"}

    def ads_aguardando(self):
        return set(self.bids_aguardando().keys())

    def bids_por_origem(self, ad_ids):
        return {(b["origem_ad_id"], b["destino_adset_id"]) for b in self.bids if b["origem_ad_id"] in ad_ids}

    def atualizar_bids_aguardando(self, ad_id, numeros):
        for b in self.bids:
            if b["origem_ad_id"] == ad_id and b["status"] == "aguardando":
                b.update(numeros)

    def remover_bids_aguardando(self, ad_id):
        self.bids = [b for b in self.bids if not (b["origem_ad_id"] == ad_id and b["status"] == "aguardando")]

    def gravar_bids(self, linhas):
        for i, l in enumerate(linhas):
            self.bids.append({**l, "id": f"B{len(self.bids) + 1}"})

    def bids_copiados(self):
        return [b for b in self.bids if b.get("status") == "copiado" and b.get("novo_ad_id")]

    def gravar_bids_diario(self, linhas):
        for l in linhas:
            self.bids_diario[(l["ad_id"], l["dia"])] = l

    def totais_bids_diario(self, ad_ids):
        alvo = set(ad_ids)
        saida = {}
        for (aid, _), r in self.bids_diario.items():
            if aid not in alvo:
                continue
            acc = saida.setdefault(aid, {"gasto": 0.0, "impressoes": 0, "cliques": 0, "vendas": 0.0})
            acc["gasto"] += float(r.get("gasto") or 0)
            acc["impressoes"] += int(r.get("impressoes") or 0)
            acc["cliques"] += int(r.get("cliques") or 0)
            acc["vendas"] += float(r.get("vendas") or 0)
        return saida

    def atualizar_status_bids(self, atualizacoes):
        por_id = {u["novo_ad_id"]: u for u in atualizacoes}
        for b in self.bids:
            u = por_id.get(b.get("novo_ad_id"))
            if u and b.get("status") == "copiado":
                b["bid_status"] = u["bid_status"]
                b["bid_efetivo"] = u["bid_efetivo"]
                b["bid_visto_em"] = u["bid_visto_em"]

    def bids_aceitos(self):
        return [b for b in self.bids if b["status"] == "aceito"]

    def pegar_bid(self, bid_id):
        b = next(b for b in self.bids if b["id"] == bid_id)
        if b["status"] != "aceito":
            return False
        b["status"] = "executando"
        return True

    def variacoes_ja_usadas(self, origem_ad_id):
        return {v for b in self.bids if b["origem_ad_id"] == origem_ad_id and b["status"] == "copiado"
                and (v := _extrair_variacao_do_detalhe(b.get("detalhe")))}

    def fechar_bid(self, bid_id, campos):
        next(b for b in self.bids if b["id"] == bid_id).update(campos)

    def bids_recentes(self, desde):
        return list(self.bids)

    def campanhas_salvas(self):
        return list(self.campanhas.values())

    def gravar_campanhas(self, linhas):
        for l in linhas:
            self.campanhas[l["campanha_id"]] = dict(l)

    def marcar_campanha_inativa(self, campanha_id, agora):
        if campanha_id in self.campanhas:
            self.campanhas[campanha_id]["status"] = "PAUSED"
            self.campanhas[campanha_id]["efetivo"] = "PAUSED"
            self.campanhas[campanha_id]["visto_em"] = agora.isoformat()

    def pausas_aguardando(self):
        return [dict(p) for p in self.pausas if p["status"] == "aguardando"]

    def pausas_existentes(self, alvo_ids):
        alvo = set(alvo_ids)
        return {(p["tipo"], p["alvo_id"]) for p in self.pausas if p["alvo_id"] in alvo}

    def atualizar_pausa_aguardando(self, pausa_id, campos):
        for p in self.pausas:
            if p["id"] == pausa_id and p["status"] == "aguardando":
                p.update(campos)

    def remover_pausa_aguardando(self, pausa_id):
        self.pausas = [p for p in self.pausas if not (p["id"] == pausa_id and p["status"] == "aguardando")]

    def remover_pausas_aguardando_da_campanha(self, campanha_id):
        self.pausas = [p for p in self.pausas if not (p["campanha_id"] == campanha_id and p["status"] == "aguardando")]

    def gravar_pausas(self, linhas):
        if linhas:
            chaves = set(linhas[0].keys())
            for l in linhas[1:]:
                assert set(l.keys()) == chaves, "PGRST102: All object keys must match"
        existentes = {(p["tipo"], p["alvo_id"]) for p in self.pausas}
        for l in linhas:
            if (l["tipo"], l["alvo_id"]) not in existentes:
                self.pausas.append({**l, "id": f"P{len(self.pausas) + 1}"})
                existentes.add((l["tipo"], l["alvo_id"]))

    def pausas_aceitas(self):
        return [p for p in self.pausas if p["status"] == "aceito"]

    def pegar_pausa(self, pausa_id):
        p = next(p for p in self.pausas if p["id"] == pausa_id)
        if p["status"] != "aceito":
            return False
        p["status"] = "executando"
        return True

    def fechar_pausa(self, pausa_id, campos):
        next(p for p in self.pausas if p["id"] == pausa_id).update(campos)

    def pausas_recentes(self, desde):
        return list(self.pausas)

    def aposentados_aguardando(self):
        return [dict(a) for a in self.aposentados if a["status"] == "aguardando"]

    def aposentados_existentes(self, bid_ids):
        alvo = set(bid_ids)
        return {str(a["bid_id"]) for a in self.aposentados if str(a["bid_id"]) in alvo}

    def atualizar_aposentado_aguardando(self, apos_id, campos):
        for a in self.aposentados:
            if a["id"] == apos_id and a["status"] == "aguardando":
                a.update(campos)

    def remover_aposentado_aguardando(self, apos_id):
        self.aposentados = [a for a in self.aposentados if not (a["id"] == apos_id and a["status"] == "aguardando")]

    def gravar_aposentados(self, linhas):
        existentes = {str(a["bid_id"]) for a in self.aposentados}
        for l in linhas:
            if str(l["bid_id"]) not in existentes:
                self.aposentados.append({**l, "id": f"A{len(self.aposentados) + 1}", "status": "aguardando"})
                existentes.add(str(l["bid_id"]))

    def aposentados_aceitos(self):
        return [a for a in self.aposentados if a["status"] == "aceito"]

    def pegar_aposentado(self, apos_id):
        a = next(a for a in self.aposentados if a["id"] == apos_id)
        if a["status"] != "aceito":
            return False
        a["status"] = "executando"
        return True

    def fechar_aposentado(self, apos_id, campos):
        next(a for a in self.aposentados if a["id"] == apos_id).update(campos)

    def aposentado_ja_criado(self, origem_ad_id, destino_campanha_id):
        for a in self.aposentados:
            if (a.get("origem_ad_id") == origem_ad_id and a.get("destino_campanha_id") == destino_campanha_id
                    and a.get("aposentado_ad_id")):
                return a
        return None

    def aposentados_recentes(self, desde):
        return list(self.aposentados)

    def relatorio_enviado(self, dia):
        return dia in self.relatorios and not self.relatorios[dia]["erro"]

    def gravar_relatorio(self, dia, texto, fila, erro):
        self.relatorios[dia] = {"texto": texto, "fila": fila, "erro": erro}

    def estado(self, agora, *, erro, cursor=None):
        self.estados.append({"erro": erro, "cursor": cursor})


class ClickupFalso:
    def __init__(self):
        self.avisos: list[tuple] = []

    def avisar_grupo(self, grupo, texto, chave):
        self.avisos.append((grupo, texto, chave))
        return "FILA1"


def _cenario(simular=True, executar_bids=None):
    meta, painel, clickup = MetaFalsa(), PainelFalso(), ClickupFalso()
    criado = lambda h: (AGORA - timedelta(hours=h)).isoformat()  # noqa: E731
    meta.conjuntos_ = [
        {"id": "S24", "name": "SEM VENDA 30H", "campaign_id": "C1", "status": "ACTIVE", "effective_status": "ACTIVE",
         "created_time": criado(30), "daily_min_spend_target": "2000"},
        {"id": "S48", "name": "SEM VENDA 50H", "campaign_id": "C1", "status": "ACTIVE", "effective_status": "ACTIVE",
         "created_time": criado(50), "daily_min_spend_target": "2000"},
        {"id": "BOM", "name": "BOM 50H", "campaign_id": "C1", "status": "ACTIVE", "effective_status": "ACTIVE",
         "created_time": criado(50), "daily_min_spend_target": "2000"},
    ]
    meta.anuncios_ = [
        {"id": "AD1", "name": "ESP-ANUNCIO", "adset_id": "BOM", "status": "ACTIVE", "effective_status": "ACTIVE"},
        {"id": "AD2", "name": "ESP-PAUSADO", "adset_id": "BOM", "status": "PAUSED", "effective_status": "PAUSED"},
        {"id": "AD3", "name": "ESP-SEM-VENDA", "adset_id": "BOM", "status": "ACTIVE", "effective_status": "ACTIVE"},
        {"id": "AD4", "name": "ESP-ROAS-BAIXO", "adset_id": "BOM", "status": "ACTIVE", "effective_status": "ACTIVE"},
        {"id": "AD5", "name": "ESP-REPROVADO", "adset_id": "BOM", "status": "ACTIVE", "effective_status": "DISAPPROVED"},
    ]
    meta.insights_ = [{"adset_id": "BOM", "spend": "40", "actions": [{"action_type": "purchase", "value": "3"}],
                       "action_values": [{"action_type": "purchase", "value": "90"}]},
                      {"adset_id": "S48", "spend": "45"}]
    meta.insights_anuncios_ = [
        {"ad_id": "AD1", "adset_id": "BOM", "spend": "10", "actions": [{"action_type": "purchase", "value": "6"}],
         "action_values": [{"action_type": "purchase", "value": "82.1"}]},
        {"ad_id": "AD2", "adset_id": "BOM", "spend": "2", "actions": [{"action_type": "purchase", "value": "6"}],
         "action_values": [{"action_type": "purchase", "value": "47.4"}]},
        {"ad_id": "AD3", "adset_id": "BOM", "spend": "18"},
        {"ad_id": "AD4", "adset_id": "BOM", "spend": "60", "actions": [{"action_type": "purchase", "value": "6"}],
         "action_values": [{"action_type": "purchase", "value": "47.4"}]},
        {"ad_id": "AD5", "adset_id": "BOM", "spend": "1", "actions": [{"action_type": "purchase", "value": "6"}],
         "action_values": [{"action_type": "purchase", "value": "47.4"}]},
    ]
    t = AutomacaoTestes(meta, painel, clickup, {"USD 01": "act_1"}, bids=BIDS,
                        aposentados={"USD 01": {"ESP": "CAMP_APOS_ESP"}, "USD 02": {"ING": "CAMP_APOS_ING"}},
                        simular=simular, executar_bids=executar_bids, agora=lambda: AGORA)
    return t, meta, painel, clickup


def test_simulacao_registra_mas_nao_mexe_na_meta():
    t, meta, painel, clickup = _cenario(simular=True)
    r = t.analisar()
    assert {(a["adset_id"], a["acao"]) for a in r.acoes} == {
        ("S24", "tirar_trava_24h"), ("S48", "pausar_48h"), ("BOM", "tirar_trava_48h")}
    assert meta.chamadas == [] and all(a["simulado"] for a in painel.acoes)
    # propostas: só o anúncio ligado que bateu 6+ vendas e ROAS >= 1,0, com as métricas do próprio anúncio
    assert sorted((b["origem_ad_id"], b["destino_rotulo"]) for b in painel.bids) == [("AD1", "VALOR"), ("AD1", "VOLUME")]
    assert all(b["vendas"] == 6 and b["gasto"] == 10 and b["roas"] == 8.21 for b in painel.bids)
    [(grupo, texto, chave)] = clickup.avisos
    assert grupo == "990000000000000018@g.us" and chave == "tstauto-relatorio-2026-12-02"
    assert "SIMULAÇÃO" in texto and "Pausados (48h sem venda): 1" in texto and "3+ vendas com ROAS 1+" in texto
    assert "Aguardando aprovação: 1 anúncio(s)" in texto and "ESP-ANUNCIO" in texto
    # de novo: nada se repete e o relatório do dia não sai duas vezes
    r2 = t.analisar()
    assert r2.acoes == [] and len(painel.bids) == 2 and len(clickup.avisos) == 1
    # aceito na simulação: não copia
    painel.bids[0]["status"] = "aceito"
    assert t.executar_aceitos() == 0 and painel.bids[0]["status"] == "aceito"


def test_agindo_tira_trava_pausa_e_copia_com_texto_variado_e_link_da_campanha():
    t, meta, painel, _ = _cenario(simular=False)
    meta.campanhas_destino["BID_VAL"] = "--US--BidRoas-Ing-USA-U-N-I-C-A https://start.example.com/ing-eua VALOR"
    t.analisar()
    assert sorted(meta.chamadas) == [("pausar", "S48"), ("tirar_trava", "BOM"), ("tirar_trava", "S24")]
    assert t.executar_aceitos() == 0  # ninguém aceitou ainda
    for b in painel.bids:
        b["status"] = "aceito"
    assert t.executar_aceitos() == 2
    criados = {c[2]: c for c in meta.chamadas if c[0] == "criar_bid"}
    # Nome do anúncio permanece idêntico ao original nos dois destinos
    assert criados["BID_VOL"][3] == "ESP-ANUNCIO" and criados["BID_VAL"][3] == "ESP-ANUNCIO"
    # No BID_VOL já existia o texto "sem ponto", então pula para "."; no BID_VAL usa "sem ponto"
    txt_vol = criados["BID_VOL"][4]["asset_feed_spec"]["bodies"][0]["text"]
    txt_val = criados["BID_VAL"][4]["asset_feed_spec"]["bodies"][0]["text"]
    assert txt_vol == "Texto principal do teste.." and txt_val == "Texto principal do teste"
    assert txt_vol != txt_val
    # Link da campanha destino só substitui onde a campanha trouxe URL no nome
    link_vol = criados["BID_VOL"][4]["object_story_spec"]["video_data"]["call_to_action"]["value"]["link"]
    link_val = criados["BID_VAL"][4]["object_story_spec"]["video_data"]["call_to_action"]["value"]["link"]
    assert link_vol == "https://start.example.com/offer-esp"
    assert link_val == "https://start.example.com/ing-eua"
    assert all(b["status"] == "copiado" and b["novo_ad_id"] and b["novo_nome"] == "ESP-ANUNCIO" for b in painel.bids)
    detalhes = {b["destino_adset_id"]: b["detalhe"] for b in painel.bids}
    assert detalhes["BID_VOL"] == "texto: ."
    assert detalhes["BID_VAL"] == "texto: sem ponto · link: https://start.example.com/ing-eua"
    # Conjunto original renomeado uma única vez com ` BYD` na Meta e atualizado em tstauto_conjuntos
    renomeacoes = [c for c in meta.chamadas if c[0] == "renomear_conjunto"]
    assert renomeacoes == [("renomear_conjunto", "BOM", "BOM 50H BYD")]
    assert next(c for c in painel.conjuntos if c["adset_id"] == "BOM")["adset_nome"] == "BOM 50H BYD"


def test_nome_conjunto_com_bid():
    assert nome_conjunto_com_bid("O-PAPAGAIO-VELHO-CASSIANOFARIA") == "O-PAPAGAIO-VELHO-CASSIANOFARIA BYD"
    assert nome_conjunto_com_bid("  NOME_CONJUNTO  ") == "NOME_CONJUNTO BYD"
    assert nome_conjunto_com_bid("ELA-AINDA-CONTA-NOS-DEDOS-TONICARVALHO BYD") == "ELA-AINDA-CONTA-NOS-DEDOS-TONICARVALHO BYD"
    assert nome_conjunto_com_bid("CONJ byd") == "CONJ byd"
    assert nome_conjunto_com_bid("CONJ_BYD") == "CONJ_BYD"
    assert nome_conjunto_com_bid("CONJ-BYD") == "CONJ-BYD"
    assert nome_conjunto_com_bid("CONJ - BYD") == "CONJ - BYD"
    assert nome_conjunto_com_bid("O-PAPAGAIO-VELHO-CASSIANOFARIA_BID") == "O-PAPAGAIO-VELHO-CASSIANOFARIA BYD"
    assert nome_conjunto_com_bid("CONJ_bid") == "CONJ BYD"
    assert nome_conjunto_com_bid("CONJ - BID") == "CONJ BYD"
    assert nome_conjunto_com_bid("CONJ BYD_BID") == "CONJ BYD"
    assert nome_conjunto_com_bid("A-FOTO-DA-GELADEIRA-ANIMACAO-3D-EMERSONSOUZA_BID BYD") == (
        "A-FOTO-DA-GELADEIRA-ANIMACAO-3D-EMERSONSOUZA BYD"
    )
    assert nome_conjunto_com_bid("CONJ_BID_BID") == "CONJ BYD"
    assert nome_conjunto_com_bid("O-FORBID") == "O-FORBID BYD"
    assert nome_conjunto_com_bid("O-ABYD") == "O-ABYD BYD"
    assert nome_conjunto_com_bid("") == ""
    assert nome_conjunto_com_bid(None) == ""


def test_meta_renomear_conjunto_envia_post_com_name():
    pedidos = []

    class ClienteMetaFalso:
        def _pedir(self, metodo, caminho, **kw):
            pedidos.append((metodo, caminho, kw))
            return {"success": True}

    MetaTestes(ClienteMetaFalso()).renomear_conjunto("990000000000000007", "A-CAIXA BYD")
    assert pedidos == [("POST", "990000000000000007", {"data": {"name": "A-CAIXA BYD"}})]


def test_renomear_conjunto_nao_duplica_e_erro_nao_falha_bid():
    t, meta, painel, _ = _cenario(simular=False)
    t.analisar()

    # Se renomear falhar na Meta, o anúncio copiado continua marcado como `copiado` (nunca `erro`),
    # e a próxima cópia do lote tenta renomear de novo.
    meta.falhar_renomear = True
    painel.bids[0]["status"] = "aceito"
    assert t.executar_aceitos() == 1
    assert painel.bids[0]["status"] == "copiado" and painel.bids[0]["novo_ad_id"]
    assert not any(c[0] == "renomear_conjunto" for c in meta.chamadas)

    # Na segunda cópia, renomeação volta a funcionar e aplica ` BYD` uma única vez.
    meta.falhar_renomear = False
    painel.bids[1]["status"] = "aceito"
    assert t.executar_aceitos() == 1
    assert [c for c in meta.chamadas if c[0] == "renomear_conjunto"] == [("renomear_conjunto", "BOM", "BOM 50H BYD")]

    # Se outro gancho do mesmo conjunto subir depois (já com ` BYD` na Meta), não chama renomear de novo.
    meta.chamadas.clear()
    painel.bids.append({**painel.bids[0], "id": "B99", "destino_adset_id": "BID_EXTRA", "status": "aceito",
                        "novo_ad_id": None})
    assert t.executar_aceitos() == 1
    assert not any(c[0] == "renomear_conjunto" for c in meta.chamadas)


def test_renomear_conjunto_ignora_conjunto_deletado():
    t, meta, painel, _ = _cenario(simular=False)
    t.analisar()
    next(s for s in meta.conjuntos_ if s["id"] == "BOM")["effective_status"] = "DELETED"
    painel.bids[0]["status"] = "aceito"
    assert t.executar_aceitos() == 1
    assert painel.bids[0]["status"] == "copiado"
    assert not any(c[0] == "renomear_conjunto" for c in meta.chamadas)


def test_executar_bids_pode_ficar_ativo_com_travas_em_simulacao():
    t, meta, painel, clickup = _cenario(simular=True, executar_bids=True)
    t.analisar()
    # Travas/pausas continuam em simulação (nenhuma chamada tirar_trava/pausar na Meta)
    assert meta.chamadas == [] and all(a["simulado"] for a in painel.acoes)
    assert "cópia de bids aprovados ativa" in clickup.avisos[0][1]
    # Mas o bid aprovado na dash sobe de verdade
    painel.bids[0]["status"] = "aceito"
    assert t.executar_aceitos() == 1
    assert any(c[0] == "criar_bid" for c in meta.chamadas)
    assert painel.bids[0]["status"] == "copiado"


def test_copia_com_erro_fica_registrada():
    t, meta, painel, _ = _cenario(simular=False)
    t.analisar()
    meta.falhar_copia = True
    painel.bids[0]["status"] = "aceito"
    t.executar_aceitos()
    assert painel.bids[0]["status"] == "erro" and "não deu" in painel.bids[0]["detalhe"]
    assert not any(c[0] == "renomear_conjunto" for c in meta.chamadas)


def test_teto_de_acoes_adia_o_resto():
    t, meta, painel, _ = _cenario(simular=False)
    t.max_acoes = 1
    r = t.analisar()
    assert len(r.acoes) == 1 and r.adiadas == 2
    assert len(t.analisar().acoes) == 1  # a próxima rodada pega mais uma


def test_sem_destino_de_bid_so_relata():
    t, meta, painel, clickup = _cenario()
    t.bids = {}
    r = t.analisar()
    assert painel.bids == [] and [(c.adset_id, ad.ad_id) for c, ad in r.sem_destino] == [("BOM", "AD1")]
    assert "sem conjunto de bid configurado" in clickup.avisos[0][1] and "ESP-ANUNCIO" in clickup.avisos[0][1]


def test_so_anuncio_que_vendeu_vai_para_bid_mesmo_se_conjunto_tiver_roas_baixo():
    # Conjunto com 5 variações onde 4 gastaram US$ 80 sem vender (ROAS do conjunto 0,68),
    # mas 1 variação (C1G3) fez 6 vendas gastando US$ 20 (ROAS 3,40). Só o C1G3 vai para o bid.
    t, meta, painel, _ = _cenario(simular=True)
    meta.conjuntos_ = [
        {"id": "PAP", "name": "O-PAPAGAIO-VELHO", "campaign_id": "C1", "status": "ACTIVE",
         "effective_status": "ACTIVE", "created_time": (AGORA - timedelta(hours=10)).isoformat(),
         "daily_min_spend_target": "2000"},
    ]
    meta.anuncios_ = [
        {"id": f"G{i}", "name": f"ESP-PAPAGAIO-C1G{i}", "adset_id": "PAP", "status": "ACTIVE",
         "effective_status": "ACTIVE"} for i in range(1, 6)
    ]
    meta.insights_ = [{"adset_id": "PAP", "spend": "100.00", "actions": [{"action_type": "purchase", "value": "6"}],
                       "action_values": [{"action_type": "purchase", "value": "68.0"}]}]
    meta.insights_anuncios_ = [
        {"ad_id": "G1", "adset_id": "PAP", "spend": "30.00"},
        {"ad_id": "G2", "adset_id": "PAP", "spend": "25.00"},
        {"ad_id": "G3", "adset_id": "PAP", "spend": "20.00", "actions": [{"action_type": "purchase", "value": "6"}],
         "action_values": [{"action_type": "purchase", "value": "68.0"}]},
        {"ad_id": "G4", "adset_id": "PAP", "spend": "25.00", "actions": [{"action_type": "purchase", "value": "5"}],
         "action_values": [{"action_type": "purchase", "value": "50.0"}]},  # 5 vendas não bate o crivo de 6+
        # G5 nem aparece nos insights (gasto 0, vendas 0)
    ]
    t.analisar(com_relatorio=False)
    assert sorted((b["origem_ad_id"], b["destino_rotulo"]) for b in painel.bids) == [("G3", "VALOR"), ("G3", "VOLUME")]
    assert all(b["vendas"] == 6 and b["gasto"] == 20.0 and round(b["roas"], 2) == 3.40 for b in painel.bids)


def test_atualiza_aguardando_remove_se_roas_cair_e_repropoe_se_voltar():
    t, meta, painel, _ = _cenario(simular=True)
    t.analisar(com_relatorio=False)
    assert all(b["gasto"] == 10 and b["roas"] == 8.21 for b in painel.bids)

    # ROAS exatamente 1,00 com 6 vendas ainda fica na fila e atualiza métricas.
    meta.insights_anuncios_[0]["spend"] = "82.1"
    t.analisar(com_relatorio=False)
    assert len(painel.bids) == 2
    assert all(b["gasto"] == 82.1 and b["roas"] == 1.0 for b in painel.bids)

    # Gestor já aceitou/copiou um destino (VOLUME) e deixou o outro (VALOR) aguardando.
    vol = next(b for b in painel.bids if b["destino_rotulo"] == "VOLUME")
    vol["status"] = "copiado"

    # ROAS cai abaixo de 1,00: remove só a proposta aguardando (mantém a copiada).
    meta.insights_anuncios_[0]["spend"] = "90.0"
    t.analisar(com_relatorio=False)
    assert [(b["destino_rotulo"], b["status"]) for b in painel.bids] == [("VOLUME", "copiado")]

    # Nova venda faz o ROAS voltar >= 1,00: repropõe apenas o destino faltante (VALOR).
    meta.insights_anuncios_[0]["actions"] = [{"action_type": "purchase", "value": "7"}]
    meta.insights_anuncios_[0]["action_values"] = [{"action_type": "purchase", "value": "120"}]
    t.analisar(com_relatorio=False)
    assert sorted((b["destino_rotulo"], b["status"]) for b in painel.bids) == [
        ("VALOR", "aguardando"), ("VOLUME", "copiado"),
    ]

    # Se o anúncio for pausado enquanto aguardando, a proposta aguardando também sai da fila.
    meta.anuncios_[0]["status"] = "PAUSED"
    meta.anuncios_[0]["effective_status"] = "PAUSED"
    t.analisar(com_relatorio=False)
    assert [(b["destino_rotulo"], b["status"]) for b in painel.bids] == [("VOLUME", "copiado")]


def test_erro_de_leitura_na_meta_nao_remove_propostas_aguardando():
    t, meta, painel, _ = _cenario(simular=True)
    t.analisar(com_relatorio=False)
    assert len(painel.bids) == 2
    # Rate limit temporário na leitura da conta não pode apagar o que está aguardando aprovação.
    meta.campanhas = lambda act, tag: (_ for _ in ()).throw(LimiteDaMeta("Meta: 17/2446079"))
    r = t.analisar(com_relatorio=False)
    assert len(r.erros) == 1 and len(painel.bids) == 2


def test_relatorio_so_a_partir_das_9h():
    t, _, _, clickup = _cenario()
    t._agora = lambda: datetime(2026, 12, 2, 11, 0, tzinfo=timezone.utc)  # 08:00 em Brasília
    t.analisar()
    assert clickup.avisos == []


def test_relatorio_sem_campanhas():
    texto = texto_do_relatorio(AGORA, [], [], [], simular=False, sem_destino=[])
    assert "Nenhuma campanha ativa" in texto and "SIMULAÇÃO" not in texto


def test_linha_diaria_do_bid_extrai_video_link_checkout_e_vendas_sem_duplicar():
    row = {
        "ad_id": "999",
        "date_start": "2026-12-02",
        "spend": "24.835",
        "impressions": "5909",
        "clicks": "423",
        "inline_link_clicks": "204",
        "actions": [
            {"action_type": "video_view", "value": "3176"},
            {"action_type": "initiate_checkout", "value": "27"},
            {"action_type": "omni_initiated_checkout", "value": "27"},
            {"action_type": "offsite_conversion.fb_pixel_initiate_checkout", "value": "27"},
            {"action_type": "purchase", "value": "2"},
            {"action_type": "omni_purchase", "value": "2"},
        ],
        "action_values": [
            {"action_type": "purchase", "value": "27.8"},
            {"action_type": "omni_purchase", "value": "27.8"},
        ],
        "video_thruplay_watched_actions": [{"action_type": "video_view", "value": "1662"}],
    }
    assert checkouts(row["actions"]) == 27
    assert views_3s(row["actions"]) == 3176
    assert thru_plays(row["video_thruplay_watched_actions"]) == 1662
    linha = linha_diaria_do_bid(row, AGORA)
    assert linha == {
        "ad_id": "999",
        "dia": "2026-12-02",
        "gasto": 24.84,
        "impressoes": 5909,
        "cliques": 423,
        "cliques_link": 204,
        "views_3s": 3176,
        "thru_plays": 1662,
        "checkouts": 27,
        "vendas": 2.0,
        "valor": 27.8,
        "visto_em": AGORA.isoformat(),
    }
    assert linha_diaria_do_bid({"ad_id": "", "date_start": "2026-12-02"}, AGORA) is None


def test_atualizar_metricas_bids_coleta_diario_status_e_janela_recente():
    t, meta, painel, _ = _cenario(simular=False)
    painel.bids = [
        # 1. Nunca medido -> lê maximum
        {"id": "B1", "conta": "USD 01", "origem_ad_id": "O1", "destino_adset_id": "D1",
         "status": "copiado", "novo_ad_id": "NEW1",
         "executado_em": (AGORA - timedelta(days=1)).isoformat()},
        # 2. Já medido e ativo -> lê janela recente (desde/ate)
        {"id": "B2", "conta": "USD 01", "origem_ad_id": "O2", "destino_adset_id": "D1",
         "status": "copiado", "novo_ad_id": "NEW2",
         "bid_status": "ACTIVE", "bid_efetivo": "ACTIVE",
         "bid_visto_em": (AGORA - timedelta(hours=1)).isoformat(),
         "executado_em": (AGORA - timedelta(days=2)).isoformat()},
        # 3. Pausado antigo já medido -> não pede insights
        {"id": "B3", "conta": "USD 01", "origem_ad_id": "O3", "destino_adset_id": "D1",
         "status": "copiado", "novo_ad_id": "NEW3",
         "bid_status": "PAUSED", "bid_efetivo": "PAUSED",
         "bid_visto_em": (AGORA - timedelta(hours=1)).isoformat(),
         "executado_em": (AGORA - timedelta(days=20)).isoformat()},
        # 4. Sumiu da Meta -> marcado como DELETED
        {"id": "B4", "conta": "USD 01", "origem_ad_id": "O4", "destino_adset_id": "D1",
         "status": "copiado", "novo_ad_id": "NEW4",
         "bid_status": "ACTIVE", "bid_efetivo": "ACTIVE",
         "bid_visto_em": (AGORA - timedelta(hours=1)).isoformat(),
         "executado_em": (AGORA - timedelta(days=3)).isoformat()},
    ]
    meta.status_anuncios_ = [
        {"id": "NEW1", "status": "ACTIVE", "effective_status": "ACTIVE"},
        {"id": "NEW2", "status": "ACTIVE", "effective_status": "DISAPPROVED"},
        {"id": "NEW3", "status": "PAUSED", "effective_status": "PAUSED"},
    ]
    meta.insights_diarios_ = [
        {"ad_id": "NEW1", "date_start": "2026-12-01", "spend": "10", "impressions": "1000", "clicks": "80",
         "inline_link_clicks": "60", "actions": [{"action_type": "video_view", "value": "500"}, {"action_type": "purchase", "value": "1"}],
         "action_values": [{"action_type": "purchase", "value": "15.9"}],
         "video_thruplay_watched_actions": [{"action_type": "video_view", "value": "250"}]},
        {"ad_id": "NEW2", "date_start": "2026-12-02", "spend": "5", "impressions": "500", "clicks": "20",
         "inline_link_clicks": "10"},
    ]
    r = t.analisar(com_relatorio=False)
    assert r.bids_medidos == 4
    assert ("NEW1", "2026-12-01") in painel.bids_diario
    assert painel.bids_diario[("NEW1", "2026-12-01")]["views_3s"] == 500
    assert painel.bids_diario[("NEW1", "2026-12-01")]["thru_plays"] == 250
    assert painel.bids_diario[("NEW1", "2026-12-01")]["cliques_link"] == 60
    assert ("NEW2", "2026-12-02") in painel.bids_diario

    por_id = {b["novo_ad_id"]: b for b in painel.bids if b.get("novo_ad_id")}
    assert (por_id["NEW1"]["bid_status"], por_id["NEW1"]["bid_efetivo"]) == ("ACTIVE", "ACTIVE")
    assert (por_id["NEW2"]["bid_status"], por_id["NEW2"]["bid_efetivo"]) == ("ACTIVE", "DISAPPROVED")
    assert (por_id["NEW4"]["bid_status"], por_id["NEW4"]["bid_efetivo"]) == ("DELETED", "DELETED")

    chamadas_ins = [c for c in meta.chamadas if c[0] == "insights_diarios"]
    # NEW1 foi no maximum (desde=None); NEW2 (acabou de virar DISAPPROVED) e NEW4 (virou DELETED) foram no recente; NEW3 ficou fora.
    assert any(c[2] == ["NEW1"] and c[3] is None and c[4] is None for c in chamadas_ins)
    assert any(set(c[2]) == {"NEW2", "NEW4"} and c[3] == "2026-11-22" and c[4] == "2026-12-03" for c in chamadas_ins)


def test_metricas_bids_ignora_migration_ausente_sem_quebrar_analise():
    t, _, painel, _ = _cenario(simular=True)
    painel.bids_copiados = lambda: (_ for _ in ()).throw(
        ErroDoSupabase("42703: column tstauto_bids.bid_status does not exist")
    )
    r = t.analisar(com_relatorio=False)
    assert r.erros == [] and r.bids_medidos == 0


def test_pausa_manual_conjunto_72h_fluxo_completo():
    t, meta, painel, _ = _cenario(simular=False)
    criado = lambda h: (AGORA - timedelta(hours=h)).isoformat()  # noqa: E731
    meta.conjuntos_ = [
        {"id": "RUIM72", "name": "CONJ-RUIM-72H", "campaign_id": "C1", "status": "ACTIVE",
         "effective_status": "ACTIVE", "created_time": criado(74), "daily_min_spend_target": "0"},
        {"id": "LIMITE72", "name": "CONJ-075-72H", "campaign_id": "C1", "status": "ACTIVE",
         "effective_status": "ACTIVE", "created_time": criado(74), "daily_min_spend_target": "0"},
        {"id": "CEDO", "name": "CONJ-RUIM-60H", "campaign_id": "C1", "status": "ACTIVE",
         "effective_status": "ACTIVE", "created_time": criado(60), "daily_min_spend_target": "0"},
    ]
    meta.anuncios_ = []
    meta.insights_ = [
        {"adset_id": "RUIM72", "spend": "40", "actions": [{"action_type": "purchase", "value": "2"}],
         "action_values": [{"action_type": "purchase", "value": "24"}]},   # ROAS 0,60 < 0,75 -> propõe
        {"adset_id": "LIMITE72", "spend": "40", "actions": [{"action_type": "purchase", "value": "3"}],
         "action_values": [{"action_type": "purchase", "value": "30"}]},   # ROAS 0,75 -> não propõe
        {"adset_id": "CEDO", "spend": "40", "actions": [{"action_type": "purchase", "value": "1"}],
         "action_values": [{"action_type": "purchase", "value": "10"}]},   # 60h -> ainda não
    ]
    meta.insights_anuncios_ = []

    r = t.analisar(com_relatorio=False)
    # NÃO pausa automaticamente na Meta! Apenas gera recomendação manual.
    assert meta.chamadas == []
    assert r.pausas_novas == 1
    assert len(painel.pausas) == 1
    p = painel.pausas[0]
    assert (p["tipo"], p["alvo_id"], p["status"]) == ("pausar_conjunto_72h", "RUIM72", "aguardando")
    assert p["roas"] == 0.6

    # Se o ROAS recuperar para >= 0,75 enquanto aguardando, sai da fila automaticamente.
    meta.insights_[0]["action_values"] = [{"action_type": "purchase", "value": "32"}]  # ROAS 0,80
    t.analisar(com_relatorio=False)
    assert painel.pausas == []

    # Se voltar a cair abaixo de 0,75, volta para a fila.
    meta.insights_[0]["action_values"] = [{"action_type": "purchase", "value": "20"}]  # ROAS 0,50
    t.analisar(com_relatorio=False)
    assert len(painel.pausas) == 1 and painel.pausas[0]["roas"] == 0.5

    # Aceito na tela -> executar_pausas_aceitas() pausa na Meta e atualiza espelho local.
    painel.pausas[0]["status"] = "aceito"
    assert t.executar_pausas_aceitas() == 1
    assert meta.chamadas == [("pausar", "RUIM72")]
    assert painel.pausas[0]["status"] == "pausado"
    assert next(c for c in painel.conjuntos if c["adset_id"] == "RUIM72")["status"] == "PAUSED"


def test_pausa_manual_recusada_nao_repropoe_e_simulacao_nao_pausa():
    t, meta, painel, _ = _cenario(simular=True)
    meta.conjuntos_ = [
        {"id": "R1", "name": "CONJ-R1", "campaign_id": "C1", "status": "ACTIVE",
         "effective_status": "ACTIVE", "created_time": (AGORA - timedelta(hours=80)).isoformat(),
         "daily_min_spend_target": "0"},
    ]
    meta.anuncios_ = []
    meta.insights_ = [{"adset_id": "R1", "spend": "50", "actions": [{"action_type": "purchase", "value": "1"}],
                       "action_values": [{"action_type": "purchase", "value": "15"}]}]
    meta.insights_anuncios_ = []

    t.analisar(com_relatorio=False)
    assert len(painel.pausas) == 1
    # Em simulação, aceitar não pausa na Meta.
    painel.pausas[0]["status"] = "aceito"
    assert t.executar_pausas_aceitas() == 0
    assert meta.chamadas == [] and painel.pausas[0]["status"] == "aceito"

    # Recusada não volta a aparecer em rodadas seguintes.
    painel.pausas[0]["status"] = "recusado"
    r2 = t.analisar(com_relatorio=False)
    assert r2.pausas_novas == 0 and len(painel.pausas) == 1 and painel.pausas[0]["status"] == "recusado"


def test_campanha_marco_72h_e_checagem_120h_roas_pos_72h():
    t, meta, painel, clickup = _cenario(simular=False)
    inicio = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    relogio_atual = [inicio + timedelta(hours=50)]
    t._agora = lambda: relogio_atual[0]

    meta.conjuntos_ = [
        {"id": "S1", "name": "BOM-SET", "campaign_id": "C1", "status": "ACTIVE",
         "effective_status": "ACTIVE", "created_time": inicio.isoformat(), "daily_min_spend_target": "0"},
        {"id": "S2", "name": "RUIM-SET", "campaign_id": "C1", "status": "ACTIVE",
         "effective_status": "ACTIVE", "created_time": inicio.isoformat(), "daily_min_spend_target": "0"},
    ]
    meta.anuncios_ = []
    meta.insights_ = [
        {"adset_id": "S1", "spend": "60", "actions": [{"action_type": "purchase", "value": "6"}],
         "action_values": [{"action_type": "purchase", "value": "70"}]},
        {"adset_id": "S2", "spend": "40", "actions": [{"action_type": "purchase", "value": "1"}],
         "action_values": [{"action_type": "purchase", "value": "10"}]},
    ]
    meta.insights_campanhas_ = [
        {"campaign_id": "C1", "spend": "100", "actions": [{"action_type": "purchase", "value": "7"}],
         "action_values": [{"action_type": "purchase", "value": "80"}]},
    ]
    meta.insights_anuncios_ = []

    # 1) Em 50h: ainda não grava base_72h nem propõe pausa.
    t.analisar(com_relatorio=False)
    assert painel.campanhas["C1"]["base_72h_em"] is None
    assert painel.pausas == []

    # 2) Ao bater 72h: grava a foto de 72h (gasto=200, valor=100 -> vida inteira ROAS 0,50) e propõe pausar S2 (< 0,75).
    relogio_atual[0] = inicio + timedelta(hours=72, minutes=10)
    meta.insights_campanhas_[0] = {
        "campaign_id": "C1", "spend": "200", "actions": [{"action_type": "purchase", "value": "10"}],
        "action_values": [{"action_type": "purchase", "value": "100"}],
    }
    t.analisar(com_relatorio=False)
    c_salva = painel.campanhas["C1"]
    assert c_salva["base_72h_em"] == relogio_atual[0].isoformat()
    assert c_salva["base_72h_gasto"] == 200.0 and c_salva["base_72h_valor"] == 100.0
    assert [(p["tipo"], p["alvo_id"]) for p in painel.pausas] == [("pausar_conjunto_72h", "S2")]

    # 3) Em 100h: base_72h não é sobrescrita; pós-72h acumula (+100 gasto, +50 valor -> ROAS 0,50), mas ainda < 120h.
    relogio_atual[0] = inicio + timedelta(hours=100)
    meta.insights_campanhas_[0] = {
        "campaign_id": "C1", "spend": "300", "actions": [{"action_type": "purchase", "value": "14"}],
        "action_values": [{"action_type": "purchase", "value": "150"}],
    }
    t.analisar(com_relatorio=False)
    assert painel.campanhas["C1"]["base_72h_gasto"] == 200.0  # baseline preservado!
    assert painel.campanhas["C1"]["gasto_pos_72h"] == 100.0
    assert painel.campanhas["C1"]["roas_pos_72h"] == 0.5
    assert not any(p["tipo"] == "pausar_campanha_120h" for p in painel.pausas)

    # 4) Em 120h com ROAS pós-72h >= 0,80 (ex.: +200 gasto, +170 valor -> 0,85), mesmo com vida inteira 0,675: NÃO recomenda!
    relogio_atual[0] = inicio + timedelta(hours=120, minutes=5)
    meta.insights_campanhas_[0] = {
        "campaign_id": "C1", "spend": "400", "actions": [{"action_type": "purchase", "value": "22"}],
        "action_values": [{"action_type": "purchase", "value": "270"}],
    }
    t.analisar(com_relatorio=False)
    assert round(painel.campanhas["C1"]["roas_pos_72h"], 2) == 0.85
    assert not any(p["tipo"] == "pausar_campanha_120h" for p in painel.pausas)

    # 5) Em 122h com ROAS pós-72h < 0,80 (+250 gasto, +180 valor -> 0,72): recomenda pausar a campanha toda!
    relogio_atual[0] = inicio + timedelta(hours=122)
    meta.insights_campanhas_[0] = {
        "campaign_id": "C1", "spend": "450", "actions": [{"action_type": "purchase", "value": "23"}],
        "action_values": [{"action_type": "purchase", "value": "280"}],
    }
    t.analisar(com_relatorio=True)
    p_camp = next(p for p in painel.pausas if p["tipo"] == "pausar_campanha_120h")
    assert p_camp["alvo_id"] == "C1" and p_camp["status"] == "aguardando"
    assert p_camp["gasto"] == 250.0 and p_camp["valor"] == 180.0 and p_camp["roas"] == 0.72
    assert p_camp["gasto_total"] == 450.0 and p_camp["valor_total"] == 280.0
    assert meta.chamadas == []  # continua manual!
    # Relatório lista as pausas recomendadas
    assert "Pausas recomendadas (manual)" in clickup.avisos[0][1]
    assert "Campanhas 120h+ (ROAS pós-72h < 0,80): 1" in clickup.avisos[0][1]

    # 6) Aprovada na tela -> pausa campanha na Meta, marca conjuntos e limpa pausas pendentes dos conjuntos dela.
    p_camp["status"] = "aceito"
    assert t.executar_pausas_aceitas() == 1
    assert meta.chamadas == [("pausar_campanha", "C1")]
    assert p_camp["status"] == "pausado"
    assert painel.campanhas["C1"]["status"] == "PAUSED"
    assert all(c["efetivo"] == "CAMPAIGN_PAUSED" for c in painel.conjuntos if c["campanha_id"] == "C1")
    assert not any(p["tipo"] == "pausar_conjunto_72h" and p["status"] == "aguardando" for p in painel.pausas)


def test_erro_leitura_meta_preserva_pausas_e_migration_ausente_nao_quebra():
    t, meta, painel, _ = _cenario(simular=True)
    meta.conjuntos_ = [
        {"id": "R1", "name": "CONJ-R1", "campaign_id": "C1", "status": "ACTIVE",
         "effective_status": "ACTIVE", "created_time": (AGORA - timedelta(hours=80)).isoformat(),
         "daily_min_spend_target": "0"},
    ]
    meta.anuncios_ = []
    meta.insights_ = [{"adset_id": "R1", "spend": "50", "actions": [{"action_type": "purchase", "value": "1"}],
                       "action_values": [{"action_type": "purchase", "value": "15"}]}]
    meta.insights_anuncios_ = []
    t.analisar(com_relatorio=False)
    assert len(painel.pausas) == 1

    # Rate limit temporário não apaga a recomendação aguardando
    meta.campanhas = lambda act, tag: (_ for _ in ()).throw(LimiteDaMeta("Meta: 17/2446079"))
    r = t.analisar(com_relatorio=False)
    assert len(r.erros) == 1 and len(painel.pausas) == 1

    # Migration pendente nas tabelas novas não quebra a análise nem a execução
    t2, _, painel2, _ = _cenario(simular=True)
    painel2.campanhas_salvas = lambda: (_ for _ in ()).throw(
        ErroDoSupabase('42P01: relation "public.tstauto_campanhas" does not exist')
    )
    painel2.pausas_aceitas = lambda: (_ for _ in ()).throw(
        ErroDoSupabase('42P01: relation "public.tstauto_pausas" does not exist')
    )
    r2 = t2.analisar(com_relatorio=False)
    assert r2.erros == [] and t2.executar_pausas_aceitas() == 0


def test_proximo_nome_conjunto_e_ler_aposentados():
    assert proximo_nome_conjunto_aposentados("Vencedoras 2", ["Vencedoras 2"]) == "Vencedoras 2 — tstauto #1"
    assert proximo_nome_conjunto_aposentados(
        "Vencedoras 2 — tstauto #1", ["Vencedoras 2", "Vencedoras 2 — tstauto #1"]
    ) == "Vencedoras 2 — tstauto #2"
    assert ler_aposentados('{"USD 01": {"esp": "123", "FRA": "456"}}') == {"USD 01": {"ESP": "123", "FRA": "456"}}
    # 10/12/2026: USD 01 bloqueada; ESP nas cópias da USD 05 e FRA nas da USD 04
    assert "USD 01" not in APOSENTADOS_PADRAO and "USD 01" not in BIDS_PADRAO
    assert APOSENTADOS_PADRAO["USD 05"]["ESP"] == "99000000000022"
    assert APOSENTADOS_PADRAO["USD 04"]["FRA"] == "990000000000000011"
    assert BIDS_PADRAO["USD 05"]["ESP"] == [("VOLUME", "99000000000023"), ("VALOR", "99000000000021")]
    assert BIDS_PADRAO["USD 04"]["FRA"] == [("VOLUME", "990000000000000009"), ("VALOR", "990000000000000010")]
    assert APOSENTADOS_PADRAO["USD 02"]["ING"] == "990000000000000016"


def test_aposentados_propoe_7d_sem_venda_e_remove_se_vender_ou_pausar():
    t, meta, painel, clickup = _cenario(simular=False)
    agora_apos = datetime(2026, 12, 10, 12, 30, tzinfo=timezone.utc)
    t._agora = lambda: agora_apos
    meta.campanhas_ = {"act_1": []}
    meta.conjuntos_ = []
    meta.anuncios_ = []
    meta.insights_ = []
    meta.insights_anuncios_ = []

    painel.bids = [
        # 1) Elegível: 8 dias na bid, ativo, 0 vendas
        {"id": "B_ELIG", "conta": "USD 01", "idioma": "ESP", "origem_ad_id": "AD1", "origem_ad_nome": "ESP-ANUNCIO",
         "origem_adset_nome": "CONJ1", "destino_rotulo": "VOLUME", "destino_adset_id": "BID_VOL",
         "destino_campanha_nome": "BidRoas VOLUME", "status": "copiado", "novo_ad_id": "BID_AD_1",
         "novo_nome": "ESP-ANUNCIO", "executado_em": (agora_apos - timedelta(days=8)).isoformat(),
         "bid_status": "ACTIVE", "bid_efetivo": "ACTIVE", "bid_visto_em": (agora_apos - timedelta(hours=1)).isoformat()},
        # 2) Novo demais: só 6 dias e 20h
        {"id": "B_NOVO", "conta": "USD 01", "idioma": "ESP", "origem_ad_id": "AD2", "origem_ad_nome": "ESP-NOVO",
         "origem_adset_nome": "CONJ2", "destino_rotulo": "VOLUME", "destino_adset_id": "BID_VOL",
         "destino_campanha_nome": "BidRoas VOLUME", "status": "copiado", "novo_ad_id": "BID_AD_2",
         "novo_nome": "ESP-NOVO", "executado_em": (agora_apos - timedelta(days=6, hours=20)).isoformat(),
         "bid_status": "ACTIVE", "bid_efetivo": "ACTIVE", "bid_visto_em": (agora_apos - timedelta(hours=1)).isoformat()},
        # 3) 8 dias, mas COM venda na bid -> não propõe
        {"id": "B_VENDEU", "conta": "USD 01", "idioma": "ESP", "origem_ad_id": "AD3", "origem_ad_nome": "ESP-VENDEU",
         "origem_adset_nome": "CONJ3", "destino_rotulo": "VALOR", "destino_adset_id": "BID_VAL",
         "destino_campanha_nome": "BidRoas VALOR", "status": "copiado", "novo_ad_id": "BID_AD_3",
         "novo_nome": "ESP-VENDEU", "executado_em": (agora_apos - timedelta(days=8)).isoformat(),
         "bid_status": "ACTIVE", "bid_efetivo": "ACTIVE", "bid_visto_em": (agora_apos - timedelta(hours=1)).isoformat()},
        # 4) 8 dias sem venda, mas PAUSADO na Meta -> não propõe
        {"id": "B_PAUSADO", "conta": "USD 01", "idioma": "ESP", "origem_ad_id": "AD4", "origem_ad_nome": "ESP-PAUSADO",
         "origem_adset_nome": "CONJ4", "destino_rotulo": "VALOR", "destino_adset_id": "BID_VAL",
         "destino_campanha_nome": "BidRoas VALOR", "status": "copiado", "novo_ad_id": "BID_AD_4",
         "novo_nome": "ESP-PAUSADO", "executado_em": (agora_apos - timedelta(days=8)).isoformat(),
         "bid_status": "PAUSED", "bid_efetivo": "PAUSED", "bid_visto_em": (agora_apos - timedelta(hours=1)).isoformat()},
    ]
    meta.status_anuncios_ = [
        {"id": "BID_AD_1", "status": "ACTIVE", "effective_status": "ACTIVE"},
        {"id": "BID_AD_2", "status": "ACTIVE", "effective_status": "ACTIVE"},
        {"id": "BID_AD_3", "status": "ACTIVE", "effective_status": "ACTIVE"},
        {"id": "BID_AD_4", "status": "PAUSED", "effective_status": "PAUSED"},
    ]
    meta.insights_diarios_ = [
        {"ad_id": "BID_AD_1", "date_start": "2026-12-08", "spend": "18.5", "impressions": "900", "clicks": "12"},
        {"ad_id": "BID_AD_3", "date_start": "2026-12-08", "spend": "30", "impressions": "1200", "clicks": "25",
         "actions": [{"action_type": "purchase", "value": "1"}],
         "action_values": [{"action_type": "purchase", "value": "45"}]},
    ]

    r = t.analisar(com_relatorio=True)
    assert r.aposentados_novos == 1
    assert len(painel.aposentados) == 1
    a = painel.aposentados[0]
    assert a["bid_id"] == "B_ELIG"
    assert a["status"] == "aguardando"
    assert a["gasto_bid"] == 18.5 and a["impressoes_bid"] == 900 and a["vendas_bid"] == 0
    assert a["destino_campanha_id"] == "CAMP_APOS_ESP"
    assert a["destino_campanha_nome"] == "*******Esp-Mundo-Aposentados-MAE"
    assert "Aposentados da bid (7d sem venda · manual)" in clickup.avisos[0][1]
    assert "ESP-ANUNCIO" in clickup.avisos[0][1]

    # Se vender enquanto estiver aguardando -> sai automaticamente da fila!
    meta.insights_diarios_.append(
        {"ad_id": "BID_AD_1", "date_start": "2026-12-10", "spend": "5", "impressions": "200", "clicks": "4",
         "actions": [{"action_type": "purchase", "value": "1"}],
         "action_values": [{"action_type": "purchase", "value": "40"}]}
    )
    t.analisar(com_relatorio=False)
    assert painel.aposentados == []


def test_aposentados_executa_copia_unica_deduplica_por_criativo_e_deleta_bid():
    t, meta, painel, _ = _cenario(simular=False)
    painel.bids = [
        {"id": "B1", "conta": "USD 01", "idioma": "ESP", "origem_ad_id": "AD1", "origem_ad_nome": "ESP-ANUNCIO",
         "destino_rotulo": "VOLUME", "destino_adset_id": "BID_VOL", "status": "copiado", "novo_ad_id": "BID_AD_1"},
        {"id": "B2", "conta": "USD 01", "idioma": "ESP", "origem_ad_id": "AD1", "origem_ad_nome": "ESP-ANUNCIO",
         "destino_rotulo": "VALOR", "destino_adset_id": "BID_VAL", "status": "copiado", "novo_ad_id": "BID_AD_2"},
    ]
    painel.aposentados = [
        {"id": "A1", "bid_id": "B1", "conta": "USD 01", "idioma": "ESP", "origem_ad_id": "AD1",
         "origem_ad_nome": "ESP-ANUNCIO", "bid_ad_id": "BID_AD_1", "bid_ad_nome": "ESP-ANUNCIO",
         "bid_rotulo": "VOLUME", "bid_adset_id": "BID_VOL", "destino_campanha_id": "CAMP_APOS_ESP",
         "destino_campanha_nome": "*******Esp-Mundo-Aposentados-MAE", "status": "aceito"},
        {"id": "A2", "bid_id": "B2", "conta": "USD 01", "idioma": "ESP", "origem_ad_id": "AD1",
         "origem_ad_nome": "ESP-ANUNCIO", "bid_ad_id": "BID_AD_2", "bid_ad_nome": "ESP-ANUNCIO",
         "bid_rotulo": "VALOR", "bid_adset_id": "BID_VAL", "destino_campanha_id": "CAMP_APOS_ESP",
         "destino_campanha_nome": "*******Esp-Mundo-Aposentados-MAE", "status": "aceito"},
    ]

    feitos = t.executar_aposentados_aceitos()
    assert feitos == 2
    criacoes = [c for c in meta.chamadas if c[0] == "criar_bid"]
    delecoes = [c for c in meta.chamadas if c[0] == "deletar_anuncio"]
    # Criou SOMENTE 1 cópia na campanha de Aposentados e deletou os 2 anúncios das bids!
    assert len(criacoes) == 1
    assert criacoes[0][2] == "APOS_SET_1"
    assert delecoes == [("deletar_anuncio", "BID_AD_1"), ("deletar_anuncio", "BID_AD_2")]
    # Garante que a criação em Aposentados veio ANTES da deleção da bid
    idx_criar = next(i for i, c in enumerate(meta.chamadas) if c[0] == "criar_bid")
    idx_del1 = next(i for i, c in enumerate(meta.chamadas) if c == ("deletar_anuncio", "BID_AD_1"))
    assert idx_criar < idx_del1

    a1, a2 = painel.aposentados
    assert a1["status"] == "aposentado" and a1["criou_copia"] is True and a1["aposentado_ad_id"] == "NOVO-APOS_SET_1"
    assert a2["status"] == "aposentado" and a2["criou_copia"] is False and a2["aposentado_ad_id"] == "NOVO-APOS_SET_1"
    assert all(b["bid_efetivo"] == "DELETED" for b in painel.bids)


def test_aposentados_clona_conjunto_no_teto_50_e_preserva_idempotencia_em_falha():
    t, meta, painel, _ = _cenario(simular=False)
    meta.ativos_por_conjunto["APOS_SET_1"] = 50  # bateu teto de 50 ativos!
    meta.status_anuncios_ = [{"id": "BID_AD_1", "status": "ACTIVE", "effective_status": "ACTIVE"}]
    painel.aposentados = [
        {"id": "A1", "bid_id": "B1", "conta": "USD 01", "idioma": "ESP", "origem_ad_id": "AD1",
         "origem_ad_nome": "ESP-ANUNCIO", "bid_ad_id": "BID_AD_1", "bid_ad_nome": "ESP-ANUNCIO",
         "bid_rotulo": "VOLUME", "bid_adset_id": "BID_VOL", "destino_campanha_id": "CAMP_APOS_ESP",
         "destino_campanha_nome": "*******Esp-Mundo-Aposentados-MAE", "status": "aceito"},
    ]

    # 1) Se falhar na criação do anúncio, NÃO deleta da bid!
    meta.falhar_copia = True
    assert t.executar_aposentados_aceitos() == 0
    assert painel.aposentados[0]["status"] == "erro"
    assert not any(c[0] == "deletar_anuncio" for c in meta.chamadas)
    # Abriu o novo conjunto porque APOS_SET_1 tinha 50 ativos
    clones = [c for c in meta.chamadas if c[0] == "clonar_conjunto"]
    assert clones == [("clonar_conjunto", "APOS_SET_1", "CAMP_APOS_ESP", "WorldWide-Mundo-Esp-Vencedoras 2 — tstauto #1")]

    # 2) Agora a cópia passa no conjunto novo (CLONE_1 tem 0 ativos), mas o delete falha -> preserva aposentado_ad_id!
    meta.falhar_copia = False
    meta.falhar_deletar = True
    meta.chamadas.clear()
    painel.aposentados[0]["status"] = "aceito"
    assert t.executar_aposentados_aceitos() == 0
    assert painel.aposentados[0]["status"] == "erro"
    assert painel.aposentados[0]["aposentado_ad_id"] == "NOVO-CLONE_1"
    assert len([c for c in meta.chamadas if c[0] == "criar_bid"]) == 1

    # 3) Retry após falha no delete -> NÃO duplica em Aposentados, só deleta da bid!
    meta.falhar_deletar = False
    meta.chamadas.clear()
    painel.aposentados[0]["status"] = "aceito"
    assert t.executar_aposentados_aceitos() == 1
    assert not any(c[0] == "criar_bid" for c in meta.chamadas)
    assert meta.chamadas == [("deletar_anuncio", "BID_AD_1")]
    assert painel.aposentados[0]["status"] == "aposentado"


def test_aposentados_fallback_link_ww_reaproveita_meta_e_tolera_migration_pendente():
    t, meta, painel, _ = _cenario(simular=False)
    t.contas["USD 02"] = "act_2"
    # Origem foi apagada; fallback lê do anúncio da bid USA VALOR (que tinha link ing-eua) -> corrige para WW!
    meta.anuncios_completos["BID_US_1"] = {
        "id": "BID_US_1", "name": "ING-AD", "account_id": "2", "conversion_domain": "start.example.com",
        "creative": {
            "id": "CR_US",
            "object_story_spec": {
                "page_id": "990000000000019",
                "video_data": {
                    "video_id": "V2", "message": "Learn AI today.",
                    "call_to_action": {"type": "SEE_DETAILS", "value": {"link": "https://start.example.com/ing-eua"}},
                },
            },
        },
    }
    painel.aposentados = [
        {"id": "A_US", "bid_id": "B_US", "conta": "USD 02", "idioma": "ING", "origem_ad_id": "ORIG_APAGADO",
         "origem_ad_nome": "ING-AD", "bid_ad_id": "BID_US_1", "bid_ad_nome": "ING-AD", "bid_rotulo": "USA VALOR",
         "bid_adset_id": "BID_USA", "bid_campanha_nome": "--US--BidRoas https://start.example.com/ing-eua VALOR",
         "destino_campanha_id": "CAMP_APOS_ING", "destino_campanha_nome": "*******WW-Ing-Mundo-Aposentados-MAE",
         "status": "aceito"},
    ]
    assert t.executar_aposentados_aceitos() == 1
    criacao = next(c for c in meta.chamadas if c[0] == "criar_bid")
    link_usado = criacao[4]["object_story_spec"]["video_data"]["call_to_action"]["value"]["link"]
    assert link_usado == "https://start.example.com/offer-ing"

    # Anúncio já existia ativo na campanha de Aposentados (subido manualmente) -> reaproveita e só deleta da bid
    meta.chamadas.clear()
    meta.existentes_em_campanha[("CAMP_APOS_ESP", "ESP-MANUAL")] = {
        "id": "EXIST_APOS_1", "adset_id": "APOS_SET_1", "adset_name": "WorldWide-Mundo-Esp-Vencedoras 2",
    }
    painel.aposentados.append(
        {"id": "A_MAN", "bid_id": "B_MAN", "conta": "USD 01", "idioma": "ESP", "origem_ad_id": "ORIG_MAN",
         "origem_ad_nome": "ESP-MANUAL", "bid_ad_id": "BID_MAN_1", "bid_ad_nome": "ESP-MANUAL",
         "bid_rotulo": "VOLUME", "bid_adset_id": "BID_VOL", "destino_campanha_id": "CAMP_APOS_ESP",
         "destino_campanha_nome": "*******Esp-Mundo-Aposentados-MAE", "status": "aceito"}
    )
    assert t.executar_aposentados_aceitos() == 1
    assert not any(c[0] == "criar_bid" for c in meta.chamadas)
    assert meta.chamadas == [("deletar_anuncio", "BID_MAN_1")]
    assert painel.aposentados[-1]["aposentado_ad_id"] == "EXIST_APOS_1"
    assert painel.aposentados[-1]["criou_copia"] is False

    # Migration pendente não quebra análise nem execução
    t2, _, painel2, _ = _cenario(simular=True)
    painel2.aposentados_aguardando = lambda: (_ for _ in ()).throw(
        ErroDoSupabase('42P01: relation "public.tstauto_aposentados" does not exist')
    )
    painel2.aposentados_aceitos = lambda: (_ for _ in ()).throw(
        ErroDoSupabase('42P01: relation "public.tstauto_aposentados" does not exist')
    )
    painel2.aposentados_recentes = lambda desde: (_ for _ in ()).throw(
        ErroDoSupabase('42P01: relation "public.tstauto_aposentados" does not exist')
    )
    r2 = t2.analisar(com_relatorio=True)
    assert r2.erros == [] and t2.executar_aposentados_aceitos() == 0


def test_gravar_pausas_conjunto_e_campanha_no_mesmo_lote_tem_chaves_iguais():
    """Regressão PGRST102: conjunto 72h+ e campanha 120h+ no mesmo POST precisam ter exatamente as mesmas chaves."""
    meta, painel, clickup = MetaFalsa(), PainelFalso(), ClickupFalso()
    inicio = AGORA - timedelta(hours=125)
    meta.campanhas_ = {"act_1": [{"id": "C1", "name": "Esp tstauto", "status": "ACTIVE", "effective_status": "ACTIVE",
                                  "created_time": inicio.isoformat()}]}
    meta.conjuntos_ = [{"id": "S1", "name": "RUIM 72H", "campaign_id": "C1", "status": "ACTIVE",
                        "effective_status": "ACTIVE", "created_time": inicio.isoformat(),
                        "daily_min_spend_target": "0"}]
    meta.insights_ = [{"adset_id": "S1", "spend": "100", "actions": [{"action_type": "purchase", "value": "2"}],
                       "action_values": [{"action_type": "purchase", "value": "30"}]}]
    meta.insights_campanhas_ = [{"campaign_id": "C1", "spend": "300", "actions": [{"action_type": "purchase", "value": "6"}],
                                 "action_values": [{"action_type": "purchase", "value": "150"}]}]
    painel.campanhas["C1"] = {
        "campanha_id": "C1", "conta": "USD 01", "campanha_nome": "Esp tstauto", "idioma": "ESP",
        "inicio_em": inicio.isoformat(), "idade_h": 72.0, "status": "ACTIVE", "efetivo": "ACTIVE",
        "base_72h_em": (inicio + timedelta(hours=72)).isoformat(),
        "base_72h_vendas": 4.0, "base_72h_valor": 100.0, "base_72h_gasto": 150.0,
    }
    t = AutomacaoTestes(meta, painel, clickup, {"USD 01": "act_1"}, bids=BIDS, simular=False, agora=lambda: AGORA)
    r = t.analisar(com_relatorio=False)
    assert r.pausas_novas == 2
    assert {(p["tipo"], p["alvo_id"]) for p in painel.pausas} == {
        ("pausar_conjunto_72h", "S1"),
        ("pausar_campanha_120h", "C1"),
    }
