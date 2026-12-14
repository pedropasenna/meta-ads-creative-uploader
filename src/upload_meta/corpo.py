"""O "corpo" de um criativo: idioma + título da história, tirado do NOME (pedido do Carlos, 30/11/2026).

Lead e pré-gancho são variações do mesmo corpo: `ESP-TresMinutos-PréGancho02-…` e
`BRAND-ESP-LEAD-TRES-MINUTOS-C1G5-…` são o mesmo corpo (`esp:tresminutos`). A triagem (triagem.py)
bloqueia a subida de um arquivo cujo corpo já foi reprovado na Meta no mesmo idioma, em qualquer estilo
(realista, animação, lipsync…).

Como sai o título, em cima das palavras do nome (camelCase separado, sem acento, sem extensão):
  1. tudo o que não é título vira MARCA: idioma, lead/pré-gancho N, CxGy, estilo (realista, animação,
     lipsync, var N, versão N), código (R1000, TOP12, SID155, COD), creator (…XYZnnn), editor/revisor
     (lista NOMES_DE_PESSOAS), data, HOME/HOMEOFFICE, prefixos (BRAND, REVISAO, DISC, IMG);
  2. o título é a primeira sequência de palavras sem marca DEPOIS do idioma com 3+ letras fora os
     artigos; se não houver nenhuma, a última assim ANTES dele (`P-Ganchos-2-capacete-ING-…`);
  3. número solto na ponta sai (`ESP-6-ElTrabajo`), no meio fica (`Tiro-de-12-Angulo`);
  4. as palavras são coladas: `TRES-MINUTOS` e `TresMinutos` dão `tresminutos`.

Dois corpos batem (`mesmo_corpo`) quando o idioma é o mesmo e o título é igual, ou igual sem o artigo do
começo (`O-Capacete` x `Capacete`, `LACINTAMETRICA` x `LA-CINTA-METRICA`). Começo parecido NÃO basta:
`PEAO-VIRA-DONO` e `PEAO-VIRA-DONO-TRES-MINUTOS` são histórias diferentes da mesma linha.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from .idioma import IDIOMAS, SIGLAS_EM_QUALQUER_POSICAO, idiomas_do_nome

TITULO_MINIMO = 3      # título menor que isso (sem artigo) não é corpo: não bloqueia nada ("FAB" vale)

# Editores, revisores e gestores que aparecem no nome dos criativos (lidos dos reprovados em 30/11/2026).
# Nome de pessoa no meio do título corta o título ali. TRIAGEM_NOMES_EXTRAS (vírgulas) acrescenta.
NOMES_DE_PESSOAS = frozenset({
    "ITALLO", "ITALO", "MORASKI", "MORASKY", "GUILHERME", "SIDNEY", "SYDNEY", "SIDAO", "SENNA", "BRUNO",
    "EMANUEL", "ERICK", "DIEGO", "FILIPE", "FELIPE", "KAYKY", "LUAN", "NICOLAS", "PEDRO", "LUCAS", "KAUAN",
    "RYHAN", "BATISTA", "SANTOS", "THIAGO", "MATHEUS", "GUSTAVO", "RAFAEL", "CASSIANO", "JOAO", "DANIEL",
    "RENATO", "VINICIUS", "ALEXANDRE", "PH", "JH", "CRIS", "SID", "CARLOS", "MARCOS", "IGOR", "VITOR",
    "SAMUEL", "ARTHUR", "BECKER", "FERREIRA", "ADRIEL", "YURISALES",
})

# Palavras que nunca são título (fora idioma, pessoas e os padrões abaixo). Só o que não aparece como
# palavra de história: "VIDEO", "AUDIO", "CORTE", "IA" ficam de fora ("THE-VIDEO-GAME", "QUEM-IA-TE-QUERER").
_MARCAS = frozenset({
    "BRAND", "EDY", "REVISAO", "REVISADO", "REVISADA", "IMG", "IMAGEM", "DISC", "COPIA", "COPY", "REWORK",
    "LEAD", "LEADS", "GANCHO", "GANCHOS", "PREGANCHO", "PREGANCHOS", "PG", "SEMCOPY", "COMCORPO",
    "REALISTA", "REALISTIC", "ANIMACAO", "ANIMADO", "ANIMADA", "ANIME", "ANIMATION", "LIPSYNC", "LIPSYNCS",
    "LIP", "MESCLA", "VAR", "VARIACAO", "VERSAO", "VERSION", "MELHORADO",
    "HOME", "HOMEOFFICE", "COD", "CODIGO", "ATM", "UGC", "POST", "STORY", "REELS",
    "US", "USA", "EUA", "LATAM", "WW", "BOM", "TST", "HD", "4K", "3D", "2D",
})
_PADROES_DE_MARCA = (
    re.compile(r"^C\d+G\d+$"), re.compile(r"^G\d+C\d+$"), re.compile(r"^[CG]\d+$"),
    re.compile(r"^R[C]?\d{2,5}$"), re.compile(r"^TOP\d+$"), re.compile(r"^SID\d+$"), re.compile(r"^V\d+$"),
    re.compile(r"^VAR\d+$"), re.compile(r"^VERSAO\d+$"), re.compile(r"^LEAD\d+$"), re.compile(r"^PG\d+$"),
    re.compile(r"^(PRE)?GANCHOS?\d+$"), re.compile(r"^P\d+$"), re.compile(r"^[A-Z]*XYZ\d*$"),
    re.compile(r"^\d{6,8}$"), re.compile(r"^O\d$"),
)
_ARTIGOS = ("the", "los", "las", "les", "el", "la", "le", "os", "as", "um", "uma", "un", "una", "l", "o", "a")

_EXTENSAO = re.compile(r"\.+(mp4|mov|m4v|webm|avi|mkv|jpe?g|png|gif|webp|bmp|tiff?)?\s*$", re.I)
# Datas: 25-11-2026, 25.11.26, 25/11, 29 10 2026 (8 dígitos colados saem como marca).
_DATA = re.compile(r"(?<![0-9])\d{1,2}\s*[-./_ ]\s*\d{1,2}(\s*[-./_ ]\s*(\d{4}|\d{2,3}))?(?![0-9])")
# "Pré-Gancho 5", "P-Ganchos-2", "PRE-GANCHOS", "Lead-6", "PréGancho02" -> uma marca só (antes de separar).
_LEAD_GANCHO = re.compile(r"(?i)\b(?:pre[\s_-]*|p[\s_-]+)?ganchos?(?:[\s_-]*\d+)?|\blead(?:[\s_-]*\d+)?(?![a-z])")


@dataclass(frozen=True)
class Corpo:
    idioma: str
    titulo: str

    def __str__(self) -> str:
        return f"{self.idioma.lower()}:{self.titulo}"


def _sem_acento(s: str) -> str:
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s if not unicodedata.combining(c))


def _palavras(nome: str) -> list[str]:
    s = _EXTENSAO.sub("", (nome or "").strip())
    s = _sem_acento(s)
    s = re.sub(r"\[[^\]]*\]", " ", s)                       # [IMG], [EDY], [POST]
    s = re.sub(r"(?i)^\s*(c[oó]pia de|copy of)\s+", " ", s)
    s = _LEAD_GANCHO.sub(" PREGANCHO ", s)
    s = _DATA.sub(" ", s)
    s = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", s)              # TresMinutos -> Tres Minutos
    s = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", s)         # OEmail -> O Email
    s = "".join(c if c.isalnum() else " " for c in s)
    s = s.encode("ascii", "ignore").decode().upper()
    return [p for p in s.split() if p]


def _eh_marca(p: str, pessoas: frozenset[str]) -> bool:
    if p in _MARCAS or p in pessoas or p in SIGLAS_EM_QUALQUER_POSICAO:
        return True
    return any(r.match(p) for r in _PADROES_DE_MARCA)


def _eh_idioma(p: str) -> bool:
    return p in SIGLAS_EM_QUALQUER_POSICAO or any(p in siglas for siglas, _ in IDIOMAS.values())


def _sequencias(palavras: list[str], pessoas: frozenset[str]) -> list[list[str]]:
    """Sequências de palavras sem marca, na ordem do nome, sem número solto nas pontas."""
    saida: list[list[str]] = []
    atual: list[str] = []
    for p in palavras + ["BRAND"]:
        if _eh_marca(p, pessoas):
            while atual and atual[0].isdigit():
                atual.pop(0)
            while atual and atual[-1].isdigit():
                atual.pop()
            if atual:
                saida.append(atual)
            atual = []
        else:
            atual.append(p)
    return saida


def _serve(seq: list[str]) -> bool:
    return len("".join(p for p in seq if p.lower() not in _ARTIGOS)) >= TITULO_MINIMO


def _palavras_do_titulo(nome: str, pessoas: frozenset[str] = NOMES_DE_PESSOAS) -> list[str]:
    palavras = _palavras(nome)
    pos = next((i for i, p in enumerate(palavras) if _eh_idioma(p) and (len(p) >= 3 or i == 0)), -1)
    depois = [s for s in _sequencias(palavras[pos + 1:], pessoas) if _serve(s)]
    antes = [s for s in _sequencias(palavras[:max(pos, 0)], pessoas) if _serve(s)]
    return depois[0] if depois else (antes[-1] if antes else [])


def titulo(nome: str, pessoas: frozenset[str] = NOMES_DE_PESSOAS) -> str:
    """O título colado e em minúsculas ('' se não achou)."""
    return "".join(_palavras_do_titulo(nome, pessoas)).lower()


def titulo_visivel(nome: str, pessoas: frozenset[str] = NOMES_DE_PESSOAS) -> str:
    """Palavras do título com hífens, maiúsculas e sem acento ('' se não achou)."""
    return "-".join(_palavras_do_titulo(nome, pessoas))


_RE_CREATOR = re.compile(r"^([A-Z]+)XYZ\d+$")


def creator(nome: str) -> str:
    """Nome do creator no token `…XYZnnn` (sem o `XYZnnn`), em maiúsculas e sem acento ('' se não achou)."""
    s = _EXTENSAO.sub("", (nome or "").strip())
    s = _sem_acento(s)
    s = re.sub(r"\[[^\]]*\]", " ", s)
    s = "".join(c if c.isalnum() else " " for c in s)
    s = s.encode("ascii", "ignore").decode().upper()
    for token in s.split():
        m = _RE_CREATOR.match(token)
        if m:
            return m.group(1)
    return ""


def corpo(nome: str, *, idioma: str | None = None, pessoas: frozenset[str] = NOMES_DE_PESSOAS) -> Corpo | None:
    """Corpo do criativo, ou None (sem idioma, dois idiomas, ou sem título que dê para comparar).
    `idioma`: o já decidido por outro caminho (pasta do Drive), usado se o nome não tiver nenhum."""
    achados = idiomas_do_nome(nome or "")
    if len(achados) > 1:
        return None
    idioma = achados[0] if achados else idioma
    if not idioma:
        return None
    t = titulo(nome, pessoas)
    if not t:
        return None
    return Corpo(idioma.upper(), t)


def sem_artigo(t: str) -> str:
    for a in _ARTIGOS:
        if t.startswith(a) and len(t) - len(a) >= TITULO_MINIMO:
            return t[len(a):]
    return t


def chaves(c: Corpo) -> set[str]:
    """As formas de comparar um corpo: o título e o título sem o artigo do começo."""
    return {f"{c.idioma}:{c.titulo}", f"{c.idioma}:{sem_artigo(c.titulo)}"}


def mesmo_corpo(a: Corpo | None, b: Corpo | None) -> bool:
    return a is not None and b is not None and bool(chaves(a) & chaves(b))


def pessoas_do_ambiente(extras: str | None) -> frozenset[str]:
    nomes = {_sem_acento(n).strip().upper() for n in (extras or "").split(",") if n.strip()}
    return NOMES_DE_PESSOAS | frozenset(nomes)
