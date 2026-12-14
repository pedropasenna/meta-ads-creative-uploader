"""Nova tentativa para falhas passageiras (rede, 429, 5xx), comum ao Drive e à Meta."""

from __future__ import annotations

from typing import Callable

import httpx

STATUS_PASSAGEIRO = frozenset({408, 429, 500, 502, 503, 504})


def com_tentativas(fazer: Callable[[], httpx.Response], *, dormir: Callable[[float], None],
                   passageiro: Callable[[httpx.Response], bool] = lambda r: r.status_code in STATUS_PASSAGEIRO,
                   tentativas: int = 4) -> httpx.Response:
    """Repete `fazer` com espera crescente (2, 4, 8 s). Na última, devolve a resposta ou relança a exceção."""
    for n in range(tentativas):
        ultima = n == tentativas - 1
        try:
            r = fazer()
        except httpx.TransportError:
            if ultima:
                raise
        else:
            if ultima or not passageiro(r):
                return r
        dormir(2 ** (n + 1))
    raise AssertionError("inalcançável")
