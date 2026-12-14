"""Atualização automática do PC: a versão (impressão do código), o pacote que a VPS entrega, o
atualizador (baixa, confere, testa, drena, troca) e o lançador (desfaz a versão que não fica no ar)."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import threading
import zipfile
from pathlib import Path

import httpx
import pytest

from test_modo_pc import agora, fila  # noqa: F401 - fixtures
from upload_meta import api, versao
from upload_meta.atualizacao import Atualizador, ler_estado
from upload_meta.coordenador import descrever_pcs
from upload_meta.local import ClienteVps
from upload_meta.versao import PacoteInvalido, extrair, impressao, montar_pacote

REPO = Path(__file__).resolve().parents[1]
TOKEN = "t" * 32
V1 = "VALOR = 1\n"
V2 = "VALOR = 2\n"


def instalar(raiz: Path, corpo: str = V1, lock: str = "trava 1\n") -> Path:
    """Uma instalação mínima: o que a versão e o pacote olham."""
    pacote = raiz / "src" / "upload_meta"
    (pacote / "painel_web").mkdir(parents=True)
    (pacote / "__init__.py").write_text("", encoding="utf-8")
    (pacote / "local.py").write_text(corpo, encoding="utf-8")
    (pacote / "painel_web" / "index.html").write_text("<html></html>\n", encoding="utf-8")
    (raiz / "pyproject.toml").write_text('[project]\nname = "x"\n', encoding="utf-8")
    (raiz / "uv.lock").write_text(lock, encoding="utf-8")
    return raiz


def codigo(raiz: Path) -> str:
    return (raiz / "src" / "upload_meta" / "local.py").read_text(encoding="utf-8")


def _lancador():
    spec = importlib.util.spec_from_file_location("lancador_do_pc", REPO / "deploy" / "windows" / "lancador.py")
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo


lancador = _lancador()


# --- versão e pacote -------------------------------------------------------------------------

def test_versao_e_a_impressao_do_codigo(tmp_path):
    a, b = instalar(tmp_path / "a"), instalar(tmp_path / "b")
    v = impressao(a)
    assert len(v) == 12 and impressao(b) == v
    # fim de linha, bytecode e __pycache__ não contam (clone no Windows x VPS, Python que já rodou)
    (b / "src/upload_meta/local.py").write_bytes(V1.replace("\n", "\r\n").encode())
    (b / "src/upload_meta/__pycache__").mkdir()
    (b / "src/upload_meta/__pycache__/local.cpython-312.pyc").write_bytes(b"\0\1")
    (b / "README.md").write_text("fora do pacote", encoding="utf-8")
    assert impressao(b) == v
    # qualquer mudança de verdade conta: código, tela, dependência, arquivo a mais
    for mudar in (lambda r: (r / "src/upload_meta/local.py").write_text(V2, encoding="utf-8"),
                  lambda r: (r / "src/upload_meta/painel_web/index.html").write_text("<p>", encoding="utf-8"),
                  lambda r: (r / "uv.lock").write_text("trava 2\n", encoding="utf-8"),
                  lambda r: (r / "src/upload_meta/novo.py").write_text("", encoding="utf-8")):
        c = instalar(tmp_path / f"c{len(list(tmp_path.iterdir()))}")
        mudar(c)
        assert impressao(c) != v


def test_o_repositorio_tem_versao_e_cabe_no_pacote():
    assert versao.raiz_do_codigo() == REPO
    p = versao.pacote_local()
    assert p.versao == versao.versao_atual() == impressao(REPO) and len(p.versao) == 12
    nomes = zipfile.ZipFile(io.BytesIO(p.dados)).namelist()
    assert {"pyproject.toml", "uv.lock", "src/upload_meta/local.py", "src/upload_meta/atualizacao.py",
            "src/upload_meta/painel_web/index.html", "src/upload_meta/painel_web/renderer.js"} <= set(nomes)
    assert not [n for n in nomes if "__pycache__" in n or n.endswith(".pyc") or "env" in n.lower()]
    assert len(p.dados) < 2 * 1024 * 1024


def test_pacote_vai_e_volta_e_recusa_arquivo_fora_do_lugar(tmp_path):
    origem = instalar(tmp_path / "vps", V2)
    p = montar_pacote(origem)
    assert p.sha256 == hashlib.sha256(p.dados).hexdigest()
    extrair(p.dados, tmp_path / "pc")
    assert impressao(tmp_path / "pc") == p.versao and codigo(tmp_path / "pc") == V2

    def zipar(nomes: dict[str, str]) -> bytes:
        saida = io.BytesIO()
        with zipfile.ZipFile(saida, "w") as z:
            for nome, texto in nomes.items():
                z.writestr(nome, texto)
        return saida.getvalue()
    inteiro = {"pyproject.toml": "", "uv.lock": "", "src/upload_meta/__init__.py": ""}
    for fora in ("../fora.py", "src/upload_meta/../../fora.py", "/etc/passwd", "C:/Windows/x.py", "lancador.py",
                 "src/outro/x.py", "src/upload_meta/sub/../../../fora.py"):
        with pytest.raises(PacoteInvalido, match="fora do lugar"):
            extrair(zipar(inteiro | {fora: "x"}), tmp_path / "ruim")
        assert not (tmp_path / "ruim").exists() and not (tmp_path / "fora.py").exists()
    with pytest.raises(PacoteInvalido, match="incompleto"):
        extrair(zipar({"pyproject.toml": "", "src/upload_meta/__init__.py": ""}), tmp_path / "falta")
    with pytest.raises(PacoteInvalido, match="não é um zip"):
        extrair(b"isto nao e um zip", tmp_path / "lixo")


# --- a VPS entrega o próprio código -----------------------------------------------------------

@pytest.fixture
def vps_no_ar(fila):  # noqa: F811
    srv = api.criar_servidor(fila, TOKEN, 0, host="127.0.0.1")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def test_api_entrega_versao_e_pacote_so_com_token(vps_no_ar, tmp_path, monkeypatch):
    cab = {"Authorization": f"Bearer {TOKEN}"}
    for rota in ("/v1/versao", "/v1/pacote"):
        assert httpx.get(vps_no_ar + rota).status_code == 401
        assert httpx.get(vps_no_ar + rota, headers={"Authorization": "Bearer errado"}).status_code == 401
    info = httpx.get(f"{vps_no_ar}/v1/versao", headers=cab).json()
    r = httpx.get(f"{vps_no_ar}/v1/pacote", headers=cab)
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    assert info == {"versao": impressao(REPO), "sha256": hashlib.sha256(r.content).hexdigest(),
                    "tamanho": len(r.content), "versao_pc": versao.impressao_do_pc(REPO)}
    extrair(r.content, tmp_path / "pc")
    assert impressao(tmp_path / "pc") == info["versao"]  # o que chega é o que foi anunciado
    assert httpx.get(f"{vps_no_ar}/v1/outra", headers=cab).status_code == 404
    monkeypatch.setattr(versao, "pacote_local", lambda: None)  # VPS sem o código à mão (imagem antiga)
    assert httpx.get(f"{vps_no_ar}/v1/versao", headers=cab).status_code == 404
    assert httpx.get(f"{vps_no_ar}/v1/pacote", headers=cab).status_code == 404


def test_vps_sabe_a_versao_do_pc_e_avisa_enquanto_ele_nao_convergiu(vps_no_ar, fila, agora):  # noqa: F811
    daqui = versao.versao_do_pc_atual()  # o PC manda a versão do código dele, não a do pacote inteiro
    with httpx.Client() as http:
        ClienteVps(http, vps_no_ar, TOKEN, "ANTIGO", dormir=lambda s: None).pegar(0)  # PC de antes: não manda
        ClienteVps(http, vps_no_ar, TOKEN, "ATRASADO", dormir=lambda s: None, versao="aaaaaaaaaaaa").pegar(0)
        ClienteVps(http, vps_no_ar, TOKEN, "SENNA", dormir=lambda s: None, versao=daqui).pegar(0, limite=32)
    pcs = fila.pcs()
    assert pcs["SENNA"]["versao"] == daqui and not pcs["ANTIGO"].get("versao")
    assert descrever_pcs(fila, agora.t) == ("PC ANTIGO ok · PC ATRASADO ok (atualizando) · PC SENNA ok (32 por vez)"
                                            " · 0 na fila, 0 subindo")


# --- o atualizador -----------------------------------------------------------------------------

class Tempo:
    def __init__(self):
        self.t = 5_000.0

    def __call__(self):
        return self.t


class Cena:
    """Um PC instalado, uma VPS falsa com o pacote dela, e o serviço visto pelo atualizador."""

    def __init__(self, tmp_path: Path, corpo_vps: str = V2, lock_vps: str = "trava 1\n"):
        self.raiz = instalar(tmp_path / "pc")
        self.origem = instalar(tmp_path / "vps", corpo_vps, lock_vps)
        self.pacote = montar_pacote(self.origem)
        self.resposta_versao: dict | int = {"versao": self.pacote.versao, "sha256": self.pacote.sha256,
                                            "tamanho": len(self.pacote.dados)}
        self.dados = self.pacote.dados
        self.tempo = Tempo()
        self.pedidos: list[str] = []
        self.no_meio: list[int] = []
        self.drenos: list[bool] = []
        self.saiu = 0
        self.parando = False
        self.esperas = 0
        self.cair = False

    def tratar(self, req: httpx.Request) -> httpx.Response:
        self.pedidos.append(req.url.path)
        if self.cair:
            raise httpx.ConnectError("sem rede")
        if req.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, json={"erro": "token inválido"})
        if req.url.path == "/v1/versao":
            if isinstance(self.resposta_versao, int):
                return httpx.Response(self.resposta_versao, json={"erro": "x"})
            return httpx.Response(200, json=self.resposta_versao)
        return httpx.Response(200, content=self.dados, headers={"Content-Type": "application/zip"})

    def esperar(self, s: float) -> bool:
        self.esperas += 1
        self.tempo.t += s
        if self.no_meio:
            self.no_meio.pop()  # um arquivo termina a cada espera
        return self.parando

    def sair(self) -> None:
        self.saiu += 1

    def atualizador(self, **extra) -> Atualizador:
        http = httpx.Client(transport=httpx.MockTransport(self.tratar))
        opcoes = dict(segurados=lambda: list(self.no_meio), drenar=self.drenos.append, sair=self.sair,
                      relogio=self.tempo, esperar=self.esperar, importar=False)
        return Atualizador(http, "https://vps.exemplo", extra.pop("token", TOKEN), self.raiz,
                           extra.pop("versao", impressao(self.raiz)), **(opcoes | extra))


@pytest.fixture
def cena(tmp_path):
    return Cena(tmp_path)


def test_em_dia_nao_baixa_nada(tmp_path):
    cena = Cena(tmp_path, corpo_vps=V1)
    a = cena.atualizador()
    assert a.resumo()["situacao"] == "iniciando"
    a.passo()
    assert a.resumo() | {"conferido_em": None} == {
        "versao": impressao(cena.raiz), "automatica": True, "situacao": "em_dia", "alvo": None, "detalhe": None,
        "conferido_em": None, "desfeita": None, "desfeita_motivo": None}
    assert cena.pedidos == ["/v1/versao"] and cena.drenos == [] and cena.saiu == 0
    a.passo()  # só confere de novo depois de 5 min
    cena.tempo.t += 299
    a.passo()
    assert cena.pedidos == ["/v1/versao"]
    cena.tempo.t += 2
    a.passo()
    assert cena.pedidos == ["/v1/versao"] * 2
    assert not (cena.raiz / "atualizacao").exists()


def test_versao_nova_drena_troca_e_pede_para_reiniciar(cena):
    antes = impressao(cena.raiz)
    cena.no_meio = [11, 12]  # dois arquivos no meio: espera terminarem
    a = cena.atualizador()
    a.passo()
    assert cena.pedidos == ["/v1/versao", "/v1/pacote"]
    assert cena.drenos == [True] and cena.esperas == 2 and cena.saiu == 1  # segue drenando até o serviço sair
    assert codigo(cena.raiz) == V2 and impressao(cena.raiz) == cena.pacote.versao
    guardado = cena.raiz / "atualizacao" / "anterior"
    assert codigo(guardado) == V1 and impressao(guardado) == antes  # a volta está inteira
    assert not (cena.raiz / "atualizacao" / "novo").exists()
    estado = ler_estado(cena.raiz)
    assert estado == {"alvo": cena.pacote.versao, "anterior": antes, "inicios": 0, "dependencias": False,
                      "sincronizado": False, "em": estado["em"], "falharam": [], "situacao": "aplicada"}
    assert a.resumo()["situacao"] == "reiniciando" and a.resumo()["alvo"] == cena.pacote.versao


def test_dreno_tem_teto_e_servico_parando_adia(tmp_path):
    cena = Cena(tmp_path / "a")
    cena.esperar = lambda s: setattr(cena.tempo, "t", cena.tempo.t + s) or False  # ninguém termina nunca
    cena.no_meio = [1]
    a = cena.atualizador(dreno_max_s=20)
    a.passo()
    assert cena.saiu == 1 and codigo(cena.raiz) == V2  # passou do teto: troca assim mesmo (o job volta à fila)

    cena = Cena(tmp_path / "b")
    cena.no_meio, cena.parando = [1, 2, 3], True  # o serviço está parando por outro motivo
    a = cena.atualizador()
    a.passo()
    assert cena.drenos == [True, False] and cena.saiu == 0 and codigo(cena.raiz) == V1
    assert ler_estado(cena.raiz) == {}


@pytest.mark.parametrize("estrago, mensagem", [
    ("sha", "corrompido"), ("outra", "não é a versão anunciada"), ("sintaxe", "não compila"),
    ("fora", "fora do lugar"), ("lixo", "não é um zip"), ("401", "respondeu 401"), ("500", "respondeu 500")])
def test_pacote_ruim_nao_encosta_no_codigo(tmp_path, estrago, mensagem):
    cena = Cena(tmp_path, corpo_vps="def quebrado(:\n" if estrago == "sintaxe" else V2)
    token = TOKEN
    if estrago == "sha":
        cena.dados = cena.dados[:-1] + bytes([cena.dados[-1] ^ 1])
    elif estrago == "outra":
        cena.resposta_versao = cena.resposta_versao | {"versao": "0123456789ab"}
    elif estrago in ("fora", "lixo"):
        saida = io.BytesIO()
        with zipfile.ZipFile(saida, "a") as z:
            for nome in ("pyproject.toml", "uv.lock", "src/upload_meta/__init__.py", "../lancador.py"):
                z.writestr(nome, "")
        cena.dados = saida.getvalue() if estrago == "fora" else b"<html>erro do proxy</html>"
        cena.resposta_versao = cena.resposta_versao | {"sha256": hashlib.sha256(cena.dados).hexdigest()}
    elif estrago == "401":
        token = "x" * 32
    elif estrago == "500":
        cena.resposta_versao = 500
    a = cena.atualizador(token=token)
    a.passo()
    r = a.resumo()
    assert r["situacao"] == "erro" and mensagem in r["detalhe"], r
    assert codigo(cena.raiz) == V1 and cena.drenos == [] and cena.saiu == 0 and ler_estado(cena.raiz) == {}
    assert not (cena.raiz.parent / "lancador.py").exists()


def test_sem_pacote_sem_conexao_e_sem_versao(cena):
    cena.resposta_versao = 404  # VPS de antes desta versão
    a = cena.atualizador()
    a.passo()
    assert a.resumo()["situacao"] == "sem_pacote" and cena.pedidos == ["/v1/versao"]
    cena.cair = True
    cena.tempo.t += 301
    a.passo()
    assert a.resumo()["situacao"] == "sem_conexao" and "sem rede" in a.resumo()["detalhe"]
    cena.pedidos.clear()
    a = cena.atualizador(versao=versao.DESCONHECIDA)
    a.passo()
    assert a.resumo()["situacao"] == "erro" and cena.pedidos == [] and codigo(cena.raiz) == V1


def test_troca_que_falha_no_meio_volta_tudo(cena, monkeypatch):
    a = cena.atualizador()
    moveu = []
    de_verdade = a._mover

    def mover(de, para):
        moveu.append(para)
        if len(moveu) == 2:  # guardou a atual, falhou ao pôr a nova
            raise PermissionError("arquivo em uso")
        de_verdade(de, para)
    monkeypatch.setattr(a, "_mover", mover)
    a.passo()
    assert a.resumo()["situacao"] == "erro" and "não deu para trocar" in a.resumo()["detalhe"]
    assert codigo(cena.raiz) == V1 and impressao(cena.raiz) == a.versao
    assert cena.drenos == [True, False] and cena.saiu == 0  # o serviço volta a pegar arquivo
    assert ler_estado(cena.raiz) == {}


def test_confirma_a_versao_nova_com_dois_minutos_no_ar(cena):
    a = cena.atualizador()
    a.passo()
    assert ler_estado(cena.raiz)["situacao"] == "aplicada"
    cena.pedidos.clear()
    # o serviço religou já na versão nova
    b = cena.atualizador()
    assert b.versao == cena.pacote.versao
    cena.tempo.t += 119
    b.passo()
    assert ler_estado(cena.raiz)["situacao"] == "aplicada" and b.resumo()["situacao"] == "em_dia"
    cena.tempo.t += 2
    b.passo()
    estado = ler_estado(cena.raiz)
    assert estado["situacao"] == "confirmada" and estado["confirmada_em"] == cena.tempo.t
    assert cena.pedidos == ["/v1/versao"] and cena.saiu == 1


def test_instalacao_que_nao_converge_nao_fica_reiniciando(cena):
    a = cena.atualizador()
    a.passo()
    assert cena.saiu == 1
    cena.pedidos.clear()
    # religou e, por algum motivo, o código de lá continua com outra impressão
    b = cena.atualizador(versao="ffffffffffff")
    b.passo()
    assert b.resumo()["situacao"] == "erro" and "instalar.ps1" in b.resumo()["detalhe"]
    assert cena.pedidos == ["/v1/versao"] and cena.saiu == 1 and cena.drenos == [True]


def test_dependencia_nova_fica_para_o_lancador(tmp_path):
    cena = Cena(tmp_path, lock_vps="trava 2\n")
    # com dependência nova o import só funciona depois do `uv sync`: não testa importando aqui
    a = cena.atualizador(importar=True, python=str(tmp_path / "python-que-nao-existe.exe"))
    a.passo()
    estado = ler_estado(cena.raiz)
    assert estado["situacao"] == "aplicada" and estado["dependencias"] is True and estado["sincronizado"] is False
    assert (cena.raiz / "uv.lock").read_text(encoding="utf-8") == "trava 2\n"
    assert (cena.raiz / "atualizacao/anterior/uv.lock").read_text(encoding="utf-8") == "trava 1\n"


def _copia_do_repositorio(destino: Path) -> Path:
    shutil.copytree(REPO / "src" / "upload_meta", destino / "src" / "upload_meta",
                    ignore=shutil.ignore_patterns("__pycache__"))
    for nome in ("pyproject.toml", "uv.lock"):
        shutil.copy2(REPO / nome, destino / nome)
    return destino


def test_codigo_de_verdade_e_importado_antes_de_trocar(tmp_path):
    """O teste que o PC faz na versão nova, com o código deste repositório: importa num processo à parte."""
    cena = Cena(tmp_path)
    shutil.rmtree(cena.raiz)
    shutil.rmtree(cena.origem)
    _copia_do_repositorio(cena.raiz)
    _copia_do_repositorio(cena.origem)
    with open(cena.origem / "src/upload_meta/preferencias.py", "a", encoding="utf-8") as f:
        f.write("\n# uma versão adiante\n")
    cena.pacote = montar_pacote(cena.origem)
    cena.dados = cena.pacote.dados
    cena.resposta_versao = {"versao": cena.pacote.versao, "sha256": cena.pacote.sha256}
    a = cena.atualizador(importar=True, python=sys.executable)
    a.passo()
    assert a.resumo()["situacao"] == "reiniciando", a.resumo()
    assert impressao(cena.raiz) == cena.pacote.versao and cena.saiu == 1

    # a seguinte compila mas não importa: fica onde está
    (cena.origem / "src/upload_meta/andamento.py").write_text("import modulo_que_nao_existe\n", encoding="utf-8")
    cena.pacote = montar_pacote(cena.origem)
    cena.dados = cena.pacote.dados
    cena.resposta_versao = {"versao": cena.pacote.versao, "sha256": cena.pacote.sha256}
    b = cena.atualizador(importar=True, python=sys.executable)
    b.passo()
    r = b.resumo()
    assert r["situacao"] == "erro" and "não importa" in r["detalhe"] and "modulo_que_nao_existe" in r["detalhe"]
    assert impressao(cena.raiz) == b.versao and cena.saiu == 1 and cena.drenos == [True]


# --- o lançador ----------------------------------------------------------------------------------

def _atualizado(cena: Cena) -> str:
    """Deixa o PC da cena recém-trocado para a versão da VPS. Devolve a versão anterior."""
    antes = impressao(cena.raiz)
    cena.atualizador().passo()
    assert ler_estado(cena.raiz)["situacao"] == "aplicada" and codigo(cena.raiz) == V2
    return antes


def test_lancador_nao_faz_nada_sem_atualizacao_pendente(cena):
    lan = lancador.Lancador(cena.raiz, sincronizar=lambda: pytest.fail("não era para sincronizar"))
    assert lan.preparar() == {} and not (cena.raiz / "atualizacao").exists()
    _atualizado(cena)
    b = cena.atualizador()
    cena.tempo.t += 121
    b.passo()  # confirmada
    estado = ler_estado(cena.raiz)
    assert lan.preparar() == estado and ler_estado(cena.raiz) == estado and codigo(cena.raiz) == V2
    assert lan.caiu_ao_ligar("caiu depois de confirmada") is False and codigo(cena.raiz) == V2


def test_lancador_desfaz_na_terceira_partida_sem_confirmacao(cena):
    antes = _atualizado(cena)
    lan = lancador.Lancador(cena.raiz, sincronizar=lambda: pytest.fail("não era para sincronizar"),
                            relogio=cena.tempo)
    assert lan.preparar()["inicios"] == 1 and codigo(cena.raiz) == V2
    assert lan.preparar()["inicios"] == 2 and codigo(cena.raiz) == V2
    estado = lan.preparar()
    assert estado == {"situacao": "revertida", "alvo": cena.pacote.versao, "anterior": antes,
                      "motivo": "não ficou no ar em 2 partidas", "falharam": [cena.pacote.versao],
                      "em": cena.tempo.t}
    assert ler_estado(cena.raiz) == estado
    assert codigo(cena.raiz) == V1 and impressao(cena.raiz) == antes
    assert codigo(cena.raiz / "atualizacao" / "quebrada") == V2  # fica para olhar o que deu errado
    assert "desfeita" in (cena.raiz / "atualizacao" / "lancador.log").read_text(encoding="utf-8")
    assert lan.preparar() == estado  # e daí em diante só liga

    # o serviço volta na versão anterior e não tenta a mesma de novo; outra versão, tenta
    cena.pedidos.clear()
    a = cena.atualizador()
    a.passo()
    r = a.resumo()
    assert r["situacao"] == "bloqueada" and r["desfeita"] == cena.pacote.versao
    assert r["desfeita_motivo"] == "não ficou no ar em 2 partidas"
    assert cena.pedidos == ["/v1/versao"] and codigo(cena.raiz) == V1 and cena.saiu == 1
    (cena.origem / "src/upload_meta/local.py").write_text("VALOR = 3\n", encoding="utf-8")
    cena.pacote = montar_pacote(cena.origem)
    cena.dados = cena.pacote.dados
    cena.resposta_versao = {"versao": cena.pacote.versao, "sha256": cena.pacote.sha256}
    cena.tempo.t += 301
    a.passo()
    assert codigo(cena.raiz) == "VALOR = 3\n" and cena.saiu == 2
    assert ler_estado(cena.raiz)["falharam"] == [estado["alvo"]]  # a lista do que falhou continua


def test_lancador_desfaz_quando_o_servico_cai_ao_ligar(cena):
    antes = _atualizado(cena)
    lan = lancador.Lancador(cena.raiz, relogio=cena.tempo)
    lan.preparar()
    assert lan.caiu_ao_ligar("o serviço caiu ao ligar: ImportError: x") is True
    estado = ler_estado(cena.raiz)
    assert estado["situacao"] == "revertida" and "ImportError" in estado["motivo"]
    assert codigo(cena.raiz) == V1 and impressao(cena.raiz) == antes
    assert lan.caiu_ao_ligar("de novo") is False  # já voltou: outra queda não é da versão nova


def test_lancador_conserta_troca_cortada_no_meio(cena):
    a = cena.atualizador()
    antes = a.versao
    # o PC desligou depois de guardar a versão atual e antes de pôr a nova
    de_verdade = a._mover

    def mover(de, para):
        de_verdade(de, para)
        raise KeyboardInterrupt()
    a._mover = mover
    with pytest.raises(KeyboardInterrupt):
        a.conferir()
    assert ler_estado(cena.raiz)["situacao"] == "aplicando" and not (cena.raiz / "src/upload_meta").exists()
    lan = lancador.Lancador(cena.raiz, relogio=cena.tempo)
    estado = lan.preparar()
    assert estado["situacao"] == "interrompida" and estado["falharam"] == []  # a versão nova não teve culpa
    assert codigo(cena.raiz) == V1 and impressao(cena.raiz) == antes
    # na partida seguinte o serviço tenta a mesma versão de novo, agora até o fim
    cena.drenos.clear()
    cena.atualizador().passo()
    assert codigo(cena.raiz) == V2 and ler_estado(cena.raiz)["situacao"] == "aplicada"


def test_lancador_sincroniza_dependencias_uma_vez_e_desfaz_se_falhar(tmp_path):
    cena = Cena(tmp_path / "a", lock_vps="trava 2\n")
    _atualizado(cena)
    chamadas = []
    lan = lancador.Lancador(cena.raiz, sincronizar=lambda: chamadas.append(1) or True, relogio=cena.tempo)
    estado = lan.preparar()
    assert chamadas == [1] and estado["sincronizado"] is True and estado["inicios"] == 1
    lan.preparar()
    assert chamadas == [1]  # só na primeira partida
    lan.preparar()  # 3ª: desfaz, e as dependências da anterior voltam com outro sync
    assert chamadas == [1, 1] and codigo(cena.raiz) == V1
    assert (cena.raiz / "uv.lock").read_text(encoding="utf-8") == "trava 1\n"

    cena = Cena(tmp_path / "b", lock_vps="trava 2\n")
    _atualizado(cena)
    chamadas = []
    lan = lancador.Lancador(cena.raiz, sincronizar=lambda: chamadas.append(1) and False, relogio=cena.tempo)
    estado = lan.preparar()  # o uv sync falhou (sem internet, pacote que não existe): volta já
    assert estado["situacao"] == "revertida" and estado["motivo"] == "uv sync falhou" and chamadas == [1, 1]
    assert codigo(cena.raiz) == V1 and (cena.raiz / "uv.lock").read_text(encoding="utf-8") == "trava 1\n"


def test_lancador_sem_versao_guardada_avisa_e_nao_apaga_nada(cena):
    _atualizado(cena)
    shutil.rmtree(cena.raiz / "atualizacao" / "anterior")
    lan = lancador.Lancador(cena.raiz, relogio=cena.tempo)
    lan.preparar(), lan.preparar()
    estado = lan.preparar()
    assert estado["situacao"] == "sem_volta" and codigo(cena.raiz) == V2
    assert "instalar.ps1" in (cena.raiz / "atualizacao" / "lancador.log").read_text(encoding="utf-8")


SERVICO_FALSO = """import json, os, sys
from pathlib import Path
Path(os.environ["UPLOAD_RAIZ"], "rodou.json").write_text(json.dumps({
    "valor": %s, "lancador": os.environ.get("UPLOAD_LANCADOR"), "argumentos": sys.argv[1:],
    "nome": __name__}), encoding="utf-8")
sys.exit(%d)
"""


def test_lancador_de_verdade_liga_o_servico_e_desfaz_o_que_sai_com_erro(tmp_path):
    """O arquivo que o NSSM chama, num processo de verdade: liga o `upload_meta.local` da pasta dele (não o
    instalado no Python) e, se a versão nova sai com erro ao ligar, na partida seguinte roda a anterior."""
    cena = Cena(tmp_path, corpo_vps=SERVICO_FALSO % (2, 3))
    (cena.raiz / "src/upload_meta/local.py").write_text(SERVICO_FALSO % (1, 0), encoding="utf-8")
    shutil.copy2(REPO / "deploy" / "windows" / "lancador.py", cena.raiz / "lancador.py")
    antes = impressao(cena.raiz)

    def ligar() -> tuple[int, dict]:
        r = subprocess.run([sys.executable, str(cena.raiz / "lancador.py"), "--env", "local.env"],
                           capture_output=True, text=True, errors="replace", timeout=60, cwd=tmp_path)
        return r.returncode, json.loads((cena.raiz / "rodou.json").read_text(encoding="utf-8"))
    assert ligar() == (0, {"valor": 1, "lancador": "1", "argumentos": ["--env", "local.env"], "nome": "__main__"})
    cena.atualizador(versao=antes).passo()
    assert ler_estado(cena.raiz)["situacao"] == "aplicada"
    codigo_de_saida, rodou = ligar()
    assert (codigo_de_saida, rodou["valor"]) == (1, 2)  # a nova rodou, saiu com erro
    estado = ler_estado(cena.raiz)
    assert estado["situacao"] == "revertida" and "código 3" in estado["motivo"]
    assert ligar()[1]["valor"] == 1 and impressao(cena.raiz) == antes  # o NSSM religa: versão anterior
