"""Velocidade do PC: download em várias conexões, host do envio de vídeo, e o ritmo escolhido no painel
(todos de uma vez ou em fila de N em N), que vale na hora."""

from __future__ import annotations

import json
import threading
import time

import httpx
import pytest

from test_modo_pc import _Corta, agora, coord, fila, pc, supa_falso  # noqa: F401 - fixtures
from test_processador import JPG, PASTA
from upload_meta import drive as modulo_drive
from upload_meta import local
from upload_meta.andamento import Painel, iniciar_servidor
from upload_meta.config import ConfigInvalida
from upload_meta.drive import Drive, ErroDoDrive
from upload_meta.local import ConfigLocal, EscolhaDoHost
from upload_meta.preferencias import Preferencias, Ritmo

DADOS = bytes(range(256)) * 40  # 10.240 bytes


@pytest.fixture
def segmento_pequeno(monkeypatch):
    monkeypatch.setattr(modulo_drive, "SEGMENTO_MIN", 1000)


def _drive(falsos, relogio, tratar=None):
    http = httpx.Client(transport=httpx.MockTransport(tratar or falsos.tratar))
    return http, Drive(http, "cid", "segredo", "refresh", relogio=relogio, dormir=relogio.dormir)


def _faixas(falsos) -> list[str]:
    return sorted(p.headers["range"] for p in falsos.pedidos if p.headers.get("range"))


# --- download em várias conexões ---------------------------------------------------------

def test_download_em_partes_junta_o_arquivo_inteiro(falsos, relogio, tmp_path, segmento_pequeno):
    falsos.pasta("PASTA00001")
    falsos.arquivo("VIDGRANDE1", "x.mp4", "video/mp4", DADOS, "PASTA00001")
    http, d = _drive(falsos, relogio)
    vistos: list[int] = []
    with http:
        d.baixar_para("VIDGRANDE1", tmp_path / "v", tamanho=len(DADOS), md5=falsos.itens["VIDGRANDE1"]["md5"],
                      progresso=vistos.append, conexoes=4)
    assert (tmp_path / "v").read_bytes() == DADOS
    assert _faixas(falsos) == ["bytes=0-2559", "bytes=2560-5119", "bytes=5120-7679", "bytes=7680-10239"]
    assert vistos[-1] == len(DADOS) and vistos == sorted(vistos)  # o progresso é a soma das partes, nunca volta


def test_download_em_partes_retoma_so_a_parte_que_caiu(falsos, relogio, tmp_path, segmento_pequeno):
    falsos.pasta("PASTA00001")
    falsos.arquivo("VIDGRANDE1", "x.mp4", "video/mp4", DADOS, "PASTA00001")
    cortou = threading.Event()

    def tratar(req):
        r = falsos.tratar(req)
        if req.headers.get("range") == "bytes=2560-5119" and not cortou.is_set():
            cortou.set()
            return httpx.Response(206, stream=_Corta(r.content[:1000]))
        return r
    http, d = _drive(falsos, relogio, tratar)
    with http:
        d.baixar_para("VIDGRANDE1", tmp_path / "v", tamanho=len(DADOS), md5=falsos.itens["VIDGRANDE1"]["md5"],
                      conexoes=4)
    assert (tmp_path / "v").read_bytes() == DADOS
    assert "bytes=3560-5119" in _faixas(falsos)  # continuou de onde parou, sem rebaixar a parte


def test_download_em_partes_cai_para_uma_conexao_se_o_range_for_ignorado(falsos, relogio, tmp_path, segmento_pequeno):
    falsos.pasta("PASTA00001")
    falsos.arquivo("VIDGRANDE1", "x.mp4", "video/mp4", DADOS, "PASTA00001")
    falsos.sem_faixas = True
    http, d = _drive(falsos, relogio)
    with http:
        d.baixar_para("VIDGRANDE1", tmp_path / "v", tamanho=len(DADOS), md5=falsos.itens["VIDGRANDE1"]["md5"],
                      conexoes=4)
    assert (tmp_path / "v").read_bytes() == DADOS


def test_download_em_partes_interrompido_nao_deixa_arquivo_que_parece_inteiro(falsos, relogio, tmp_path,
                                                                             segmento_pequeno):
    falsos.pasta("PASTA00001")
    falsos.arquivo("VIDGRANDE1", "x.mp4", "video/mp4", DADOS, "PASTA00001")

    class Cancelado(Exception):
        pass

    def progresso(n):
        raise Cancelado()
    http, d = _drive(falsos, relogio)
    with http, pytest.raises(Cancelado):  # é assim que o cancelamento na tela interrompe (local.py)
        d.baixar_para("VIDGRANDE1", tmp_path / "v", tamanho=len(DADOS), progresso=progresso, conexoes=4)
    assert not (tmp_path / "v").exists()
    falsos.sem_acesso.add("VIDGRANDE1")
    http, d = _drive(falsos, relogio)
    with http, pytest.raises(ErroDoDrive, match="não tem acesso"):
        d.baixar_para("VIDGRANDE1", tmp_path / "v", tamanho=len(DADOS), conexoes=4)
    assert not (tmp_path / "v").exists()


def test_arquivo_pequeno_baixa_numa_conexao_so(falsos, relogio, tmp_path):
    falsos.pasta("PASTA00001")
    falsos.arquivo("VIDGRANDE1", "x.mp4", "video/mp4", DADOS, "PASTA00001")
    http, d = _drive(falsos, relogio)
    with http:
        d.baixar_para("VIDGRANDE1", tmp_path / "v", tamanho=len(DADOS), conexoes=4)
    assert (tmp_path / "v").read_bytes() == DADOS and _faixas(falsos) == []


def test_conexoes_por_arquivo_dividem_o_teto(pc):  # noqa: F811
    pc.conexoes = 4
    for ativos, esperado in ((0, 4), (1, 4), (4, 4), (5, 3), (8, 2), (9, 1), (16, 1)):
        pc._ativos = set(range(ativos))
        assert pc.conexoes_por_arquivo() == esperado, ativos


# --- host do envio de vídeo ----------------------------------------------------------------

GRANDE = local.AMOSTRA_MIN


def test_escolha_do_host_alterna_mede_e_fica_com_o_mais_rapido():
    e = EscolhaDoHost("comparar")
    assert e.proximo(1000) == "graph"  # vídeo pequeno não entra na medição
    dados = []
    for _ in range(2 * local.AMOSTRAS_POR_HOST):
        host = e.proximo(GRANDE)
        dados.append(host)
        e.medir(host, GRANDE, 10.0 if host == "graph" else 8.0)  # o alternativo é 25% mais rápido
    assert dados[:4] == ["graph", "graph-video", "graph", "graph-video"]
    assert e.proximo(GRANDE) == "graph-video" and e.proximo(1000) == "graph-video"
    j = e.json()
    assert j["host"] == "graph-video" and j["medias"]["graph"]["amostras"] == local.AMOSTRAS_POR_HOST
    assert "graph-video.facebook.com" in j["motivo"]


def test_escolha_do_host_fica_no_de_sempre_sem_ganho_real():
    e = EscolhaDoHost("comparar")
    for _ in range(2 * local.AMOSTRAS_POR_HOST):
        host = e.proximo(GRANDE)
        e.medir(host, GRANDE, 10.0 if host == "graph" else 9.6)  # 4%: dentro do ruído
    assert e.json()["host"] == "graph"
    assert EscolhaDoHost("graph-video").proximo(10) == "graph-video"  # fixo no local.env: não mede
    with pytest.raises(ValueError):
        EscolhaDoHost("outro")


def _um_video(coord, pc, supa_falso, falsos):  # noqa: F811
    falsos.pasta("PASTA00001", nome="Entrega")
    falsos.arquivo("VIDESP0001", "ESP-VIDEO.mp4", "video/mp4", b"0123456789abcdefghij-video", "PASTA00001")
    supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    [job] = pc.vps.pegar(1)
    return job


def test_video_sobe_pelo_host_escolhido(coord, pc, supa_falso, falsos):  # noqa: F811
    pc.escolha = EscolhaDoHost("graph-video")
    pc.fazer(_um_video(coord, pc, supa_falso, falsos))
    assert falsos.hosts_de_video == ["graph-video.facebook.com"]
    assert list(falsos.videos) == ["ESP-VIDEO.mp4"]
    assert pc.escolha.json()["host"] == "graph-video"


def test_host_alternativo_que_falha_tenta_no_de_sempre_e_sai_de_uso(coord, pc, supa_falso, falsos):  # noqa: F811
    pc.escolha = EscolhaDoHost("graph-video")
    falsos.host_quebrado = "graph-video.facebook.com"
    pc.fazer(_um_video(coord, pc, supa_falso, falsos))
    pc.conferir()
    assert falsos.hosts_de_video == ["graph-video.facebook.com", "graph.facebook.com"]
    assert list(falsos.videos) == ["ESP-VIDEO.mp4"]  # o arquivo subiu mesmo assim
    assert pc.painel.estado()["contadores"]["subiram"] == 1
    j = pc.escolha.json()
    assert j["host"] == "graph" and "falhou" in j["motivo"]


# --- ritmo: preferências e o laço -------------------------------------------------------------

def test_preferencias_valem_gravam_e_voltam(tmp_path):
    arquivo = tmp_path / "pc" / "preferencias.json"
    p = Preferencias(arquivo, Ritmo("fila", 3), teto=16)
    assert p.json() == {"modo": "fila", "por_vez": 3, "teto": 16, "limite": 3}  # sem arquivo: o do local.env
    assert p.definir({"modo": "todos"}) == Ritmo("todos", 3) and p.limite() == 16
    assert p.definir({"modo": "fila", "por_vez": 1}) == Ritmo("fila", 1) and p.limite() == 1
    assert json.loads(arquivo.read_text(encoding="utf-8")) == {"ritmo": {"modo": "fila", "por_vez": 1}}
    assert Preferencias(arquivo, Ritmo("fila", 3), teto=16).ritmo == Ritmo("fila", 1)  # sobrevive ao reinício
    for ruim in ({"modo": "rapido"}, {"por_vez": 0}, {"por_vez": 17}, {"por_vez": "3"}, {"por_vez": True}, [1]):
        with pytest.raises(ValueError):
            p.definir(ruim)
    assert p.ritmo == Ritmo("fila", 1)  # pedido ruim não muda nada
    arquivo.write_text("{quebrado", encoding="utf-8")
    assert Preferencias(arquivo, Ritmo("fila", 3), teto=16).ritmo == Ritmo("fila", 3)
    assert Preferencias(None, Ritmo("fila", 40), teto=16).limite() == 16  # o padrão também respeita o teto


def test_config_do_ritmo_e_da_velocidade():
    base = {"UPLOAD_VPS_URL": "https://upload.exemplo.com", "UPLOAD_API_TOKEN": "x" * 32, "META_TOKEN": "t",
            "GOOGLE_OAUTH_CLIENT_ID": "c", "GOOGLE_OAUTH_CLIENT_SECRET": "s", "GOOGLE_OAUTH_REFRESH_TOKEN": "r"}
    c = ConfigLocal.do_ambiente(base)
    # "todos de uma vez" sem UPLOAD_PARALELO_MAX: 32 (19/11/2026; antes 16)
    assert (c.paralelo, c.teto, c.conexoes, c.host_video, c.atualizar) == (3, 32, 4, "comparar", True)
    assert c.atualizar_a_cada_s == 300
    c = ConfigLocal.do_ambiente(base | {"UPLOAD_PARALELO": "20", "UPLOAD_PARALELO_MAX": "8",
                                        "UPLOAD_CONEXOES_DOWNLOAD": "99", "UPLOAD_HOST_VIDEO": "Graph-Video",
                                        "UPLOAD_ATUALIZAR": "0", "UPLOAD_ATUALIZAR_A_CADA_S": "5"})
    assert (c.teto, c.conexoes, c.host_video, c.atualizar) == (20, 16, "graph-video", False)
    assert c.atualizar_a_cada_s == 30  # nunca mais rápido que isso
    assert ConfigLocal.do_ambiente(base | {"UPLOAD_PARALELO_MAX": "500"}).teto == local.TETO_MAXIMO
    with pytest.raises(ConfigInvalida, match="UPLOAD_HOST_VIDEO"):
        ConfigLocal.do_ambiente(base | {"UPLOAD_HOST_VIDEO": "outro"})


class _VpsQueAnota:
    """Por cima da VpsDireta: guarda quantos jobs o laço pediu de cada vez."""

    def __init__(self, vps):
        self._vps = vps
        self.pedidos: list[int] = []

    def pegar(self, quantos, **info):
        self.pedidos.append(quantos)
        return self._vps.pegar(quantos, **info)

    def __getattr__(self, nome):
        return getattr(self._vps, nome)


def _esperar(condicao, segundos=10.0) -> bool:
    fim = time.time() + segundos
    while time.time() < fim:
        if condicao():
            return True
        time.sleep(0.02)
    return False


def test_ritmo_muda_com_o_laco_rodando_e_o_dreno_segura_a_fila(coord, pc, supa_falso, falsos):  # noqa: F811
    falsos.pasta("PASTA00001", nome="Entrega")
    for i in range(6):
        falsos.arquivo(f"IMGESP000{i}", f"ESP-X{i}.jpg", "image/jpeg", JPG + bytes([i]), "PASTA00001")
    pid = supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()

    pc.vps = _VpsQueAnota(pc.vps)
    pc.teto = 6
    assert pc.definir_paralelo(1) == 1 and pc.definir_paralelo(99) == 6 and pc.definir_paralelo(0) == 1
    pc.drenar(True)  # atualização a caminho: o laço roda mas não pega nada
    parar = threading.Event()
    t = threading.Thread(target=pc.rodar, args=(parar, 0.02), daemon=True)
    t.start()
    try:
        time.sleep(0.3)
        assert pc.vps.pedidos == [] and falsos.imagens == {}
        pc.drenar(False)  # em fila, 1 por vez: nunca pede mais que 1
        assert _esperar(lambda: len(falsos.imagens) >= 2)
        assert set(pc.vps.pedidos) == {1}
        pc.definir_paralelo(6)  # "todos de uma vez" no painel: vale na hora
        assert _esperar(lambda: len(falsos.imagens) == 6)
        assert max(pc.vps.pedidos) > 1
    finally:
        parar.set()
        t.join(5)
    assert not t.is_alive()
    coord.uma_vez()
    assert "6 de 6 na biblioteca" in supa_falso.concluidos[pid][1]


def test_laco_sobrevive_a_erro_inesperado(pc, monkeypatch):  # noqa: F811
    chamadas = {"n": 0}

    def quebra():
        chamadas["n"] += 1
        raise RuntimeError("erro que ninguém previu")
    monkeypatch.setattr(pc, "espaco_ok", quebra)
    parar = threading.Event()
    t = threading.Thread(target=pc.rodar, args=(parar, 0.02), daemon=True)
    t.start()
    assert _esperar(lambda: chamadas["n"] >= 3)  # caiu, registrou e voltou a tentar
    assert t.is_alive()
    parar.set()
    t.join(5)


# --- o painel: a tela e o POST /config ---------------------------------------------------------

@pytest.fixture
def servidor():
    prefs = Preferencias(None, Ritmo("fila", 3), teto=16)
    painel = Painel()
    painel.extra = lambda: {"ritmo": prefs.json()}

    def configurar(pedido):
        prefs.definir(pedido)
        return prefs.json()
    srv = iniciar_servidor(painel, 0, configurar=configurar)
    yield f"http://127.0.0.1:{srv.server_address[1]}", prefs
    srv.shutdown()
    srv.server_close()


def test_painel_serve_a_tela_e_muda_o_ritmo(servidor):
    url, prefs = servidor
    r = httpx.get(f"{url}/")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert "script-src 'self'" in r.headers["content-security-policy"] and 'id="modo-todos"' in r.text
    for arquivo, tipo in (("renderer.js", "text/javascript"), ("style.css", "text/css")):
        r = httpx.get(f"{url}/{arquivo}")
        assert r.status_code == 200 and r.headers["content-type"].startswith(tipo) and len(r.content) > 500
    assert httpx.get(f"{url}/../local.py").status_code == 404 and httpx.get(f"{url}/local.env").status_code == 404

    r = httpx.post(f"{url}/config", json={"modo": "todos"})
    assert r.status_code == 200 and r.json() == {"modo": "todos", "por_vez": 3, "teto": 16, "limite": 16}
    r = httpx.post(f"{url}/config", json={"modo": "fila", "por_vez": 2}, headers={"Origin": url})
    assert r.status_code == 200 and prefs.ritmo == Ritmo("fila", 2)
    assert httpx.get(f"{url}/estado").json()["ritmo"]["limite"] == 2
    r = httpx.post(f"{url}/config", json={"por_vez": 99})
    assert r.status_code == 400 and "1 a 16" in r.json()["erro"]
    assert httpx.post(f"{url}/config", content=b"{nao e json", headers={"Content-Type": "application/json"}
                      ).status_code == 400
    assert httpx.post(f"{url}/outra", json={}).status_code == 404
    assert prefs.ritmo == Ritmo("fila", 2)


def test_pagina_de_fora_nao_mexe_no_servico(servidor):
    url, prefs = servidor
    corpo = json.dumps({"modo": "todos"})
    # formulário de um site qualquer (não dispara a checagem prévia do navegador): recusado pelo tipo
    for tipo in ("text/plain", "application/x-www-form-urlencoded"):
        assert httpx.post(f"{url}/config", content=corpo, headers={"Content-Type": tipo}).status_code == 415
    # outra origem, mesmo mandando JSON
    r = httpx.post(f"{url}/config", content=corpo, headers={"Content-Type": "application/json",
                                                            "Origin": "https://site-malicioso.example"})
    assert r.status_code == 403
    # outro nome apontado para 127.0.0.1 (DNS rebinding): nem lê nem muda
    host = {"Host": "site-malicioso.example"}
    assert httpx.get(f"{url}/estado", headers=host).status_code == 403
    assert httpx.post(f"{url}/config", content=corpo, headers={"Content-Type": "application/json", **host}
                      ).status_code == 403
    assert httpx.post(f"{url}/config", content=b"x" * 5000, headers={"Content-Type": "application/json"}
                      ).status_code == 413
    assert prefs.ritmo == Ritmo("fila", 3)


def test_estado_soma_a_velocidade_de_cada_sentido():
    t = {"agora": 100.0}
    p = Painel(relogio=lambda: t["agora"])
    for jid, fase in ((1, "baixando"), (2, "baixando"), (3, "enviando")):
        p.comecou({"id": jid, "nome": f"v{jid}.mp4", "tamanho": 10_000})
        p.fase(jid, fase)
    t["agora"] += 2
    for jid, feito in ((1, 2000), (2, 4000), (3, 1000)):
        p.progresso(jid, feito)
    assert p.estado()["velocidade"] == {"baixando": 3000, "enviando": 500}


@pytest.mark.parametrize("status, corpo, passa, trecho", [
    (200, {"id": "1"}, True, "/me -> 200"),
    (403, {"error": {"message": "(#4) Application request limit reached", "code": 4, "is_transient": True}},
     True, "limite de chamadas"),
    (400, {"error": {"message": "User request limit reached", "code": 17}}, True, "limite de chamadas"),
    (400, {"error": {"message": "Invalid OAuth access token", "code": 190}}, False, "#190"),
])
def test_verificar_aceita_limite_da_meta(tmp_path, capsys, status, corpo, passa, trecho):
    """Limite de chamadas do app não barra a instalação: a Meta reconheceu o token. Token inválido barra."""
    def responder(req: httpx.Request) -> httpx.Response:
        if req.url.host == "graph.facebook.com":
            return httpx.Response(status, json=corpo)
        if "oauth2" in req.url.host or "token" in req.url.path:
            return httpx.Response(200, json={"access_token": "a", "expires_in": 3600})
        return httpx.Response(200, json={"perdidos": [], "cancelados": []})

    base = {"UPLOAD_VPS_URL": "https://upload.exemplo.com", "UPLOAD_API_TOKEN": "x" * 32, "META_TOKEN": "t",
            "GOOGLE_OAUTH_CLIENT_ID": "c", "GOOGLE_OAUTH_CLIENT_SECRET": "s", "GOOGLE_OAUTH_REFRESH_TOKEN": "r",
            "UPLOAD_PASTA": str(tmp_path), "UPLOAD_DISCO_LIVRE_MIN_GB": "0.001"}
    with httpx.Client(transport=httpx.MockTransport(responder)) as http:
        ok = local.verificar(ConfigLocal.do_ambiente(base), http)
    saida = capsys.readouterr().out
    linha_meta = next(l for l in saida.splitlines() if "Meta:" in l)
    assert trecho in linha_meta and linha_meta.startswith("[ok]" if passa else "[FALHOU]")
    assert ok is passa, saida


# --- conferência dos vídeos: uma consulta para todos, pausa no limite da Meta (18/11/2026) -------------

def _tres_videos(coord, pc, supa_falso, falsos):  # noqa: F811
    falsos.pasta("PASTA00001", nome="Entrega")
    for n in (1, 2, 3):
        falsos.arquivo(f"VIDESP000{n}", f"ESP-VIDEO-{n}.mp4", "video/mp4", b"0123456789abcdefghij-video", "PASTA00001")
    supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    jobs = pc.vps.pegar(3)
    for j in jobs:
        pc.fazer(j)
    falsos.consultas_de_status = 0
    return jobs


def test_conferencia_consulta_todos_os_videos_de_uma_vez(coord, pc, supa_falso, falsos):  # noqa: F811
    _tres_videos(coord, pc, supa_falso, falsos)
    pc.conferir()
    assert falsos.consultas_de_status == 1  # antes: um GET por vídeo, a cada 10 s
    assert pc.painel.estado()["contadores"]["subiram"] == 3 and not pc._conferindo


def test_conferencia_pausa_no_limite_da_meta_sem_dar_ninguem_como_processando(coord, pc, supa_falso, falsos,  # noqa: F811
                                                                             relogio, caplog):
    _tres_videos(coord, pc, supa_falso, falsos)
    falsos.limite_no_status = True
    pc.conferir()
    feitas = falsos.consultas_de_status
    assert feitas >= 1 and "a Meta pediu para esperar" in caplog.text
    relogio.agora += local.PAUSA_LIMITE_S - 1  # o prazo do vídeo (60 s) já passou, mas a pausa não
    pc.conferir()
    assert falsos.consultas_de_status == feitas  # pausado: nenhuma chamada a mais
    assert len(pc._conferindo) == 3  # e ninguém foi dado como 'processando' sem outra chance
    falsos.limite_no_status = False
    relogio.agora += 1
    pc.conferir()
    assert falsos.consultas_de_status == feitas + 1
    assert pc.painel.estado()["contadores"]["subiram"] == 3


def test_conferencia_com_video_apagado_consulta_o_lote_um_por_um(coord, pc, supa_falso, falsos):  # noqa: F811
    _tres_videos(coord, pc, supa_falso, falsos)
    falsos.videos_apagados = {"v2"}
    pc.conferir()
    assert falsos.consultas_de_status == 1 + 3
    assert pc.painel.estado()["contadores"]["subiram"] == 2
    assert [vid for _, vid, _ in pc._conferindo.values()] == ["v2"]  # fica para a próxima passada (ou o prazo)


def test_estados_dos_videos_em_lotes_de_50(falsos):
    from upload_meta.meta import Meta
    with falsos.cliente() as http:
        estados = Meta(http, "meta-tk").estados_dos_videos([f"x{i}" for i in range(120)] + ["x0"])
    assert falsos.consultas_de_status == 3 and len(estados) == 120
    assert set(estados.values()) == {"ready"}
