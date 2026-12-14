"""Funil da Central de Reprovados (reprovados.py): regras puras, a rodada com Drive/Meta/bancos falsos
e as chamadas novas do Drive e da Meta."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone

import httpx
import pytest

from upload_meta.drive import Drive, ErroDoDrive
from upload_meta.meta import Meta
from upload_meta.reprovados import (MAX_TENTATIVAS, PASTAS_PADRAO, Agenda, ConfigDoFunil, Funil, Pastas, chave,
                                    faixa, janela_d30, tem_disc)
from upload_meta.supabase import ErroDoSupabase

P = Pastas(raiz="RAIZ000000", falta="FALTA00000", roas_alto="ALTO000000", roas_baixo="BAIXO00000",
           sem_vendas="SEMV000000", entregue="ENTREGUE00", trafego="TRAFEGO000", reprovado_disc="REPDISC000",
           originais="ORIGINAIS0")
AGORA = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)
DESDE = datetime(2026, 11, 24, 3, 0, tzinfo=timezone.utc)


# ── regras puras ──────────────────────────────────────────────────────────────────────────────────

def test_chave_ignora_disc_top_extensao_acento_e_separadores():
    assert chave("disc BRAND-ESP-LEAD-TRES-MINUTOS-C1G5-MATHEUZMARTINSXYZ136-MORASKI-14112026.mp4") == \
        chave("BRAND-ESP-LEAD-TRES-MINUTOS-C1G5-MATHEUZMARTINSXYZ136-MORASKI-14-11-2026.mp4")
    assert chave("DISC TOP264-BRAND-ING-O-ANUNCIO-C1G2.mp4") == chave("BRAND-ING-O-ANUNCIO-C1G2")
    assert chave("ESP-O-CAPACETE-05-11-2026..mp4") == chave("ESP-O-CAPACETE-05-11-2026")
    assert chave("PEÃO-VIRA-DONO-TRÊS") == chave("PEAO VIRA DONO TRES")
    assert chave("Cópia de ESP-X") == chave("ESP-X")
    assert chave("ING-TRAIDA-C1G1") != chave("ING-TRAIDA-C1G2")


def test_tem_disc_em_qualquer_posicao_e_fail_open():
    assert tem_disc("disc ESP-X")
    assert tem_disc("TOP243-SIDNEY-Disc-FRA")
    assert tem_disc("ESP-X - DISC")
    assert tem_disc("O DISCO VOADOR")  # falso positivo aceito (fail open)
    assert not tem_disc("ESP-X")
    assert not tem_disc(None)


@pytest.mark.parametrize("vendas,valor,gasto,esperado", [
    (0, 0, 100, "sem_vendas"), (1, 65, 100, "roas_alto"), (1, 64.9, 100, "roas_baixo"),
    (3, 10, 0, "roas_alto"), (0.0, 50, 0, "sem_vendas")])
def test_faixa(vendas, valor, gasto, esperado):
    assert faixa(vendas, valor, gasto) == esperado


def test_janela_d30_no_dia_de_brasilia():
    # 02:00 UTC do dia 23 ainda é dia 22 em Brasília: ontem = 21
    assert janela_d30(datetime(2026, 11, 23, 2, 0, tzinfo=timezone.utc)) == (date(2026, 10, 23), date(2026, 11, 21))


# ── falsos ────────────────────────────────────────────────────────────────────────────────────────

class DriveFalso:
    def __init__(self):
        self.pastas: dict[str, list[dict]] = {p: [] for p, _, _ in P.estagios()}
        self.fora: dict[str, dict] = {}  # arquivos fora da Central (origens)
        self.ops: list[tuple] = []
        self.falhar_escrita = False

    def por(self, pasta: str, fid: str, nome: str, md5: str | None = None) -> None:
        self.pastas[pasta].append({"id": fid, "name": nome, "mimeType": "video/mp4", "md5Checksum": md5})

    def filhos(self, pid):
        return list(self.pastas.get(pid, []))

    def info(self, fid):
        from upload_meta.drive import ArquivoDoDrive, SemAcesso
        f = self.fora.get(fid)
        if not f:
            raise SemAcesso("não existe")
        return ArquivoDoDrive(id=fid, nome=f["name"], mime="video/mp4", tamanho=1, md5=f.get("md5Checksum"))

    def buscar_por_nome(self, prefixo):
        todos = list(self.fora.values()) + [f for fs in self.pastas.values() for f in fs]
        return [f for f in todos if f["name"].startswith(prefixo)]

    def copiar(self, fid, destino, nome=None):
        if self.falhar_escrita:
            raise ErroDoDrive("a credencial do Google não tem permissão de escrita no Drive (escopo drive)")
        novo = f"copia-{fid}"
        self.ops.append(("copiar", fid, destino))
        self.pastas.setdefault(destino, []).append({"id": novo, "name": nome, "mimeType": "video/mp4",
                                                    "md5Checksum": self.fora[fid].get("md5Checksum")})
        return novo

    def mover(self, fid, de, para):
        self.ops.append(("mover", fid, de, para))
        item = next(f for f in self.pastas[de] if f["id"] == fid)
        self.pastas[de].remove(item)
        self.pastas.setdefault(para, []).append(item)


class MetaFalsa:
    def __init__(self, midia: dict[str, str] | None = None):
        self.midia = midia or {}  # ad_id -> video_id

    def criativos_dos_anuncios(self, ad_ids):
        return {a: {"video_id": self.midia[a]} for a in ad_ids if a in self.midia}


class ClickupFalso:
    def __init__(self, arquivo_da_midia: dict[str, str] | None = None, com_anuncio: set[str] | None = None):
        self.arquivo_da_midia = arquivo_da_midia or {}  # video_id -> drive_id
        self.com_anuncio = com_anuncio or set()

    def arquivos_por_midia(self, meta_ids):
        return [{"meta_id": m, "arquivo_drive_id": self.arquivo_da_midia[m]} for m in meta_ids
                if m in self.arquivo_da_midia]

    def anuncios_por_arquivo(self, drive_ids):
        return [{"arquivo_drive_id": d, "ad_id": "x"} for d in drive_ids if d in self.com_anuncio]


class PainelFalso:
    def __init__(self, reprovados=(), tratados=None, arquivos=None, desempenho=None):
        self.reprovados = list(reprovados)
        self.tratados = dict(tratados or {})
        self._arquivos = dict(arquivos or {})
        self._desempenho = dict(desempenho or {})
        self.gravados_anuncios: list[dict] = []
        self.gravados_arquivos: list[dict] = []
        self.estados: list[dict] = []
        self.pedidos_desempenho: list[tuple] = []

    def reprovados_abertos(self, desde):
        return [r for r in self.reprovados if r.get("first_seen_at", "9999") >= desde.isoformat()]

    def anuncios_tratados(self):
        return self.tratados

    def arquivos(self):
        return self._arquivos

    def desempenho(self, nomes, de, ate):
        self.pedidos_desempenho.append((tuple(sorted(nomes)), de, ate))
        return {n: v for n, v in self._desempenho.items() if n in nomes}

    def gravar_anuncios(self, linhas):
        self.gravados_anuncios += linhas

    def gravar_arquivos(self, linhas):
        self.gravados_arquivos += linhas

    def estado(self, agora, *, erro, cursor=None):
        self.estados.append({"erro": erro, "cursor": cursor})


def ad(ad_id, nome, visto="2026-11-24T10:00:00+00:00"):
    return {"ad_id": ad_id, "ad_name": nome, "account_name": "USD 01", "first_seen_at": visto}


def funil(drive, meta, clickup, painel, **kw):
    return Funil(drive, meta, clickup, painel, P, DESDE, agora=lambda: AGORA, simular=kw.pop("simular", False), **kw)


# ── a rodada ──────────────────────────────────────────────────────────────────────────────────────

def test_reprovado_sem_disc_vira_uma_copia_na_subpasta_do_desempenho():
    d = DriveFalso()
    d.fora["ORIGEM0001"] = {"id": "ORIGEM0001", "name": "ESP-A-PATROA-C1G1.mp4", "md5Checksum": "m1"}
    painel = PainelFalso(reprovados=[ad("a1", "ESP-A-PATROA-C1G1"), ad("a2", "ESP-A-PATROA-C1G1 - USD02")],
                         desempenho={"ESP-A-PATROA-C1G1": (2, 50, 100), "ESP-A-PATROA-C1G1 - USD02": (1, 30, 20)})
    f = funil(d, MetaFalsa({"a1": "v1", "a2": "v1"}), ClickupFalso({"v1": "ORIGEM0001"}), painel)
    res = f.rodada()
    # dois anúncios, a mesma mídia: UMA cópia; ROAS somado = 80/120 = 0,67 -> roas_alto
    assert d.ops == [("copiar", "ORIGEM0001", P.roas_alto)]
    assert res.copiados == 1
    assert {(r["ad_id"], r["situacao"], r["drive_id"]) for r in painel.gravados_anuncios} == {
        ("a1", "copiado", "copia-ORIGEM0001"), ("a2", "copiado", "copia-ORIGEM0001")}
    linha = next(r for r in painel.gravados_arquivos if r["drive_id"] == "copia-ORIGEM0001")
    assert linha["estagio"] == "falta_disc" and linha["subpasta"] == "roas_alto"
    assert linha["entrou_por"] == "automacao" and linha["origem_drive_id"] == "ORIGEM0001"
    assert linha["vendas_d30"] == 3 and linha["historico"][-1]["por"] == "automacao"
    assert painel.estados[-1]["erro"] is None
    assert painel.pedidos_desempenho[0][1:] == janela_d30(AGORA)


def test_reprovado_sem_vendas_vai_para_sem_vendas():
    d = DriveFalso()
    d.fora["ORIGEM0001"] = {"id": "ORIGEM0001", "name": "ING-X.mp4"}
    f = funil(d, MetaFalsa({"a1": "v1"}), ClickupFalso({"v1": "ORIGEM0001"}), PainelFalso([ad("a1", "ING-X")]))
    f.rodada()
    assert d.ops == [("copiar", "ORIGEM0001", P.sem_vendas)]


def test_ja_na_central_por_nome_nao_copia_de_novo():
    d = DriveFalso()
    d.por(P.entregue, "DISCENTREG1", "disc ESP-EL-CORTE-11-11-2026.mp4")
    d.fora["ORIGEM0001"] = {"id": "ORIGEM0001", "name": "ESP-EL-CORTE-11112026.mp4"}
    painel = PainelFalso([ad("a1", "ESP-EL-CORTE-11-11-2026")])
    funil(d, MetaFalsa({"a1": "v1"}), ClickupFalso({"v1": "ORIGEM0001"}), painel).rodada()
    assert d.ops == []
    assert painel.gravados_anuncios[0]["situacao"] == "ja_estava"
    assert painel.gravados_anuncios[0]["drive_id"] == "DISCENTREG1"


def test_ja_na_central_pelo_md5_mesmo_com_outro_nome():
    d = DriveFalso()
    d.por(P.sem_vendas, "COPIAANT01", "nome antigo.mp4", md5="igual")
    d.fora["ORIGEM0001"] = {"id": "ORIGEM0001", "name": "nome novo.mp4", "md5Checksum": "igual"}
    painel = PainelFalso([ad("a1", "outro nome do anuncio")])
    funil(d, MetaFalsa({"a1": "v1"}), ClickupFalso({"v1": "ORIGEM0001"}), painel).rodada()
    assert d.ops == [] and painel.gravados_anuncios[0]["situacao"] == "ja_estava"


def test_disc_reprovado_que_esta_na_pasta_2_ou_3_vai_para_a_4():
    d = DriveFalso()
    d.por(P.trafego, "DISCTRAF01", "DISC TOP264-ING-O-ANUNCIO.mp4")
    painel = PainelFalso([ad("a1", "DISC TOP264-ING-O-ANUNCIO")])
    # a mídia do anúncio foi subida a partir do próprio arquivo da Central
    funil(d, MetaFalsa({"a1": "v9"}), ClickupFalso({"v9": "DISCTRAF01"}), painel).rodada()
    assert d.ops == [("mover", "DISCTRAF01", P.trafego, P.reprovado_disc)]
    assert painel.gravados_anuncios[0]["situacao"] == "movido"
    linha = next(r for r in painel.gravados_arquivos if r["drive_id"] == "DISCTRAF01")
    assert linha["estagio"] == "reprovado_disc"


def test_disc_reprovado_fora_da_central_e_copiado_para_a_4():
    d = DriveFalso()
    d.por(P.sem_vendas, "ORIGCOPIA1", "ESP-X.mp4")  # a cópia do original (não é o disc)
    d.fora["DISCORIG01"] = {"id": "DISCORIG01", "name": "disc ESP-X.mp4"}
    painel = PainelFalso([ad("a1", "disc ESP-X")])
    funil(d, MetaFalsa({"a1": "v1"}), ClickupFalso({"v1": "DISCORIG01"}), painel).rodada()
    assert d.ops == [("copiar", "DISCORIG01", P.reprovado_disc)]


def test_disc_ja_na_4_nao_mexe():
    d = DriveFalso()
    d.por(P.reprovado_disc, "DISC4ANT01", "DISC TOP1-ESP-X.mp4")
    painel = PainelFalso([ad("a1", "DISC TOP1-ESP-X")])
    funil(d, MetaFalsa(), ClickupFalso(), painel).rodada()
    assert d.ops == [] and painel.gravados_anuncios[0]["situacao"] == "ja_estava"


def test_sem_registro_do_upload_busca_pelo_nome():
    d = DriveFalso()
    d.fora["ACHADO0001"] = {"id": "ACHADO0001", "name": "FRA-L-HOMME-INVISIBLE.mp4"}
    d.fora["OUTRO00001"] = {"id": "OUTRO00001", "name": "FRA-L-HOMME-INVISIBLE-V2.mp4"}
    painel = PainelFalso([ad("a1", "FRA-L-HOMME-INVISIBLE")])
    funil(d, MetaFalsa(), ClickupFalso(), painel).rodada()
    assert d.ops == [("copiar", "ACHADO0001", P.sem_vendas)]


def test_sem_arquivo_fica_nao_encontrado_e_desiste_depois_do_teto():
    d = DriveFalso()
    painel = PainelFalso([ad("a1", "ESP-SUMIU")])
    funil(d, MetaFalsa(), ClickupFalso(), painel).rodada()
    assert painel.gravados_anuncios[0]["situacao"] == "nao_encontrado"
    assert painel.gravados_anuncios[0]["tentativas"] == 1

    painel2 = PainelFalso([ad("a1", "ESP-SUMIU")],
                          tratados={"a1": {"situacao": "nao_encontrado", "tentativas": MAX_TENTATIVAS}})
    res = funil(DriveFalso(), MetaFalsa(), ClickupFalso(), painel2).rodada()
    assert res.reprovados_novos == 0 and painel2.gravados_anuncios == []


def test_anuncio_ja_tratado_nao_volta_e_antigo_nao_entra():
    d = DriveFalso()
    d.fora["ORIGEM0001"] = {"id": "ORIGEM0001", "name": "ESP-X.mp4"}
    painel = PainelFalso([ad("a1", "ESP-X"), ad("a2", "ESP-Y", visto="2026-11-20T10:00:00+00:00")],
                         tratados={"a1": {"situacao": "copiado", "tentativas": 1}})
    res = funil(d, MetaFalsa({"a1": "v1"}), ClickupFalso({"v1": "ORIGEM0001"}), painel).rodada()
    assert res.reprovados_novos == 0 and d.ops == []


def test_erro_de_escrita_vira_situacao_erro_e_tenta_de_novo_depois():
    d = DriveFalso()
    d.falhar_escrita = True
    d.fora["ORIGEM0001"] = {"id": "ORIGEM0001", "name": "ESP-X.mp4"}
    painel = PainelFalso([ad("a1", "ESP-X")])
    res = funil(d, MetaFalsa({"a1": "v1"}), ClickupFalso({"v1": "ORIGEM0001"}), painel).rodada()
    assert res.erros == 1
    assert painel.gravados_anuncios[0]["situacao"] == "erro"
    assert "escrita" in painel.gravados_anuncios[0]["detalhe"]


def test_teto_de_copias_por_rodada_deixa_o_resto_para_depois():
    d = DriveFalso()
    for i in range(3):
        d.fora[f"ORIGEM000{i}"] = {"id": f"ORIGEM000{i}", "name": f"ESP-{i}.mp4"}
    painel = PainelFalso([ad(f"a{i}", f"ESP-{i}") for i in range(3)])
    funil(d, MetaFalsa({f"a{i}": f"v{i}" for i in range(3)}),
          ClickupFalso({f"v{i}": f"ORIGEM000{i}" for i in range(3)}), painel, max_copias=2).rodada()
    assert len(d.ops) == 2 and len(painel.gravados_anuncios) == 2


def test_teto_de_anuncios_por_rodada_prioriza_nunca_tentados():
    painel = PainelFalso([ad("velho", "ESP-SUMIU-1"), ad("novo", "ESP-SUMIU-2")],
                         tratados={"velho": {"situacao": "nao_encontrado", "tentativas": 3}})
    res = funil(DriveFalso(), MetaFalsa(), ClickupFalso(), painel, max_anuncios=1).rodada()
    assert res.reprovados_novos == 1
    assert [r["ad_id"] for r in painel.gravados_anuncios] == ["novo"]


def test_pasta_2_tira_o_original_da_1_e_sobe_quem_ja_tem_anuncio():
    d = DriveFalso()
    d.por(P.roas_alto, "ORIGCOPIA1", "BRAND-ESP-TRES-MINUTOS-14-11-2026.mp4")
    d.por(P.entregue, "DISCENTREG1", "disc BRAND-ESP-TRES-MINUTOS-14112026.mp4")
    d.por(P.entregue, "DISCENTREG2", "disc ING-OUTRO.mp4")
    painel = PainelFalso()
    funil(d, MetaFalsa(), ClickupFalso(com_anuncio={"DISCENTREG2"}), painel).rodada()
    assert ("mover", "ORIGCOPIA1", P.roas_alto, P.originais) in d.ops
    assert ("mover", "DISCENTREG2", P.entregue, P.trafego) in d.ops
    assert not any(op[1] == "DISCENTREG1" for op in d.ops)  # sem anúncio ainda: fica na 2
    estagios = {r["drive_id"]: r["estagio"] for r in painel.gravados_arquivos}
    assert estagios == {"ORIGCOPIA1": "original_com_disc", "DISCENTREG1": "entregue", "DISCENTREG2": "no_trafego"}


def test_retrato_guarda_historico_e_marca_quem_saiu_da_central():
    d = DriveFalso()
    d.por(P.trafego, "MOVIDOAMAO", "disc ESP-A.mp4")
    antes = {
        "MOVIDOAMAO": {"drive_id": "MOVIDOAMAO", "estagio": "entregue", "entrou_por": "manual",
                       "entrou_em": "2026-11-20T00:00:00+00:00", "movido_em": "2026-11-20T00:00:00+00:00",
                       "historico": [{"em": "2026-11-20", "de": None, "para": "entregue", "por": "manual"}]},
        "SUMIU00001": {"drive_id": "SUMIU00001", "nome": "ESP-B.mp4", "estagio": "falta_disc", "historico": []},
    }
    painel = PainelFalso(arquivos=antes)
    funil(d, MetaFalsa(), ClickupFalso(), painel).rodada()
    linhas = {r["drive_id"]: r for r in painel.gravados_arquivos}
    assert linhas["MOVIDOAMAO"]["estagio"] == "no_trafego"
    assert linhas["MOVIDOAMAO"]["historico"][-1] == {"em": AGORA.isoformat(), "de": "entregue",
                                                     "para": "no_trafego", "por": "manual"}
    assert linhas["MOVIDOAMAO"]["entrou_em"] == "2026-11-20T00:00:00+00:00"
    assert linhas["SUMIU00001"]["estagio"] == "fora"
    assert len({frozenset(r) for r in painel.gravados_arquivos}) == 1  # PostgREST exige as mesmas chaves


def test_simulacao_nao_escreve_no_drive_nem_no_banco():
    d = DriveFalso()
    d.fora["ORIGEM0001"] = {"id": "ORIGEM0001", "name": "ESP-X.mp4"}
    d.por(P.entregue, "DISCENTREG1", "disc ING-Y.mp4")
    painel = PainelFalso([ad("a1", "ESP-X")])
    res = funil(d, MetaFalsa({"a1": "v1"}), ClickupFalso({"v1": "ORIGEM0001"}, {"DISCENTREG1"}), painel,
                simular=True).rodada()
    assert d.ops == []
    assert painel.gravados_anuncios == [] and painel.gravados_arquivos == [] and painel.estados == []
    assert res.copiados == 1 and res.movidos == 1 and len(res.acoes) == 2


def test_simulacao_sem_a_migration_segue():
    class SemTabela(PainelFalso):
        def anuncios_tratados(self):
            raise ErroDoSupabase("404", ausente=True)
    res = funil(DriveFalso(), MetaFalsa(), ClickupFalso(), SemTabela([ad("a1", "X")]), simular=True).rodada()
    assert res.nao_encontrados == 1


def test_agenda_nunca_levanta_e_grava_o_erro():
    class Quebrado(PainelFalso):
        def reprovados_abertos(self, desde):
            raise ErroDoSupabase("fora do ar")
    painel = Quebrado()
    t = [0.0]
    ag = Agenda(funil(DriveFalso(), MetaFalsa(), ClickupFalso(), painel), 900, relogio=lambda: t[0],
                atraso_inicial_s=0)
    assert ag.rodar_se_for_hora() is True
    assert "fora do ar" in painel.estados[-1]["erro"]
    assert ag.rodar_se_for_hora() is False  # só depois do intervalo
    t[0] = 901
    assert ag.rodar_se_for_hora() is True


# ── configuração ──────────────────────────────────────────────────────────────────────────────────

def test_config_padrao_simula_e_pede_desde_e_painel():
    fc = ConfigDoFunil.do_ambiente({})
    assert fc.simular is True and fc.intervalo_s == 900 and fc.pastas == PASTAS_PADRAO
    assert "REPROVADOS_FUNIL_DESDE" in fc.motivo_para_nao_ligar()
    fc = ConfigDoFunil.do_ambiente({"REPROVADOS_FUNIL_DESDE": "2026-11-24T00:00:00-03:00",
                                    "PAINEL_SUPABASE_URL": "https://x.supabase.co", "PAINEL_SUPABASE_SERVICE_ROLE_KEY": "k"})
    assert fc.motivo_para_nao_ligar() is None
    assert fc.desde == datetime(2026, 11, 24, 3, 0, tzinfo=timezone.utc)
    fc = ConfigDoFunil.do_ambiente({"REPROVADOS_FUNIL_DESDE": "2026-11-24", "REPROVADOS_FUNIL_SIMULAR": "0",
                                    "PAINEL_SUPABASE_URL": "u", "PAINEL_SUPABASE_SERVICE_ROLE_KEY": "k"})
    assert "GOOGLE_DRIVE_ESCRITA_REFRESH_TOKEN" in fc.motivo_para_nao_ligar()
    fc = ConfigDoFunil.do_ambiente({"REPROVADOS_FUNIL_PASTAS": json.dumps({"entregue": "OUTRA00000"})})
    assert fc.pastas.entregue == "OUTRA00000" and fc.pastas.trafego == PASTAS_PADRAO.trafego


# ── chamadas novas do Drive e da Meta ─────────────────────────────────────────────────────────────

def _drive(tratar) -> tuple[Drive, list[httpx.Request]]:
    pedidos: list[httpx.Request] = []

    def roteador(req: httpx.Request) -> httpx.Response:
        if req.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "tk", "expires_in": 3600})
        pedidos.append(req)
        return tratar(req)
    return Drive(httpx.Client(transport=httpx.MockTransport(roteador)), "c", "s", "r", dormir=lambda s: None), pedidos


def test_drive_copiar_e_mover():
    drive, pedidos = _drive(lambda req: httpx.Response(200, json={"id": "NOVO000001"}))
    assert drive.copiar("ORIGEM0001", "DESTINO001", "nome.mp4") == "NOVO000001"
    drive.mover("ARQUIVO001", "DE00000001", "PARA000001")
    copia, move = pedidos
    assert copia.method == "POST" and copia.url.path.endswith("/files/ORIGEM0001/copy")
    assert json.loads(copia.content) == {"parents": ["DESTINO001"], "name": "nome.mp4"}
    assert copia.url.params["supportsAllDrives"] == "true"
    assert move.method == "PATCH" and move.url.params["addParents"] == "PARA000001"
    assert move.url.params["removeParents"] == "DE00000001"


def test_drive_sem_escopo_de_escrita_diz_o_motivo():
    drive, _ = _drive(lambda req: httpx.Response(403, json={"error": {"message": "Request had insufficient authentication scopes."}}))
    with pytest.raises(ErroDoDrive, match="escrita"):
        drive.copiar("ORIGEM0001", "DESTINO001")


def test_drive_mover_recusado_traz_o_motivo_do_google():
    from upload_meta.drive import SemAcesso
    drive, _ = _drive(lambda req: httpx.Response(403, json={"error": {
        "code": 403, "message": "Increasing the number of parents is not allowed",
        "errors": [{"reason": "cannotAddParent", "message": "Increasing the number of parents is not allowed"}]}}))
    with pytest.raises(SemAcesso, match="cannotAddParent"):
        drive.mover("ARQUIVO001", "DE00000001", "PARA000001")


def test_drive_busca_por_nome_escapa_aspas():
    drive, pedidos = _drive(lambda req: httpx.Response(200, json={"files": [{"id": "A", "name": "x"}]}))
    assert drive.buscar_por_nome("L'HOMME") == [{"id": "A", "name": "x"}]
    assert "name contains 'L\\'HOMME'" in pedidos[0].url.params["q"]


def test_meta_criativos_dos_anuncios_pula_o_id_que_nao_existe():
    def roteador(req: httpx.Request) -> httpx.Response:
        ids = req.url.params["ids"].split(",")
        if "morto" in ids:
            return httpx.Response(400, json={"error": {"message": "Some of the aliases you requested do not exist",
                                                       "code": 100}})
        return httpx.Response(200, json={i: {"id": i, "creative": {"video_id": f"v-{i}"}} for i in ids})
    meta = Meta(httpx.Client(transport=httpx.MockTransport(roteador)), "tk", dormir=lambda s: None)
    assert meta.criativos_dos_anuncios(["a1", "morto", "a2"]) == {"a1": {"video_id": "v-a1"},
                                                                  "a2": {"video_id": "v-a2"}}
