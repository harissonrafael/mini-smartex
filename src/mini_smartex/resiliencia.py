"""Resiliência da conexão com o CLP: backoff exponencial com teto e jitter.

Atividade de 25/11 do cronograma. Duas peças, as duas sem rede, para dar para
testar com relógio e sorteio falsos:

- `Backoff` calcula quanto esperar antes da próxima tentativa.
- `Reconectador` decide **se** é hora de tentar, sem nunca segurar o chamador:
  fora da hora, devolve False na hora; na hora, dispara a conexão em segundo
  plano e só espera um instante por ela. Uma conexão recusada pode levar o
  timeout inteiro (~2 s no Windows), e o produtor não pode ficar preso nisso.
  Assim ele continua no ritmo e cada varredura perdida fica contada
  (`falhas_leitura`).

Por que não deixar a reconexão com o pymodbus? Ele já tem uma (exponencial, sem
jitter, em segundo plano). Com duas políticas disputando a mesma conexão, fica
difícil saber quem fez o quê. Aqui a política fica num lugar só, com log e
contadores.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import time
from collections.abc import Awaitable, Callable

log = logging.getLogger("resiliencia")


class Backoff:
    """Espera exponencial com teto e jitter.

    Sem jitter, a n-ésima espera é `min(teto, base * fator**n)`:
    com base 1 e teto 30, fica 1, 2, 4, 8, 16, 30, 30...

    O **jitter** sorteia uma parte da espera para baixo: com `jitter=0.5`, cada
    espera cai entre 50 % e 100 % do valor acima. Serve para quando vários
    clientes perdem a conexão juntos (queda de switch, CLP reiniciado): sem
    jitter, todos voltam no mesmo instante e martelam o equipamento em ondas.
    `jitter=1` é o "full jitter" (entre 0 e o valor), `jitter=0` desliga.
    """

    def __init__(
        self,
        base: float = 1.0,
        teto: float = 30.0,
        fator: float = 2.0,
        jitter: float = 0.5,
        sortear: Callable[[], float] = random.random,
    ) -> None:
        if base <= 0 or teto < base or fator < 1 or not 0 <= jitter <= 1:
            raise ValueError("Backoff: use 0 < base <= teto, fator >= 1 e 0 <= jitter <= 1")
        self.base, self.teto, self.fator, self.jitter = base, teto, fator, jitter
        self._sortear = sortear
        self.tentativas = 0

    def proximo(self) -> float:
        """Espera antes da próxima tentativa (e conta mais uma tentativa)."""
        # min() antes da potência para não estourar com muitas tentativas
        expoente = min(self.tentativas, 64)
        espera = min(self.teto, self.base * self.fator**expoente)
        self.tentativas += 1
        return espera * (1 - self.jitter * self._sortear())

    def reiniciar(self) -> None:
        """Volta para a espera inicial. Chame quando a conexão voltar."""
        self.tentativas = 0


class Reconectador:
    """Tenta reconectar só quando o backoff permite, sem bloquear quem chama."""

    def __init__(
        self,
        conectar: Callable[[], Awaitable[bool]],
        backoff: Backoff,
        relogio: Callable[[], float] = time.monotonic,
        espera_max: float = 0.05,
    ) -> None:
        self._conectar = conectar
        # Quanto `tentar` espera pela conexão antes de devolver o controle. Basta
        # para uma conexão boa na rede local; uma lenta segue em segundo plano.
        self.espera_max = espera_max
        self._tentativa: asyncio.Task[bool] | None = None
        self.backoff = backoff
        self._relogio = relogio
        self.proxima_tentativa = 0.0  # 0 = pode tentar já
        self.caiu_em: float | None = None  # quando a conexão foi perdida (relógio monotônico)
        self.ja_conectou = False  # a primeira conexão não conta como reconexão
        self.reconexoes = 0  # vezes que a conexão voltou depois de cair
        self.tentativas_falhas = 0  # total, para o resumo

    def perdeu_conexao(self) -> None:
        """Marca o início de uma queda (se ainda não estiver marcada)."""
        if self.caiu_em is None:
            self.caiu_em = self._relogio()

    @property
    def conectando(self) -> bool:
        """Há uma tentativa de conexão em andamento (ou terminada e ainda não vista)."""
        return self._tentativa is not None

    def situacao(self) -> str:
        """Resumo da queda para a linha de status do coletor."""
        agora = self._relogio()
        fora = agora - self.caiu_em if self.caiu_em is not None else 0.0
        if self.conectando:
            proxima = "conectando..."
        else:
            proxima = f"próxima em {max(0.0, self.proxima_tentativa - agora):.0f} s"
        return f"CLP fora há {fora:.0f} s ({self.backoff.tentativas} tentativa(s) falha(s), {proxima})"

    async def tentar(self) -> bool:
        """Uma tentativa, se já for a hora. Devolve True se conectou.

        Nunca segura o chamador por mais de `espera_max`: a conexão roda numa
        tarefa própria, e o resultado é visto numa chamada seguinte.
        """
        self.perdeu_conexao()
        if self._tentativa is None:
            if self._relogio() < self.proxima_tentativa:
                return False  # ainda esperando o backoff: não segura o produtor
            log.info("Tentando conectar ao CLP (tentativa %d)...", self.backoff.tentativas + 1)
            self._tentativa = asyncio.create_task(self._conectar(), name="conectar")

        # asyncio.wait não cancela a tarefa no timeout: ela segue em segundo plano
        await asyncio.wait({self._tentativa}, timeout=self.espera_max)
        if not self._tentativa.done():
            return False  # conexão em andamento; o resultado sai numa próxima chamada

        tarefa, self._tentativa = self._tentativa, None
        try:
            conectou = tarefa.result()
        except Exception as erro:  # connect que levanta em vez de devolver False
            log.warning("Erro ao conectar: %r", erro)
            conectou = False

        if conectou:
            fora = self._relogio() - self.caiu_em if self.caiu_em is not None else 0.0
            if self.ja_conectou:
                self.reconexoes += 1
                log.info(
                    "Conexão restabelecida após %d tentativa(s) falha(s) e %.1f s fora",
                    self.backoff.tentativas,
                    fora,
                )
            else:
                log.info("Conectado ao CLP")
            self.ja_conectou = True
            self.backoff.reiniciar()
            self.caiu_em = None
            self.proxima_tentativa = 0.0
            return True

        self.tentativas_falhas += 1
        espera = self.backoff.proximo()
        self.proxima_tentativa = self._relogio() + espera
        log.warning(
            "Sem conexão com o CLP (tentativa %d). Próxima em %.1f s",
            self.backoff.tentativas,
            espera,
        )
        return False

    async def encerrar(self) -> None:
        """Cancela a tentativa em andamento (na saída do coletor)."""
        if self._tentativa is not None:
            self._tentativa.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._tentativa
            self._tentativa = None
