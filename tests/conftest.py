from __future__ import annotations

import pytest

from falsos import Falsos
from upload_meta.banco import Banco
from upload_meta.config import Contas
from upload_meta.drive import Drive
from upload_meta.meta import Meta
from upload_meta.processador import Processador

CONTAS = {"USD 01": "act_111", "USD 02": "act_222", "USD 03": "act_333", "USD 04": "act_444", "USD 05": "act_555"}


@pytest.fixture
def falsos():
    return Falsos()


@pytest.fixture
def banco():
    b = Banco(":memory:")
    yield b
    b.fechar()


@pytest.fixture
def relogio():
    """Relógio falso: dormir avança o tempo, nada espera de verdade."""
    class Relogio:
        agora = 0.0
        sonos: list[float] = []

        def __call__(self):
            return self.agora

        def dormir(self, s):
            self.sonos.append(s)
            self.agora += s
    return Relogio()


@pytest.fixture
def proc(falsos, banco, relogio):
    http = falsos.cliente()
    drive = Drive(http, "cid", "segredo", "refresh", relogio=relogio, dormir=relogio.dormir)
    meta = Meta(http, "meta-tk", relogio=relogio, dormir=relogio.dormir)
    yield Processador(banco, drive, meta, Contas(CONTAS), espera_video_s=60)
    http.close()
