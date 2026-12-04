"""Testes do destino Postgres (30/11). Sem banco: conexão falsa em memória.

O SQL em si foi conferido num Postgres de verdade; aqui o foco é a lógica:
transposição em colunas, contagem de inseridas × repetidas, reconexão e o
`importar`.
"""

import asyncio
import json
from datetime import datetime, timedelta

import pytest

from mini_smartex import banco
from mini_smartex.coletor import Leitura
from mini_smartex.dicionario import Tag

INICIO = datetime.fromisoformat("2026-12-03T10:00:00-03:00")
TAG = Tag(
    tag="EXT01_TEMP_ZONA1", nome="Zona 1", unidade="°C", tipo_bruto="FLOAT32", registrador=0,
    bit=None, ordem_palavras="ABCD", escala=1.0, offset=0.0, frequencia_s=5.0,
    faixa_min=0.0, faixa_max=350.0,
)


def leituras(n, inicio=0):
    return [
        Leitura(f"{TAG.tag}@{(INICIO + timedelta(seconds=i)).isoformat()}", INICIO + timedelta(seconds=i),
                TAG.tag, 170.0 + i, "Good", None)
        for i in range(inicio, inicio + n)
    ]


class BancoFalso:
    """Guarda as chaves (tag, ts) e imita o ON CONFLICT DO NOTHING."""

    def __init__(self):
        self.chaves: set = set()
        self.tags: dict = {}
        self.conexoes = 0
        self.cair_no_proximo = False


class CursorFalso:
    def __init__(self, banco_falso):
        self.b = banco_falso
        self.rowcount = -1

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, sql, params):
        if self.b.cair_no_proximo:
            self.b.cair_no_proximo = False
            raise ConnectionError("conexão caiu")
        ts, tags, valores, qualidades, status = params
        assert len({len(ts), len(tags), len(valores), len(qualidades), len(status)}) == 1
        novas = 0
        for chave in zip(tags, ts):
            if chave not in self.b.chaves:
                self.b.chaves.add(chave)
                novas += 1
        self.rowcount = novas

    async def executemany(self, sql, linhas):
        for linha in linhas:
            self.b.tags[linha[0]] = linha


class ConexaoFalsa:
    def __init__(self, banco_falso):
        self.b = banco_falso
        self.closed = False

    def cursor(self):
        return CursorFalso(self.b)

    async def commit(self):
        pass

    async def close(self):
        self.closed = True


def destino_falso():
    b = BancoFalso()

    async def conectar(dsn):
        b.conexoes += 1
        return ConexaoFalsa(b)

    return b, banco.DestinoPostgres("postgresql://falso", [TAG], conectar=conectar)


def test_colunas_transpoe_e_converte_bit_em_numero():
    lote = leituras(2) + [Leitura("EXT01_FALHA@x", INICIO, "EXT01_FALHA", True, "Good", None)]
    ts, tags, valores, qualidades, status = banco.colunas(lote)
    assert tags == [TAG.tag, TAG.tag, "EXT01_FALHA"]
    assert valores == [170.0, 171.0, 1.0]
    assert isinstance(valores[2], float)
    assert qualidades == ["Good"] * 3 and status == [None] * 3


def test_reenvio_conta_como_repetida_sem_erro():
    b, destino = destino_falso()

    async def roteiro():
        await destino.gravar(leituras(5))
        await destino.gravar(leituras(5))  # o mesmo lote de novo (store-and-forward)
        await destino.gravar(leituras(3, inicio=4))  # 1 repetida + 2 novas
        await destino.fechar()

    asyncio.run(roteiro())
    assert destino.inseridas == 7
    assert destino.repetidas == 6
    assert len(b.chaves) == 7


def test_tags_do_dicionario_vao_para_o_banco_ao_conectar():
    b, destino = destino_falso()
    asyncio.run(destino.gravar(leituras(1)))
    assert TAG.tag in b.tags
    assert b.tags[TAG.tag][3] == "FLOAT32"


def test_conexao_que_cai_e_descartada_e_reconecta_na_proxima():
    b, destino = destino_falso()

    async def roteiro():
        await destino.gravar(leituras(2))
        b.cair_no_proximo = True
        with pytest.raises(ConnectionError):
            await destino.gravar(leituras(2, inicio=2))  # o store-and-forward tenta de novo depois
        await destino.gravar(leituras(2, inicio=2))

    asyncio.run(roteiro())
    assert b.conexoes == 2
    assert destino.inseridas == 4


def test_importar_duas_vezes_nao_duplica(tmp_path):
    arquivo = tmp_path / "leituras-2026-12-03T10-00-00.jsonl"
    arquivo.write_text("\n".join(l.para_json() for l in leituras(12)) + "\n", encoding="utf-8")
    b, destino = destino_falso()
    asyncio.run(banco.importar([arquivo], destino, tamanho_lote=5))
    assert (destino.inseridas, destino.repetidas) == (12, 0)

    _, de_novo = destino_falso()
    de_novo._conectar = destino._conectar  # mesmo "banco"
    asyncio.run(banco.importar([arquivo], de_novo, tamanho_lote=5))
    assert (de_novo.inseridas, de_novo.repetidas) == (0, 12)
    assert len(b.chaves) == 12


def test_sql_de_insercao_usa_on_conflict_pela_chave_da_tabela():
    assert "ON CONFLICT (tag, ts) DO NOTHING" in banco.SQL_INSERIR_LEITURAS
    assert "unnest(" in banco.SQL_INSERIR_LEITURAS


def test_situacao_conta_inseridas_e_repetidas_so_do_periodo():
    _, destino = destino_falso()
    destino.inseridas, destino.repetidas = 100, 5
    assert destino.situacao() == "Postgres: 100 inseridas, 5 repetidas"
    destino.inseridas, destino.repetidas = 160, 5
    assert destino.situacao() == "Postgres: 60 inseridas, 0 repetidas"
