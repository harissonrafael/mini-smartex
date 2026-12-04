"""Store-and-forward: buffer local em SQLite entre o coletor e o destino.

Atividade de 26/11 do cronograma. Responde à P02 e à P03 do README.

Sem buffer, o caminho era: produtor → fila em memória → consumidor → destino.
Se o destino (hoje um arquivo; no P1, o RabbitMQ) cair ou ficar lento, a fila
enche e as leituras são **descartadas**. Com o buffer:

    produtor → fila em memória → consumidor → BUFFER (SQLite, disco local)
                                                  │
                                    encaminhador ─┘→ destino (com backoff)

- O consumidor grava no disco local, que está sempre lá. A fila em memória não
  enche mais por causa do destino.
- Uma tarefa separada (o **encaminhador**) lê do buffer na ordem de chegada,
  envia ao destino e só então apaga do buffer. Se o destino falhar, espera com
  o mesmo `Backoff` de 25/11 e tenta de novo.
- O buffer **sobrevive a um reinício**: o que não foi enviado é enviado na
  próxima execução.

Garantia: **pelo menos uma vez** (*at-least-once*). Se o coletor morrer depois
de o destino gravar e antes de o buffer apagar, o lote é reenviado. O destino
precisa ser idempotente: o `id` (tag@timestamp) é a chave para descartar a
repetição (no Postgres, `ON CONFLICT DO NOTHING`).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol

from mini_smartex.resiliencia import Backoff

log = logging.getLogger("buffer")

# ~1 dia de 11 tags a cada 1 s (950 mil leituras). Passando disso, os registros
# mais antigos saem para dar lugar aos novos: o disco do coletor é finito.
MAXIMO_PADRAO = 1_000_000


class Registro(Protocol):
    id: str

    def para_json(self) -> str: ...


class BufferSqlite:
    """Fila persistente em SQLite: guardar, ler os mais antigos, confirmar (apagar).

    Todas as operações rodam numa thread (`asyncio.to_thread`), uma de cada vez,
    para o disco não travar o loop do asyncio.
    """

    def __init__(self, caminho: Path, maximo: int = MAXIMO_PADRAO) -> None:
        caminho = Path(caminho)
        caminho.parent.mkdir(parents=True, exist_ok=True)
        self.caminho = caminho
        self.maximo = maximo
        self._db = sqlite3.connect(caminho, check_same_thread=False, isolation_level=None)
        # WAL: leitura e escrita não se bloqueiam, e cada transação é um append no
        # arquivo -wal. synchronous=NORMAL sobrevive à queda do processo; numa
        # queda de energia, pode perder só a última transação.
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS pendente ("
            " seq INTEGER PRIMARY KEY AUTOINCREMENT,"  # ordem de chegada
            " id TEXT NOT NULL UNIQUE,"  # tag@timestamp: a mesma leitura não entra duas vezes
            " dado TEXT NOT NULL)"
        )
        self.pendentes = self._db.execute("SELECT COUNT(*) FROM pendente").fetchone()[0]
        self.descartadas = 0  # saíram por causa do limite `maximo`
        self._trava = asyncio.Lock()

    # -- operações (síncronas, rodam numa thread) --------------------------------
    def _guardar(self, registros: Sequence[Registro]) -> None:
        with self._transacao():
            antes = self._db.total_changes
            self._db.executemany(
                "INSERT OR IGNORE INTO pendente (id, dado) VALUES (?, ?)",
                [(r.id, r.para_json()) for r in registros],
            )
            self.pendentes += self._db.total_changes - antes
            excesso = self.pendentes - self.maximo
            if excesso > 0:
                self._db.execute(
                    "DELETE FROM pendente WHERE seq IN (SELECT seq FROM pendente ORDER BY seq LIMIT ?)",
                    (excesso,),
                )
                self.pendentes -= excesso
                self.descartadas += excesso
                log.warning("Buffer cheio (%d): %d leituras mais antigas descartadas", self.maximo, excesso)

    def _mais_antigos(self, n: int) -> list[tuple[str, str]]:
        return self._db.execute("SELECT id, dado FROM pendente ORDER BY seq LIMIT ?", (n,)).fetchall()

    def _confirmar(self, ids: Sequence[str]) -> None:
        with self._transacao():
            antes = self._db.total_changes
            self._db.executemany("DELETE FROM pendente WHERE id = ?", [(i,) for i in ids])
            self.pendentes -= self._db.total_changes - antes

    @contextlib.contextmanager
    def _transacao(self):
        self._db.execute("BEGIN")
        try:
            yield
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    # -- interface assíncrona -----------------------------------------------------
    async def guardar(self, registros: Sequence[Registro]) -> None:
        async with self._trava:
            await asyncio.to_thread(self._guardar, registros)

    async def mais_antigos(self, n: int) -> list[tuple[str, str]]:
        async with self._trava:
            return await asyncio.to_thread(self._mais_antigos, n)

    async def confirmar(self, ids: Sequence[str]) -> None:
        async with self._trava:
            await asyncio.to_thread(self._confirmar, ids)

    def fechar(self) -> None:
        self._db.close()


class StoreAndForward:
    """Destino do coletor que guarda no buffer e encaminha ao destino final.

    Segue o mesmo protocolo `Destino` do coletor (`gravar` e `fechar`), então o
    `coletar` não precisa saber que existe um buffer no meio.
    """

    def __init__(
        self,
        buffer: BufferSqlite,
        destino: Any,  # o Destino do coletor: async gravar(lote), async fechar()
        decodificar: Callable[[str], Any],  # texto do buffer -> objeto que o destino aceita
        backoff: Backoff | None = None,
        tamanho_lote: int = 500,
        tempo_fechamento: float = 5.0,
    ) -> None:
        self.buffer = buffer
        self.destino = destino
        self.decodificar = decodificar
        self.backoff = backoff or Backoff(base=1.0, teto=30.0)
        self.tamanho_lote = tamanho_lote
        self.tempo_fechamento = tempo_fechamento
        self.encaminhadas = 0
        self._encaminhadas_no_status = 0  # total no último status
        self.falhas_destino = 0
        self.destino_fora = False
        self._ha_dados = asyncio.Event()
        self._tarefa: asyncio.Task[None] | None = None

    def iniciar(self) -> None:
        """Começa a encaminhar (também envia o que sobrou de uma execução anterior)."""
        if self._tarefa is None:
            if self.buffer.pendentes:
                log.info("Buffer com %d leituras de uma execução anterior: encaminhando", self.buffer.pendentes)
            self._ha_dados.set()
            self._tarefa = asyncio.create_task(self._encaminhar(), name="encaminhador")

    async def gravar(self, lote: Sequence[Registro]) -> None:
        self.iniciar()
        await self.buffer.guardar(lote)
        self._ha_dados.set()

    async def _encaminhar(self) -> None:
        while True:
            # clear antes de consultar: um gravar que chegar no meio volta a acordar
            self._ha_dados.clear()
            linhas = await self.buffer.mais_antigos(self.tamanho_lote)
            if not linhas:
                await self._ha_dados.wait()
                continue
            lote = [self.decodificar(dado) for _, dado in linhas]
            try:
                await self.destino.gravar(lote)
            except Exception as erro:
                self.falhas_destino += 1
                self.destino_fora = True
                espera = self.backoff.proximo()
                log.warning(
                    "Destino indisponível (%r). %d leituras guardadas no buffer. Nova tentativa em %.1f s",
                    erro,
                    self.buffer.pendentes,
                    espera,
                )
                await asyncio.sleep(espera)
                continue
            # Só apaga depois de o destino confirmar. Se o processo morrer entre as
            # duas linhas, o lote é reenviado: pelo menos uma vez.
            await self.buffer.confirmar([i for i, _ in linhas])
            self.encaminhadas += len(linhas)
            if self.destino_fora:
                log.info("Destino de volta. Ainda no buffer: %d leituras", self.buffer.pendentes)
                self.destino_fora = False
            self.backoff.reiniciar()

    def situacao(self) -> str:
        """Para a linha de status: pendentes é o estado de agora; encaminhadas
        conta só o período desde a chamada anterior (o total fica no atributo)."""
        no_periodo = self.encaminhadas - self._encaminhadas_no_status
        self._encaminhadas_no_status = self.encaminhadas
        texto = f"buffer {self.buffer.pendentes} pendentes, {no_periodo} encaminhadas"
        return texto + (" (destino fora)" if self.destino_fora else "")

    async def fechar(self) -> None:
        """Dá até `tempo_fechamento` s para esvaziar o buffer, para e fecha tudo.

        O que não der tempo de enviar **fica no disco** para a próxima execução.
        """
        if self._tarefa is not None:
            limite = asyncio.get_running_loop().time() + self.tempo_fechamento
            # Espera mesmo com o destino fora: ele pode voltar dentro do prazo.
            while self.buffer.pendentes and asyncio.get_running_loop().time() < limite:
                await asyncio.sleep(0.05)
            self._tarefa.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._tarefa
        await self.destino.fechar()
        log.info(
            "Store-and-forward: %d encaminhadas, %d falhas do destino, %d ficaram no buffer (%s)%s",
            self.encaminhadas,
            self.falhas_destino,
            self.buffer.pendentes,
            self.buffer.caminho,
            f", {self.buffer.descartadas} descartadas por limite" if self.buffer.descartadas else "",
        )
        self.buffer.fechar()


class DestinoComFalhaSimulada:
    """Envolve um destino e falha enquanto o arquivo `gatilho` existir.

    Serve para os exercícios: crie o arquivo e o destino "cai"; apague e ele
    "volta". No P1, quem cai de verdade é o RabbitMQ.
    """

    def __init__(self, destino: Any, gatilho: Path) -> None:
        self.destino = destino
        self.gatilho = Path(gatilho)

    async def gravar(self, lote) -> None:
        if self.gatilho.exists():
            raise ConnectionError(f"destino fora (simulado por {self.gatilho})")
        await self.destino.gravar(lote)

    async def fechar(self) -> None:
        await self.destino.fechar()
