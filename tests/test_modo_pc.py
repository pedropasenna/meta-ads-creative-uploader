"""Modo PC (UPLOAD_EXECUTOR=pc): a VPS decide e enfileira, o PC baixa para o disco e sobe."""

from __future__ import annotations

import os
from pathlib import Path
import time

import httpx
import pytest

from falsos import erro_meta
from test_processador import JPG, MP4, PASTA, contas_usadas, entrega_com_idiomas
from test_servico import SupabaseFalso
from upload_meta import api
from upload_meta.coordenador import Coordenador, descrever_pcs
from upload_meta.drive import Drive, ErroDoDrive
from upload_meta.fila import Fila
from upload_meta.local import ClienteVps, ErroDaVps, Executor
from upload_meta.meta import Meta
from upload_meta.supabase import Supabase


class Agora:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


class VpsDireta:
    """O ClienteVps do PC falando com a fila sem HTTP (a rota é a mesma de api.atender)."""

    def __init__(self, fila: Fila, pc: str = "SENNA"):
        self.fila, self.pc = fila, pc
        self.falhar_concluir = 0

    def _rota(self, rota, **corpo):
        return api.atender(self.fila, rota, {"pc": self.pc, **corpo})

    def pegar(self, quantos, **info):
        return self._rota("/v1/pegar", quantos=quantos, **info)["jobs"]

    def soltar(self):
        return self._rota("/v1/soltar")["devolvidos"]

    def renovar(self, ids):
        r = self._rota("/v1/renovar", ids=ids)
        return {"perdidos": r["perdidos"], "cancelados": r["cancelados"]}

    def enviado(self, job_id, meta_id):
        return self._rota("/v1/enviado", id=job_id, meta_id=meta_id)["ok"]

    def concluir(self, job_id, desfecho, **extra):
        if self.falhar_concluir:
            self.falhar_concluir -= 1
            raise ErroDaVps("sem conexão com a VPS: caiu")
        return self._rota("/v1/concluir", id=job_id, desfecho=desfecho, **extra)["ok"]


@pytest.fixture
def agora():
    return Agora()


@pytest.fixture
def fila(banco, agora):
    return Fila(banco, relogio=agora, prazo_posse_s=600)


@pytest.fixture
def supa_falso():
    return SupabaseFalso()


@pytest.fixture
def coord(proc, fila, supa_falso, agora, relogio):
    with httpx.Client(transport=httpx.MockTransport(supa_falso.tratar)) as http:
        yield Coordenador(proc, Supabase(http, "https://x.supabase.co", "service", dormir=relogio.dormir), fila,
                          intervalo_s=1, dormir=relogio.dormir, relogio=agora)


@pytest.fixture
def pc(fila, falsos, relogio, tmp_path):
    http = falsos.cliente()
    ex = Executor(VpsDireta(fila), Drive(http, "cid", "segredo", "refresh", relogio=relogio, dormir=relogio.dormir),
                  Meta(http, "meta-tk", relogio=relogio, dormir=relogio.dormir), tmp_path / "baixando",
                  paralelo=3, disco_max_gb=1, livre_min_gb=0.001, espera_video_s=60, relogio=relogio,
                  espaco_livre=lambda p: 50 * 1024 ** 3, dormir=relogio.dormir)
    yield ex
    http.close()


def trabalhar(ex: Executor, quantos: int = 10) -> list[dict]:
    """Uma rodada do PC: pega, faz um por um (sem threads) e confere os vídeos."""
    jobs = ex.vps.pegar(quantos)
    for j in jobs:
        ex.fazer(j)
    ex.conferir()
    return jobs


def test_pedido_vai_para_o_pc_e_a_resposta_e_a_mesma_de_antes(coord, pc, supa_falso, falsos, fila):
    entrega_com_idiomas(falsos)
    pid = supa_falso.pedido(f"/criativos {PASTA}")
    assert coord.uma_vez() is True
    # a VPS não subiu nada: só listou e decidiu
    assert falsos.imagens == {} and falsos.videos == {}
    assert pid not in supa_falso.concluidos
    assert {p["arquivo_drive_id"] for p in supa_falso.pendencias} == {"SEMIDI0001"}
    assert fila.contagem() == {"fila": 5, "andando": 0}

    jobs = trabalhar(pc)
    assert len(jobs) == 5 and {j["act"] for j in jobs} == {"act_222", "act_444", "act_555"}
    assert contas_usadas(falsos) == {
        "ESP-EL-MECANICO-C1G4-COPY-JOAOXYZ064.jpg": "act_555", "BRAND-FRA-LE-MECANICIEN-C1G4.mp4": "act_444",
        "ING-THE-MECHANIC-C1G4.jpg": "act_222", "THE-MECHANIC-v2.jpg": "act_222",
        "ALE-DER-MECHANIKER.jpg": "act_444"}
    assert falsos.videos == {"BRAND-FRA-LE-MECANICIEN-C1G4.mp4": MP4}
    assert list(pc.pasta.iterdir()) == []  # disco limpo

    assert coord.uma_vez() is True
    status, texto = supa_falso.concluidos[pid]
    assert status == "concluido"
    assert texto.startswith("*/criativos*\n5 de 5 na biblioteca.\nPor conta: USD 02: 2 · USD 04: 2 · USD 05: 1")
    assert "1 sem conta definida, esperando decisão no clickup" in texto
    assert supa_falso.resultados[pid]["pastas"][0]["por_conta"] == {
        "USD 02": {"subidos": 2, "ja_estavam": 0, "falhas": 0},
        "USD 04": {"subidos": 2, "ja_estavam": 0, "falhas": 0},
        "USD 05": {"subidos": 1, "ja_estavam": 0, "falhas": 0}}

    # mandar de novo: tudo "já estava", sem job nenhum para o PC
    pid2 = supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    assert fila.contagem() == {"fila": 0, "andando": 0}
    assert "5 já estavam lá antes" in supa_falso.concluidos[pid2][1]


def test_falha_no_pc_vira_erro_e_aparece_na_resposta(coord, pc, supa_falso, falsos, banco):
    entrega_com_idiomas(falsos)
    falsos.falhas_meta_imagem["ING-THE-MECHANIC-C1G4.jpg"] = erro_meta(400, "Invalid image", 100)
    pid = supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    trabalhar(pc)
    coord.uma_vez()
    texto = supa_falso.concluidos[pid][1]
    assert "4 de 5 na biblioteca" in texto and "Falharam 1" in texto and "Invalid image" in texto
    [erro] = banco.erros()
    assert (erro["arquivo_nome"], erro["etapa"], erro["conta"]) == ("ING-THE-MECHANIC-C1G4.jpg", "enviar", "USD 02")


def test_pedido_reivindicado_de_novo_continua_com_o_pc(coord, supa_falso, falsos, fila):
    entrega_com_idiomas(falsos)
    pid = supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    supa_falso.pedidos[0]["status"] = "pendente"  # o Supabase devolveu (passou do _abandono)
    assert coord.uma_vez() is False
    assert fila.contagem()["fila"] == 5 and pid not in supa_falso.concluidos


def test_posse_vencida_volta_para_a_fila_e_video_enviado_so_e_conferido(coord, supa_falso, falsos, fila, agora, pc):
    falsos.pasta("PASTA00001", nome="Entrega")
    falsos.arquivo("VIDESP0001", "ESP-VIDEO.mp4", "video/mp4", MP4, "PASTA00001")
    falsos.status_video = "processing"
    pid = supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()

    [job] = pc.vps.pegar(1)
    pc.fazer(job)  # subiu, avisou o meta_id, ficou conferindo... e o PC caiu
    inicios = sum(1 for p in falsos.pedidos if b"upload_phase=start" in p.content)
    assert inicios == 1

    agora.t += 601
    outro = VpsDireta(fila, pc="OUTRO")
    [de_novo] = outro.pegar(1)
    assert de_novo["id"] == job["id"] and de_novo["meta_id"] == "v1"
    assert pc.vps.renovar([job["id"]]) == {"perdidos": [job["id"]], "cancelados": []}  # o primeiro PC perdeu a posse

    falsos.status_video = "ready"
    pc.vps = outro
    pc.fazer(de_novo)
    pc.conferir()
    assert sum(1 for p in falsos.pedidos if b"upload_phase=start" in p.content) == 1  # não subiu de novo
    coord.uma_vez()
    assert "1 de 1 na biblioteca" in supa_falso.concluidos[pid][1]


def test_job_que_nunca_termina_desiste(fila, coord, supa_falso, falsos, agora):
    falsos.pasta("PASTA00001", nome="Entrega")
    falsos.arquivo("IMGESP0001", "ESP-X.jpg", "image/jpeg", JPG, "PASTA00001")
    pid = supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    vps = VpsDireta(fila)
    for _ in range(fila.max_tentativas):
        assert len(vps.pegar(1)) == 1
        agora.t += 601
    assert vps.pegar(1) == []
    coord.uma_vez()
    assert "não terminou este arquivo em 4 tentativas" in supa_falso.concluidos[pid][1]


def test_pendencia_decidida_na_tela_sobe_pelo_pc(coord, pc, supa_falso, falsos):
    entrega_com_idiomas(falsos)
    supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    trabalhar(pc)
    coord.uma_vez()
    p = supa_falso.decidir("SEMIDI0001", "USD 01")
    falsos.falhas_meta_imagem["EL-MECANICO-v3.jpg"] = erro_meta(400, "Invalid image", 100)
    coord.uma_vez()
    trabalhar(pc)
    coord.uma_vez()
    assert (p["status"], p["detalhe"]) == ("erro", "Enviar para a Meta: Meta: Invalid image · código 100 · fbtrace_id abc")
    # decidida de novo depois do erro: rodada nova, mesmo id
    del falsos.falhas_meta_imagem["EL-MECANICO-v3.jpg"]
    supa_falso.decidir("SEMIDI0001", "USD 01")
    coord.uma_vez()
    trabalhar(pc)
    coord.uma_vez()
    assert (p["status"], p["detalhe"]) == ("enviada", None)
    assert contas_usadas(falsos)["EL-MECANICO-v3.jpg"] == "act_111"


def test_mesmo_arquivo_em_dois_pedidos_sobe_uma_vez(coord, pc, supa_falso, falsos):
    falsos.pasta("PASTA00001", nome="Entrega")
    falsos.arquivo("IMGESP0001", "ESP-X.jpg", "image/jpeg", JPG, "PASTA00001")
    p1 = supa_falso.pedido(f"/criativos {PASTA}")
    p2 = supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    coord.uma_vez()
    trabalhar(pc)  # pega o primeiro; o segundo vira "já estava" na hora de pegar
    trabalhar(pc)
    coord.uma_vez()
    assert len(falsos.imagens) == 1
    assert "1 de 1 na biblioteca" in supa_falso.concluidos[p1][1]
    assert "1 já estavam lá antes" in supa_falso.concluidos[p2][1]


def test_aviso_que_falha_e_reenviado_e_segura_a_posse(coord, pc, supa_falso, falsos):
    falsos.pasta("PASTA00001", nome="Entrega")
    falsos.arquivo("IMGESP0001", "ESP-X.jpg", "image/jpeg", JPG, "PASTA00001")
    pid = supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    pc.vps.falhar_concluir = 1
    [job] = trabalhar(pc)
    assert pc.segurados() == [job["id"]]
    pc.renovar()
    coord.uma_vez()
    assert pid not in supa_falso.concluidos
    pc.reenviar_avisos()
    assert pc.segurados() == []
    coord.uma_vez()
    assert "1 de 1 na biblioteca" in supa_falso.concluidos[pid][1]


def test_sem_espaco_no_disco(coord, pc, supa_falso, falsos):
    falsos.pasta("PASTA00001", nome="Entrega")
    falsos.arquivo("IMGESP0001", "ESP-X.jpg", "image/jpeg", JPG, "PASTA00001")
    pid = supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    pc._espaco_livre = lambda p: 0
    assert pc.espaco_ok() is False
    trabalhar(pc)
    coord.uma_vez()
    assert "não cabe no disco do PC" in supa_falso.concluidos[pid][1]


def test_limpeza_de_disco(pc, tmp_path):
    sobra = pc.pasta / "77-ABCDEFGHIJ"
    sobra.write_bytes(b"x" * 10)
    assert pc.limpar_tudo() == 1 and not sobra.exists()
    velha, nova = pc.pasta / "1-A", pc.pasta / "2-B"
    velha.write_bytes(b"x")
    nova.write_bytes(b"x")
    dois_dias = time.time() - 2 * 24 * 3600
    os.utime(velha, (dois_dias, dois_dias))
    pc.logs = tmp_path / "logs"
    pc.logs.mkdir()
    log_velho = pc.logs / "upload-meta.log.3"
    log_velho.write_text("x")
    quinze = time.time() - 15 * 24 * 3600
    os.utime(log_velho, (quinze, quinze))
    assert pc.faxina() == 2
    assert not velha.exists() and nova.exists() and not log_velho.exists()
    # o painel guarda cada limpeza (a do início e a automática) e mostra o espaço
    e = pc.painel.estado()
    assert [(l["tipo"], l["arquivos"]) for l in e["limpezas"]] == [("automática", 2), ("ao iniciar", 1)]
    assert e["limpezas"][1]["bytes"] == 10
    d = pc.disco()
    assert (d["usado"], d["logs"], d["travado"]) == (1, 0, False) and d["proxima_faxina"] > time.time()


def test_download_retoma_e_confere_md5(falsos, relogio, tmp_path):
    dados = b"0123456789" * 1000
    falsos.pasta("PASTA00001")
    falsos.arquivo("VIDGRANDE1", "x.mp4", "video/mp4", dados, "PASTA00001")
    cortes = {"n": 0}
    original = falsos.tratar

    def tratar(req):
        r = original(req)
        if req.url.params.get("alt") == "media" and cortes["n"] == 0:
            cortes["n"] += 1
            return httpx.Response(200, stream=_Corta(r.content[:3000]))
        return r
    with httpx.Client(transport=httpx.MockTransport(tratar)) as http:
        d = Drive(http, "cid", "segredo", "refresh", relogio=relogio, dormir=relogio.dormir)
        destino = tmp_path / "v"
        d.baixar_para("VIDGRANDE1", destino, tamanho=len(dados), md5=falsos.itens["VIDGRANDE1"]["md5"])
        assert destino.read_bytes() == dados
        assert any(p.headers.get("range") == "bytes=3000-" for p in falsos.pedidos)
        with pytest.raises(ErroDoDrive, match="md5"):
            d.baixar_para("VIDGRANDE1", destino, tamanho=len(dados), md5="errado")
        assert not destino.exists()


class _Corta(httpx.SyncByteStream):
    """Entrega uns bytes e derruba a conexão."""

    def __init__(self, parte: bytes):
        self.parte = parte

    def __iter__(self):
        yield self.parte
        raise httpx.ReadError("conexão caiu")


def test_api_http_exige_token(fila):
    token = "t" * 32
    srv = api.criar_servidor(fila, token, 0, host="127.0.0.1")
    import threading
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        with httpx.Client() as http:
            assert http.get(f"{url}/saude").json() == {"ok": True}
            assert http.post(f"{url}/v1/pegar", json={"pc": "X", "quantos": 1}).status_code == 401
            assert http.post(f"{url}/v1/pegar", json={"pc": "X", "quantos": 1},
                             headers={"Authorization": "Bearer errado"}).status_code == 401
            vps = ClienteVps(http, url, token, "SENNA", dormir=lambda s: None)
            assert vps.pegar(2) == [] and vps.renovar([5]) == {"perdidos": [5], "cancelados": []}
            with pytest.raises(ErroDaVps, match="recusou o token"):
                ClienteVps(http, url, "x" * 32, "SENNA", dormir=lambda s: None).pegar(1)
            r = http.post(f"{url}/v1/concluir", json={"pc": "X", "id": 1, "desfecho": "?"},
                          headers={"Authorization": f"Bearer {token}"})
            assert r.status_code == 400
        assert "PC SENNA ok" in descrever_pcs(fila, agora=fila._agora())
    finally:
        srv.shutdown()


def test_descrever_pcs(fila, agora):
    assert descrever_pcs(fila, agora.t) == "nenhum PC conectou ainda · 0 na fila, 0 subindo"
    fila.visto("SENNA")
    assert descrever_pcs(fila, agora.t + 60) == "PC SENNA ok · 0 na fila, 0 subindo"
    assert descrever_pcs(fila, agora.t + 600) == "PC SENNA sem sinal há 10 min · 0 na fila, 0 subindo"


def test_laco_real_com_threads(coord, pc, supa_falso, falsos):
    import threading
    falsos.pasta("PASTA00001", nome="Entrega")
    for i in range(5):
        falsos.arquivo(f"IMGESP000{i}", f"ESP-X{i}.jpg", "image/jpeg", JPG + bytes([i]), "PASTA00001")
    pid = supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    parar = threading.Event()
    t = threading.Thread(target=pc.rodar, args=(parar, 0.02), daemon=True)
    t.start()
    fim = time.time() + 10
    while time.time() < fim and len(falsos.imagens) < 5:
        time.sleep(0.02)
    parar.set()
    t.join(5)
    assert not t.is_alive()
    coord.uma_vez()
    assert "5 de 5 na biblioteca" in supa_falso.concluidos[pid][1]
    assert list(pc.pasta.iterdir()) == []


def test_config_do_modo_pc():
    from upload_meta.config import Config, ConfigInvalida
    from upload_meta.local import ConfigLocal, ler_arquivo_env
    base = {"META_TOKEN": "t", "META_CONTAS": '{"USD 01": "act_1"}', "GOOGLE_OAUTH_CLIENT_ID": "c",
            "GOOGLE_OAUTH_CLIENT_SECRET": "s", "GOOGLE_OAUTH_REFRESH_TOKEN": "r"}
    assert Config.do_ambiente(base).executor == "vps"
    with pytest.raises(ConfigInvalida, match="UPLOAD_API_TOKEN"):
        Config.do_ambiente(base | {"UPLOAD_EXECUTOR": "pc"})
    cfg = Config.do_ambiente(base | {"UPLOAD_EXECUTOR": "PC", "UPLOAD_API_TOKEN": "x" * 32})
    assert (cfg.executor, cfg.api_porta) == ("pc", 8097)
    local = {k: v for k, v in base.items() if k != "META_CONTAS"} | {"UPLOAD_API_TOKEN": "x" * 32}
    with pytest.raises(ConfigInvalida, match="https"):
        ConfigLocal.do_ambiente(local | {"UPLOAD_VPS_URL": "http://upload.exemplo.com"})
    c = ConfigLocal.do_ambiente(local | {"UPLOAD_VPS_URL": "https://upload.exemplo.com/", "UPLOAD_PARALELO": "4",
                                         "UPLOAD_PASTA": "D:/tmp/up"})
    assert (c.vps_url, c.paralelo, str(c.pasta)) == ("https://upload.exemplo.com", 4, str(Path("D:/tmp/up")))


def test_arquivo_env(tmp_path):
    from upload_meta.local import ler_arquivo_env
    p = tmp_path / "local.env"
    p.write_text("\ufeff# comentário\nA=1\n\nB='{\"x\": 1}'\nC = c = d\n", encoding="utf-8")
    assert ler_arquivo_env(p) == {"A": "1", "B": "'{\"x\": 1}'", "C": "c = d"}


def test_no_grupo_vai_so_a_reacao(coord, pc, supa_falso, falsos):
    entrega_com_idiomas(falsos)  # 5 sobem (incluindo ALE na USD 04), 1 sem idioma espera decisão
    pid = supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    trabalhar(pc)
    coord.uma_vez()
    assert supa_falso.reacoes[pid] == "⚠️"
    assert "5 de 5 na biblioteca" in supa_falso.concluidos[pid][1]  # o texto vai para o banco (aba Upload Meta)
    pid2 = supa_falso.pedido(f"/criativos USD 01 {PASTA}")
    coord.uma_vez()
    trabalhar(pc)
    coord.uma_vez()
    assert supa_falso.reacoes[pid2] == "⚠️"  # SEMIDI0001 continua sem idioma/conta
    pid3 = supa_falso.pedido("/criativos erros")
    coord.uma_vez()
    assert supa_falso.reacoes[pid3] is None  # consulta: responde em texto
    pid4 = supa_falso.pedido("/criativos USD 01")
    coord.uma_vez()
    assert supa_falso.reacoes[pid4] == "❌"


def test_reacao_do_pedido():
    from upload_meta.reacao import reacao_do_pedido as r

    def up(**p):
        return {"tipo": "upload", "pastas": [{"subidos": 0, "ja_estavam": 0, "total_falhas": 0, "aguardando": 0,
                                               "erro_do_pedido": None, **p}]}
    assert r("concluido", up(subidos=3)) == "✅"
    assert r("concluido", up(ja_estavam=3)) == "✅"
    assert r("concluido", up(subidos=3, total_falhas=1)) == "⚠️"
    assert r("concluido", up(subidos=3, aguardando=2)) == "⚠️"
    assert r("concluido", up(aguardando=2)) == "⚠️"
    assert r("concluido", up(total_falhas=2)) == "❌"
    assert r("concluido", up(erro_do_pedido="pasta sem acesso")) == "❌"
    assert r("concluido", up()) == "⚠️"  # nenhuma imagem ou vídeo na pasta
    assert r("erro", {"tipo": "interno"}) == "❌"
    assert r("concluido", {"tipo": "consulta_erros", "abertos": 1}) is None
    assert r("cancelado", up(subidos=3)) == "🚫"
    assert r("cancelado", None) == "🚫"


# --- cancelamento na tela (17/11/2026) ---------------------------------------------------------

def test_cancelar_antes_do_pc_pegar_nao_sobe_nada(coord, pc, supa_falso, falsos, fila):
    entrega_com_idiomas(falsos)
    pid = supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    assert fila.contagem()["fila"] == 5
    assert supa_falso.cancelar(pid) == "cancelando"
    assert coord.uma_vez() is True
    status, texto = supa_falso.concluidos[pid]
    assert status == "cancelado" and supa_falso.reacoes[pid] == "🚫"
    assert texto.startswith("Cancelado na tela.")
    assert "5 arquivo(s) não subiram: o pedido foi cancelado." in texto
    assert supa_falso.resultados[pid]["pastas"][0]["cancelados"] == 5
    assert fila.contagem() == {"fila": 0, "andando": 0}
    assert trabalhar(pc) == [] and falsos.imagens == {} and falsos.videos == {}
    assert {p["status"] for p in supa_falso.pendencias} == {"descartada"}
    assert coord.uma_vez() is False  # não fecha de novo


def test_cancelar_com_o_pc_no_meio_para_o_arquivo(coord, pc, supa_falso, falsos, fila):
    falsos.pasta("PASTA00001", nome="Entrega")
    falsos.arquivo("VIDESP0001", "ESP-VIDEO.mp4", "video/mp4", MP4, "PASTA00001")
    falsos.arquivo("IMGESP0001", "ESP-X.jpg", "image/jpeg", JPG, "PASTA00001")
    pid = supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    jobs = pc.vps.pegar(10)
    assert len(jobs) == 2
    for j in jobs:
        pc._ativos.add(int(j["id"]))  # como no laço: conta como ocupado antes de começar

    # cancelam na tela enquanto o vídeo baixa: a VPS fecha o pedido, o PC sabe na renovação seguinte
    original = pc.painel.progresso

    def baixando(jid, n):
        if pid not in supa_falso.concluidos:
            supa_falso.cancelar(pid)
            coord.uma_vez()
            pc.renovar()
        original(jid, n)
    pc.painel.progresso = baixando
    for j in jobs:
        pc.fazer(j)
    pc.conferir()

    assert supa_falso.concluidos[pid][0] == "cancelado"
    assert not any(b"upload_phase=start" in p.content for p in falsos.pedidos)  # o vídeo não começou a subir
    assert falsos.imagens == {}
    assert list(pc.pasta.iterdir()) == []  # o que baixou foi apagado
    assert pc.painel.contadores["cancelados"] == 2 and pc.painel.contadores["falharam"] == 0
    assert pc.segurados() == [] and fila.contagem() == {"fila": 0, "andando": 0}


def test_video_ja_enviado_quando_cancela_conta_como_subido(coord, pc, supa_falso, falsos, banco):
    falsos.pasta("PASTA00001", nome="Entrega")
    falsos.arquivo("VIDESP0001", "ESP-VIDEO.mp4", "video/mp4", MP4, "PASTA00001")
    falsos.status_video = "processing"
    pid = supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    trabalhar(pc)  # enviou; a Meta ainda processa
    supa_falso.cancelar(pid)
    coord.uma_vez()
    status, texto = supa_falso.concluidos[pid]
    assert status == "cancelado" and "1 de 1 na biblioteca" in texto and "ainda processando na Meta" in texto
    assert banco.ja_enviado("USD 05", "VIDESP0001", None)


def test_pc_que_termina_job_cancelado_registra_o_envio(coord, pc, supa_falso, falsos, banco):
    falsos.pasta("PASTA00001", nome="Entrega")
    falsos.arquivo("IMGESP0001", "ESP-X.jpg", "image/jpeg", JPG, "PASTA00001")
    pid = supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    [job] = pc.vps.pegar(1)
    supa_falso.cancelar(pid)
    coord.uma_vez()  # cancelado antes de o PC renovar: ele não sabe e termina de subir
    assert supa_falso.concluidos[pid][0] == "cancelado"
    pc.fazer(job)
    assert "ESP-X.jpg" in falsos.imagens
    assert banco.ja_enviado("USD 05", "IMGESP0001", None)  # mandar a pasta de novo não sobe outra vez
    pid2 = supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    assert "1 já estavam lá antes" in supa_falso.concluidos[pid2][1]


def test_cancelado_sem_lote_so_fecha(coord, supa_falso):
    pid = supa_falso.pedido(f"/criativos {PASTA}", status="processando", tentativas=1)
    supa_falso.cancelar(pid)
    coord._retomar_agora = False
    assert coord.uma_vez() is True
    assert supa_falso.concluidos[pid] == ("cancelado", "Cancelado na tela antes de subir.")
    assert supa_falso.reacoes[pid] == "🚫"


def test_banco_antigo_ganha_a_coluna_do_cancelamento(tmp_path):
    import sqlite3
    from upload_meta.banco import Banco
    caminho = tmp_path / "velho.db"
    c = sqlite3.connect(caminho)
    c.execute("CREATE TABLE lotes (id INTEGER PRIMARY KEY, origem TEXT NOT NULL, ref_id TEXT NOT NULL,"
              " mensagem_id TEXT, estado TEXT NOT NULL, resposta TEXT, criado_em REAL NOT NULL, fechado_em REAL,"
              " UNIQUE (origem, ref_id))")
    c.commit()
    c.close()
    b = Banco(str(caminho))
    assert "cancelado_em" in {r["name"] for r in b._c.execute("PRAGMA table_info(lotes)")}
    b.fechar()
    Banco(str(caminho)).fechar()  # de novo: não tenta acrescentar outra vez
