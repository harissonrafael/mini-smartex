"""Resiliência da conexão com o CLP: backoff exponencial com teto e jitter.

Atividade de 25/11 do cronograma. Duas peças, as duas sem rede, para dar para
testar com relógio e sorteio falsos:

- `Backoff` calcula quanto esperar antes da próxima tentativa.
- `Reconectador` decide **se** é hora de tentar, sem nunca segurar o chamador:
  fora da hora, devolve False na hora. Assim o produtor do coletor continua no
  ritmo e cada varredura perdida fica contada (`falhas_leitura`).

Por que não deixar a reconexão com o pymodbus? Ele já tem uma (exponencial, sem
jitter, em segundo plano). Com duas políticas disputando a mesma conexão, fica
difícil saber quem fez o quê. Aqui a política fica num lugar só, com log e
contadores.
"""

from __future__ import annotations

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
    ) -> None:
        self._conectar = conectar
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

    def situacao(self) -> str:
        """Resumo da queda para a linha de status do coletor."""
        agora = self._relogio()
        fora = agora - self.caiu_em if self.caiu_em is not None else 0.0
        proxima = max(0.0, self.proxima_tentativa - agora)
        return (
            f"CLP fora há {fora:.0f} s ({self.backoff.tentativas} tentativa(s) falha(s), "
            f"próxima em {proxima:.0f} s)"
        )

    async def tentar(self) -> bool:
        """Uma tentativa, se já for a hora. Devolve True se conectou."""
        agora = self._relogio()
        self.perdeu_conexao()
        if agora < self.proxima_tentativa:
            return False  # ainda esperando o backoff: não segura o produtor

        if await self._conectar():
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
