"""O que se escolhe no painel do PC e vale na hora, sem reiniciar o serviço.

Ritmo: `todos` (tudo o que a fila tiver, até o teto) ou `fila` (N arquivos por vez). Fica gravado em
`preferencias.json`; sem o arquivo, vale o UPLOAD_PARALELO do local.env (o comportamento de antes).
"""

from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

MODOS = ("todos", "fila")


@dataclass(frozen=True)
class Ritmo:
    modo: str = "fila"
    por_vez: int = 3

    def limite(self, teto: int) -> int:
        """Quantos arquivos ao mesmo tempo."""
        return teto if self.modo == "todos" else max(1, min(self.por_vez, teto))


class Preferencias:
    def __init__(self, caminho: Path | None, padrao: Ritmo, teto: int):
        self.caminho = Path(caminho) if caminho else None
        self.teto = max(1, int(teto))
        self._trava = threading.Lock()
        self._ritmo = self._ler(padrao)

    def _validar(self, bruto: dict, atual: Ritmo) -> Ritmo:
        if not isinstance(bruto, dict):
            raise ValueError("mande um objeto com 'modo' e 'por_vez'")
        modo = bruto.get("modo", atual.modo)
        if modo not in MODOS:
            raise ValueError("'modo' tem de ser 'todos' ou 'fila'")
        por_vez = bruto.get("por_vez", atual.por_vez)
        if isinstance(por_vez, bool) or not isinstance(por_vez, int) or not 1 <= por_vez <= self.teto:
            raise ValueError(f"'por_vez' tem de ser um número de 1 a {self.teto}")
        return Ritmo(modo, por_vez)

    def _ler(self, padrao: Ritmo) -> Ritmo:
        padrao = Ritmo(padrao.modo, max(1, min(padrao.por_vez, self.teto)))
        if not self.caminho or not self.caminho.is_file():
            return padrao
        try:
            return self._validar(json.loads(self.caminho.read_text(encoding="utf-8")).get("ritmo"), padrao)
        except (OSError, ValueError, AttributeError) as e:
            log.warning("preferências ilegíveis (%s): %s; valendo o padrão", self.caminho, e)
            return padrao

    @property
    def ritmo(self) -> Ritmo:
        with self._trava:
            return self._ritmo

    def limite(self) -> int:
        return self.ritmo.limite(self.teto)

    def json(self) -> dict:
        r = self.ritmo
        return {"modo": r.modo, "por_vez": r.por_vez, "teto": self.teto, "limite": r.limite(self.teto)}

    def definir(self, pedido: dict) -> Ritmo:
        """Valida, aplica e grava. ValueError com o motivo se o pedido não servir."""
        with self._trava:
            novo = self._validar(pedido, self._ritmo)
            self._ritmo = novo
            if self.caminho:
                try:  # troca atômica: nunca fica um arquivo pela metade
                    self.caminho.parent.mkdir(parents=True, exist_ok=True)
                    temporario = self.caminho.with_suffix(".tmp")
                    temporario.write_text(json.dumps({"ritmo": {"modo": novo.modo, "por_vez": novo.por_vez}}),
                                          encoding="utf-8")
                    os.replace(temporario, self.caminho)
                except OSError as e:
                    log.warning("não deu para gravar as preferências em %s (%s); valem até reiniciar",
                                self.caminho, e)
        return novo
