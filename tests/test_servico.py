"""O laço do serviço contra um Supabase falso que imita as RPCs das migrations."""

import json

import httpx
import pytest

from upload_meta import servico as mod_servico
from upload_meta.servico import MAX_TENTATIVAS, Servico
from upload_meta.supabase import ErroDoSupabase, Supabase

PASTA = "https://drive.google.com/drive/folders/PASTA00001"


class SupabaseFalso:
    def __init__(self):
        self.pedidos: list[dict] = []
        self.concluidos: dict[str, tuple[str, str | None]] = {}
        self.resultados: dict[str, dict | None] = {}
        self.reacoes: dict[str, str | None] = {}
        self.batimentos: list[dict] = []
        self.pendencias: list[dict] = []
        self.chamadas: list[tuple[str, dict]] = []
        self.fora_do_ar = False
        self.sem_rpc_de_cancelamento = False  # o banco ainda sem a migration 20261117210000
        # Compliance (migration em paralelo): o que o serviço registrou, e como o banco responde.
        self.arquivos: list[dict] = []          # cada chamada de criativos_registrar_arquivos: {_pedido_id, _itens}
        self.anuncios: dict[str, list[dict]] = {}   # conta -> anúncios registrados
        self.varreduras: dict[str, str | None] = {}  # conta -> última varredura (ISO)
        self.entregas_compliance: list[dict] = []   # retorno de criativos_compliance_entregas
        self.reacoes_publicadas: list[dict] = []    # chamadas efetivas de criativos_reagir_publicado
        self.reacoes_publicadas_chaves: set[tuple[str, str, str]] = set()
        self.sem_rpc_de_compliance = False      # banco sem a migration: 404 / PGRST202
        self.sem_rpc_de_reacao_rodando = False  # banco sem a migration nova de reação 🚀
        self.erro_de_compliance: int | None = None  # outro erro (ex.: 500) nas RPCs de compliance
        self.erro_de_reacao_rodando: int | None = None  # erro só em criativos_reagir_publicado

    def pedido(self, texto: str, *, status="pendente", tentativas=0) -> str:
        pid = f"p{len(self.pedidos) + 1}"
        self.pedidos.append({"id": pid, "texto": texto, "mensagem_id": f"M{pid}", "grupo_jid": "g@g.us",
                             "autor_nome": "Gui", "status": status, "tentativas": tentativas})
        return pid

    def cancelar(self, pid: str) -> str:
        """O que o admin faz na tela (criativos_cancelar_pedido): pendente fecha na hora; processando marca."""
        p = next(p for p in self.pedidos if p["id"] == pid)
        if p["status"] == "pendente":
            p["status"] = "cancelado"
            return "cancelado"
        p["cancelar"] = True
        for x in self.pendencias:
            if x["pedido_id"] == pid and x["status"] in ("aguardando", "decidida"):
                x["status"] = "descartada"
        return "cancelando"

    def decidir(self, arquivo_drive_id: str, conta: str) -> dict:
        """O que o admin faz na tela (criativos_decidir_pendencia)."""
        p = next(p for p in self.pendencias if p["arquivo_drive_id"] == arquivo_drive_id)
        p.update(status="decidida", conta=conta, tentativas=0)
        return p

    def itens_de_arquivos(self) -> list[dict]:
        """Todos os itens de criativos_registrar_arquivos, na ordem em que chegaram."""
        return [it for c in self.arquivos for it in c["_itens"]]

    def transicoes(self) -> dict[str, list[str]]:
        """arquivo_drive_id -> status registrados, em ordem."""
        saida: dict[str, list[str]] = {}
        for it in self.itens_de_arquivos():
            saida.setdefault(it["arquivo_drive_id"], []).append(it["status"])
        return saida

    def ultimo(self, arquivo_drive_id: str) -> dict:
        return [it for it in self.itens_de_arquivos() if it["arquivo_drive_id"] == arquivo_drive_id][-1]

    def tratar(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["apikey"] == "service" and req.headers["authorization"] == "Bearer service"
        if self.fora_do_ar:
            return httpx.Response(401, json={"message": "Invalid API key"})
        nome = req.url.path.rsplit("/", 1)[1]
        args = json.loads(req.read() or b"{}")
        self.chamadas.append((nome, args))
        if nome == "criativos_reivindicar_pedido":
            retomar = args.get("_abandono") == "0 seconds"
            for p in self.pedidos:
                if p["status"] == "pendente" or (retomar and p["status"] == "processando" and not p.get("cancelar")):
                    p["status"] = "processando"
                    p["tentativas"] += 1
                    return httpx.Response(200, json=[p])
            return httpx.Response(200, json=[])
        if nome == "criativos_concluir_pedido":
            p = next(p for p in self.pedidos if p["id"] == args["_id"])
            p["status"] = args["_status"]
            self.concluidos[p["id"]] = (args["_status"], args["_resposta"])
            self.resultados[p["id"]] = args.get("_resultado")
            self.reacoes[p["id"]] = args.get("_reacao")
            return httpx.Response(200, json=f"fila-{p['id']}" if args["_resposta"] else None)
        if nome in ("criativos_registrar_arquivos", "criativos_ultima_varredura", "criativos_registrar_anuncios",
                    "criativos_compliance_entregas", "criativos_reagir_publicado"):
            if self.sem_rpc_de_compliance or (
                self.sem_rpc_de_reacao_rodando
                and nome in ("criativos_compliance_entregas", "criativos_reagir_publicado")
            ):
                return httpx.Response(404, json={"code": "PGRST202", "message": "Could not find the function"})
            if self.erro_de_compliance:
                return httpx.Response(self.erro_de_compliance, json={"message": "boom"})
            if nome == "criativos_registrar_arquivos":
                self.arquivos.append(args)
                return httpx.Response(200, json=len(args["_itens"]))
            if nome == "criativos_ultima_varredura":
                return httpx.Response(200, json=self.varreduras.get(args["_conta"]))
            if nome == "criativos_compliance_entregas":
                return httpx.Response(200, json=self.entregas_compliance)
            if nome == "criativos_reagir_publicado":
                if self.erro_de_reacao_rodando:
                    return httpx.Response(self.erro_de_reacao_rodando, json={"message": "falha ao reagir"})
                chave = (args["_grupo_jid"], args["_mensagem_id"], args["_reacao"])
                if chave in self.reacoes_publicadas_chaves:
                    return httpx.Response(200, json=None)  # idempotência remota: já reagida
                self.reacoes_publicadas_chaves.add(chave)
                self.reacoes_publicadas.append(args)
                return httpx.Response(200, json=f"fila-reacao-{len(self.reacoes_publicadas)}")
            self.anuncios.setdefault(args["_conta"], []).extend(args["_itens"])
            return httpx.Response(200, json=len(args["_itens"]))
        if nome == "criativos_cancelamentos":
            if self.sem_rpc_de_cancelamento:
                return httpx.Response(404, json={"code": "PGRST202", "message": "Could not find the function"})
            return httpx.Response(200, json=[{"id": p["id"]} for p in self.pedidos
                                             if p["status"] == "processando" and p.get("cancelar")])
        if nome == "criativos_batimento":
            self.batimentos.append(args)
            return httpx.Response(204)
        if nome == "criativos_registrar_pendencias":
            novas = 0
            for item in args["_itens"]:
                if any(p["arquivo_drive_id"] == item["arquivo_drive_id"]
                       and (p["pedido_id"] == args["_pedido_id"] or p["status"] in ("aguardando", "decidida", "subindo"))
                       for p in self.pendencias):
                    continue
                self.pendencias.append({**item, "id": f"x{len(self.pendencias) + 1}", "pedido_id": args["_pedido_id"],
                                        "status": "aguardando", "conta": None, "tentativas": 0, "detalhe": None})
                novas += 1
            return httpx.Response(200, json=novas)
        if nome == "criativos_reivindicar_pendencia":
            retomar = args.get("_abandono") == "0 seconds"
            for p in self.pendencias:
                if p["status"] == "decidida" or (retomar and p["status"] == "subindo"):
                    p["status"] = "subindo"
                    p["tentativas"] += 1
                    msg = next(d["mensagem_id"] for d in self.pedidos if d["id"] == p["pedido_id"])
                    return httpx.Response(200, json=[{**p, "mensagem_id": msg}])
            return httpx.Response(200, json=[])
        if nome == "criativos_concluir_pendencia":
            p = next(p for p in self.pendencias if p["id"] == args["_id"])
            p.update(status=args["_status"], detalhe=args["_detalhe"])
            return httpx.Response(204)
        raise AssertionError(nome)


@pytest.fixture
def supa_falso():
    return SupabaseFalso()


@pytest.fixture
def servico(proc, supa_falso, relogio):
    with httpx.Client(transport=httpx.MockTransport(supa_falso.tratar)) as http:
        yield Servico(proc, Supabase(http, "https://x.supabase.co/", "service", dormir=relogio.dormir),
                      intervalo_s=10, dormir=relogio.dormir)


def entrega(f):
    f.pasta("PASTA00001")
    f.arquivo("IMG0000001", "ESP-a.jpg", "image/jpeg", b"\xff\xd8", "PASTA00001")


def test_atende_pedido_e_responde(servico, supa_falso, falsos):
    entrega(falsos)
    pid = supa_falso.pedido(f"/criativos {PASTA}")
    assert servico.uma_vez() is True
    status, resposta = supa_falso.concluidos[pid]
    assert status == "concluido" and "1 de 1 na biblioteca" in resposta
    assert servico.uma_vez() is False


def entrega_sem_idioma(f):
    f.pasta("PASTA00001", nome="Entrega")
    f.arquivo("ESPIMG0001", "ESP-EL-MECANICO.jpg", "image/jpeg", b"\xff\xd8 esp", "PASTA00001")
    f.arquivo("SEMIDI0001", "EL-MECANICO-v3.jpg", "image/jpeg", b"\xff\xd8 sem", "PASTA00001")


def test_arquivo_sem_conta_vira_pendencia_e_sobe_quando_decidido(servico, supa_falso, falsos):
    entrega_sem_idioma(falsos)
    pid = supa_falso.pedido(f"/criativos {PASTA}")
    assert servico.uma_vez() is True
    nomes = [c[0] for c in supa_falso.chamadas]
    assert nomes.index("criativos_registrar_pendencias") < nomes.index("criativos_concluir_pedido")
    [pend] = supa_falso.pendencias
    assert (pend["pedido_id"], pend["nome"], pend["status"], pend["caminho"]) == (pid, "EL-MECANICO-v3.jpg", "aguardando", "Entrega")
    assert "1 sem conta definida" in supa_falso.concluidos[pid][1]
    assert set(falsos.imagens) == {"ESP-EL-MECANICO.jpg"}

    assert servico.uma_vez() is False  # ninguém decidiu ainda
    supa_falso.decidir("SEMIDI0001", "USD 02")
    assert servico.uma_vez() is True
    assert (pend["status"], pend["detalhe"]) == ("enviada", None)
    assert "EL-MECANICO-v3.jpg" in falsos.imagens
    assert any("/act_222/adimages" in str(p.url) for p in falsos.pedidos)
    assert len(supa_falso.concluidos) == 1  # nada novo no grupo: o resultado fica só na tela


def test_pedido_novo_tem_preferencia_sobre_pendencia(servico, supa_falso, falsos):
    entrega_sem_idioma(falsos)
    supa_falso.pedido(f"/criativos {PASTA}")
    servico.uma_vez()
    supa_falso.decidir("SEMIDI0001", "USD 01")
    p2 = supa_falso.pedido("/criativos erros")
    servico.uma_vez()
    assert p2 in supa_falso.concluidos and supa_falso.pendencias[0]["status"] == "decidida"


def test_pendencia_que_falha_fica_com_o_motivo(servico, supa_falso, falsos):
    entrega_sem_idioma(falsos)
    supa_falso.pedido(f"/criativos {PASTA}")
    servico.uma_vez()
    del falsos.itens["SEMIDI0001"]  # apagaram do Drive depois do pedido
    supa_falso.decidir("SEMIDI0001", "USD 01")
    servico.uma_vez()
    pend = supa_falso.pendencias[0]
    assert pend["status"] == "erro" and pend["detalhe"].startswith("Abrir no Drive:")


def test_pendencia_reiniciada_demais_desiste(servico, supa_falso, falsos):
    entrega_sem_idioma(falsos)
    supa_falso.pedido(f"/criativos {PASTA}")
    servico.uma_vez()
    supa_falso.decidir("SEMIDI0001", "USD 01")["tentativas"] = MAX_TENTATIVAS
    servico.uma_vez()
    pend = supa_falso.pendencias[0]
    assert pend["status"] == "erro" and "Escolha a conta de novo" in pend["detalhe"]
    assert "EL-MECANICO-v3.jpg" not in falsos.imagens


def test_ao_subir_retoma_o_que_ficou_processando(servico, supa_falso, falsos):
    entrega(falsos)
    pid = supa_falso.pedido(f"/criativos USD 01 {PASTA}", status="processando", tentativas=1)
    assert servico.uma_vez() is True
    assert supa_falso.chamadas[0] == ("criativos_reivindicar_pedido", {"_abandono": "0 seconds"})
    assert supa_falso.concluidos[pid][0] == "concluido"
    servico.uma_vez()
    pedidos = [c for c in supa_falso.chamadas if c[0] == "criativos_reivindicar_pedido"]
    assert pedidos[-1] == ("criativos_reivindicar_pedido", {})  # só na primeira


def test_desiste_depois_de_muitas_tentativas(servico, supa_falso, falsos):
    entrega(falsos)
    pid = supa_falso.pedido(f"/criativos USD 01 {PASTA}", tentativas=MAX_TENTATIVAS)
    servico.uma_vez()
    status, resposta = supa_falso.concluidos[pid]
    assert status == "erro" and "Mande o link de novo" in resposta
    assert not falsos.imagens


def test_falha_inesperada_fecha_o_pedido_e_registra(servico, supa_falso, proc, banco):
    def explode(*_a, **_k):
        raise RuntimeError("bug")
    proc.drive.arquivos_do_link = explode  # fora dos erros previstos do Drive
    pid = supa_falso.pedido(f"/criativos USD 01 {PASTA}")
    servico.uma_vez()
    status, resposta = supa_falso.concluidos[pid]
    assert status == "erro" and "RuntimeError" in resposta
    [erro] = banco.erros()
    assert erro["etapa"] == "interno" and erro["link_pasta"] == PASTA and erro["mensagem_id"] == f"M{pid}"


def test_rodar_dorme_sem_pedido_e_sobrevive_ao_supabase_fora(servico, supa_falso, relogio):
    supa_falso.fora_do_ar = True
    with pytest.raises(ErroDoSupabase, match="401"):
        servico.supa.reivindicar()

    def parar_depois_de_dois(s):
        relogio.sonos.append(s)
        if len(relogio.sonos) == 2:
            servico.parar = True
    servico._dormir = parar_depois_de_dois
    servico.rodar()
    assert relogio.sonos == [10, 10]


def test_concluir_leva_o_resumo_estruturado(servico, supa_falso, falsos):
    entrega(falsos)
    pid = supa_falso.pedido(f"/criativos USD 01 {PASTA}")
    servico.uma_vez()
    r = supa_falso.resultados[pid]
    assert r["tipo"] == "upload" and "conta" not in r and r["pastas"][0]["subidos"] == 1
    assert r["pastas"][0]["por_conta"] == {"USD 05": {"subidos": 1, "ja_estavam": 0, "falhas": 0}}


def test_resumo_de_desistencia_e_de_falha_interna(servico, supa_falso, proc, falsos):
    entrega(falsos)
    pid = supa_falso.pedido(f"/criativos USD 01 {PASTA}", tentativas=MAX_TENTATIVAS)
    servico.uma_vez()
    assert supa_falso.resultados[pid] == {"tipo": "desistiu", "tentativas": MAX_TENTATIVAS}

    def explode(*_a, **_k):
        raise RuntimeError("bug")
    proc.drive.arquivos_do_link = explode
    pid = supa_falso.pedido(f"/criativos USD 01 {PASTA}")
    servico.uma_vez()
    assert supa_falso.resultados[pid] == {"tipo": "interno", "detalhe": "RuntimeError: bug"}


def test_batimento_avisa_o_supabase(servico, supa_falso):
    servico.supa.batimento("2026-11-16T12:00:00+00:00", ["USD 01", "USD 02"], "srv")
    assert supa_falso.batimentos == [{"_no_ar_desde": "2026-11-16T12:00:00+00:00",
                                      "_contas": ["USD 01", "USD 02"], "_host": "srv"}]


def test_thread_do_batimento_sobrevive_a_falha_no_aviso(monkeypatch, tmp_path):
    import threading
    monkeypatch.setattr(mod_servico, "ARQUIVO_VIVO", tmp_path / "vivo")
    monkeypatch.setattr(mod_servico, "BATIMENTO_S", 0)
    parar = threading.Event()
    avisos = []

    def avisar():
        avisos.append(1)
        if len(avisos) == 3:
            parar.set()
        if len(avisos) == 1:
            raise RuntimeError("Supabase fora")
    mod_servico._batimento(parar, avisar)
    assert len(avisos) == 3 and (tmp_path / "vivo").exists()


def test_cancelado_na_tela_fecha_como_cancelado(servico, supa_falso):
    pid = supa_falso.pedido(f"/criativos {PASTA}", status="processando", tentativas=1)
    supa_falso.cancelar(pid)
    assert servico.uma_vez() is True  # a retomada não pega pedido cancelado; o cancelamento fecha
    assert supa_falso.concluidos[pid] == ("cancelado", "Cancelado na tela antes de subir.")
    assert supa_falso.reacoes[pid] == "🚫"
    assert servico.uma_vez() is False


def test_banco_sem_a_rpc_de_cancelamento_nao_trava_o_servico(servico, supa_falso, falsos):
    supa_falso.sem_rpc_de_cancelamento = True
    assert servico.uma_vez() is False
    entrega(falsos)
    pid = supa_falso.pedido(f"/criativos USD 01 {PASTA}")
    assert servico.uma_vez() is True and supa_falso.concluidos[pid][0] == "concluido"
    assert servico.uma_vez() is False
