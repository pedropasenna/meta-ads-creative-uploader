"""Fila de arquivos para o PC (modo UPLOAD_EXECUTOR=pc), no mesmo SQLite da VPS.

A VPS só lista, decide a conta e valida. Cada arquivo a subir vira um job; o PC pega pela API
(api.py), baixa, sobe e devolve o desfecho. Quando todos os jobs de um lote (um pedido ou uma
pendência decidida na tela) terminam, o coordenador monta a resposta e fecha no Supabase.

Posse: o PC renova os jobs que tem na mão a cada minuto. Job sem renovação há `prazo_posse_s`
volta para a fila (o PC caiu ou reiniciou). Vídeo que já foi enviado (`meta_id`) volta só para
conferir o processamento, nunca para subir de novo.

Cancelamento (na tela do clickup, 17/11/2026): `cancelar_lote` fecha na hora os jobs que não
terminaram com desfecho 'cancelado'. O PC fica sabendo na próxima renovação (`cancelados`) e
larga o arquivo. Vídeo que já foi enviado (`meta_id`) não é cancelado: já está na Meta e conta
como 'processando'. Se o PC terminar de subir um job cancelado mesmo assim, o envio é registrado
(o mesmo arquivo não sobe de novo depois).

Ordem (19/11/2026): não é mais a de chegada. Primeiro os vídeos que só faltam conferir (não ocupam o
link); depois o pedido com MENOS MB por subir, e cada minuto de espera desconta ENVELHECER_MB_POR_MIN
(um pedido de 18 GB parado 90 min passa na frente de qualquer novo). Um pedido gigante não segura mais
os pequenos, e nenhum fica parado para sempre. Pedido já começado tem menos a subir, então termina antes.

PC que reinicia devolve na hora o que tinha na mão (`soltar`), sem esperar os 10 min da posse.

`foto()`: posição e previsão de cada pedido aberto, para as telas (vai no batimento do Supabase).

Dois fios usam a fila (o laço do coordenador e o servidor da API): tudo passa pela trava.

Compliance: cada transição de job vira um evento em memória (`eventos()`), já no formato da RPC
criativos_registrar_arquivos. 'subindo' = o PC pegou o arquivo (baixa e envia); 'processando' = a Meta
já tem o vídeo e ainda processa (as telas do clickup e da dash separam os dois, 19/11/2026). Quem chama o Supabase é o laço do coordenador, nunca a thread da API: o
PC não espera a rede do Supabase. Evento perdido (reinício) é refeito quando o lote fecha.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from datetime import datetime
from typing import Callable

from .banco import Banco
from .compliance import item, item_ja_estava, iso_do_epoch

log = logging.getLogger(__name__)

DESFECHOS = ("subiu", "processando", "ja_estava", "falha")
PRAZO_POSSE_S = 10 * 60
MAX_TENTATIVAS_JOB = 4
MB = 1024 * 1024
# Prioridade: cada minuto na fila vale como este tanto de MB a menos por subir (ver a docstring).
ENVELHECER_MB_POR_MIN = 200
# Vazão do PC para a previsão: o que a Meta recebeu nesta janela (só com pelo menos VAZAO_MIN_ARQUIVOS).
JANELA_VAZAO_S = 15 * 60
VAZAO_MIN_ARQUIVOS = 3
# Janela mínima da conta: logo depois de o PC começar, uns poucos arquivos em segundos dariam uma vazão irreal.
VAZAO_JANELA_MIN_S = 5 * 60
# Depois do último envio, a Meta ainda processa o vídeo e a conferência passa a cada minuto.
PROCESSAR_META_S = 3 * 60
MAX_PEDIDOS_NA_FOTO = 200
# Lote fechado some depois disso (o histórico que importa fica em `erros` e `enviados`).
GUARDAR_LOTES_S = 30 * 24 * 3600
CAMPOS_DO_JOB = ("id", "conta", "act", "arquivo_drive_id", "nome", "mime", "tamanho", "md5", "tipo", "meta_id")


class Fila:
    def __init__(self, banco: Banco, *, relogio: Callable[[], float] = time.time,
                 prazo_posse_s: float = PRAZO_POSSE_S, max_tentativas: int = MAX_TENTATIVAS_JOB):
        self.banco = banco
        self._c: sqlite3.Connection = banco._c
        self._trava = threading.RLock()
        self._agora = relogio
        self.prazo_posse_s = prazo_posse_s
        self.max_tentativas = max_tentativas
        self._pcs: dict[str, dict] = {}  # nome do PC -> {"visto": t, ...} (só em memória)
        self._eventos: list[tuple[str | None, dict]] = []  # (pedido_id, item da RPC), só em memória

    # --- lado do coordenador ------------------------------------------------------

    def criar_lote(self, origem: str, ref_id: str, mensagem_id: str | None, estado: dict,
                   jobs: list[dict]) -> int:
        """`jobs`: dicts com indice, conta, act, arquivo_drive_id, nome, mime, tamanho, md5, pastas, tipo."""
        with self._trava:
            self._c.execute("BEGIN IMMEDIATE")
            try:
                lote_id = self._c.execute(
                    "INSERT INTO lotes (origem, ref_id, mensagem_id, estado, criado_em) VALUES (?, ?, ?, ?, ?)",
                    (origem, ref_id, mensagem_id, json.dumps(estado, ensure_ascii=False), self._agora())).lastrowid
                for j in jobs:
                    self._c.execute(
                        "INSERT INTO jobs (lote_id, indice, conta, act, arquivo_drive_id, nome, mime, tamanho, md5,"
                        " pastas, tipo) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (lote_id, j.get("indice", 0), j["conta"], j["act"], j["arquivo_drive_id"], j["nome"],
                         j["mime"], j.get("tamanho"), j.get("md5"), json.dumps(list(j.get("pastas") or ())),
                         j["tipo"]))
                self._c.execute("COMMIT")
            except BaseException:
                self._c.execute("ROLLBACK")
                raise
            return int(lote_id)

    # --- compliance ------------------------------------------------------------------

    def eventos(self) -> list[tuple[str | None, dict]]:
        """Esvazia e devolve as transições desde a última chamada: [(pedido_id | None, item)]."""
        with self._trava:
            saida, self._eventos = self._eventos, []
        return saida

    def item_do_job(self, j, status: str, *, meta_id: str | None = None, etapa: str | None = None,
                    detalhe: str | None = None, upado_em: str | None = None, ja=None) -> tuple[str | None, dict]:
        """(pedido_id | None, item) deste job: pedido -> pedido_id; pendência -> pendencia_id (pedido_id None)."""
        with self._trava:
            lote = self._c.execute("SELECT origem, ref_id, estado FROM lotes WHERE id = ?", (j["lote_id"],)).fetchone()
        try:
            estado = json.loads(lote["estado"] or "{}")
        except ValueError:
            estado = {}
        if lote["origem"] == "pedido":
            resultados = estado.get("resultados") or []
            i = j["indice"] or 0
            link = (resultados[i] if i < len(resultados) else {}).get("link") or ""
            pedido_id, pendencia_id = lote["ref_id"], None
        else:
            link = estado.get("link") or ""
            pedido_id, pendencia_id = None, lote["ref_id"]
        base = {"link_pasta": link, "arquivo_drive_id": j["arquivo_drive_id"], "nome": j["nome"], "tipo": j["tipo"],
                "conta": j["conta"], "pendencia_id": pendencia_id}
        if status == "ja_estava":
            return pedido_id, item_ja_estava(**base, linha=ja)
        return pedido_id, item(**base, status=status, meta_id=meta_id, etapa=etapa, detalhe=detalhe, upado_em=upado_em)

    def _evento(self, j, status: str, **extra) -> None:
        """Anota a transição (sob a trava). Compliance nunca quebra a fila."""
        try:
            self._eventos.append(self.item_do_job(j, status, **extra))
        except Exception:  # noqa: BLE001
            log.warning("compliance: não anotei a transição do job %s", j["id"], exc_info=True)

    def lote_de(self, origem: str, ref_id: str) -> sqlite3.Row | None:
        with self._trava:
            return self._c.execute("SELECT * FROM lotes WHERE origem = ? AND ref_id = ?", (origem, ref_id)).fetchone()

    def lotes_prontos(self) -> list[sqlite3.Row]:
        """Lotes abertos sem nenhum job por terminar, do mais antigo para o mais novo."""
        with self._trava:
            return self._c.execute(
                "SELECT * FROM lotes l WHERE l.fechado_em IS NULL AND NOT EXISTS"
                " (SELECT 1 FROM jobs j WHERE j.lote_id = l.id AND j.situacao != 'feito') ORDER BY l.id").fetchall()

    def jobs_do_lote(self, lote_id: int) -> list[sqlite3.Row]:
        with self._trava:
            return self._c.execute("SELECT * FROM jobs WHERE lote_id = ? ORDER BY id", (lote_id,)).fetchall()

    def guardar_resposta(self, lote_id: int, resposta: dict) -> None:
        with self._trava:
            self._c.execute("UPDATE lotes SET resposta = ? WHERE id = ?",
                            (json.dumps(resposta, ensure_ascii=False), lote_id))

    def fechar_lote(self, lote_id: int) -> None:
        with self._trava:
            self._c.execute("UPDATE lotes SET fechado_em = ? WHERE id = ?", (self._agora(), lote_id))

    def cancelar_lote(self, lote_id: int) -> dict[str, int]:
        """Fecha os jobs que não terminaram. Devolve quantos foram cancelados e quantos vídeos já
        estavam na Meta (esses ficam como 'processando')."""
        saida = {"cancelados": 0, "ja_enviados": 0}
        with self._trava:
            abertos = self._c.execute("SELECT * FROM jobs WHERE lote_id = ? AND situacao != 'feito'",
                                      (lote_id,)).fetchall()
            for j in abertos:
                if j["meta_id"]:
                    self._feito(j["id"], "processando", meta_id=j["meta_id"])
                    self._registrar_envio(j, j["meta_id"])
                    self._evento(j, "processando", meta_id=j["meta_id"])
                    saida["ja_enviados"] += 1
                else:
                    self._feito(j["id"], "cancelado", detalhe="cancelado na tela")
                    self._evento(j, "cancelado", detalhe="cancelado na tela")
                    saida["cancelados"] += 1
            self._c.execute("UPDATE lotes SET cancelado_em = COALESCE(cancelado_em, ?) WHERE id = ?",
                            (self._agora(), lote_id))
        return saida

    def apagar_lote(self, lote_id: int) -> None:
        with self._trava:
            self._c.execute("DELETE FROM jobs WHERE lote_id = ?", (lote_id,))
            self._c.execute("DELETE FROM lotes WHERE id = ?", (lote_id,))

    def faxina(self) -> int:
        """Apaga lotes fechados há mais de 30 dias e os jobs deles."""
        limite = self._agora() - GUARDAR_LOTES_S
        with self._trava:
            velhos = [r[0] for r in self._c.execute("SELECT id FROM lotes WHERE fechado_em < ?", (limite,))]
            for lid in velhos:
                self._c.execute("DELETE FROM jobs WHERE lote_id = ?", (lid,))
                self._c.execute("DELETE FROM lotes WHERE id = ?", (lid,))
            return len(velhos)

    def contagem(self) -> dict[str, int]:
        with self._trava:
            linhas = self._c.execute("SELECT situacao, count(*) FROM jobs WHERE situacao != 'feito'"
                                     " GROUP BY situacao").fetchall()
        saida = {"fila": 0, "andando": 0}
        saida.update({s: n for s, n in linhas})
        return saida

    # --- lado do PC (chamado pela API) ----------------------------------------------

    def visto(self, pc: str, **info) -> None:
        with self._trava:
            self._pcs[pc] = {**self._pcs.get(pc, {}), **info, "visto": self._agora()}

    def pcs(self) -> dict[str, dict]:
        with self._trava:
            return {k: dict(v) for k, v in self._pcs.items()}

    def _devolver(self, j) -> None:
        """Job 'andando' volta para a fila (sob a trava)."""
        self._c.execute("UPDATE jobs SET situacao = 'fila', dono = NULL WHERE id = ?", (j["id"],))
        if not j["meta_id"]:  # vídeo já enviado segue 'processando' na tela: volta só para conferir
            self._evento(j, "fila")

    def soltar(self, pc: str) -> int:
        """O PC acabou de ligar: o que estava com ele volta para a fila agora (não há ninguém fazendo)."""
        with self._trava:
            seus = self._c.execute("SELECT * FROM jobs WHERE situacao = 'andando' AND dono = ?", (pc,)).fetchall()
            for j in seus:
                self._devolver(j)
        if seus:
            log.info("PC %s religou: %d arquivo(s) que estavam com ele voltaram para a fila", pc, len(seus))
        return len(seus)

    def _em_ordem(self, agora: float) -> list[sqlite3.Row]:
        """Os jobs na fila, na ordem em que o PC deve pegar (ver a docstring do módulo). Sob a trava."""
        linhas = self._c.execute(
            "SELECT j.*, l.origem AS lote_origem, l.estado AS lote_estado, l.criado_em AS lote_em, l.ref_id AS lote_ref"
            " FROM jobs j JOIN lotes l ON l.id = j.lote_id WHERE j.situacao = 'fila'").fetchall()
        falta = dict(self._c.execute(
            "SELECT lote_id, SUM(COALESCE(tamanho, 0)) FROM jobs WHERE situacao != 'feito' AND meta_id IS NULL"
            " GROUP BY lote_id").fetchall())

        def chave(j):
            if j["meta_id"]:
                return (0, 0.0, j["lote_id"], j["id"])
            espera_min = max(0.0, agora - (j["lote_em"] or agora)) / 60
            return (1, (falta.get(j["lote_id"]) or 0) / MB - ENVELHECER_MB_POR_MIN * espera_min, j["lote_id"], j["id"])
        return sorted(linhas, key=chave)

    def pegar(self, pc: str, quantos: int) -> list[dict]:
        """Até `quantos` jobs para o PC, na ordem da prioridade (`_em_ordem`). Antes, devolve à fila o que
        perdeu a posse."""
        agora = self._agora()
        saida: list[dict] = []
        with self._trava:
            perdidos = self._c.execute("SELECT * FROM jobs WHERE situacao = 'andando' AND renovado_em < ?",
                                       (agora - self.prazo_posse_s,)).fetchall()
            for j in perdidos:
                self._devolver(j)
            for j in self._em_ordem(agora):
                if len(saida) >= max(0, quantos):
                    break
                if j["tentativas"] >= self.max_tentativas:
                    if j["meta_id"]:
                        # o vídeo está na Meta: só a conferência não terminou. Fica 'processando', não 'falha'.
                        self._feito(j["id"], "processando", meta_id=j["meta_id"])
                        self._registrar_envio(j, j["meta_id"])
                        self._evento(j, "processando", meta_id=j["meta_id"])
                        continue
                    detalhe = f"o PC não terminou este arquivo em {j['tentativas']} tentativas"
                    self._feito(j["id"], "falha", etapa="interno", detalhe=detalhe)
                    self._evento(j, "erro", etapa="interno", detalhe=detalhe)
                    continue
                ja = None if j["meta_id"] else self.banco.ja_enviado(j["conta"], j["arquivo_drive_id"], j["md5"])
                if ja:
                    self._feito(j["id"], "ja_estava")  # outro pedido subiu o mesmo arquivo enquanto este esperava
                    self._evento(j, "ja_estava", ja=ja)
                    continue
                if self._c.execute("SELECT 1 FROM jobs WHERE situacao = 'andando' AND conta = ? AND arquivo_drive_id = ?"
                                   " LIMIT 1", (j["conta"], j["arquivo_drive_id"])).fetchone():
                    continue  # o mesmo arquivo já está subindo por outro pedido: espera e vira "já estava"
                self._c.execute("UPDATE jobs SET situacao = 'andando', dono = ?, renovado_em = ?,"
                                " tentativas = tentativas + 1, pego_em = COALESCE(pego_em, ?) WHERE id = ?",
                                (pc, agora, agora, j["id"]))
                if not j["meta_id"]:
                    # na tela: 'subindo' (o PC baixa e envia) até virar 'processando' (a Meta tem o vídeo)
                    self._evento(j, "subindo")
                saida.append({**{k: j[k] for k in CAMPOS_DO_JOB}, "pedido": _pedido_do_lote(j)})
        return saida

    def renovar(self, pc: str, ids: list[int]) -> list[int]:
        """Renova a posse; devolve os ids que o PC não tem mais (voltaram para a fila ou já terminaram)."""
        perdidos = []
        with self._trava:
            for i in ids:
                n = self._c.execute("UPDATE jobs SET renovado_em = ? WHERE id = ? AND dono = ? AND situacao = 'andando'",
                                    (self._agora(), int(i), pc)).rowcount
                if not n:
                    perdidos.append(int(i))
        return perdidos

    def cancelados(self, ids: list[int]) -> list[int]:
        """Dos `ids`, os que foram cancelados na tela: o PC larga o que estiver fazendo com eles."""
        if not ids:
            return []
        with self._trava:
            marcas = ",".join("?" * len(ids))
            return [int(r[0]) for r in self._c.execute(
                f"SELECT id FROM jobs WHERE id IN ({marcas}) AND situacao = 'feito' AND desfecho = 'cancelado'",
                [int(i) for i in ids])]

    def enviado(self, pc: str, job_id: int, meta_id: str) -> bool:
        """Vídeo enviado, falta a Meta processar: se o PC cair, quem pegar só confere."""
        with self._trava:
            ok = bool(self._c.execute(
                "UPDATE jobs SET meta_id = ?, renovado_em = ?, enviado_em = COALESCE(enviado_em, ?)"
                " WHERE id = ? AND situacao != 'feito'",
                (str(meta_id), self._agora(), self._agora(), int(job_id))).rowcount)
            if ok:
                self._evento(self._c.execute("SELECT * FROM jobs WHERE id = ?", (int(job_id),)).fetchone(),
                             "processando", meta_id=str(meta_id))
            return ok

    def concluir(self, pc: str, job_id: int, desfecho: str, *, meta_id: str | None = None,
                 etapa: str | None = None, detalhe: str | None = None) -> bool:
        """O primeiro desfecho vale (o job pode ter voltado para a fila e ido para outro PC)."""
        if desfecho not in DESFECHOS:
            raise ValueError(f"desfecho desconhecido: {desfecho}")
        if desfecho in ("subiu", "processando") and not meta_id:
            raise ValueError("subiu sem meta_id")
        with self._trava:
            j = self._c.execute("SELECT * FROM jobs WHERE id = ?", (int(job_id),)).fetchone()
            if j is None:
                return False
            if j["situacao"] == "feito":
                if j["desfecho"] == "cancelado" and desfecho in ("subiu", "processando"):
                    # cancelado no meio, mas o PC terminou antes de saber: está na Meta, não pode subir de novo
                    self._registrar_envio(j, meta_id)
                    self._evento_do_desfecho(j, desfecho, meta_id, None, None)
                return False
            self._feito(j["id"], desfecho, meta_id=meta_id or j["meta_id"], etapa=etapa, detalhe=detalhe)
            if desfecho in ("subiu", "processando"):
                # já aqui, e não só ao fechar o lote: outro pedido com o mesmo arquivo não sobe de novo
                self._registrar_envio(j, meta_id)
            self._evento_do_desfecho(j, desfecho, meta_id or j["meta_id"], etapa, detalhe)
            return True

    def _evento_do_desfecho(self, j, desfecho: str, meta_id, etapa, detalhe) -> None:
        """'subiu' (imagem enviada, ou vídeo que a Meta confirmou pronto) -> 'enviado'; 'processando' segue;
        'ja_estava' leva a linha do SQLite; 'falha' -> 'erro'."""
        if desfecho == "subiu":
            self._evento(j, "enviado", meta_id=meta_id, upado_em=iso_do_epoch(self._agora()))
        elif desfecho == "processando":
            self._evento(j, "processando", meta_id=meta_id)
        elif desfecho == "ja_estava":
            self._evento(j, "ja_estava", ja=self.banco.ja_enviado(j["conta"], j["arquivo_drive_id"], j["md5"]))
        else:
            self._evento(j, "erro", etapa=etapa, detalhe=detalhe)

    def _registrar_envio(self, j, meta_id) -> None:
        self.banco.registrar_envio(conta=j["conta"], arquivo_drive_id=j["arquivo_drive_id"], md5=j["md5"],
                                   arquivo_nome=j["nome"], tipo=j["tipo"], meta_id=str(meta_id))

    def _feito(self, job_id: int, desfecho: str, *, meta_id: str | None = None, etapa: str | None = None,
               detalhe: str | None = None) -> None:
        agora = self._agora()
        # Imagem não passa por `enviado`: chegou à Meta quando termina. Vídeo que já tinha meta_id chegou antes
        # (no `enviado`): a hora da conferência não é a do envio e inflaria a vazão (o CASE lê o meta_id de antes).
        enviado = agora if desfecho in ("subiu", "processando") else None
        self._c.execute("UPDATE jobs SET situacao = 'feito', desfecho = ?, meta_id = COALESCE(?, meta_id), etapa = ?,"
                        " detalhe = ?, feito_em = ?,"
                        " enviado_em = COALESCE(enviado_em, CASE WHEN meta_id IS NULL THEN ? END) WHERE id = ?",
                        (desfecho, meta_id, etapa, (detalhe or "")[:2000] or None, agora, enviado, job_id))

    # --- foto da fila (telas) ------------------------------------------------------

    def vazao(self, agora: float | None = None) -> float | None:
        """Bytes/s que chegaram à Meta na última janela. A janela começa no primeiro desses arquivos que o PC
        pegou (fila parada antes não puxa a média para baixo). None com poucos arquivos para medir."""
        agora = self._agora() if agora is None else agora
        with self._trava:
            # só quem tem pego_em: o que o PC pegou antes destas colunas existirem não tem como entrar na conta
            r = self._c.execute(
                "SELECT COUNT(*), SUM(COALESCE(tamanho, 0)), MIN(pego_em) FROM jobs"
                " WHERE enviado_em > ? AND pego_em IS NOT NULL", (agora - JANELA_VAZAO_S,)).fetchone()
        n, soma, primeiro = r[0] or 0, r[1] or 0, r[2]
        if n < VAZAO_MIN_ARQUIVOS or not soma:
            return None
        inicio = max(agora - JANELA_VAZAO_S, primeiro or (agora - JANELA_VAZAO_S))
        return soma / max(VAZAO_JANELA_MIN_S, agora - inicio)

    def foto(self) -> dict:
        """Posição e previsão de cada lote aberto, na ordem em que o PC vai atender.

        A sequência é: o que o PC já tem na mão (conta metade do tamanho: está no meio) e depois a fila na
        ordem de `_em_ordem`. A previsão de um lote é o que vem antes do último arquivo dele, dividido pela
        vazão, mais o processamento na Meta. `na_frente`: lotes que começam antes dele na sequência."""
        agora = self._agora()
        vazao = self.vazao(agora)
        with self._trava:
            andando = self._c.execute(
                "SELECT j.*, l.origem AS lote_origem, l.ref_id AS lote_ref, l.criado_em AS lote_em FROM jobs j"
                " JOIN lotes l ON l.id = j.lote_id WHERE j.situacao = 'andando' ORDER BY j.pego_em, j.id").fetchall()
            em_ordem = self._em_ordem(agora)
            comecos = dict(self._c.execute(
                "SELECT j.lote_id, MIN(j.pego_em) FROM jobs j JOIN lotes l ON l.id = j.lote_id"
                " WHERE l.fechado_em IS NULL GROUP BY j.lote_id").fetchall())
        lotes: dict[int, dict] = {}
        ordem: list[int] = []
        acumulado = 0.0

        def lote(j) -> dict:
            if j["lote_id"] not in lotes:
                pedido = j["lote_origem"] == "pedido"
                lotes[j["lote_id"]] = {
                    "pedido_id": j["lote_ref"] if pedido else None, "pendencia_id": None if pedido else j["lote_ref"],
                    "na_frente": len(ordem), "fila": 0, "subindo": 0, "processando": 0, "falta_mb": 0.0,
                    "comecou_em": iso_do_epoch(comecos[j["lote_id"]]) if comecos.get(j["lote_id"]) else None,
                    "_fim": 0.0, "_video": False}
                ordem.append(j["lote_id"])
            return lotes[j["lote_id"]]

        for j in andando:
            x = lote(j)
            if j["meta_id"]:
                x["processando"] += 1
                x["_video"] = True
                continue
            x["subindo"] += 1
            x["_video"] |= j["tipo"] == "video"
            resto = (j["tamanho"] or 0) / 2
            acumulado += resto
            x["falta_mb"] += resto / MB
            x["_fim"] = acumulado
        for j in em_ordem:
            x = lote(j)
            if j["meta_id"]:
                x["processando"] += 1
                x["_video"] = True
                continue
            x["fila"] += 1
            x["_video"] |= j["tipo"] == "video"
            acumulado += j["tamanho"] or 0
            x["falta_mb"] += (j["tamanho"] or 0) / MB
            x["_fim"] = acumulado
        saida = []
        for lid in ordem[:MAX_PEDIDOS_NA_FOTO]:
            x = lotes[lid]
            fim, video = x.pop("_fim"), x.pop("_video")
            x["falta_mb"] = round(x["falta_mb"], 1)
            x["previsao_s"] = (round(fim / vazao + (PROCESSAR_META_S if video else 0)) if vazao else None)
            saida.append(x)
        return {"em": iso_do_epoch(agora), "vazao_mb_s": round(vazao / MB, 1) if vazao else None,
                "falta_mb": round(acumulado / MB), "fila_arquivos": sum(x["fila"] for x in saida),
                "subindo": sum(x["subindo"] for x in saida), "processando": sum(x["processando"] for x in saida),
                "pcs": self._pcs_para_foto(agora), "pedidos": saida}

    def _pcs_para_foto(self, agora: float) -> list[dict]:
        return [{"nome": nome, "visto_ha_s": round(agora - info["visto"]), "por_vez": info.get("limite"),
                 "ativos": info.get("ativos"), "livre_gb": info.get("livre_gb"), "versao": info.get("versao")}
                for nome, info in sorted(self.pcs().items())]


def _pedido_do_lote(j) -> dict:
    """Quem pediu e quando, para o painel do PC. Hora: a da mensagem no grupo (epoch s) ou a do lote."""
    try:
        estado = json.loads(j["lote_estado"] or "{}")
    except ValueError:
        estado = {}
    em = j["lote_em"]
    if estado.get("recebida_em"):
        try:
            em = datetime.fromisoformat(str(estado["recebida_em"]).replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return {"origem": j["lote_origem"], "autor": estado.get("autor"), "em": em}
