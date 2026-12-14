"""SQLite da automação: os erros (com link do Drive e nome do arquivo) e o que já subiu.

Um processo só grava aqui (replicas: 1, stop-first no deploy). WAL deixa o
`python -m upload_meta.erros` ler enquanto o serviço grava.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Sequence
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS erros (
  id               INTEGER PRIMARY KEY,
  criado_em        TEXT NOT NULL DEFAULT (datetime('now')),
  mensagem_id      TEXT,
  conta            TEXT,
  link_pasta       TEXT NOT NULL,
  arquivo_nome     TEXT,
  arquivo_drive_id TEXT,
  arquivo_link     TEXT,
  etapa            TEXT NOT NULL,
  detalhe          TEXT NOT NULL,
  resolvido_em     TEXT
);
CREATE INDEX IF NOT EXISTS erros_abertos ON erros (resolvido_em, id);
CREATE INDEX IF NOT EXISTS erros_por_arquivo ON erros (conta, arquivo_drive_id);

CREATE TABLE IF NOT EXISTS enviados (
  conta            TEXT NOT NULL,
  arquivo_drive_id TEXT NOT NULL,
  md5              TEXT,
  arquivo_nome     TEXT NOT NULL,
  tipo             TEXT NOT NULL,
  meta_id          TEXT NOT NULL,
  enviado_em       TEXT NOT NULL DEFAULT (datetime('now')),
  PRIMARY KEY (conta, arquivo_drive_id)
);
CREATE INDEX IF NOT EXISTS enviados_por_md5 ON enviados (conta, md5);

-- Modo PC (UPLOAD_EXECUTOR=pc, ver fila.py): o pedido ou a pendência vira um lote, e cada arquivo
-- a subir vira um job que o PC pega pela API.
CREATE TABLE IF NOT EXISTS lotes (
  id           INTEGER PRIMARY KEY,
  origem       TEXT NOT NULL,          -- 'pedido' | 'pendencia'
  ref_id       TEXT NOT NULL,          -- id no Supabase
  mensagem_id  TEXT,
  estado       TEXT NOT NULL,          -- JSON: o que já se sabe do pedido sem o PC
  resposta     TEXT,                   -- JSON: a resposta montada, enquanto o Supabase não confirma
  criado_em    REAL NOT NULL,
  fechado_em   REAL,
  cancelado_em REAL,                   -- cancelado na tela (o que não começou não sobe mais)
  UNIQUE (origem, ref_id)
);
CREATE INDEX IF NOT EXISTS lotes_abertos ON lotes (fechado_em, id);

CREATE TABLE IF NOT EXISTS jobs (
  id               INTEGER PRIMARY KEY,
  lote_id          INTEGER NOT NULL REFERENCES lotes (id),
  indice           INTEGER NOT NULL DEFAULT 0,   -- qual link do pedido
  conta            TEXT NOT NULL,
  act              TEXT NOT NULL,
  arquivo_drive_id TEXT NOT NULL,
  nome             TEXT NOT NULL,
  mime             TEXT NOT NULL,
  tamanho          INTEGER,
  md5              TEXT,
  pastas           TEXT NOT NULL DEFAULT '[]',
  tipo             TEXT NOT NULL,                -- 'imagem' | 'video'
  situacao         TEXT NOT NULL DEFAULT 'fila', -- 'fila' | 'andando' | 'feito'
  dono             TEXT,
  renovado_em      REAL,
  tentativas       INTEGER NOT NULL DEFAULT 0,
  meta_id          TEXT,                         -- vídeo já enviado: quem pegar de novo só confere
  desfecho         TEXT,                         -- 'subiu' | 'processando' | 'ja_estava' | 'falha' | 'cancelado'
  etapa            TEXT,
  detalhe          TEXT,
  feito_em         REAL,
  pego_em          REAL,                         -- a 1ª vez que um PC pegou (a espera na fila acaba aqui)
  enviado_em       REAL                          -- a Meta recebeu o arquivo (a vazão do PC sai daqui)
);
CREATE INDEX IF NOT EXISTS jobs_fila ON jobs (situacao, id);
CREATE INDEX IF NOT EXISTS jobs_lote ON jobs (lote_id, situacao);

-- Reações enviadas pelo compliance (ex.: 🚀 quando o vídeo já subiu na Meta e está rodando/ativo).
-- Garante persistência e idempotência local para nunca reenviar a mesma reação na mesma mensagem.
CREATE TABLE IF NOT EXISTS reacoes_enviadas (
  grupo_jid   TEXT NOT NULL,
  mensagem_id TEXT NOT NULL,
  reacao      TEXT NOT NULL,
  instancia   TEXT,
  pedido_id   TEXT,
  task_ids    TEXT NOT NULL DEFAULT '[]',
  ad_ids      TEXT NOT NULL DEFAULT '[]',
  enviada_em  TEXT NOT NULL DEFAULT (datetime('now')),
  PRIMARY KEY (grupo_jid, mensagem_id, reacao)
);
"""

ETAPAS = ("pedido", "listar", "validar", "baixar", "enviar", "processar_meta", "interno")
MAX_DETALHE = 2000


def link_do_arquivo(drive_id: str) -> str:
    return f"https://drive.google.com/file/d/{drive_id}/view"


class Banco:
    def __init__(self, caminho: str):
        if caminho != ":memory:":
            Path(caminho).parent.mkdir(parents=True, exist_ok=True)
        self._trava = threading.RLock()
        self._c = sqlite3.connect(caminho, isolation_level=None, check_same_thread=False)
        self._c.row_factory = sqlite3.Row
        self._c.execute("PRAGMA busy_timeout = 5000")
        if caminho != ":memory:":
            self._c.execute("PRAGMA journal_mode = WAL")
        self._c.executescript(SCHEMA)
        # Colunas que chegaram depois da tabela existir (CREATE TABLE IF NOT EXISTS não acrescenta).
        colunas = {r["name"] for r in self._c.execute("PRAGMA table_info(lotes)")}
        if "cancelado_em" not in colunas:
            self._c.execute("ALTER TABLE lotes ADD COLUMN cancelado_em REAL")
        colunas = {r["name"] for r in self._c.execute("PRAGMA table_info(jobs)")}
        for nova in ("pego_em", "enviado_em"):  # 19/11/2026: posição e previsão da fila
            if nova not in colunas:
                self._c.execute(f"ALTER TABLE jobs ADD COLUMN {nova} REAL")

    def fechar(self) -> None:
        self._c.close()

    # --- erros -----------------------------------------------------------------

    def registrar_erro(self, *, link_pasta: str, etapa: str, detalhe: str, conta: str | None = None,
                       mensagem_id: str | None = None, arquivo_nome: str | None = None,
                       arquivo_drive_id: str | None = None) -> int:
        if etapa not in ETAPAS:
            raise ValueError(f"etapa desconhecida: {etapa}")
        cur = self._c.execute(
            "INSERT INTO erros (mensagem_id, conta, link_pasta, arquivo_nome, arquivo_drive_id, arquivo_link,"
            " etapa, detalhe) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (mensagem_id, conta, link_pasta, arquivo_nome, arquivo_drive_id,
             link_do_arquivo(arquivo_drive_id) if arquivo_drive_id else None,
             etapa, (detalhe or "sem detalhe")[:MAX_DETALHE]))
        return int(cur.lastrowid)

    def resolver_erros_do_arquivo(self, conta: str, arquivo_drive_id: str) -> int:
        return self._c.execute(
            "UPDATE erros SET resolvido_em = datetime('now')"
            " WHERE conta = ? AND arquivo_drive_id = ? AND resolvido_em IS NULL",
            (conta, arquivo_drive_id)).rowcount

    def resolver_erros_do_pedido(self, link_pasta: str) -> int:
        """Erro sem arquivo (pasta sem acesso, conta errada) some quando o mesmo link volta a listar."""
        return self._c.execute(
            "UPDATE erros SET resolvido_em = datetime('now')"
            " WHERE link_pasta = ? AND arquivo_drive_id IS NULL AND resolvido_em IS NULL",
            (link_pasta,)).rowcount

    def erros(self, *, abertos: bool = True, limite: int = 20) -> list[sqlite3.Row]:
        filtro = "WHERE resolvido_em IS NULL" if abertos else ""
        return self._c.execute(f"SELECT * FROM erros {filtro} ORDER BY id DESC LIMIT ?", (limite,)).fetchall()

    def contar_erros_abertos(self) -> int:
        return self._c.execute("SELECT count(*) FROM erros WHERE resolvido_em IS NULL").fetchone()[0]

    # --- enviados --------------------------------------------------------------

    def ja_enviado(self, conta: str, arquivo_drive_id: str, md5: str | None) -> sqlite3.Row | None:
        """Mesmo arquivo do Drive, ou o mesmo conteúdo (md5) copiado para outra pasta."""
        linha = self._c.execute("SELECT * FROM enviados WHERE conta = ? AND arquivo_drive_id = ?",
                                (conta, arquivo_drive_id)).fetchone()
        if linha is None and md5:
            linha = self._c.execute("SELECT * FROM enviados WHERE conta = ? AND md5 = ? LIMIT 1",
                                    (conta, md5)).fetchone()
        return linha

    def registrar_envio(self, *, conta: str, arquivo_drive_id: str, md5: str | None, arquivo_nome: str,
                        tipo: str, meta_id: str) -> None:
        self._c.execute(
            "INSERT OR REPLACE INTO enviados (conta, arquivo_drive_id, md5, arquivo_nome, tipo, meta_id)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (conta, arquivo_drive_id, md5, arquivo_nome, tipo, meta_id))

    # --- reações de compliance (idempotência) ----------------------------------

    def ja_reagiu(self, grupo_jid: str, mensagem_id: str, reacao: str) -> bool:
        """True se esta reação já foi registrada para a mensagem no grupo."""
        with self._trava:
            linha = self._c.execute(
                "SELECT 1 FROM reacoes_enviadas WHERE grupo_jid = ? AND mensagem_id = ? AND reacao = ?",
                (grupo_jid, mensagem_id, reacao)).fetchone()
            return linha is not None

    def reacao_enviada(self, grupo_jid: str, mensagem_id: str, reacao: str) -> sqlite3.Row | None:
        with self._trava:
            return self._c.execute(
                "SELECT * FROM reacoes_enviadas WHERE grupo_jid = ? AND mensagem_id = ? AND reacao = ?",
                (grupo_jid, mensagem_id, reacao)).fetchone()

    def registrar_reacao(self, *, grupo_jid: str, mensagem_id: str, reacao: str,
                         instancia: str | None = None, pedido_id: str | None = None,
                         task_ids: Sequence[str] = (), ad_ids: Sequence[str] = ()) -> bool:
        """Grava a reação enviada (idempotente). Devolve True se inseriu agora, False se já existia."""
        with self._trava:
            cur = self._c.execute(
                "INSERT OR IGNORE INTO reacoes_enviadas"
                " (grupo_jid, mensagem_id, reacao, instancia, pedido_id, task_ids, ad_ids)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (grupo_jid, mensagem_id, reacao, instancia, pedido_id,
                 json.dumps(list(task_ids)), json.dumps(list(ad_ids))))
            return cur.rowcount > 0
