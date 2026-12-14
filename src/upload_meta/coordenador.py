"""O serviço da VPS no modo PC (UPLOAD_EXECUTOR=pc): pega os pedidos, decide e PASSA os arquivos ao PC.

Mesmo contrato com o Supabase do modo antigo (servico.py), mas a VPS não baixa nem sobe nada:

  1. pedido /criativos -> lista o Drive, decide a conta de cada arquivo, valida pelos metadados e
     registra as pendências (tudo como antes). O que falta subir vira job na fila (fila.py) e o
     pedido fica 'processando' no Supabase;
  2. o PC pega os jobs pela API (api.py), baixa para o disco, sobe e devolve o desfecho;
  3. quando o último job do pedido termina, a resposta é montada aqui (mesmo texto de antes) e
     o pedido é concluído, com a mensagem no grupo.

Arquivo decidido na tela (pendência) faz o mesmo caminho, com um job só.

O Supabase devolve um 'processando' parado há mais que `_abandono` como se fosse novo. Aqui o
pedido continua nosso enquanto houver lote aberto para ele: é ignorado, não reprocessado.

Cancelado na tela (criativos_cancelamentos): o lote para na hora (Fila.cancelar_lote), o PC larga o
que estava fazendo na próxima renovação, e o pedido fecha como 'cancelado' com o que já tinha subido.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Callable

from .comando import PedidoDeUpload, ler_comando
from .compliance import Registro, iso_do_epoch
from .drive import ArquivoDoDrive
from .fila import Fila
from .processador import Processador, Resultado, Tarefa
from .servico import MAX_TENTATIVAS, Servico, texto_desistiu
from .supabase import Pedido, Supabase
from .versao import DESCONHECIDA, versao_do_pc_atual

log = logging.getLogger("upload_meta.coordenador")

# Pedido grande com o PC lento pode passar de 3 h (o padrão da RPC): aqui o lote local é que manda.
ABANDONO = "12 hours"
FAXINA_S = 3600
# Sem sinal do PC há mais que isso: aparece na tela do clickup (batimento).
PC_SUMIDO_S = 3 * 60


class Coordenador(Servico):
    def __init__(self, proc: Processador, supa: Supabase, fila: Fila, *, intervalo_s: float,
                 dormir: Callable[[float], None] = time.sleep, relogio: Callable[[], float] = time.time,
                 anuncios=None):
        super().__init__(proc, supa, intervalo_s=intervalo_s, dormir=dormir, anuncios=anuncios)
        self.fila = fila
        self._relogio = relogio
        self._ultima_faxina = 0.0

    def uma_vez(self) -> bool:
        self._registrar_eventos()
        cancelou = self._cancelar_pedidos()  # antes de tudo: o PC não pega job de pedido cancelado
        fechou = self.fechar_lotes() or cancelou
        if self._relogio() - self._ultima_faxina > FAXINA_S:
            self._ultima_faxina = self._relogio()
            self.fila.faxina()
        return self._um_pedido() or self._uma_pendencia() or fechou

    # --- entrada ---------------------------------------------------------------------

    def _ainda_nosso(self, origem: str, ref_id: str) -> bool:
        lote = self.fila.lote_de(origem, ref_id)
        if lote is None:
            return False
        if lote["fechado_em"] is None:
            return True
        self.fila.apagar_lote(lote["id"])  # a pendência voltou (decidida de novo na tela): rodada nova
        return False

    def _um_pedido(self) -> bool:
        abandono = "0 seconds" if self._retomar_agora else ABANDONO
        self._retomar_agora = False
        pedido = self.supa.reivindicar(abandono=abandono)
        if pedido is None:
            return False
        if self._ainda_nosso("pedido", pedido.id):
            log.info("pedido %s continua com o PC", pedido.id)
            return False
        log.info("pedido %s (tentativa %d): %s", pedido.id, pedido.tentativas, pedido.texto[:200])
        if pedido.tentativas > MAX_TENTATIVAS:
            self.supa.concluir(pedido.id, "erro", texto_desistiu(pedido.tentativas),
                               {"tipo": "desistiu", "tentativas": pedido.tentativas - 1})
            return True
        comando = ler_comando(pedido.texto)
        if not (isinstance(comando, PedidoDeUpload) and comando.links):
            # /criativos erros, pedido sem link: responde na hora, sem PC
            status, resposta, resultado, pendencias = self._atender(pedido)
            self.supa.concluir(pedido.id, status, resposta, resultado)
            return True
        try:
            with self.proc.com_registro(Registro(self.supa, pedido.id)):  # compliance: fila / já estava / erro, num lote
                resultados, jobs = self._planejar(pedido, comando)
        except Exception as e:  # noqa: BLE001 - o pedido tem de ser fechado e respondido de qualquer jeito
            log.exception("pedido %s falhou ao planejar", pedido.id)
            for link in comando.links:
                self.proc.banco.registrar_erro(link_pasta=link, etapa="interno", detalhe=f"{type(e).__name__}: {e}",
                                               mensagem_id=pedido.mensagem_id)
            self.supa.concluir(pedido.id, "erro",
                               f"Falha interna no upload ({type(e).__name__}). Ficou registrado; veja /criativos erros.",
                               {"tipo": "interno", "detalhe": f"{type(e).__name__}: {e}"[:500]})
            return True
        pendencias = tuple(p for r in resultados for p in r.pendencias())
        if pendencias:
            novas = self.supa.registrar_pendencias(pedido.id, pendencias)
            log.info("pedido %s: %d arquivo(s) esperando decisão de conta (%d novos)", pedido.id, len(pendencias), novas)
        self.fila.criar_lote("pedido", pedido.id, pedido.mensagem_id,
                             {"texto": pedido.texto, "resultados": [r.para_dict() for r in resultados],
                              "autor": pedido.autor_nome, "recebida_em": pedido.recebida_em}, jobs)
        log.info("pedido %s: %d arquivo(s) para o PC", pedido.id, len(jobs))
        if not jobs:  # tudo já estava, falhou na validação ou espera decisão: responde já
            self.fechar_lotes()
        return True

    def _planejar(self, pedido: Pedido, comando: PedidoDeUpload) -> tuple[list[Resultado], list[dict]]:
        resultados: list[Resultado] = []
        jobs: list[dict] = []
        for i, link in enumerate(comando.links):
            res, tarefas = self.proc.planejar(link, mensagem_id=pedido.mensagem_id)
            resultados.append(res)
            jobs += [self._job(i, t) for t in tarefas]
        return resultados, jobs

    def _job(self, indice: int, t: Tarefa) -> dict:
        a = t.arquivo
        return {"indice": indice, "conta": t.conta, "act": self.proc.contas.por_nome[t.conta],
                "arquivo_drive_id": a.id, "nome": a.nome, "mime": a.mime, "tamanho": a.tamanho, "md5": a.md5,
                "pastas": list(a.pastas), "tipo": t.tipo}

    def _uma_pendencia(self) -> bool:
        abandono = "0 seconds" if self._retomar_pendencia else ABANDONO
        self._retomar_pendencia = False
        p = self.supa.reivindicar_pendencia(abandono=abandono)
        if p is None:
            return False
        if self._ainda_nosso("pendencia", p.id):
            return False
        log.info("decisão da tela: %s -> %s (tentativa %d)", p.nome, p.conta, p.tentativas)
        if p.tentativas > MAX_TENTATIVAS:
            self.supa.concluir_pendencia(p.id, "erro", f"Desisti depois de {p.tentativas - 1} tentativas (o serviço "
                                                       "reiniciou no meio). Escolha a conta de novo.")
            return True
        try:
            with self.proc.com_registro(Registro(self.supa, None, pendencia_id=p.id)):
                t = self.proc.preparar_decidido(p.conta, p.arquivo_drive_id, p.link_pasta, mensagem_id=p.mensagem_id)
        except Exception as e:  # noqa: BLE001 - a pendência tem de ser fechada de qualquer jeito
            log.exception("pendência %s falhou", p.id)
            t = ("erro", f"Erro interno: {type(e).__name__}: {e}"[:500])
        if not isinstance(t, Tarefa):
            self.supa.concluir_pendencia(p.id, *t)
            return True
        self.fila.criar_lote("pendencia", p.id, p.mensagem_id, {"conta": p.conta, "link": p.link_pasta, "autor": "decisão na tela"},
                             [self._job(0, t)])
        return True

    def _cancelar_pedidos(self) -> bool:
        mudou = False
        for pid in self._pedidos_a_cancelar():
            lote = self.fila.lote_de("pedido", pid)
            if lote is None or lote["fechado_em"] is not None:
                self._fechar_cancelado(pid)  # nada com o PC (ou já respondido): só fecha
                mudou = True
            elif lote["cancelado_em"] is None:
                n = self.fila.cancelar_lote(lote["id"])
                log.info("pedido %s cancelado na tela: %d arquivo(s) não sobem mais, %d vídeo(s) já estavam na Meta",
                         pid, n["cancelados"], n["ja_enviados"])
                mudou = True
        return mudou

    # --- saída -------------------------------------------------------------------------

    def fechar_lotes(self) -> bool:
        """Responde os lotes cujo último job terminou. False se não havia nenhum."""
        fechou = False
        for lote in self.fila.lotes_prontos():
            resposta = json.loads(lote["resposta"]) if lote["resposta"] else None
            if resposta is None:  # montar registra erros e envios: só uma vez, mesmo se o Supabase falhar
                resposta = self._montar(lote)
                self.fila.guardar_resposta(lote["id"], resposta)
                self._registrar_fechamento(lote)
            if lote["origem"] == "pedido":
                fila_wpp = self.supa.concluir(lote["ref_id"], resposta["status"], resposta["texto"],
                                              resposta["resultado"])
                log.info("pedido %s %s; resposta na fila %s", lote["ref_id"], resposta["status"], fila_wpp)
            else:
                self.supa.concluir_pendencia(lote["ref_id"], resposta["status"], resposta["detalhe"])
                log.info("decisão da tela %s: %s %s", lote["ref_id"], resposta["status"], resposta["detalhe"] or "")
            self.fila.fechar_lote(lote["id"])
            fechou = True
        return fechou

    # --- compliance ------------------------------------------------------------------------

    def _registrar_eventos(self) -> None:
        """Manda ao Supabase as transições que a API anotou (PC avisou enviado, concluiu, cancelamento...),
        um lote por pedido. Falha só vira log (supabase.py); o fechamento do lote refaz o que faltar."""
        por_pedido: dict[str | None, list[dict]] = {}
        for pedido_id, it in self.fila.eventos():
            por_pedido.setdefault(pedido_id, []).append(it)
        for pedido_id, itens in por_pedido.items():
            self.supa.registrar_arquivos(pedido_id, itens)

    def _registrar_fechamento(self, lote) -> None:
        """Rede de segurança: o estado final de cada job do lote, de uma vez (o upsert é idempotente e o
        banco não regride). Cobre evento perdido se o serviço reiniciou no meio."""
        try:
            itens = []
            for j in self.fila.jobs_do_lote(lote["id"]):
                status = {"subiu": "enviado", "processando": "processando", "ja_estava": "ja_estava",
                          "cancelado": "cancelado"}.get(j["desfecho"], "erro")
                extra: dict = {}
                if status in ("enviado", "processando"):
                    extra = {"upado_em": iso_do_epoch(j["feito_em"]) if j["feito_em"] else None}
                elif status == "ja_estava":
                    extra = {"ja": self.proc.banco.ja_enviado(j["conta"], j["arquivo_drive_id"], j["md5"])}
                elif status == "erro":
                    extra = {"etapa": j["etapa"] or "interno", "detalhe": j["detalhe"]}
                elif status == "cancelado":
                    extra = {"detalhe": j["detalhe"]}
                itens.append(self.fila.item_do_job(j, status, meta_id=j["meta_id"] if status != "ja_estava" else None,
                                                   **extra))
            por_pedido: dict[str | None, list[dict]] = {}
            for pedido_id, it in itens:
                por_pedido.setdefault(pedido_id, []).append(it)
            for pedido_id, lista in por_pedido.items():
                self.supa.registrar_arquivos(pedido_id, lista)
        except Exception:  # noqa: BLE001 - compliance não pode impedir a resposta do pedido
            log.warning("compliance: não registrei o fechamento do lote %s", lote["id"], exc_info=True)

    def _montar(self, lote) -> dict:
        estado = json.loads(lote["estado"])
        jobs = self.fila.jobs_do_lote(lote["id"])
        if lote["origem"] == "pedido":
            resultados = [Resultado.de_dict(d) for d in estado["resultados"]]
            for j in jobs:
                self._aplicar(resultados[j["indice"]], j, lote["mensagem_id"])
            at = self.proc.atendimento_do_pedido(resultados)
            if lote["cancelado_em"] is not None:
                return {"status": "cancelado", "resultado": at.resultado,
                        "texto": f"Cancelado na tela. O que já tinha subido ficou na biblioteca.\n\n{at.texto}"}
            return {"status": "concluido", "texto": at.texto, "resultado": at.resultado}
        res = Resultado(link=estado["link"])
        for j in jobs:
            self._aplicar(res, j, lote["mensagem_id"])
        status, detalhe = self.proc.desfecho_decidido(res)
        return {"status": status, "detalhe": detalhe}

    def _aplicar(self, res: Resultado, j, mensagem_id: str | None) -> None:
        arquivo = ArquivoDoDrive(j["arquivo_drive_id"], j["nome"], j["mime"], j["tamanho"], j["md5"],
                                 tuple(json.loads(j["pastas"] or "[]")))
        self.proc.aplicar_desfecho(res, res.link, arquivo, j["conta"], j["tipo"], j["desfecho"] or "falha",
                                   meta_id=j["meta_id"], etapa=j["etapa"], detalhe=j["detalhe"],
                                   mensagem_id=mensagem_id)


def descrever_pcs(fila: Fila, agora: float | None = None) -> str:
    """Para o campo `host` do batimento (tela do clickup): 'PC SENNA ok (32 por vez) · 2 na fila, 3 subindo'."""
    agora = time.time() if agora is None else agora
    pcs = fila.pcs()
    c = fila.contagem()
    fila_txt = f"{c['fila']} na fila, {c['andando']} subindo"
    if not pcs:
        return f"nenhum PC conectou ainda · {fila_txt}"
    partes = []
    daqui = versao_do_pc_atual()  # o PC manda a versão do código dele (versao.py, DO_PC)
    for nome, info in sorted(pcs.items()):
        idade = agora - info["visto"]
        # O PC se atualiza sozinho pelo código desta VPS; enquanto não convergiu, aparece aqui.
        outra = info.get("versao") and daqui != DESCONHECIDA and info["versao"] != daqui
        ok = (f"PC {nome} ok" + (f" ({info['limite']} por vez)" if info.get("limite") else "")
              + (" (atualizando)" if outra else ""))
        partes.append(ok if idade <= PC_SUMIDO_S else f"PC {nome} sem sinal há {int(idade // 60)} min")
    return " · ".join(partes + [fila_txt])
