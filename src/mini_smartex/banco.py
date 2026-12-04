"""Destino PostgreSQL: grava as leituras do coletor na tabela smartex.leitura.

Atividade de 30/11 do cronograma (série temporal no Postgres).

    uv run coletor --destino postgres            # coletor grava no banco (via buffer)
    uv run importar dados/                       # carrega JSONL antigos no banco

O banco sobe com `docker compose up -d` (arquivo `docker-compose.yaml` desta
pasta) e o schema está em `sql/001_schema.sql`.

Idempotência: a chave da tabela é (tag, ts), o mesmo `id` do coletor. O lote
entra com `ON CONFLICT DO NOTHING`, então uma leitura reenviada pelo
store-and-forward (entrega "pelo menos uma vez", D13) é contada como
**repetida** e ignorada, sem erro.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from collections.abc import Awaitable, Callable, Iterable, Sequence
from pathlib import Path
from typing import Any

from mini_smartex import dicionario, tempo

log = logging.getLogger("banco")

DSN_PADRAO = os.environ.get("SMARTEX_DSN", "postgresql://smartex:smartex@localhost:5433/smartex")

# Um INSERT só por lote: cada coluna vai como um array, e o unnest() volta a
# montar as linhas. É uma ida ao banco por lote (em vez de uma por leitura), e o
# rowcount diz exatamente quantas linhas entraram de fato.
SQL_INSERIR_LEITURAS = """
INSERT INTO smartex.leitura (ts, tag, valor, qualidade, status)
SELECT * FROM unnest(
    %s::timestamptz[], %s::text[], %s::double precision[], %s::text[], %s::text[]
)
ON CONFLICT (tag, ts) DO NOTHING
"""

# Tags vêm do dicionário de dados (D01): o banco nunca é a fonte, só uma cópia.
SQL_UPSERT_TAG = """
INSERT INTO smartex.tag (tag, nome, unidade, tipo_bruto, frequencia_s, faixa_min, faixa_max)
VALUES (%s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (tag) DO UPDATE SET
    nome = EXCLUDED.nome, unidade = EXCLUDED.unidade, tipo_bruto = EXCLUDED.tipo_bruto,
    frequencia_s = EXCLUDED.frequencia_s, faixa_min = EXCLUDED.faixa_min,
    faixa_max = EXCLUDED.faixa_max, atualizado_em = now()
"""


def colunas(lote: Iterable[Any]) -> list[list]:
    """Transpõe o lote (linhas) em 5 listas (colunas) para o unnest.

    Bits (True/False) viram 1.0/0.0: no formato longo, todas as tags dividem a
    mesma coluna `valor`, que é numérica.
    """
    ts, tags, valores, qualidades, status = [], [], [], [], []
    for leitura in lote:
        valor = leitura.valor
        if isinstance(valor, bool):
            valor = float(valor)
        ts.append(leitura.ts)
        tags.append(leitura.tag)
        valores.append(valor)
        qualidades.append(leitura.qualidade)
        status.append(leitura.status)
    return [ts, tags, valores, qualidades, status]


def rodar(coro):
    """`asyncio.run` que funciona com o psycopg também no Windows.

    No Windows, o loop padrão do asyncio (Proactor) não é aceito pelo psycopg
    assíncrono; ele precisa do SelectorEventLoop.
    """
    if sys.platform == "win32":
        return asyncio.run(coro, loop_factory=asyncio.SelectorEventLoop)
    return asyncio.run(coro)


async def conectar_psycopg(dsn: str):
    import psycopg  # import tardio: os testes rodam sem o psycopg

    return await psycopg.AsyncConnection.connect(dsn, connect_timeout=5)


class DestinoPostgres:
    """Destino do coletor (mesmo protocolo: `gravar` e `fechar`).

    Se a conexão cair, `gravar` levanta o erro e descarta a conexão; a próxima
    chamada reconecta. Quem repete é o encaminhador do store-and-forward, com
    backoff: aqui não há laço de retentativa (a política fica num lugar só, D09).
    """

    def __init__(
        self,
        dsn: str,
        tags: Sequence[dicionario.Tag],
        conectar: Callable[[str], Awaitable[Any]] = conectar_psycopg,
    ) -> None:
        self.dsn = dsn
        self.tags = tags
        self._conectar = conectar
        self._con: Any = None
        self.inseridas = 0
        self.repetidas = 0  # já estavam no banco: reenvio do store-and-forward ou reimportação
        self._status_anterior = (0, 0)  # (inseridas, repetidas) no último status

    async def _conexao(self):
        if self._con is None or self._con.closed:
            self._con = await self._conectar(self.dsn)
            await self._garantir_tags()
            log.info("Conectado ao Postgres (%d tags conferidas no banco)", len(self.tags))
        return self._con

    async def _garantir_tags(self) -> None:
        async with self._con.cursor() as cur:
            await cur.executemany(
                SQL_UPSERT_TAG,
                [
                    (t.tag, t.nome, t.unidade, t.tipo_bruto, t.frequencia_s, t.faixa_min, t.faixa_max)
                    for t in self.tags
                ],
            )
        await self._con.commit()

    async def gravar(self, lote: Sequence[Any]) -> None:
        try:
            con = await self._conexao()
            async with con.cursor() as cur:
                await cur.execute(SQL_INSERIR_LEITURAS, colunas(lote))
                novas = cur.rowcount
            await con.commit()
        except Exception:
            await self._descartar_conexao()
            raise
        self.inseridas += novas
        self.repetidas += len(lote) - novas

    async def _descartar_conexao(self) -> None:
        if self._con is not None:
            try:
                await self._con.close()
            except Exception:
                pass
        self._con = None

    def situacao(self) -> str:
        """Para a linha de status: só o período desde a chamada anterior."""
        inseridas = self.inseridas - self._status_anterior[0]
        repetidas = self.repetidas - self._status_anterior[1]
        self._status_anterior = (self.inseridas, self.repetidas)
        return f"Postgres: {inseridas} inseridas, {repetidas} repetidas"

    async def fechar(self) -> None:
        await self._descartar_conexao()
        log.info(
            "Postgres: %d inseridas, %d repetidas (repetidas = já estavam no banco, ignoradas pelo ON CONFLICT)",
            self.inseridas,
            self.repetidas,
        )


# --------------------------------------------------------------------------
# uv run importar: carrega arquivos JSONL no banco (um "backfill")
# --------------------------------------------------------------------------
async def importar(arquivos: Sequence[Path], destino: DestinoPostgres, tamanho_lote: int = 5000) -> None:
    from mini_smartex.coletor import Leitura  # import tardio: evita import circular

    try:
        for caminho in arquivos:
            antes_ins, antes_rep = destino.inseridas, destino.repetidas
            lote: list[Leitura] = []
            with open(caminho, encoding="utf-8") as arquivo:
                for linha in arquivo:
                    if linha.strip():
                        lote.append(Leitura.de_json(linha))
                    if len(lote) >= tamanho_lote:
                        await destino.gravar(lote)
                        lote = []
            if lote:
                await destino.gravar(lote)
            log.info(
                "%s: %d inseridas, %d repetidas",
                caminho.name,
                destino.inseridas - antes_ins,
                destino.repetidas - antes_rep,
            )
    finally:
        await destino.fechar()


def main_importar() -> None:
    parser = argparse.ArgumentParser(description="Carrega os JSONL do coletor no Postgres (idempotente)")
    parser.add_argument("pastas", nargs="*", default=["dados"])
    parser.add_argument("--dsn", default=DSN_PADRAO, help="ou a variável de ambiente SMARTEX_DSN")
    parser.add_argument("--dicionario", default=None)
    args = parser.parse_args()

    tempo.configurar_logging()
    caminho = Path(args.dicionario) if args.dicionario else dicionario.localizar_dicionario()
    tags = dicionario.carregar(caminho)
    arquivos = sorted(p for pasta in map(Path, args.pastas) for p in pasta.glob("leituras-*.jsonl"))
    if not arquivos:
        print("Nenhum arquivo leituras-*.jsonl nas pastas informadas")
        return
    rodar(importar(arquivos, DestinoPostgres(args.dsn, tags)))


if __name__ == "__main__":
    main_importar()
