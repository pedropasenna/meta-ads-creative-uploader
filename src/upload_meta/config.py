"""Configuração lida do ambiente e resolução do nome da conta que vem na mensagem.

META_CONTAS tem o mesmo formato do mcp-server do clickup: {"USD 01": "act_…"}.
Quem escreve a mensagem não precisa acertar a grafia: "usd 1", "USD01" e
"USD 01" caem na mesma conta.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field


class ConfigInvalida(RuntimeError):
    pass


def normalizar_conta(nome: str) -> str:
    """'usd 01' -> 'USD1': maiúsculas, sem espaço/pontuação, sem zero à esquerda."""
    s = re.sub(r"[^0-9A-Z]", "", (nome or "").upper())
    return re.sub(r"\d+", lambda m: str(int(m.group())), s)


@dataclass(frozen=True)
class Contas:
    por_nome: dict[str, str]
    _normalizadas: dict[str, str] = field(init=False, repr=False)

    def __post_init__(self):
        normalizadas: dict[str, str] = {}
        for nome in self.por_nome:
            chave = normalizar_conta(nome)
            if not chave:
                raise ConfigInvalida(f"META_CONTAS: nome de conta vazio ({nome!r})")
            if chave in normalizadas:
                raise ConfigInvalida(
                    f"META_CONTAS: {normalizadas[chave]!r} e {nome!r} viram o mesmo nome; renomeie uma")
            normalizadas[chave] = nome
        object.__setattr__(self, "_normalizadas", normalizadas)

    def resolver(self, texto: str) -> tuple[str, str] | None:
        """(nome oficial, act_…) ou None. Tenta o texto todo e depois as primeiras palavras,
        da maior para a menor, para "USD 01 segue a pasta" cair na USD 01."""
        palavras = (texto or "").split()
        for n in range(len(palavras), 0, -1):
            nome = self._normalizadas.get(normalizar_conta(" ".join(palavras[:n])))
            if nome:
                return nome, self.por_nome[nome]
        return None

    def nomes(self) -> list[str]:
        return sorted(self.por_nome)


# 16/11/2026: espanhol e francês na conta 01, inglês na 02.
# 28/11/2026: regra estrita — somente ESP, FRA e ING ficam nas contas habituais;
# todos os demais idiomas (!= ESP, FRA, ING — ex.: HIN, ITA, JAP, ALE, PT, ARA, RUS, MAND…)
# vão exclusivamente para a USD 04. Hindi e italiano NÃO sobem mais na USD 03.
# 03/12/2026: coreano (KOR) passa a subir exclusivamente na USD 05.
# 10/12/2026: a USD 01 foi bloqueada; nada sobe mais nela. FRA -> USD 04, ESP -> USD 05.
CONTAS_HABITUAIS: dict[str, str] = {
    "ESP": "USD 05",
    "FRA": "USD 04",
    "ING": "USD 02",
    "KOR": "USD 05",
}
CONTA_NOVOS_IDIOMAS = "USD 04"


def conta_padrao_do_idioma(idioma: str) -> str:
    """ESP -> USD 05, FRA -> USD 04, ING/ENG -> USD 02, KOR/COR/KO/KR -> USD 05; qualquer outro idioma vai
    para USD 04. Nenhum idioma vai para a USD 01 (bloqueada em 10/12/2026) nem para a USD 03."""
    chave = idioma.strip().upper()
    if chave == "ENG":
        chave = "ING"
    elif chave in ("COR", "KO", "KR"):
        chave = "KOR"
    return CONTAS_HABITUAIS.get(chave, CONTA_NOVOS_IDIOMAS)


CONTA_POR_IDIOMA_PADRAO: dict[str, str] = {
    "ESP": "USD 05",
    "FRA": "USD 04",
    "ING": "USD 02",
    "ITA": "USD 04",
    "HIN": "USD 04",
    "JAP": "USD 04",
    "ALE": "USD 04",
    "PT": "USD 04",
    "KOR": "USD 05",
    "ARA": "USD 04",
    "RUS": "USD 04",
    "MAND": "USD 04",
}


def ler_conta_por_idioma(bruto: str | None, contas: Contas) -> dict[str, str]:
    """JSON {"ESP": "USD 01", …} -> {idioma: nome oficial da conta}. Escrito no ambiente, idioma e conta
    têm de existir. No padrão, aplica `conta_padrao_do_idioma` para todo idioma conhecido (a conta que não
    estiver em META_CONTAS fica de fora e o idioma vira decisão humana)."""
    from .idioma import IDIOMAS
    if bruto:
        try:
            mapa = json.loads(bruto)
        except ValueError:
            mapa = None
        if not isinstance(mapa, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in mapa.items()):
            raise ConfigInvalida('META_CONTA_POR_IDIOMA malformada: use JSON {"ESP": "USD 01", "ING": "USD 02"}')
    else:
        mapa = {idioma: conta_padrao_do_idioma(idioma) for idioma in IDIOMAS}
    saida: dict[str, str] = {}
    for idioma, conta in mapa.items():
        chave = idioma.strip().upper()
        if chave not in IDIOMAS:
            raise ConfigInvalida(f"META_CONTA_POR_IDIOMA: idioma {idioma!r} desconhecido; use {', '.join(IDIOMAS)}")
        achada = contas.resolver(conta)
        if achada is None and not bruto:
            continue
        if achada is None:
            raise ConfigInvalida(f"META_CONTA_POR_IDIOMA: a conta {conta!r} não está em META_CONTAS")
        saida[chave] = achada[0]
    return saida


def ler_contas(bruto: str) -> Contas:
    try:
        contas = json.loads(bruto)
    except ValueError:
        contas = None
    if not isinstance(contas, dict) or not contas or not all(
            isinstance(k, str) and isinstance(v, str) and v.startswith("act_") for k, v in contas.items()):
        raise ConfigInvalida('META_CONTAS malformada: use JSON {"USD 01": "act_…", "USD 02": "act_…"}')
    return Contas(contas)


@dataclass(frozen=True)
class Config:
    meta_token: str
    contas: Contas
    google_client_id: str
    google_client_secret: str
    google_refresh_token: str
    banco: str
    meta_versao: str = "v23.0"
    espera_video_s: int = 600
    # Só o serviço (python -m upload_meta.servico) precisa: é por onde chegam os pedidos do grupo.
    supabase_url: str = ""
    supabase_chave: str = ""
    intervalo_s: int = 10
    conta_por_idioma: dict[str, str] = field(default_factory=lambda: dict(CONTA_POR_IDIOMA_PADRAO))
    # 'vps': a VPS baixa e sobe (o modo antigo). 'pc': a VPS só decide e o PC sobe (fila.py, api.py).
    executor: str = "vps"
    api_token: str = ""
    api_porta: int = 8097
    # Varredura de anúncios (compliance, anuncios.py): de quanto em quanto tempo. 0 desliga.
    anuncios_intervalo_s: int = 1800

    @classmethod
    def do_ambiente(cls, env=None) -> "Config":
        bruto = os.environ if env is None else env
        env = {k: _sem_aspas(v) for k, v in bruto.items() if isinstance(v, str)}
        obrigatorias = ("META_TOKEN", "META_CONTAS", "GOOGLE_OAUTH_CLIENT_ID",
                        "GOOGLE_OAUTH_CLIENT_SECRET", "GOOGLE_OAUTH_REFRESH_TOKEN")
        faltando = [n for n in obrigatorias if not env.get(n)]
        if faltando:
            raise ConfigInvalida("faltam variáveis de ambiente: " + ", ".join(faltando))
        espera = _segundos(env, "UPLOAD_ESPERA_VIDEO_S", 600)
        intervalo = _segundos(env, "UPLOAD_INTERVALO_S", 10)
        contas = ler_contas(env["META_CONTAS"].strip())
        executor = (env.get("UPLOAD_EXECUTOR") or "vps").strip().lower()
        if executor not in ("vps", "pc"):
            raise ConfigInvalida("UPLOAD_EXECUTOR tem de ser 'vps' ou 'pc'")
        api_token = (env.get("UPLOAD_API_TOKEN") or "").strip()
        if executor == "pc" and len(api_token) < 24:
            raise ConfigInvalida("UPLOAD_EXECUTOR=pc exige UPLOAD_API_TOKEN com 24+ caracteres")
        return cls(
            meta_token=env["META_TOKEN"].strip(),
            contas=contas,
            google_client_id=env["GOOGLE_OAUTH_CLIENT_ID"].strip(),
            google_client_secret=env["GOOGLE_OAUTH_CLIENT_SECRET"].strip(),
            google_refresh_token=env["GOOGLE_OAUTH_REFRESH_TOKEN"].strip(),
            banco=(env.get("UPLOAD_DB") or "upload_meta.sqlite").strip(),
            meta_versao=(env.get("META_VERSAO") or "v23.0").strip(),
            espera_video_s=espera,
            supabase_url=(env.get("SUPABASE_URL") or "").strip().rstrip("/"),
            supabase_chave=(env.get("SUPABASE_SERVICE_ROLE_KEY") or "").strip(),
            intervalo_s=intervalo,
            conta_por_idioma=ler_conta_por_idioma((env.get("META_CONTA_POR_IDIOMA") or "").strip(), contas),
            executor=executor,
            api_token=api_token,
            api_porta=_segundos(env, "UPLOAD_API_PORTA", 8097),
            anuncios_intervalo_s=_segundos_ou_zero(env, "ANUNCIOS_INTERVALO_S", 1800),
        )


def _sem_aspas(valor: str) -> str:
    """O env_file do Docker passa `'{"USD 01": …}'` com as aspas; o .env do uv exige as aspas no JSON.
    Aceita os dois: tira espaços e UM par de aspas iguais em volta."""
    v = valor.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        v = v[1:-1].strip()
    return v


def _segundos_ou_zero(env, nome: str, padrao: int) -> int:
    """Como `_segundos`, mas 0 vale (desligado); vazio cai no padrão."""
    bruto = (env.get(nome) or "").strip()
    if not bruto:
        return padrao
    try:
        valor = int(bruto)
    except ValueError:
        raise ConfigInvalida(f"{nome} tem de ser um número de segundos (0 desliga)") from None
    if valor < 0:
        raise ConfigInvalida(f"{nome} não pode ser negativo (0 desliga)")
    return valor


def _segundos(env, nome: str, padrao: int) -> int:
    try:
        valor = int(env.get(nome) or padrao)
    except ValueError:
        raise ConfigInvalida(f"{nome} tem de ser um número de segundos") from None
    if valor <= 0:
        raise ConfigInvalida(f"{nome} tem de ser maior que zero")
    return valor
