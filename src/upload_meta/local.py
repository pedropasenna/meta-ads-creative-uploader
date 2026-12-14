"""O serviço do PC fixo (Windows, em segundo plano via NSSM): baixa do Drive e sobe para a Meta.

    python -m upload_meta.local --env C:\\upload-meta\\local.env           (o serviço)
    python -m upload_meta.local --env C:\\upload-meta\\local.env --teste   (confere VPS, Google e Meta e sai)

A VPS (UPLOAD_EXECUTOR=pc) decide tudo e guarda a fila; este serviço só executa:

  * pede jobs à API da VPS: quantos ao mesmo tempo é o ritmo escolhido no painel (preferencias.py),
    "todos de uma vez" (até UPLOAD_PARALELO_MAX) ou "em fila" de N em N; vale na hora, sem reiniciar.
    Sem escolha no painel vale "todos de uma vez" (19/11/2026: o padrão era 3 e o PC usava ~6% do link de
    1 Gbit; cada arquivo sobe a ~2,5 MB/s, então só o paralelismo enche o link);
  * ao ligar, devolve à VPS o que estava com ele antes de reiniciar (sem esperar os 10 min da posse);
  * baixa o arquivo INTEIRO para o disco, em várias conexões por arquivo (UPLOAD_CONEXOES_DOWNLOAD),
    com retomada e md5, sobe para a Meta lendo do disco e apaga o arquivo na hora, dando certo ou não;
  * vídeo sobe pelo host da Meta que se mostrar mais rápido neste PC (UPLOAD_HOST_VIDEO, EscolhaDoHost);
  * vídeo enviado é conferido numa thread à parte (a Meta processa), sem segurar a vaga de download;
  * renova a posse dos jobs a cada minuto; o que não conseguir avisar à VPS fica guardado e é
    reenviado (vídeo enviado e não avisado subiria de novo);
  * job cancelado na tela (a VPS diz na renovação): o download ou o envio para no próximo bloco e o
    arquivo é apagado;
  * limpeza de disco: a pasta de trabalho é zerada ao iniciar, sobra com mais de 24 h é apagada,
    log com mais de 14 dias também, e não pega job novo sem espaço (UPLOAD_DISCO_MAX_GB / _LIVRE_MIN_GB);
  * atualiza sozinho pelo código que a VPS serve (atualizacao.py), quando roda pelo lançador.
"""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import shutil
import signal
import socket
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import httpx

from .config import ConfigInvalida, _sem_aspas
from .drive import CredencialExpirada, Drive, ErroDoDrive
from .meta import CODIGOS_DE_LIMITE, HOST_PADRAO, HOSTS_DE_VIDEO, ErroDaMeta, LimiteDaMeta, Meta
from .andamento import Painel, iniciar_servidor
from .atualizacao import Atualizador
from .preferencias import Preferencias, Ritmo
from .rede import com_tentativas
from .versao import DESCONHECIDA, raiz_do_codigo, versao_atual, versao_do_pc_atual

log = logging.getLogger("upload_meta.local")

GB = 1024 ** 3
RENOVAR_S = 60
# Status dos vídeos enviados: todos numa consulta só por minuto (Meta.estados_dos_videos). A 10 s e um
# pedido por vídeo, o PC estourava o limite de chamadas do app (#4) e todo vídeo terminava 'processando'.
CONFERIR_S = 60
PAUSA_LIMITE_S = 5 * 60  # a Meta respondeu com limite de chamadas: nenhuma consulta de status nesse tempo
FAXINA_S = 10 * 60
SOBRA_VELHA_S = 24 * 3600
LOG_VELHO_S = 14 * 24 * 3600
ESPERA_ESPACO_S = 15
MB = 1024 * 1024
TETO_MAXIMO = 48            # nem com UPLOAD_PARALELO_MAX maior (a VPS entrega até 48 por pedido)
PARALELO_MAX_PADRAO = 32    # o "todos de uma vez" sem UPLOAD_PARALELO_MAX no local.env
CONEXOES_DRIVE = 16         # conexões de download somadas (arquivos ao mesmo tempo x conexões de cada um)
HOST_ALTERNATIVO = "graph-video"
MODOS_DE_HOST = ("comparar", *HOSTS_DE_VIDEO)
AMOSTRAS_POR_HOST = 5       # vídeos medidos em cada host antes de decidir
AMOSTRA_MIN = 8 * MB        # vídeo menor que isso é quase só ida e volta de pedido: não mede velocidade
GANHO_MIN = 1.10            # o host alternativo só fica se for pelo menos 10% mais rápido


class ErroDaVps(Exception):
    pass


class _SemEspaco(Exception):
    pass


class _Cancelado(Exception):
    """O pedido do job foi cancelado na tela: larga o arquivo sem avisar a VPS (ela já fechou o job)."""


# --- configuração ---------------------------------------------------------------------

def _pasta_padrao(nome: str) -> Path:
    base = os.environ.get("ProgramData")
    return Path(base, "upload-meta", nome) if base else Path.cwd() / nome


@dataclass(frozen=True)
class ConfigLocal:
    vps_url: str
    api_token: str
    meta_token: str
    google_client_id: str
    google_client_secret: str
    google_refresh_token: str
    meta_versao: str = "v23.0"
    pasta: Path = Path("baixando")
    logs: Path = Path("logs")
    paralelo: int = 3
    disco_max_gb: float = 30
    livre_min_gb: float = 10
    espera_video_s: int = 600
    intervalo_s: int = 5
    nome_pc: str = ""
    painel_porta: int = 8798
    paralelo_max: int = PARALELO_MAX_PADRAO
    conexoes: int = 4
    host_video: str = "comparar"
    preferencias: Path = Path("preferencias.json")
    atualizar: bool = True
    atualizar_a_cada_s: int = 300

    @property
    def teto(self) -> int:
        """O máximo de arquivos ao mesmo tempo (o "todos de uma vez" do painel)."""
        return min(TETO_MAXIMO, max(self.paralelo, self.paralelo_max))

    @classmethod
    def do_ambiente(cls, bruto: dict[str, str]) -> "ConfigLocal":
        env = {k: _sem_aspas(v) for k, v in bruto.items() if isinstance(v, str)}
        obrigatorias = ("UPLOAD_VPS_URL", "UPLOAD_API_TOKEN", "META_TOKEN", "GOOGLE_OAUTH_CLIENT_ID",
                        "GOOGLE_OAUTH_CLIENT_SECRET", "GOOGLE_OAUTH_REFRESH_TOKEN")
        faltando = [n for n in obrigatorias if not env.get(n)]
        if faltando:
            raise ConfigInvalida("faltam variáveis: " + ", ".join(faltando))
        url = env["UPLOAD_VPS_URL"].strip().rstrip("/")
        if not url.startswith("https://") and not url.startswith("http://127.") and not url.startswith("http://localhost"):
            raise ConfigInvalida("UPLOAD_VPS_URL tem de ser https:// (o token não pode ir sem criptografia)")

        def numero(nome: str, padrao: float, tipo=float):
            try:
                v = tipo(env.get(nome) or padrao)
            except ValueError:
                raise ConfigInvalida(f"{nome} tem de ser um número") from None
            if v <= 0:
                raise ConfigInvalida(f"{nome} tem de ser maior que zero")
            return v

        host = (env.get("UPLOAD_HOST_VIDEO") or "comparar").strip().lower()
        if host not in MODOS_DE_HOST:
            raise ConfigInvalida("UPLOAD_HOST_VIDEO tem de ser um de: " + ", ".join(MODOS_DE_HOST))

        return cls(
            vps_url=url, api_token=env["UPLOAD_API_TOKEN"].strip(), meta_token=env["META_TOKEN"].strip(),
            google_client_id=env["GOOGLE_OAUTH_CLIENT_ID"].strip(),
            google_client_secret=env["GOOGLE_OAUTH_CLIENT_SECRET"].strip(),
            google_refresh_token=env["GOOGLE_OAUTH_REFRESH_TOKEN"].strip(),
            meta_versao=(env.get("META_VERSAO") or "v23.0").strip(),
            pasta=Path(env.get("UPLOAD_PASTA") or _pasta_padrao("baixando")),
            logs=Path(env.get("UPLOAD_LOGS") or _pasta_padrao("logs")),
            paralelo=numero("UPLOAD_PARALELO", 3, int),
            disco_max_gb=numero("UPLOAD_DISCO_MAX_GB", 30),
            livre_min_gb=numero("UPLOAD_DISCO_LIVRE_MIN_GB", 10),
            espera_video_s=numero("UPLOAD_ESPERA_VIDEO_S", 600, int),
            intervalo_s=numero("UPLOAD_INTERVALO_S", 5, int),
            nome_pc=(env.get("UPLOAD_NOME_PC") or socket.gethostname()).strip()[:80],
            painel_porta=numero("UPLOAD_PAINEL_PORTA", 8798, int),
            paralelo_max=numero("UPLOAD_PARALELO_MAX", PARALELO_MAX_PADRAO, int),
            conexoes=min(CONEXOES_DRIVE, numero("UPLOAD_CONEXOES_DOWNLOAD", 4, int)),
            host_video=host,
            preferencias=Path(env.get("UPLOAD_PREFERENCIAS") or _pasta_padrao("preferencias.json")),
            atualizar=(env.get("UPLOAD_ATUALIZAR") or "1").strip().lower() not in ("0", "nao", "não", "false", "off"),
            atualizar_a_cada_s=max(30, numero("UPLOAD_ATUALIZAR_A_CADA_S", 300, int)),
        )


def ler_arquivo_env(caminho: Path) -> dict[str, str]:
    """KEY=valor por linha; # comenta. O valor fica cru (as aspas saem em ConfigLocal)."""
    saida: dict[str, str] = {}
    for linha in Path(caminho).read_text(encoding="utf-8-sig").splitlines():
        s = linha.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        chave, _, valor = s.partition("=")
        saida[chave.strip()] = valor.strip()
    return saida


# --- conversa com a VPS --------------------------------------------------------------------

class ClienteVps:
    def __init__(self, http: httpx.Client, url: str, token: str, pc: str, *,
                 dormir: Callable[[float], None] = time.sleep, versao: str | None = None):
        self._http = http
        self._url = url.rstrip("/")
        self._cab = {"Authorization": f"Bearer {token}"}
        self.pc = pc
        self._dormir = dormir
        self.versao = versao  # a VPS mostra quando o PC está com código diferente do dela

    def _post(self, rota: str, corpo: dict) -> dict:
        try:
            r = com_tentativas(lambda: self._http.post(f"{self._url}{rota}", json={"pc": self.pc, **corpo},
                                                       headers=self._cab, timeout=httpx.Timeout(30.0)),
                               dormir=self._dormir, tentativas=3)
        except httpx.TransportError as e:
            raise ErroDaVps(f"sem conexão com a VPS: {e}") from e
        if r.status_code == 401:
            raise ErroDaVps("a VPS recusou o token (UPLOAD_API_TOKEN diferente do da VPS)")
        if r.status_code >= 400:
            raise ErroDaVps(f"{rota}: a VPS respondeu {r.status_code}: {r.text[:200]}")
        return r.json()

    def pegar(self, quantos: int, *, livre_gb: float | None = None, ativos: int | None = None,
              limite: int | None = None) -> list[dict]:
        corpo = {"quantos": quantos, "livre_gb": livre_gb, "ativos": ativos}
        if self.versao:
            corpo["versao"] = self.versao
        if limite is not None:  # quantos por vez: aparece no batimento (tela do clickup)
            corpo["limite"] = limite
        return self._post("/v1/pegar", corpo)["jobs"]

    def soltar(self) -> int:
        """Acabei de ligar: o que a VPS acha que está comigo volta para a fila agora."""
        return int(self._post("/v1/soltar", {}).get("devolvidos") or 0)

    def renovar(self, ids: list[int]) -> dict[str, list[int]]:
        """{"perdidos": [...], "cancelados": [...]} (VPS antiga não manda `cancelados`)."""
        r = self._post("/v1/renovar", {"ids": ids})
        return {"perdidos": list(r.get("perdidos") or []), "cancelados": list(r.get("cancelados") or [])}

    def enviado(self, job_id: int, meta_id: str) -> bool:
        return self._post("/v1/enviado", {"id": job_id, "meta_id": meta_id})["ok"]

    def concluir(self, job_id: int, desfecho: str, *, meta_id: str | None = None, etapa: str | None = None,
                 detalhe: str | None = None) -> bool:
        return self._post("/v1/concluir", {"id": job_id, "desfecho": desfecho, "meta_id": meta_id, "etapa": etapa,
                                           "detalhe": (detalhe or "")[:1500] or None})["ok"]


# --- o executor ------------------------------------------------------------------------------

def _texto_da_medicao(m: dict) -> str:
    """', 120 partes de até 4,0 MB, 0,35 s cada (máx 2,1 s), uso da Meta 42%, 1 espera de limite'."""
    if not m.get("partes"):
        return ""
    texto = (f", {m['partes']} partes de até {m['bytes_parte_max'] / MB:.1f} MB, {m['s_partes'] / m['partes']:.2f} s"
             f" cada (máx {m['s_parte_max']:.1f} s)")
    if m.get("uso_meta_max") is not None:
        texto += f", uso da Meta {m['uso_meta_max']:g}%"
    if m.get("esperas_limite"):
        texto += f", {m['esperas_limite']} espera(s) de limite"
    return texto


def ler_trecho_do_arquivo(caminho: Path) -> Callable[[int, int], bytes]:
    def ler(inicio: int, fim: int) -> bytes:
        with open(caminho, "rb") as f:
            f.seek(inicio)
            return f.read(fim - inicio)
    return ler


class EscolhaDoHost:
    """Por qual host da Meta o vídeo sobe (meta.HOSTS_DE_VIDEO).

    `graph` / `graph-video`: sempre esse. `comparar`: os vídeos de 8 MB ou mais alternam entre os dois
    até cada um ter AMOSTRAS_POR_HOST medições; daí em diante vale o `graph-video` se a mediana dele for
    pelo menos 10% maior, senão o de sempre. A medição é a velocidade real de cada envio neste PC (com
    os outros arquivos andando junto, por isso alterna e usa a mediana). Recomeça a cada partida do serviço.

    O alternativo que falhar num envio que o host de sempre depois completa sai de uso até reiniciar.
    """

    def __init__(self, modo: str = HOST_PADRAO):
        if modo not in MODOS_DE_HOST:
            raise ValueError(f"host de vídeo desconhecido: {modo}")
        self.modo = modo
        self._trava = threading.Lock()
        self._dados: dict[str, list[float]] = {h: [] for h in HOSTS_DE_VIDEO}  # bytes/s de cada envio
        self._dadas = {h: 0 for h in HOSTS_DE_VIDEO}  # quantos vídeos de medição cada host já recebeu
        self._decidido: str | None = None if modo == "comparar" else modo
        self.motivo: str | None = None

    def proximo(self, tamanho: int) -> str:
        with self._trava:
            if self._decidido:
                return self._decidido
            if tamanho < AMOSTRA_MIN:
                return HOST_PADRAO
            host = min(HOSTS_DE_VIDEO, key=lambda h: (self._dadas[h], h != HOST_PADRAO))
            self._dadas[host] += 1
            return host

    def medir(self, host: str, tamanho: int, segundos: float) -> None:
        if tamanho < AMOSTRA_MIN or segundos <= 0:
            return
        with self._trava:
            self._dados[host].append(tamanho / segundos)
            if self._decidido or any(len(v) < AMOSTRAS_POR_HOST for v in self._dados.values()):
                return
            padrao, outro = (statistics.median(self._dados[h]) for h in (HOST_PADRAO, HOST_ALTERNATIVO))
            self._decidido = HOST_ALTERNATIVO if outro >= padrao * GANHO_MIN else HOST_PADRAO
            self.motivo = (f"medido em {AMOSTRAS_POR_HOST} vídeos de cada: {HOSTS_DE_VIDEO[HOST_PADRAO]} "
                           f"{padrao / MB:.1f} MB/s, {HOSTS_DE_VIDEO[HOST_ALTERNATIVO]} {outro / MB:.1f} MB/s")
            log.info("envio de vídeo: fica o %s (%s)", HOSTS_DE_VIDEO[self._decidido], self.motivo)

    def falhou(self, host: str, erro: str) -> None:
        with self._trava:
            self._decidido = HOST_PADRAO
            self.motivo = f"{HOSTS_DE_VIDEO[host]} falhou num envio que o host de sempre completou: {erro[:200]}"
        log.warning("envio de vídeo: %s; fica o %s até reiniciar", self.motivo, HOSTS_DE_VIDEO[HOST_PADRAO])

    def json(self) -> dict:
        with self._trava:
            medias = {h: {"amostras": len(v), "mediana": round(statistics.median(v)) if v else None}
                      for h, v in self._dados.items()}
            return {"modo": self.modo, "host": self._decidido, "motivo": self.motivo, "medias": medias,
                    "amostras_por_host": AMOSTRAS_POR_HOST}


class Executor:
    def __init__(self, vps: ClienteVps, drive: Drive, meta: Meta, pasta: Path, *, paralelo: int = 3,
                 disco_max_gb: float = 30, livre_min_gb: float = 10, espera_video_s: float = 600,
                 logs: Path | None = None, relogio: Callable[[], float] = time.monotonic,
                 espaco_livre: Callable[[Path], int] | None = None,
                 dormir: Callable[[float], None] = time.sleep, painel: Painel | None = None,
                 teto: int | None = None, conexoes: int = 1, escolha: EscolhaDoHost | None = None):
        self.painel = painel or Painel()
        self.vps = vps
        self.drive = drive
        self.meta = meta
        self.pasta = Path(pasta)
        self.logs = Path(logs) if logs else None
        self.teto = max(1, int(paralelo), int(teto or 0))  # tamanho do pool: o limite muda sem recriá-lo
        self.paralelo = max(1, int(paralelo))  # quantos ao mesmo tempo AGORA (definir_paralelo)
        self.conexoes = max(1, int(conexoes))  # conexões por download, no máximo
        self.escolha = escolha or EscolhaDoHost()
        self.drenando = False  # atualização a caminho: termina o que está no meio e não pega mais
        self.disco_max = int(disco_max_gb * GB)
        self.livre_min = int(livre_min_gb * GB)
        self.espera_video_s = espera_video_s
        self._agora = relogio
        self._espaco_livre = espaco_livre or (lambda p: shutil.disk_usage(p).free)
        self._dormir = dormir
        self._trava = threading.RLock()
        self._ativos: set[int] = set()
        self._conferindo: dict[int, tuple[dict, str, float]] = {}  # job id -> (job, video_id, prazo)
        self._conferir_pausado_ate = 0.0  # limite de chamadas da Meta: sem consultas de status até aqui
        self._relatos: list[tuple[int, str, dict]] = []  # avisos à VPS que falharam: (job id, método, args)
        self._cancelados: set[int] = set()  # jobs em andamento que a VPS disse que foram cancelados na tela
        self._vaga = threading.Event()  # um job terminou: o laço pega o próximo na hora
        self.proxima_faxina: float | None = None  # epoch da próxima limpeza automática (painel)
        self.pasta.mkdir(parents=True, exist_ok=True)

    # --- disco ---------------------------------------------------------------------------------

    def _caminho(self, job: dict) -> Path:
        return self.pasta / f"{int(job['id'])}-{job['arquivo_drive_id']}"

    @staticmethod
    def _somar(pasta: Path) -> int:
        """Bytes dos arquivos da pasta. Outra thread pode apagar um arquivo no meio da conta: vale 0."""
        total = 0
        for p in pasta.iterdir():
            try:
                if p.is_file():
                    total += p.stat().st_size
            except OSError:
                pass
        return total

    def usado(self) -> int:
        return self._somar(self.pasta)

    def livre(self) -> int:
        return self._espaco_livre(self.pasta)

    def espaco_ok(self, tamanho: int = 0) -> bool:
        return self.livre() - tamanho >= self.livre_min and self.usado() + tamanho <= self.disco_max

    def tamanho_dos_logs(self) -> int:
        if not (self.logs and self.logs.is_dir()):
            return 0
        return self._somar(self.logs)

    def disco(self) -> dict:
        """Para o painel: espaço do disco, da pasta de trabalho e dos logs, e os limites."""
        try:
            total = shutil.disk_usage(self.pasta).total
        except OSError:
            total = None
        livre, usado = self.livre(), self.usado()
        return {"livre": livre, "total": total, "usado": usado, "logs": self.tamanho_dos_logs(),
                "max": self.disco_max, "livre_min": self.livre_min, "pasta": str(self.pasta),
                "proxima_faxina": self.proxima_faxina,
                "travado": livre < self.livre_min or usado > self.disco_max}

    @staticmethod
    def _apagar(p: Path) -> int:
        """Apaga e devolve quantos bytes liberou (0 se já não existia)."""
        try:
            tamanho = p.stat().st_size
            p.unlink()
        except FileNotFoundError:
            return 0
        except PermissionError:  # Windows: aberto por outro processo (antivírus); a faxina tenta de novo
            return 0
        return tamanho

    def limpar_tudo(self) -> int:
        """Ao iniciar não há job na mão: tudo na pasta de trabalho é sobra."""
        n = liberado = 0
        for p in self.pasta.iterdir():
            if p.is_file():
                liberado += self._apagar(p)
                n += not p.exists()
        self.painel.limpeza("ao iniciar", n, liberado)
        return n

    def faxina(self, agora_parede: float | None = None) -> int:
        agora = time.time() if agora_parede is None else agora_parede
        with self._trava:
            em_uso = {str(i) for i in self._ativos | set(self._conferindo)}
        n = liberado = 0
        alvos = [(self.pasta, SOBRA_VELHA_S, em_uso)]
        if self.logs and self.logs.is_dir():
            alvos.append((self.logs, LOG_VELHO_S, set()))
        for pasta, idade, proteger in alvos:
            for p in pasta.iterdir():
                try:
                    velho = p.is_file() and agora - p.stat().st_mtime > idade
                except OSError:  # sumiu no meio (outra thread apagou)
                    continue
                if velho and p.name.split("-")[0] not in proteger:
                    liberado += self._apagar(p)
                    n += not p.exists()
        self.painel.limpeza("automática", n, liberado)
        self.proxima_faxina = time.time() + FAXINA_S
        if n:
            log.info("limpeza: %d arquivo(s) apagados, %.1f MB liberados", n, liberado / 1024 / 1024)
        return n

    def _esperar_espaco(self, job: dict) -> None:
        tamanho = int(job.get("tamanho") or 0)
        if not self.espaco_ok(tamanho):
            self.painel.fase(job["id"], "espaco")
        while not self.espaco_ok(tamanho):
            self._checar_cancelado(job["id"])
            with self._trava:
                sozinho = self._ativos <= {job["id"]}
            if sozinho:  # ninguém mais vai liberar espaço
                raise _SemEspaco(f"o arquivo ({tamanho / GB:.1f} GB) não cabe no disco do PC "
                                 f"({self.livre() / GB:.1f} GB livres; mínimo {self.livre_min / GB:.0f} GB)")
            self._dormir(ESPERA_ESPACO_S)

    # --- avisos à VPS (o que falhar fica guardado e é reenviado) ----------------------------

    def _avisar(self, job_id: int, metodo: str, **args) -> None:
        try:
            getattr(self.vps, metodo)(job_id, **args)
        except ErroDaVps as e:
            log.warning("job %s: não deu para avisar a VPS (%s); tento de novo em %d s", job_id, e, RENOVAR_S)
            with self._trava:
                self._relatos.append((job_id, metodo, args))

    def reenviar_avisos(self) -> None:
        with self._trava:
            pendentes, self._relatos = self._relatos, []
        for job_id, metodo, args in pendentes:
            self._avisar(job_id, metodo, **args)

    def segurados(self) -> list[int]:
        with self._trava:
            return sorted(self._ativos | set(self._conferindo) | {r[0] for r in self._relatos})

    def em_maos(self) -> list[int]:
        """O que a atualização espera terminar: baixando/enviando e avisos à VPS por entregar (um vídeo
        enviado e não avisado subiria de novo). Vídeo que a Meta processa não entra: volta só para conferir."""
        with self._trava:
            return sorted(self._ativos | {r[0] for r in self._relatos})

    def renovar(self) -> None:
        ids = self.segurados()
        if not ids:
            return
        r = self.vps.renovar(ids)
        cancelados = set(r["cancelados"])
        vencidos = [i for i in r["perdidos"] if i not in cancelados]
        if vencidos:
            log.warning("a VPS devolveu à fila os jobs %s (posse vencida)", vencidos)
        if cancelados:
            log.info("cancelados na tela: jobs %s (o que estiver no meio para)", sorted(cancelados))
            with self._trava:
                self._cancelados |= cancelados & self._ativos
                self._relatos = [x for x in self._relatos if x[0] not in cancelados]

    def _checar_cancelado(self, job_id) -> None:
        with self._trava:
            if int(job_id) in self._cancelados:
                raise _Cancelado()

    # --- ritmo -----------------------------------------------------------------------------------

    def definir_paralelo(self, n: int) -> int:
        """Muda quantos arquivos andam ao mesmo tempo. Vale já: subiu, o laço pega mais na hora;
        desceu, os que estão no meio terminam e as vagas a mais não são repostas."""
        self.paralelo = max(1, min(int(n), self.teto))
        self._vaga.set()
        return self.paralelo

    def drenar(self, sim: bool) -> None:
        self.drenando = bool(sim)
        self._vaga.set()

    def conexoes_por_arquivo(self) -> int:
        """Poucos arquivos andando: cada download abre várias conexões. Muitos: uma só cada, porque o
        link já está dividido (e o Google limita quem abre conexão demais)."""
        return max(1, min(self.conexoes, CONEXOES_DRIVE // max(1, self.ocupados())))

    def _enviar_video(self, job: dict, caminho: Path, progresso: Callable[[int], None],
                      medicao: dict | None = None) -> tuple[str, str]:
        """Devolve (id do vídeo, host usado). `medicao`: ver Meta.enviar_video."""
        jid, tamanho = int(job["id"]), int(job["tamanho"])

        def enviar(host: str) -> str:
            outro = {} if host == HOST_PADRAO else {"host": host}
            if medicao is not None:
                outro["medicao"] = medicao
            return self.meta.enviar_video(job["act"], job["nome"], tamanho, ler_trecho_do_arquivo(caminho),
                                          mime=job["mime"], progresso=progresso, **outro)
        host = self.escolha.proximo(tamanho)
        t0 = self._agora()
        try:
            meta_id = enviar(host)
        except ErroDaMeta as e:
            if host == HOST_PADRAO:
                raise
            self._checar_cancelado(jid)
            log.warning("job %s: envio por %s falhou (%s); tentando pelo host de sempre", jid,
                        HOSTS_DE_VIDEO[host], e)
            self.painel.fase(jid, "enviando")
            meta_id = enviar(HOST_PADRAO)  # falhou aqui também: o problema é do arquivo, não do host
            self.escolha.falhou(host, str(e))
            return meta_id, HOST_PADRAO
        self.escolha.medir(host, tamanho, self._agora() - t0)
        return meta_id, host

    # --- um job --------------------------------------------------------------------------------

    def fazer(self, job: dict) -> None:
        jid = int(job["id"])
        caminho = self._caminho(job)
        with self._trava:
            self._ativos.add(jid)
        self.painel.comecou(job)

        def progresso(n: int) -> None:  # a cada bloco: é aqui que o cancelamento interrompe
            self._checar_cancelado(jid)
            self.painel.progresso(jid, n)
        try:
            self._checar_cancelado(jid)
            if job.get("meta_id"):  # vídeo já enviado antes (o PC caiu na conferência): só conferir
                self._para_conferir(job, str(job["meta_id"]))
                return
            self._esperar_espaco(job)
            t0 = self._agora()
            self.painel.fase(jid, "baixando")
            conexoes = self.conexoes_por_arquivo()
            self.drive.baixar_para(job["arquivo_drive_id"], caminho, tamanho=job.get("tamanho"), md5=job.get("md5"),
                                   progresso=progresso, **({"conexoes": conexoes} if conexoes > 1 else {}))
            t1 = self._agora()
            host = HOST_PADRAO
            medicao: dict = {}
            self._checar_cancelado(jid)
            self.painel.fase(jid, "enviando")
            if job["tipo"] == "imagem":
                meta_id = self.meta.enviar_imagem(job["act"], job["nome"], caminho.read_bytes(), job["mime"])
                self._avisar(jid, "concluir", desfecho="subiu", meta_id=meta_id)
                self.painel.terminou(jid, "subiu")
            else:
                meta_id, host = self._enviar_video(job, caminho, progresso, medicao)
                self._avisar(jid, "enviado", meta_id=meta_id)
                self._para_conferir(job, meta_id)
            mb = (job.get("tamanho") or 0) / MB
            baixou, subiu = t1 - t0, self._agora() - t1
            # As velocidades por arquivo ficam no log: é por elas que se compara antes e depois de uma mudança.
            log.info("job %s %s (%.1f MB): baixou em %.0f s (%.1f MB/s, %d conexões), subiu em %.0f s"
                     " (%.1f MB/s, %s), %d ao mesmo tempo%s", jid, job["nome"], mb, baixou,
                     mb / baixou if baixou > 0 else 0, conexoes, subiu, mb / subiu if subiu > 0 else 0,
                     HOSTS_DE_VIDEO[host], self.ocupados(), _texto_da_medicao(medicao))
        except _Cancelado:
            log.info("job %s %s: cancelado na tela, parei", jid, job["nome"])
            self.painel.terminou(jid, "cancelado", "cancelado na tela")
        except _SemEspaco as e:
            self._falhou(job, "baixar", str(e))
        except ErroDoDrive as e:  # inclui CredencialExpirada
            self._falhou(job, "baixar", str(e))
            if isinstance(e, CredencialExpirada):
                log.error("a autorização do Google do PC expirou: gere outro GOOGLE_OAUTH_REFRESH_TOKEN")
        except ErroDaMeta as e:
            self._falhou(job, "enviar", str(e))
        except Exception as e:  # noqa: BLE001 - um arquivo não derruba o serviço
            log.exception("job %s: falha inesperada", jid)
            self._falhou(job, "interno", f"{type(e).__name__}: {e}")
        finally:
            self.painel.apagado(self._apagar(caminho))
            with self._trava:
                self._ativos.discard(jid)
                self._cancelados.discard(jid)
            self._vaga.set()

    def _falhou(self, job: dict, etapa: str, detalhe: str) -> None:
        log.warning("job %s %s (%s): %s", job["id"], job["nome"], etapa, detalhe)
        self._avisar(int(job["id"]), "concluir", desfecho="falha", etapa=etapa, detalhe=detalhe)
        self.painel.terminou(job["id"], "falha", detalhe)

    def _para_conferir(self, job: dict, video_id: str) -> None:
        self.painel.fase(job["id"], "processando", total=0)
        with self._trava:
            self._conferindo[int(job["id"])] = (job, video_id, self._agora() + self.espera_video_s)

    def conferir(self) -> None:
        """Uma passada nos vídeos enviados: pronto, recusado pela Meta, ou prazo vencido (fica 'processando').

        Uma consulta só para todos (Meta.estados_dos_videos). Se a Meta responder com limite de chamadas,
        nenhuma consulta por PAUSA_LIMITE_S: insistir mantinha o limite estourado para sempre. Durante a
        pausa ninguém é dado como 'processando' antes de ter mais uma chance de ser conferido."""
        agora = self._agora()
        with self._trava:
            itens = list(self._conferindo.items())
        if not itens or agora < self._conferir_pausado_ate:
            return
        try:
            estados = self.meta.estados_dos_videos([vid for _, (_, vid, _) in itens])
        except LimiteDaMeta as e:
            self._conferir_pausado_ate = self._agora() + PAUSA_LIMITE_S  # conta da resposta (houve novas tentativas)
            log.warning("conferência dos vídeos: a Meta pediu para esperar (%s); %d vídeo(s) sem consulta pelos"
                        " próximos %d min", e, len(itens), PAUSA_LIMITE_S // 60)
            estados = {}
        except ErroDaMeta as e:  # rede ou Meta instável: tenta na próxima passada
            log.warning("conferência dos vídeos: %s", e)
            estados = {}
        for jid, (job, vid, prazo) in itens:
            estado = estados.get(vid, "processing")
            if isinstance(estado, ErroDaMeta):
                self._fim_da_conferencia(jid, "falha", vid, etapa="processar_meta", detalhe=str(estado))
                continue
            if estado == "ready":
                self._fim_da_conferencia(jid, "subiu", vid)
            elif self._agora() >= prazo:
                self._fim_da_conferencia(jid, "processando", vid)

    def _fim_da_conferencia(self, jid: int, desfecho: str, vid: str, **extra) -> None:
        with self._trava:
            self._conferindo.pop(jid, None)
        self._avisar(jid, "concluir", desfecho=desfecho, meta_id=vid, **extra)
        self.painel.terminou(jid, desfecho, extra.get("detalhe"))

    # --- o laço ------------------------------------------------------------------------------------

    def ocupados(self) -> int:
        with self._trava:
            return len(self._ativos)

    def rodar(self, parar: threading.Event, intervalo_s: float = 5) -> None:
        sobras = self.limpar_tudo()
        if sobras:
            log.info("limpeza ao iniciar: %d arquivo(s) de sobra apagados", sobras)
        try:  # o que estava comigo antes de reiniciar: ninguém está fazendo, volta para a fila já
            devolvidos = self.vps.soltar()
            if devolvidos:
                log.info("ao ligar: %d arquivo(s) que estavam comigo voltaram para a fila da VPS", devolvidos)
        except (ErroDaVps, AttributeError) as e:  # VPS antiga (sem a rota) ou fora do ar: vencem em 10 min
            log.info("ao ligar: não deu para devolver os arquivos de antes (%s); voltam em até 10 min", e)

        def a_cada(segundos: float, fazer: Callable[[], None], nome: str) -> None:
            def laco():
                while not parar.wait(segundos):
                    try:
                        fazer()
                    except Exception as e:  # noqa: BLE001
                        log.warning("%s: %s", nome, e)
            threading.Thread(target=laco, name=nome, daemon=True).start()

        def renovar_e_reenviar():
            self.reenviar_avisos()
            self.renovar()
        a_cada(RENOVAR_S, renovar_e_reenviar, "renovar")
        a_cada(CONFERIR_S, self.conferir, "conferir")
        a_cada(FAXINA_S, self.faxina, "faxina")
        self.proxima_faxina = time.time() + FAXINA_S

        vps_ok = True
        faxina_forcada = 0.0
        # Sem `with`: ao sair, ele esperaria os arquivos no meio (vídeo de 700 MB = minutos) e o Windows ficava
        # em "StopPending" (17/11/2026). O que estiver no meio volta para a fila da VPS; vídeo já enviado
        # volta só para conferir. O arquivo pela metade é apagado no próximo início.
        pool = ThreadPoolExecutor(max_workers=self.teto, thread_name_prefix="job")
        try:
            while not parar.is_set():
                self._vaga.clear()
                livres = 0 if self.drenando else self.paralelo - self.ocupados()
                jobs: list[dict] = []
                try:
                    if livres > 0 and self.espaco_ok():
                        try:
                            jobs = self.vps.pegar(livres, livre_gb=round(self.livre() / GB, 1), ativos=self.ocupados(),
                                                  limite=self.paralelo)
                            if not vps_ok:
                                log.info("VPS respondendo de novo")
                            vps_ok = True
                            self.painel.vps(True)
                        except ErroDaVps as e:
                            if vps_ok:
                                log.error("%s", e)
                            vps_ok = False
                            self.painel.vps(False)
                    elif livres > 0:
                        log.warning("disco: %.1f GB livres, %.1f GB na pasta de trabalho; esperando liberar",
                                    self.livre() / GB, self.usado() / GB)
                        if time.time() - faxina_forcada > 60:  # tenta liberar já, no máximo 1x por minuto
                            faxina_forcada = time.time()
                            self.faxina()
                except Exception:  # noqa: BLE001
                    # Erro que ninguém previu não pode matar o laço: com o serviço de pé, a atualização
                    # automática ainda traz o conserto; caído em laço de reinício, não.
                    log.exception("laço: falha inesperada; tento de novo em %d s", intervalo_s)
                for job in jobs:
                    with self._trava:
                        self._ativos.add(int(job["id"]))  # já conta como ocupado antes da thread começar
                    log.info("job %s: %s (%s, %s)", job["id"], job["nome"], job["tipo"], job["conta"])
                    pool.submit(self.fazer, job)
                if livres <= 0 or len(jobs) == livres:
                    self._vaga.wait(intervalo_s)  # cheio (ou drenando): volta assim que um terminar ou o ritmo mudar
                else:
                    parar.wait(intervalo_s)  # fila vazia (ou disco cheio): pergunta de novo no intervalo
        finally:
            pool.shutdown(wait=False, cancel_futures=True)


# --- verificação e main ---------------------------------------------------------------------------

def verificar(cfg: ConfigLocal, http: httpx.Client) -> bool:
    ok = True

    def linha(nome: str, certo: bool, detalhe: str) -> None:
        nonlocal ok
        ok = ok and certo
        print(f"[{'ok' if certo else 'FALHOU'}] {nome}: {detalhe}")

    linha("Versão", versao_atual() != DESCONHECIDA, versao_atual())

    try:
        r = http.get(f"{cfg.vps_url}/saude", timeout=15)
        linha("VPS", r.status_code == 200, f"{cfg.vps_url}/saude -> {r.status_code}")
        ClienteVps(http, cfg.vps_url, cfg.api_token, cfg.nome_pc).renovar([])
        linha("Token da API", True, f"aceito (este PC aparece como '{cfg.nome_pc}')")
    except (httpx.HTTPError, ErroDaVps) as e:
        linha("VPS", False, str(e))
    try:
        Drive(http, cfg.google_client_id, cfg.google_client_secret, cfg.google_refresh_token)._token_de_acesso()
        linha("Google", True, "token de acesso gerado")
    except ErroDoDrive as e:
        linha("Google", False, str(e))
    try:
        r = http.get(f"https://graph.facebook.com/{cfg.meta_versao}/me", params={"access_token": cfg.meta_token},
                     timeout=15)
        try:
            erro = (r.json() or {}).get("error") or {}
        except ValueError:
            erro = {}
        codigo = erro.get("code")
        if r.status_code == 200:
            linha("Meta", True, "/me -> 200")
        elif codigo in CODIGOS_DE_LIMITE or codigo == 32 or 80000 <= (codigo or 0) <= 80099:
            # Limite de chamadas do app (#4, #17, #32, #613...): a Meta reconheceu o token, só pediu calma.
            # Não é motivo para barrar a instalação: o upload usa outra cota e já trata esse erro com espera.
            linha("Meta", True, f"token aceito; limite de chamadas atingido agora (#{codigo}, temporário)")
        else:
            linha("Meta", False, f"/me -> {r.status_code} (#{codigo}) {erro.get('message', '')}".strip())
    except httpx.HTTPError as e:
        linha("Meta", False, str(e))
    try:
        cfg.pasta.mkdir(parents=True, exist_ok=True)
        livre = shutil.disk_usage(cfg.pasta).free / GB
        linha("Disco", livre >= cfg.livre_min_gb, f"{cfg.pasta}: {livre:.1f} GB livres (mínimo {cfg.livre_min_gb:g})")
    except OSError as e:
        linha("Disco", False, str(e))
    return ok


def _configurar_log(pasta_logs: Path) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    raiz = logging.getLogger()
    raiz.setLevel(logging.INFO)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    tela = logging.StreamHandler(sys.stdout)
    tela.setFormatter(fmt)
    raiz.addHandler(tela)
    try:
        pasta_logs.mkdir(parents=True, exist_ok=True)
        arquivo = logging.handlers.RotatingFileHandler(pasta_logs / "upload-meta.log", maxBytes=10 * 1024 * 1024,
                                                       backupCount=5, encoding="utf-8")
        arquivo.setFormatter(fmt)
        raiz.addHandler(arquivo)
    except OSError as e:
        log.warning("sem log em arquivo (%s): %s", pasta_logs, e)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="upload_meta.local", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--env", type=Path, help="arquivo KEY=valor com a configuração (local.env)")
    p.add_argument("--teste", action="store_true", help="confere VPS, Google, Meta e disco e sai")
    args = p.parse_args(argv)
    bruto = dict(os.environ)
    if args.env:
        bruto.update(ler_arquivo_env(args.env))
        # a escolha do painel fica ao lado do local.env (sobrevive à atualização e à reinstalação)
        bruto.setdefault("UPLOAD_PREFERENCIAS", str(args.env.resolve().parent / "preferencias.json"))
    try:
        cfg = ConfigLocal.do_ambiente(bruto)
    except ConfigInvalida as e:
        print(f"configuração: {e}", file=sys.stderr)
        return 2
    if args.teste:
        with httpx.Client() as http:
            return 0 if verificar(cfg, http) else 1

    _configurar_log(cfg.logs)
    parar = threading.Event()

    def encerrar(*_):
        log.info("encerrando (o que estiver no meio volta para a fila da VPS)")
        parar.set()
    for sinal in ("SIGTERM", "SIGINT", "SIGBREAK"):
        if hasattr(signal, sinal):
            signal.signal(getattr(signal, sinal), encerrar)

    versao = versao_atual()
    versao_pc = versao_do_pc_atual()  # a que conta para a atualização e a que a VPS vê (versao.py)
    raiz = raiz_do_codigo()
    reiniciar = threading.Event()
    # Sem escolha gravada no painel, "todos de uma vez" (até o teto). O "em fila" usa o UPLOAD_PARALELO como
    # ponto de partida do contador. Até 19/11/2026 o padrão era "em fila, 3" e ninguém tinha escolhido.
    prefs = Preferencias(cfg.preferencias, Ritmo("todos", cfg.paralelo), cfg.teto)
    # Downloads (até CONEXOES_DRIVE, mais as sobras de quem começou sozinho) + um envio e uma conferência por arquivo.
    limites = httpx.Limits(max_connections=cfg.teto * 2 + CONEXOES_DRIVE * 2,
                           max_keepalive_connections=cfg.teto + CONEXOES_DRIVE)
    with httpx.Client(limits=limites) as http, httpx.Client() as http_vps:
        executor = Executor(
            ClienteVps(http_vps, cfg.vps_url, cfg.api_token, cfg.nome_pc, versao=versao_pc),
            Drive(http, cfg.google_client_id, cfg.google_client_secret, cfg.google_refresh_token),
            Meta(http, cfg.meta_token, versao=cfg.meta_versao),
            cfg.pasta, paralelo=prefs.limite(), teto=cfg.teto, conexoes=cfg.conexoes,
            escolha=EscolhaDoHost(cfg.host_video), disco_max_gb=cfg.disco_max_gb, livre_min_gb=cfg.livre_min_gb,
            espera_video_s=cfg.espera_video_s, logs=cfg.logs)

        def configurar(pedido: dict) -> dict:
            ritmo = prefs.definir(pedido)
            executor.definir_paralelo(prefs.limite())
            log.info("ritmo mudado no painel: %s (%d ao mesmo tempo)",
                     "todos de uma vez" if ritmo.modo == "todos" else f"em fila, {ritmo.por_vez} por vez",
                     executor.paralelo)
            return prefs.json()

        atualizador, sem_atualizar = None, ""
        if not cfg.atualizar:
            sem_atualizar = "desligada no local.env (UPLOAD_ATUALIZAR=0)"
        elif os.environ.get("UPLOAD_LANCADOR") != "1" or raiz is None:
            sem_atualizar = "só quando o serviço roda pelo lançador (instale de novo com o instalar.ps1)"
        else:
            def sair() -> None:
                reiniciar.set()
                parar.set()
            atualizador = Atualizador(http_vps, cfg.vps_url, cfg.api_token, raiz, versao,
                                      segurados=executor.em_maos, drenar=executor.drenar, sair=sair,
                                      conferir_s=cfg.atualizar_a_cada_s, versao_pc=versao_pc)
            threading.Thread(target=atualizador.rodar, args=(parar,), name="atualizar", daemon=True).start()

        def extra() -> dict:
            atualizacao = atualizador.resumo() if atualizador else {
                "versao": versao_pc, "automatica": False, "situacao": "desligada", "detalhe": sem_atualizar}
            return {"pc": cfg.nome_pc, "vps_url": cfg.vps_url, "paralelo": executor.paralelo,
                    "ritmo": prefs.json(), "drenando": executor.drenando, "conexoes": cfg.conexoes,
                    "envio": executor.escolha.json(), "versao": versao_pc, "atualizacao": atualizacao,
                    "disco": executor.disco()}
        executor.painel.extra = extra
        iniciar_servidor(executor.painel, cfg.painel_porta, configurar=configurar)
        ritmo = prefs.ritmo
        log.info("upload_meta local no ar: versão %s, PC %s, VPS %s, %s (%d ao mesmo tempo, teto %d), até %d"
                 " conexões por download, host de vídeo '%s', atualização %s, pasta %s", versao_pc, cfg.nome_pc,
                 cfg.vps_url, "todos de uma vez" if ritmo.modo == "todos" else "em fila", executor.paralelo,
                 cfg.teto, cfg.conexoes, cfg.host_video,
                 "automática" if atualizador else f"não ({sem_atualizar})", cfg.pasta)
        executor.rodar(parar, cfg.intervalo_s)
        no_meio = executor.segurados()
        if reiniciar.is_set():
            log.info("reiniciando para aplicar a versão %s (o serviço volta em instantes)", atualizador.alvo)
        log.info("encerrado; %d arquivo(s) no meio voltam para a fila da VPS em até 10 min", len(no_meio))
    # O Python junta as threads do pool antes de sair (esperaria o upload em andamento): sai já.
    logging.shutdown()
    os._exit(0)


if __name__ == "__main__":
    sys.exit(main())
