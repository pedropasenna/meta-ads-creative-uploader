"""Do comando à biblioteca da Meta: lista, escolhe a conta, baixa, sobe, registra e monta a resposta do grupo.

A conta é decidida ARQUIVO A ARQUIVO pelo idioma no nome (ver idioma.py): ESP/FRA na 01, inglês
na 02, coreano na 05, qualquer outro idioma (!= ESP, FRA, ING, KOR) na 04. A conta escrita na mensagem NÃO vale (18/11/2026):
o que a mensagem traz é o nome do criativo, não a conta. O que não dá para decidir não sobe: vira pendência
na aba "Upload Meta" do clickup e sobe quando alguém escolhe a conta lá (`subir_decidido`).

Um arquivo que falha não para os outros: vira linha em `erros` e item na
resposta. Só a credencial do Google expirada interrompe o pedido, porque todos
os arquivos seguintes falhariam igual.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import httpx

from .banco import Banco, link_do_arquivo
from .compliance import Registro, agora_iso, tipo_do_mime
from .comando import ConsultaDeErros, PedidoDeUpload, ler_comando
from .config import Config, Contas, ler_conta_por_idioma
from .drive import ArquivoDoDrive, CredencialExpirada, Drive, ErroDoDrive, SemAcesso
from .idioma import destino_do_arquivo
from .meta import ErroDaMeta, Meta

log = logging.getLogger(__name__)

# Formatos que /adimages aceita. webp, heic, svg etc. são mídia, mas a Meta recusa: vira erro, não "ignorado".
MIMES_IMAGEM = frozenset({"image/jpeg", "image/jpg", "image/png", "image/gif", "image/bmp", "image/tiff"})
MAX_IMAGEM = 30 * 1024 * 1024
MAX_VIDEO = 4 * 1024 * 1024 * 1024
DETALHE_NA_RESPOSTA = 160
# Pendências listadas por nome na resposta do grupo (o resto fica só na tela).
PENDENTES_NA_RESPOSTA = 10
# No resumo que vai para o banco (tela "Upload Meta" do clickup): falhas por pasta e tamanho do motivo.
MAX_FALHAS_NO_RESUMO = 50
DETALHE_NO_RESUMO = 500
FUSO = ZoneInfo("America/Sao_Paulo")
ETAPA_LEGIVEL = {"listar": "Abrir no Drive", "baixar": "Baixar do Drive", "validar": "Formato ou tamanho",
                 "enviar": "Enviar para a Meta", "processar_meta": "Processamento na Meta", "interno": "Erro interno"}


@dataclass(frozen=True)
class Falha:
    nome: str
    link: str
    etapa: str
    detalhe: str
    conta: str | None = None


@dataclass(frozen=True)
class Pendente:
    """Arquivo que não subiu porque ninguém sabe a conta, ou que a triagem barrou (`bloqueio`: o corpo e o
    reprovado que bateu): decisão humana na tela. Escolher a conta de um bloqueado é liberá-lo."""
    arquivo: ArquivoDoDrive
    motivo: str
    idioma: str | None
    bloqueio: str | None = None


@dataclass(frozen=True)
class Tarefa:
    """Um arquivo com a conta decidida e validado: falta só baixar e subir (aqui ou no PC)."""
    arquivo: ArquivoDoDrive
    conta: str
    tipo: str  # 'imagem' | 'video'


@dataclass
class Resultado:
    link: str
    subidos: list[str] = field(default_factory=list)
    ja_estavam: list[str] = field(default_factory=list)
    processando: list[str] = field(default_factory=list)
    falhas: list[Falha] = field(default_factory=list)
    aguardando: list[Pendente] = field(default_factory=list)
    cancelados: list[str] = field(default_factory=list)  # não subiram porque o pedido foi cancelado na tela
    avisos_triagem: list[str] = field(default_factory=list)  # TRIAGEM_MODO=avisar: subiu, mas já reprovou
    triagem_indisponivel: bool = False
    ignorados: int = 0
    erro_do_pedido: str | None = None
    # conta -> {"subidos", "ja_estavam", "falhas"}
    por_conta: dict[str, dict[str, int]] = field(default_factory=dict)

    @property
    def total(self) -> int:
        return len(self.subidos) + len(self.ja_estavam) + len(self.falhas)

    def somar(self, conta: str | None, chave: str) -> None:
        if conta:
            self.por_conta.setdefault(conta, {"subidos": 0, "ja_estavam": 0, "falhas": 0})[chave] += 1

    def texto(self) -> str:
        contas = sorted(self.por_conta)  # a conta saiu dos arquivos (nome do arquivo ou da pasta), não da mensagem
        cabeca = f"*/criativos {contas[0]}*" if len(contas) == 1 else "*/criativos*"
        if self.erro_do_pedido:
            return f"{cabeca}\nNão deu para processar {self.link}\n{self.erro_do_pedido}"
        if self.total == 0 and not self.aguardando:
            extra = f" ({self.ignorados} arquivos que não são imagem nem vídeo)" if self.ignorados else ""
            return f"{cabeca}\nNenhuma imagem ou vídeo em {self.link}{extra}"
        linhas = [cabeca]
        if self.total:
            linhas.append(f"{len(self.subidos) + len(self.ja_estavam)} de {self.total} na biblioteca.")
        if len(contas) > 1:
            linhas.append("Por conta: " + " · ".join(
                f"{c}: {d['subidos'] + d['ja_estavam']}" for c, d in sorted(self.por_conta.items())))
        if self.ja_estavam:
            linhas.append(f"{len(self.ja_estavam)} já estavam lá antes.")
        if self.processando:
            linhas.append(f"{len(self.processando)} vídeo(s) ainda processando na Meta: " + ", ".join(self.processando))
        if self.ignorados:
            linhas.append(f"{self.ignorados} arquivo(s) ignorado(s): não são imagem nem vídeo.")
        if self.cancelados:
            linhas.append(f"{len(self.cancelados)} arquivo(s) não subiram: o pedido foi cancelado.")
        if self.falhas:
            linhas.append(f"\nFalharam {len(self.falhas)}:")
            for f in self.falhas:
                linhas.append(f"• {f.nome}: {_curto(f.detalhe)}\n  {f.link}")
        bloqueados = [p for p in self.aguardando if p.bloqueio]
        sem_conta = [p for p in self.aguardando if not p.bloqueio]
        if bloqueados:
            n = len(bloqueados)
            linhas.append(f"\n{n} barrado(s) na triagem: o mesmo corpo já foi reprovado. Para liberar, escolha a "
                          "conta no clickup (Agentes → Upload Meta):")
            for p in bloqueados[:PENDENTES_NA_RESPOSTA]:
                linhas.append(f"• {p.arquivo.nome}: {p.bloqueio}")
            if n > PENDENTES_NA_RESPOSTA:
                linhas.append(f"• e mais {n - PENDENTES_NA_RESPOSTA}")
        if sem_conta:
            n = len(sem_conta)
            linhas.append(f"\n{n} sem conta definida, esperando decisão no clickup (Agentes → Upload Meta):")
            for p in sem_conta[:PENDENTES_NA_RESPOSTA]:
                linhas.append(f"• {p.arquivo.nome}: {p.motivo}")
            if n > PENDENTES_NA_RESPOSTA:
                linhas.append(f"• e mais {n - PENDENTES_NA_RESPOSTA}")
        if self.avisos_triagem:
            linhas.append(f"\n{len(self.avisos_triagem)} subiram, mas o mesmo corpo já foi reprovado:")
            for a in self.avisos_triagem[:PENDENTES_NA_RESPOSTA]:
                linhas.append(f"• {a}")
        if self.triagem_indisponivel:
            linhas.append("\nA triagem de reprovados não rodou (histórico ainda não carregado): subiu sem checar.")
        return "\n".join(linhas)

    def resumo(self) -> dict:
        """O que a tela de acompanhamento precisa desta pasta (vai em criativos_upload_pedidos.resultado)."""
        extra = {"cancelados": len(self.cancelados)} if self.cancelados else {}
        bloqueados = sum(1 for p in self.aguardando if p.bloqueio)
        if bloqueados:
            extra["bloqueados_triagem"] = bloqueados
        if self.avisos_triagem:
            extra["avisos_triagem"] = len(self.avisos_triagem)
        if self.triagem_indisponivel:
            extra["triagem_indisponivel"] = True
        return extra | {
            "link": self.link,
            "subidos": len(self.subidos),
            "ja_estavam": len(self.ja_estavam),
            "processando": len(self.processando),
            "ignorados": self.ignorados,
            "erro_do_pedido": self.erro_do_pedido,
            "total_falhas": len(self.falhas),
            "falhas": [{"nome": f.nome, "link": f.link, "etapa": f.etapa, "conta": f.conta,
                        "detalhe": (f.detalhe or "")[:DETALHE_NO_RESUMO]}
                       for f in self.falhas[:MAX_FALHAS_NO_RESUMO]],
            "por_conta": self.por_conta,
            "aguardando": len(self.aguardando),
        }

    def para_dict(self) -> dict:
        """Estado completo, para guardar o pedido enquanto o PC sobe os arquivos (ver coordenador.py)."""
        aguardando = [{"arquivo": p.arquivo.__dict__ | {"pastas": list(p.arquivo.pastas)},
                       "motivo": p.motivo, "idioma": p.idioma, "bloqueio": p.bloqueio} for p in self.aguardando]
        return {"link": self.link, "subidos": self.subidos, "ja_estavam": self.ja_estavam,
                "processando": self.processando, "falhas": [f.__dict__ for f in self.falhas],
                "aguardando": aguardando, "cancelados": self.cancelados, "ignorados": self.ignorados,
                "avisos_triagem": self.avisos_triagem, "triagem_indisponivel": self.triagem_indisponivel,
                "erro_do_pedido": self.erro_do_pedido, "por_conta": self.por_conta}

    @classmethod
    def de_dict(cls, d: dict) -> "Resultado":
        aguardando = [Pendente(ArquivoDoDrive(**(p["arquivo"] | {"pastas": tuple(p["arquivo"].get("pastas") or ())})),
                               p["motivo"], p.get("idioma"), p.get("bloqueio")) for p in d.get("aguardando") or []]
        return cls(link=d["link"], subidos=list(d.get("subidos") or []),
                   ja_estavam=list(d.get("ja_estavam") or []), processando=list(d.get("processando") or []),
                   falhas=[Falha(**f) for f in d.get("falhas") or []], aguardando=aguardando,
                   cancelados=list(d.get("cancelados") or []),
                   avisos_triagem=list(d.get("avisos_triagem") or []),
                   triagem_indisponivel=bool(d.get("triagem_indisponivel")),
                   ignorados=int(d.get("ignorados") or 0), erro_do_pedido=d.get("erro_do_pedido"),
                   por_conta={k: dict(v) for k, v in (d.get("por_conta") or {}).items()})

    def pendencias(self) -> list[dict]:
        """Linhas para criativos_upload_pendencias (RPC criativos_registrar_pendencias)."""
        return [{"link_pasta": self.link, "arquivo_drive_id": p.arquivo.id, "nome": p.arquivo.nome,
                 "mime": p.arquivo.mime, "tamanho": p.arquivo.tamanho, "caminho": " / ".join(p.arquivo.pastas),
                 "motivo": p.motivo, "idioma": p.idioma}
                for p in self.aguardando]


@dataclass(frozen=True)
class Atendimento:
    """A resposta do grupo (None: não era /criativos), o resumo estruturado para o banco e os
    arquivos que esperam decisão de conta na tela."""
    texto: str | None
    resultado: dict | None
    pendencias: tuple[dict, ...] = ()


def _curto(texto: str) -> str:
    t = " ".join((texto or "").split())
    return t if len(t) <= DETALHE_NA_RESPOSTA else t[:DETALHE_NA_RESPOSTA - 1] + "…"


def _hora_local(utc: str | None) -> str:
    """'2026-11-14 13:32:00' (UTC, do SQLite) -> '14/11 10:32' em São Paulo."""
    try:
        d = datetime.fromisoformat(utc or "").replace(tzinfo=timezone.utc).astimezone(FUSO)
    except ValueError:
        return utc or "?"
    return d.strftime("%d/%m %H:%M")


def _tipo(arquivo: ArquivoDoDrive) -> str:
    """'imagem' | 'video' | 'formato_recusado' | 'outro'."""
    mime = arquivo.mime.lower()
    if mime in MIMES_IMAGEM:
        return "imagem"
    if mime.startswith("video/"):
        return "video"
    if mime.startswith("image/"):
        return "formato_recusado"
    return "outro"


class _FalhaDoArquivo(Exception):
    def __init__(self, etapa: str, detalhe: str):
        super().__init__(detalhe)
        self.etapa = etapa
        self.detalhe = detalhe


class Processador:
    def __init__(self, banco: Banco, drive: Drive, meta: Meta, contas: Contas, *, espera_video_s: float = 600,
                 conta_por_idioma: dict[str, str] | None = None):
        self.banco = banco
        self.drive = drive
        self.meta = meta
        self.contas = contas
        self.espera_video_s = espera_video_s
        self.conta_por_idioma = (ler_conta_por_idioma(None, contas)
                                 if conta_por_idioma is None else dict(conta_por_idioma))
        # Compliance: o serviço abre um Registro (pedido ou pendência) em volta do atendimento, com
        # `com_registro`. Sem ele (testes, consulta de erros) nada é registrado.
        self.registro: Registro | None = None
        # Triagem de reprovados (triagem.py): o serviço liga. None = desligada (testes, uso à mão).
        self.triagem = None

    @contextmanager
    def com_registro(self, registro: Registro | None):
        anterior, self.registro = self.registro, registro
        try:
            yield registro
        finally:
            self.registro = anterior
            if registro is not None:
                registro.enviar()  # o que sobrou (ex.: exceção no meio) vai mesmo assim

    def _reg(self, status: str, link: str, arquivo: ArquivoDoDrive, conta: str | None, *, tipo: str | None = None,
             ja=None, **extra) -> None:
        """Anota uma transição do arquivo para o lote de compliance. Arquivo sem conta (pendência de
        decisão) não entra: a RPC é por (arquivo, conta)."""
        if self.registro is None or not conta:
            return
        base = {"link_pasta": link, "arquivo_drive_id": arquivo.id, "nome": arquivo.nome, "conta": conta,
                "tipo": tipo if tipo in ("imagem", "video") else tipo_do_mime(arquivo.mime)}
        if status == "ja_estava":
            self.registro.adicionar_ja_estava(**base, linha=ja)
        else:
            self.registro.adicionar(**base, status=status, **extra)

    def _enviar_registro(self) -> None:
        if self.registro is not None:
            self.registro.enviar()

    @classmethod
    def montar(cls, cfg: Config, http: httpx.Client) -> "Processador":
        return cls(Banco(cfg.banco),
                   Drive(http, cfg.google_client_id, cfg.google_client_secret, cfg.google_refresh_token),
                   Meta(http, cfg.meta_token, versao=cfg.meta_versao),
                   cfg.contas, espera_video_s=cfg.espera_video_s, conta_por_idioma=cfg.conta_por_idioma)

    def regra_das_contas(self) -> str:
        """'ESP, FRA → USD 01; ING → USD 02'."""
        por_conta: dict[str, list[str]] = {}
        for idioma, conta in self.conta_por_idioma.items():
            por_conta.setdefault(conta, []).append(idioma)
        return "; ".join(f"{', '.join(i)} → {c}" for c, i in sorted(por_conta.items()))

    # --- entrada pela mensagem ---------------------------------------------------

    def responder(self, mensagem: str, *, mensagem_id: str | None = None) -> str | None:
        """Texto para responder no grupo, ou None se a mensagem não é /criativos."""
        return self.atender(mensagem, mensagem_id=mensagem_id).texto

    def atender(self, mensagem: str, *, mensagem_id: str | None = None) -> Atendimento:
        comando = ler_comando(mensagem)
        if comando is None:
            return Atendimento(None, None)
        if isinstance(comando, ConsultaDeErros):
            return Atendimento(self.texto_dos_erros(),
                               {"tipo": "consulta_erros", "abertos": self.banco.contar_erros_abertos()})
        return self._pedido(comando, mensagem_id)

    def _pedido(self, pedido: PedidoDeUpload, mensagem_id: str | None) -> Atendimento:
        if not pedido.links:
            return self.atendimento_sem_link()
        return self.atendimento_do_pedido([self.processar(link, mensagem_id=mensagem_id) for link in pedido.links])

    def atendimento_sem_link(self) -> Atendimento:
        return Atendimento(
            "Faltou o link do Drive. Use: /criativos <link da pasta>\n"
            f"A conta sai da sigla do idioma no nome do arquivo ou da pasta ({self.regra_das_contas()}).",
            {"tipo": "pedido_invalido", "detalhe": "faltou o link do Drive"})

    def atendimento_do_pedido(self, resultados: list[Resultado]) -> Atendimento:
        return Atendimento("\n\n".join(r.texto() for r in resultados),
                           {"tipo": "upload", "pastas": [r.resumo() for r in resultados]},
                           tuple(p for r in resultados for p in r.pendencias()))

    # --- o pedido em si -------------------------------------------------------------

    def processar(self, link: str, *, mensagem_id: str | None = None) -> Resultado:
        res, tarefas = self.planejar(link, mensagem_id=mensagem_id)
        self._enviar_registro()  # fila / já estava / erro de validação, num lote só
        videos: list[tuple[ArquivoDoDrive, str, str]] = []  # subidos, esperando o processamento da Meta
        for t in tarefas:
            seguir = self._tentar(res, t.conta, link, t.arquivo, t.tipo, videos, mensagem_id)
            self._enviar_registro()  # um arquivo por vez: a tela acompanha o pedido enquanto ele roda
            if not seguir:
                break
        self._conferir_videos(res, link, videos, mensagem_id)
        self._enviar_registro()
        return res

    def planejar(self, link: str,
                 mensagem_id: str | None = None) -> tuple[Resultado, list[Tarefa]]:
        """Lista o link e decide cada arquivo sem baixar nada: o que já estava, o que falha na validação e o
        que espera decisão já entram no Resultado; o que falta subir volta como Tarefa."""
        res = Resultado(link=link)
        try:
            arquivos = self.drive.arquivos_do_link(link)
        except ErroDoDrive as e:
            detalhe = f"pasta sem acesso: {e}" if isinstance(e, SemAcesso) else str(e)
            self.banco.registrar_erro(link_pasta=link, etapa="listar", detalhe=detalhe,
                                      mensagem_id=mensagem_id)
            res.erro_do_pedido = detalhe
            return res, []
        self.banco.resolver_erros_do_pedido(link)
        log.info("pedido %s: %d arquivos", link, len(arquivos))

        tarefas: list[Tarefa] = []
        for arquivo in arquivos:
            tipo = _tipo(arquivo)
            if tipo == "outro":
                res.ignorados += 1
                continue
            destino = destino_do_arquivo(arquivo.nome, arquivo.pastas, self.conta_por_idioma)
            if destino.conta is None:
                achado = self._ja_em_alguma_conta(arquivo)
                if achado:  # alguém já decidiu este arquivo antes, na tela
                    ja, linha = achado
                    self._reg("ja_estava", link, arquivo, ja, tipo=tipo, ja=linha)
                    res.ja_estavam.append(arquivo.nome)
                    res.somar(ja, "ja_estavam")
                elif tipo == "formato_recusado":  # nenhuma conta aceitaria: não vale pedir decisão
                    self._falhou(res, None, link, arquivo, "validar", _recusado(arquivo), mensagem_id)
                else:
                    # Quem decide a conta na tela também libera: o motivo já leva o reprovado, se houver.
                    b = self._triar(res, arquivo, destino.idioma)
                    motivo = destino.motivo or "conta indefinida"
                    res.aguardando.append(Pendente(arquivo, f"{motivo}. {b.motivo()}" if b else motivo,
                                                   destino.idioma, _bloqueio_curto(b) if b else None))
                continue
            t = self._tarefa(res, destino.conta, link, arquivo, tipo, mensagem_id, idioma=destino.idioma, triar=True)
            if t:
                tarefas.append(t)
        return res, tarefas

    def _triar(self, res: Resultado, arquivo: ArquivoDoDrive, idioma: str | None):
        """O Bloqueio da triagem para este arquivo, ou None (sem triagem, sem reprovado, ou índice fora)."""
        if self.triagem is None:
            return None
        from .triagem import TriagemIndisponivel
        try:
            return self.triagem.verificar(arquivo.nome, idioma)
        except TriagemIndisponivel:
            res.triagem_indisponivel = True
        except Exception:  # noqa: BLE001 - a triagem nunca derruba o pedido
            log.exception("triagem: falhou para %s", arquivo.nome)
            res.triagem_indisponivel = True
        return None

    def _tarefa(self, res: Resultado, conta: str, link: str, arquivo: ArquivoDoDrive, tipo: str,
                mensagem_id: str | None, *, idioma: str | None = None, triar: bool = False) -> Tarefa | None:
        """None: já estava na conta, a triagem barrou (vira pendência) ou não passa na validação (tudo já
        contado em `res`). `triar` False: o arquivo veio de uma decisão na tela, que já é a liberação."""
        ja = self.banco.ja_enviado(conta, arquivo.id, arquivo.md5)
        if ja:
            self._reg("ja_estava", link, arquivo, conta, tipo=tipo, ja=ja)
            res.ja_estavam.append(arquivo.nome)
            res.somar(conta, "ja_estavam")
            self.banco.resolver_erros_do_arquivo(conta, arquivo.id)
            return None
        b = self._triar(res, arquivo, idioma) if triar else None
        if b and self.triagem.bloqueia:
            log.info("triagem: %s barrado (%s)", arquivo.nome, b.motivo())
            res.aguardando.append(Pendente(arquivo, b.motivo(conta), idioma, _bloqueio_curto(b)))
            return None
        if b:
            res.avisos_triagem.append(f"{arquivo.nome}: {_bloqueio_curto(b)}")
        problema = problema_de_validacao(arquivo, tipo)
        if problema:
            self._falhou(res, conta, link, arquivo, "validar", problema, mensagem_id)
            return None
        self._reg("fila", link, arquivo, conta, tipo=tipo)
        return Tarefa(arquivo, conta, tipo)

    def preparar_decidido(self, conta: str, arquivo_drive_id: str, link_pasta: str, *,
                          mensagem_id: str | None = None) -> tuple[str, str | None] | Tarefa:
        """O arquivo que esperava decisão: a Tarefa a subir, ou o desfecho já sabido ('enviada' | 'erro', detalhe)."""
        if conta not in self.contas.por_nome:
            return "erro", f"a conta {conta!r} não está em META_CONTAS"
        try:
            arquivo = self.drive.info(arquivo_drive_id)  # de novo: o arquivo pode ter mudado no Drive
        except ErroDoDrive as e:
            return "erro", f"{ETAPA_LEGIVEL['listar']}: {e}"
        tipo = _tipo(arquivo)
        if tipo == "outro":
            return "erro", "não é imagem nem vídeo"
        res = Resultado(link=link_pasta)
        t = self._tarefa(res, conta, link_pasta, arquivo, tipo, mensagem_id)
        return t if t else self.desfecho_decidido(res)

    def subir_decidido(self, conta: str, arquivo_drive_id: str, link_pasta: str, *,
                       mensagem_id: str | None = None) -> tuple[str, str | None]:
        """O arquivo que esperava decisão, na conta escolhida na tela: ('enviada' | 'erro', detalhe)."""
        t = self.preparar_decidido(conta, arquivo_drive_id, link_pasta, mensagem_id=mensagem_id)
        if not isinstance(t, Tarefa):
            return t
        res = Resultado(link=link_pasta)
        videos: list[tuple[ArquivoDoDrive, str, str]] = []
        self._enviar_registro()  # a 'fila' da decisão, antes de baixar
        self._tentar(res, conta, link_pasta, t.arquivo, t.tipo, videos, mensagem_id)
        self._enviar_registro()
        self._conferir_videos(res, link_pasta, videos, mensagem_id)
        self._enviar_registro()
        return self.desfecho_decidido(res)

    def aplicar_desfecho(self, res: Resultado, link: str, arquivo: ArquivoDoDrive, conta: str, tipo: str,
                         desfecho: str, *, meta_id: str | None = None, etapa: str | None = None,
                         detalhe: str | None = None, mensagem_id: str | None = None) -> None:
        """O que o PC devolveu de uma Tarefa, contado no Resultado como se tivesse subido daqui.
        desfecho: 'subiu' | 'processando' (vídeo que a Meta ainda processa) | 'ja_estava' | 'falha' |
        'cancelado' (o pedido foi cancelado na tela antes de o arquivo subir)."""
        if desfecho in ("subiu", "processando") and meta_id:
            self._subiu(res, conta, arquivo, tipo, meta_id)
            if desfecho == "processando":
                res.processando.append(arquivo.nome)
        elif desfecho == "ja_estava":
            res.ja_estavam.append(arquivo.nome)
            res.somar(conta, "ja_estavam")
            self.banco.resolver_erros_do_arquivo(conta, arquivo.id)
        elif desfecho == "cancelado":
            res.cancelados.append(arquivo.nome)
        else:
            self._falhou(res, conta, link, arquivo, etapa if etapa in ETAPA_LEGIVEL else "interno",
                         detalhe or "o PC não disse o motivo", mensagem_id)

    @staticmethod
    def desfecho_decidido(res: Resultado) -> tuple[str, str | None]:
        if res.falhas:
            f = res.falhas[0]
            return "erro", f"{ETAPA_LEGIVEL.get(f.etapa, f.etapa)}: {f.detalhe}"
        if res.ja_estavam:
            return "enviada", "já estava na biblioteca desta conta"
        if res.processando:
            return "enviada", "subiu; o vídeo ainda está processando na Meta"
        return "enviada", None

    def _ja_em_alguma_conta(self, arquivo: ArquivoDoDrive):
        """(conta, linha de `enviados`) da primeira conta onde o arquivo já está, ou None."""
        for c in self.contas.nomes():
            linha = self.banco.ja_enviado(c, arquivo.id, arquivo.md5)
            if linha:
                return c, linha
        return None

    def _tentar(self, res: Resultado, conta: str, link: str, arquivo: ArquivoDoDrive, tipo: str,
                videos: list[tuple[ArquivoDoDrive, str, str]], mensagem_id: str | None) -> bool:
        """Sobe um arquivo na conta. False = parar o pedido (credencial do Google expirada)."""
        ja = self.banco.ja_enviado(conta, arquivo.id, arquivo.md5)
        if ja:
            self._reg("ja_estava", link, arquivo, conta, tipo=tipo, ja=ja)
            res.ja_estavam.append(arquivo.nome)
            res.somar(conta, "ja_estavam")
            self.banco.resolver_erros_do_arquivo(conta, arquivo.id)
            return True
        try:
            meta_id = self._subir(self.contas.por_nome[conta], arquivo, tipo)
        except CredencialExpirada as e:
            self._falhou(res, conta, link, arquivo, "baixar", str(e), mensagem_id)
            res.erro_do_pedido = f"{e}. Parei no arquivo {arquivo.nome}."
            return False
        except _FalhaDoArquivo as e:
            self._falhou(res, conta, link, arquivo, e.etapa, e.detalhe, mensagem_id)
            return True
        except Exception as e:  # noqa: BLE001 - um arquivo não pode derrubar o pedido
            log.exception("falha inesperada em %s", arquivo.nome)
            self._falhou(res, conta, link, arquivo, "interno", f"{type(e).__name__}: {e}", mensagem_id)
            return True
        if tipo == "video":
            videos.append((arquivo, meta_id, conta))
            self._reg("processando", link, arquivo, conta, tipo=tipo, meta_id=meta_id)  # enviado, a Meta ainda processa
        else:
            self._subiu(res, conta, arquivo, "imagem", meta_id)
            self._reg("enviado", link, arquivo, conta, tipo=tipo, meta_id=meta_id, upado_em=agora_iso())  # imagem não processa
        return True

    def _conferir_videos(self, res: Resultado, link: str, videos: list[tuple[ArquivoDoDrive, str, str]],
                         mensagem_id: str | None) -> None:
        if not videos:
            return
        try:
            estados = self.meta.esperar_videos([vid for _, vid, _ in videos], self.espera_video_s)
        except Exception:  # noqa: BLE001 - o envio deu certo; só não deu para conferir
            log.exception("falha ao conferir o processamento dos vídeos")
            estados = {vid: "processing" for _, vid, _ in videos}
        for arquivo, vid, conta in videos:
            estado = estados.get(vid, "processing")
            if isinstance(estado, ErroDaMeta):
                self._falhou(res, conta, link, arquivo, "processar_meta", str(estado), mensagem_id)
                continue
            self._subiu(res, conta, arquivo, "video", vid)
            if estado != "ready":
                res.processando.append(arquivo.nome)  # prazo vencido: segue 'processando' no banco
            else:
                self._reg("enviado", link, arquivo, conta, tipo="video", meta_id=vid, upado_em=agora_iso())

    def _subiu(self, res: Resultado, conta: str, arquivo: ArquivoDoDrive, tipo: str, meta_id: str) -> None:
        self.banco.registrar_envio(conta=conta, arquivo_drive_id=arquivo.id, md5=arquivo.md5,
                                   arquivo_nome=arquivo.nome, tipo=tipo, meta_id=meta_id)
        self.banco.resolver_erros_do_arquivo(conta, arquivo.id)
        res.subidos.append(arquivo.nome)
        res.somar(conta, "subidos")

    def _subir(self, act: str, arquivo: ArquivoDoDrive, tipo: str) -> str:
        """Id na Meta (hash da imagem ou id do vídeo). Erros viram _FalhaDoArquivo com a etapa certa."""
        problema = problema_de_validacao(arquivo, tipo)
        if problema:
            raise _FalhaDoArquivo("validar", problema)
        if tipo == "imagem":
            try:
                conteudo = self.drive.baixar(arquivo.id)
            except CredencialExpirada:
                raise
            except ErroDoDrive as e:
                raise _FalhaDoArquivo("baixar", str(e)) from e
            try:
                return self.meta.enviar_imagem(act, arquivo.nome, conteudo, arquivo.mime)
            except ErroDaMeta as e:
                raise _FalhaDoArquivo("enviar", str(e)) from e

        try:
            return self.meta.enviar_video(act, arquivo.nome, arquivo.tamanho,
                                          lambda ini, fim: self.drive.baixar_trecho(arquivo.id, ini, fim),
                                          mime=arquivo.mime)
        except CredencialExpirada:
            raise
        except ErroDoDrive as e:
            raise _FalhaDoArquivo("baixar", str(e)) from e
        except ErroDaMeta as e:
            raise _FalhaDoArquivo("enviar", str(e)) from e

    def _falhou(self, res: Resultado, conta: str | None, link: str, arquivo: ArquivoDoDrive, etapa: str,
                detalhe: str, mensagem_id: str | None) -> None:
        log.warning("%s %s (%s): %s", conta or "sem conta", arquivo.nome, etapa, detalhe)
        self.banco.registrar_erro(link_pasta=link, etapa=etapa, detalhe=detalhe, conta=conta,
                                  mensagem_id=mensagem_id, arquivo_nome=arquivo.nome, arquivo_drive_id=arquivo.id)
        res.falhas.append(Falha(arquivo.nome, link_do_arquivo(arquivo.id), etapa, detalhe, conta))
        res.somar(conta, "falhas")
        self._reg("erro", link, arquivo, conta, etapa=etapa, detalhe=detalhe)

    # --- /criativos erros -------------------------------------------------------------

    def texto_dos_erros(self, limite: int = 15) -> str:
        total = self.banco.contar_erros_abertos()
        if total == 0:
            return "Nenhum erro em aberto no upload de criativos."
        linhas = [f"*Erros em aberto no upload: {total}*" + (f" (os {limite} mais recentes)" if total > limite else "")]
        for e in self.banco.erros(abertos=True, limite=limite):
            quando = _hora_local(e["criado_em"])
            alvo = e["arquivo_nome"] or "pedido inteiro"
            linhas.append(f"• {quando} · {e['conta'] or '?'} · {alvo} ({e['etapa']}): {_curto(e['detalhe'])}\n"
                          f"  {e['arquivo_link'] or e['link_pasta']}")
        return "\n".join(linhas)


def _bloqueio_curto(b) -> str:
    """'corpo esp:tresminutos reprovado em ESP-…, USD 02, 25/11' (para a resposta do pedido)."""
    return f"corpo {b.corpo} reprovado em {b.reprovado.descricao()}"


def problema_de_validacao(arquivo: ArquivoDoDrive, tipo: str) -> str | None:
    """O que impede o arquivo de subir, sabido só pelos metadados do Drive (sem baixar)."""
    if tipo == "formato_recusado":
        return _recusado(arquivo)
    if not arquivo.tamanho:
        return "o Drive não informa o tamanho (arquivo vazio ou atalho)"
    limite = MAX_IMAGEM if tipo == "imagem" else MAX_VIDEO
    if arquivo.tamanho > limite:
        return f"{arquivo.tamanho / 1024 / 1024:.0f} MB passa do limite da Meta ({limite // 1024 // 1024} MB)"
    return None


def _recusado(arquivo: ArquivoDoDrive) -> str:
    return f"formato {arquivo.mime} não é aceito pela Meta; use JPG ou PNG"
