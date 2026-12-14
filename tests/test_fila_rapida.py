"""19/11/2026 (red team da lentidão): prioridade na fila, foto com posição e previsão, PC que religa devolve
o que tinha, versão só do código do PC, dreno sem esperar a Meta, limite da Meta no envio e medição por parte."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from test_atualizacao import TOKEN, V1, V2, Cena, instalar
from test_modo_pc import VpsDireta, agora, coord, fila, pc, supa_falso, trabalhar  # noqa: F401 - fixtures
from test_processador import MP4, PASTA
from upload_meta import api, versao
from upload_meta.fila import ENVELHECER_MB_POR_MIN, MB, PROCESSAR_META_S
from upload_meta.local import Executor, _texto_da_medicao
from upload_meta.meta import ESPERA_LIMITE_ENVIO_S, TENTATIVAS_NO_LIMITE, LimiteDaMeta, Meta, uso_da_meta
from upload_meta.supabase import Supabase
from upload_meta.versao import impressao, impressao_do_pc, montar_pacote

REPO = Path(__file__).resolve().parents[1]


def lote(fila, ref: str, *tamanhos_mb: float, tipo: str = "video", origem: str = "pedido") -> list[int]:  # noqa: F811
    jobs = [{"indice": 0, "conta": "USD 01", "act": "act_111", "arquivo_drive_id": f"{ref}ARQ{i:04d}",
             "nome": f"{ref}-{i}.mp4", "mime": "video/mp4", "tamanho": int(mb * MB), "md5": None, "pastas": [],
             "tipo": tipo} for i, mb in enumerate(tamanhos_mb)]
    lid = fila.criar_lote(origem, ref, None, {"resultados": [{"link": "L"}]}, jobs)
    return [j["id"] for j in fila.jobs_do_lote(lid)]


# --- prioridade ----------------------------------------------------------------------------

def test_pedido_pequeno_passa_na_frente_do_gigante_e_a_espera_conta(fila, agora):  # noqa: F811
    gigante = lote(fila, "GIG", *[600] * 30)          # 18 GB
    agora.t += 60
    pequeno = lote(fila, "PEQ", 100, 100)               # chegou 1 min depois, 200 MB
    assert [j["id"] for j in fila.pegar("SENNA", 2)] == pequeno
    assert fila.pegar("SENNA", 1)[0]["id"] == gigante[0]
    for jid in (*pequeno, gigante[0]):
        fila.concluir("SENNA", jid, "processando", meta_id=f"v{jid}")

    # o gigante esperou o bastante: um pequeno novo não passa mais na frente dele
    agora.t += (18_000 / ENVELHECER_MB_POR_MIN) * 60
    novo = lote(fila, "NOV", 100)
    assert fila.pegar("SENNA", 1)[0]["id"] == gigante[1]
    assert novo[0] in [j["id"] for j in fila.pegar("SENNA", 40)]


def test_video_que_so_falta_conferir_vai_primeiro(fila, agora):  # noqa: F811
    [a] = lote(fila, "AAA", 50)
    [b] = lote(fila, "BBB", 900)
    [j] = fila.pegar("SENNA", 1)
    assert j["id"] == a
    fila.enviado("SENNA", a, "v-a")
    agora.t += 601  # o PC caiu: volta só para conferir, antes do vídeo de 900 MB que nunca começou
    assert [x["id"] for x in fila.pegar("OUTRO", 1)] == [a]
    assert fila.pegar("OUTRO", 1)[0]["id"] == b


def test_video_ja_na_meta_nao_vira_falha_por_tentativas(fila, agora):  # noqa: F811
    [a] = lote(fila, "AAA", 50)
    fila.pegar("SENNA", 1)
    fila.enviado("SENNA", a, "v-a")
    for _ in range(fila.max_tentativas):
        agora.t += 601
        fila.pegar("SENNA", 1)
    agora.t += 601
    assert fila.pegar("SENNA", 1) == []
    [j] = fila.jobs_do_lote(fila.lote_de("pedido", "AAA")["id"])
    assert (j["desfecho"], j["meta_id"]) == ("processando", "v-a")
    assert fila.banco.ja_enviado("USD 01", "AAAARQ0000", None)  # não sobe de novo em outro pedido


# --- PC que religa ---------------------------------------------------------------------------

def test_pc_que_religa_devolve_o_que_tinha_na_hora(fila, agora):  # noqa: F811
    lote(fila, "AAA", 10, 10, 10)
    meus = [j["id"] for j in fila.pegar("SENNA", 2)]
    [dele] = [j["id"] for j in fila.pegar("OUTRO", 1)]
    fila.enviado("SENNA", meus[0], "v1")
    fila.eventos()
    assert api.atender(fila, "/v1/soltar", {"pc": "SENNA"}) == {"devolvidos": 2}
    assert fila.contagem() == {"fila": 2, "andando": 1}
    # na tela: o que não chegou à Meta volta a 'fila'; o vídeo já enviado segue 'processando'
    assert [it["status"] for _, it in fila.eventos()] == ["fila"]
    # sem esperar os 10 min: o vídeo enviado vem primeiro, só para conferir
    de_novo = fila.pegar("SENNA", 5)
    assert [j["id"] for j in de_novo] == [meus[0], meus[1]] and de_novo[0]["meta_id"] == "v1"
    assert dele not in [j["id"] for j in de_novo]


def test_executor_ao_ligar_devolve_e_dreno_nao_espera_a_meta(coord, pc, supa_falso, falsos, fila):  # noqa: F811
    falsos.pasta("PASTA00001", nome="Entrega")
    falsos.arquivo("VIDESP0001", "ESP-VIDEO.mp4", "video/mp4", MP4, "PASTA00001")
    falsos.status_video = "processing"
    supa_falso.pedido(f"/criativos {PASTA}")
    coord.uma_vez()
    [job] = trabalhar(pc)  # enviado, a Meta processa
    assert pc.segurados() == [job["id"]]  # a VPS ainda precisa saber que é dele (renovação)
    assert pc.em_maos() == []  # mas a atualização não espera a Meta terminar
    novo = Executor(VpsDireta(fila), pc.drive, pc.meta, pc.pasta, paralelo=3, relogio=pc._agora,
                    espaco_livre=lambda p: 50 * 1024 ** 3, dormir=pc._dormir)
    assert novo.vps.soltar() == 1
    [de_novo] = novo.vps.pegar(5)
    assert de_novo["id"] == job["id"] and de_novo["meta_id"]


# --- foto da fila ------------------------------------------------------------------------------

def test_foto_tem_posicao_previsao_e_vazao(fila, agora):  # noqa: F811
    assert fila.foto()["pedidos"] == [] and fila.foto()["vazao_mb_s"] is None
    a = lote(fila, "AAA", 50, 50, 50, 50)               # 200 MB
    agora.t += 1
    lote(fila, "BBB", 300)
    agora.t += 1
    c = lote(fila, "CCC", 50, origem="pendencia")
    # menor primeiro: a pendência, depois A (200 MB), e B (300 MB) espera
    assert [j["id"] for j in fila.pegar("SENNA", 3)] == [c[0], a[0], a[1]]
    foto = fila.foto()
    assert foto["vazao_mb_s"] is None  # nada chegou à Meta ainda
    por = {(x["pedido_id"] or x["pendencia_id"]): x for x in foto["pedidos"]}
    assert {por["CCC"]["na_frente"], por["AAA"]["na_frente"]} == {0, 1} and por["BBB"]["na_frente"] == 2
    assert por["AAA"]["subindo"] == 2 and por["BBB"]["previsao_s"] is None

    # em 5 min a Meta recebeu 2 vídeos de A e a imagem da pendência: 150 MB / 300 s
    for jid in a[:2]:
        fila.enviado("SENNA", jid, f"v{jid}")
    agora.t += 300
    fila.concluir("SENNA", c[0], "subiu", meta_id="h1")
    foto = fila.foto()
    assert foto["vazao_mb_s"] == pytest.approx(0.5, abs=0.05)
    por = {(x["pedido_id"] or x["pendencia_id"]): x for x in foto["pedidos"]}
    assert set(por) == {"AAA", "BBB"}  # a pendência terminou
    assert por["AAA"]["na_frente"] == 0 and por["AAA"]["comecou_em"] is not None
    assert (por["AAA"]["subindo"], por["AAA"]["processando"], por["AAA"]["fila"]) == (0, 2, 2)
    assert por["BBB"]["na_frente"] == 1 and por["BBB"]["comecou_em"] is None and por["BBB"]["fila"] == 1
    vazao = 150 * MB / 300
    assert por["AAA"]["previsao_s"] == round(100 * MB / vazao + PROCESSAR_META_S)
    assert por["BBB"]["previsao_s"] == round((100 + 300) * MB / vazao + PROCESSAR_META_S)
    assert foto["falta_mb"] == 400 and foto["fila_arquivos"] == 3 and foto["processando"] == 2
    json.dumps(foto)  # vai no RPC do Supabase


def test_vazao_ignora_o_que_veio_de_antes_das_colunas_e_a_hora_da_conferencia(fila, agora):  # noqa: F811
    """Deploy de 19/11: vídeo enviado antes (sem pego_em/enviado_em) e confirmado depois inflava a vazão."""
    ids = lote(fila, "AAA", 500, 500, 500, 500)
    fila.pegar("SENNA", 4)
    fila._c.execute("UPDATE jobs SET pego_em = NULL")  # pegos pela versão de antes
    for jid in ids:
        fila._c.execute("UPDATE jobs SET meta_id = ? WHERE id = ?", (f"v{jid}", jid))  # enviados antes
    agora.t += 30
    for jid in ids:
        fila.concluir("SENNA", jid, "subiu", meta_id=f"v{jid}")  # a conferência termina agora
    assert fila.vazao() is None
    assert all(j["enviado_em"] is None for j in fila.jobs_do_lote(fila.lote_de("pedido", "AAA")["id"]))


def test_batimento_manda_a_foto_e_banco_sem_migration_nao_para(fila):  # noqa: F811
    chamadas = []

    def tratar(req: httpx.Request) -> httpx.Response:
        corpo = json.loads(req.content)
        chamadas.append(corpo)
        if "_fila" in corpo:
            return httpx.Response(404, json={"code": "PGRST202", "message": "Could not find the function"})
        return httpx.Response(204)
    with httpx.Client(transport=httpx.MockTransport(tratar)) as http:
        supa = Supabase(http, "https://x.supabase.co", "k", dormir=lambda s: None)
        supa.batimento("2026-11-19T10:00:00Z", ["USD 01"], "h", fila=fila.foto())
        supa.batimento("2026-11-19T10:00:00Z", ["USD 01"], "h", fila=fila.foto())
    assert ["_fila" in c for c in chamadas] == [True, False, False]  # tenta uma vez, depois vai sem


# --- versão só do código do PC ---------------------------------------------------------------------

def test_mudanca_so_na_vps_nao_muda_a_versao_do_pc(tmp_path):
    a = instalar(tmp_path / "a")
    (a / "src/upload_meta/coordenador.py").write_text("X = 1\n", encoding="utf-8")
    b = instalar(tmp_path / "b")
    (b / "src/upload_meta/coordenador.py").write_text("X = 2\n", encoding="utf-8")
    assert impressao(a) != impressao(b) and impressao_do_pc(a) == impressao_do_pc(b)
    (b / "src/upload_meta/local.py").write_text(V2, encoding="utf-8")
    assert impressao_do_pc(a) != impressao_do_pc(b)
    (b / "src/upload_meta/local.py").write_text(V1, encoding="utf-8")
    (b / "src/upload_meta/painel_web/index.html").write_text("<p>", encoding="utf-8")
    assert impressao_do_pc(a) != impressao_do_pc(b)


def test_do_pc_cobre_o_que_o_servico_importa():
    r = subprocess.run([sys.executable, "-c", "import sys, upload_meta.local, upload_meta.atualizacao, "
                        "upload_meta.andamento; print(' '.join(m for m in sys.modules if m.startswith('upload_meta')))"],
                       capture_output=True, text=True, cwd=REPO, check=True)
    importados = {m.split(".", 1)[1] + ".py" if "." in m else "__init__.py" for m in r.stdout.split()}
    assert importados <= versao.DO_PC, importados - versao.DO_PC


def _cena_com_versao_pc(tmp_path, mudar_vps) -> Cena:
    cena = Cena(tmp_path, corpo_vps=V1)
    mudar_vps(cena.origem)
    cena.pacote = montar_pacote(cena.origem)
    cena.dados = cena.pacote.dados
    cena.resposta_versao = {"versao": cena.pacote.versao, "sha256": cena.pacote.sha256,
                            "tamanho": len(cena.pacote.dados), "versao_pc": cena.pacote.versao_pc}
    return cena


def test_pc_nao_drena_por_deploy_que_so_muda_a_vps(tmp_path):
    cena = _cena_com_versao_pc(tmp_path, lambda r: (r / "src/upload_meta/coordenador.py").write_text("X\n"))
    a = cena.atualizador(versao_pc=impressao_do_pc(cena.raiz))
    a.passo()
    assert a.resumo()["situacao"] == "em_dia" and cena.pedidos == ["/v1/versao"] and cena.drenos == []


def test_pc_se_atualiza_quando_o_codigo_dele_muda(tmp_path):
    cena = _cena_com_versao_pc(tmp_path, lambda r: (r / "src/upload_meta/local.py").write_text(V2, encoding="utf-8"))
    a = cena.atualizador(versao_pc=impressao_do_pc(cena.raiz))
    a.passo()
    assert cena.saiu == 1 and impressao_do_pc(cena.raiz) == cena.pacote.versao_pc
    assert a.resumo()["alvo"] == cena.pacote.versao_pc


def test_pc_antigo_ainda_atualiza_pela_versao_do_pacote(tmp_path):
    """O PC que está no ar hoje não conhece `versao_pc`: compara o pacote inteiro e chega no código novo."""
    cena = _cena_com_versao_pc(tmp_path, lambda r: (r / "src/upload_meta/coordenador.py").write_text("X\n"))
    a = cena.atualizador()  # sem versao_pc: como o código de antes
    a.passo()
    assert cena.saiu == 1 and impressao(cena.raiz) == cena.pacote.versao


# --- envio para a Meta ----------------------------------------------------------------------

def test_limite_no_meio_do_envio_espera_e_continua(falsos, relogio):
    falsos.limites_no_envio = 2
    falsos.uso_no_envio = {"call_count": 37, "total_time": 12, "total_cputime": 9}
    medicao: dict = {}
    with falsos.cliente() as http:
        meta = Meta(http, "meta-tk", relogio=relogio, dormir=relogio.dormir)
        vid = meta.enviar_video("act_111", "X.mp4", len(MP4), lambda i, f: MP4[i:f], medicao=medicao)
    assert falsos.videos["X.mp4"] == MP4 and vid == "v1"
    assert relogio.sonos.count(ESPERA_LIMITE_ENVIO_S) == 2
    assert medicao["esperas_limite"] == 2 and medicao["uso_meta_max"] == 37
    assert medicao["partes"] == -(-len(MP4) // falsos.trecho_meta) and medicao["bytes_parte_max"] == falsos.trecho_meta
    assert "partes de até" in _texto_da_medicao(medicao) and "uso da Meta 37%" in _texto_da_medicao(medicao)


def test_limite_que_nao_passa_vira_falha(falsos, relogio):
    falsos.limites_no_envio = TENTATIVAS_NO_LIMITE + 1
    with falsos.cliente() as http:
        meta = Meta(http, "meta-tk", relogio=relogio, dormir=relogio.dormir)
        with pytest.raises(LimiteDaMeta):
            meta.enviar_video("act_111", "X.mp4", len(MP4), lambda i, f: MP4[i:f])


def test_uso_da_meta_le_os_tres_cabecalhos():
    assert uso_da_meta({}) is None
    assert uso_da_meta({"x-app-usage": '{"call_count": 12, "total_time": 40}'}) == 40
    assert uso_da_meta({"x-ad-account-usage": '{"acc_id_util_pct": 71.5, "reset_time_duration": 999}'}) == 71.5
    assert uso_da_meta({"x-business-use-case-usage": json.dumps(
        {"123": [{"type": "ads_management", "call_count": 5, "total_cputime": 88,
                  "estimated_time_to_regain_access": 0}]})}) == 88
    assert uso_da_meta({"x-app-usage": "lixo"}) is None
