"""Testes do store-and-forward (26/11). Sem rede: SQLite em pasta temporária."""

import asyncio
from datetime import datetime, timedelta

from mini_smartex import coletor
from mini_smartex.buffer_local import BufferSqlite, DestinoComFalhaSimulada, StoreAndForward
from mini_smartex.coletor import Leitura
from mini_smartex.resiliencia import Backoff

INICIO = datetime.fromisoformat("2026-12-03T10:00:00-03:00")


def leituras(n, inicio=0, tag="EXT01_TEMP_ZONA1"):
    saida = []
    for i in range(inicio, inicio + n):
        ts = INICIO + timedelta(seconds=i)
        saida.append(Leitura(f"{tag}@{ts.isoformat()}", ts, tag, 170.0 + i, "Good", None))
    return saida


class DestinoMemoria:
    def __init__(self):
        self.recebidas: list[Leitura] = []
        self.fora = False
        self.fechado = False

    async def gravar(self, lote):
        if self.fora:
            raise ConnectionError("destino fora")
        self.recebidas.extend(lote)

    async def fechar(self):
        self.fechado = True


def backoff_rapido():
    return Backoff(base=0.01, teto=0.05, jitter=0)


# ------------------------------------------------------------------ BufferSqlite
def test_leitura_ida_e_volta_pelo_json():
    original = leituras(1)[0]
    assert Leitura.de_json(original.para_json()) == original


def test_buffer_fifo_e_confirmacao(tmp_path):
    async def roteiro():
        b = BufferSqlite(tmp_path / "b.sqlite")
        await b.guardar(leituras(5))
        primeiros = await b.mais_antigos(3)
        assert [Leitura.de_json(d).valor for _, d in primeiros] == [170.0, 171.0, 172.0]
        await b.confirmar([i for i, _ in primeiros])
        assert b.pendentes == 2
        b.fechar()

    asyncio.run(roteiro())


def test_buffer_nao_duplica_o_mesmo_id(tmp_path):
    async def roteiro():
        b = BufferSqlite(tmp_path / "b.sqlite")
        await b.guardar(leituras(3))
        await b.guardar(leituras(3))  # mesmas leituras de novo
        assert b.pendentes == 3
        b.fechar()

    asyncio.run(roteiro())


def test_buffer_sobrevive_a_reabrir(tmp_path):
    async def roteiro():
        b = BufferSqlite(tmp_path / "b.sqlite")
        await b.guardar(leituras(4))
        b.fechar()
        de_novo = BufferSqlite(tmp_path / "b.sqlite")
        assert de_novo.pendentes == 4
        de_novo.fechar()

    asyncio.run(roteiro())


def test_buffer_cheio_descarta_os_mais_antigos(tmp_path):
    async def roteiro():
        b = BufferSqlite(tmp_path / "b.sqlite", maximo=5)
        await b.guardar(leituras(8))
        assert b.pendentes == 5
        assert b.descartadas == 3
        restantes = [Leitura.de_json(d).valor for _, d in await b.mais_antigos(10)]
        assert restantes == [173.0, 174.0, 175.0, 176.0, 177.0]
        b.fechar()

    asyncio.run(roteiro())


# ------------------------------------------------------------------ StoreAndForward
def montar(tmp_path, destino, **kw):
    buffer = BufferSqlite(tmp_path / "b.sqlite")
    return StoreAndForward(buffer, destino, Leitura.de_json, backoff_rapido(), **kw)


def test_destino_ok_encaminha_tudo_e_esvazia_o_buffer(tmp_path):
    destino = DestinoMemoria()

    async def roteiro():
        saf = montar(tmp_path, destino)
        await saf.gravar(leituras(10))
        await saf.fechar()
        return saf

    saf = asyncio.run(roteiro())
    assert [l.valor for l in destino.recebidas] == [170.0 + i for i in range(10)]
    assert saf.buffer.pendentes == 0
    assert destino.fechado


def test_destino_fora_e_volta_nada_se_perde(tmp_path):
    destino = DestinoMemoria()
    destino.fora = True

    async def roteiro():
        saf = montar(tmp_path, destino)
        await saf.gravar(leituras(5))
        await asyncio.sleep(0.1)  # algumas tentativas falham
        assert saf.destino_fora and saf.buffer.pendentes == 5
        await saf.gravar(leituras(5, inicio=5))
        destino.fora = False
        await saf.fechar()
        return saf

    saf = asyncio.run(roteiro())
    assert len(destino.recebidas) == 10
    assert [l.valor for l in destino.recebidas] == sorted(l.valor for l in destino.recebidas)  # na ordem
    assert saf.falhas_destino >= 1


def test_pendencias_ficam_no_disco_e_saem_na_proxima_execucao(tmp_path):
    destino = DestinoMemoria()
    destino.fora = True

    async def primeira():
        saf = montar(tmp_path, destino, tempo_fechamento=0.1)
        await saf.gravar(leituras(7))
        await asyncio.sleep(0.05)
        await saf.fechar()  # destino fora: as 7 ficam no buffer

    async def segunda():
        destino.fora = False
        saf = montar(tmp_path, destino)
        assert saf.buffer.pendentes == 7
        saf.iniciar()
        await saf.fechar()
        return saf

    asyncio.run(primeira())
    assert destino.recebidas == []
    saf = asyncio.run(segunda())
    assert len(destino.recebidas) == 7
    assert saf.buffer.pendentes == 0


def test_pelo_menos_uma_vez_pode_duplicar(tmp_path):
    """O destino grava e depois falha (ex.: a confirmação se perde na rede).
    O lote é reenviado: o destino recebe repetido, com o mesmo `id`."""

    class DestinoQueFalhaDepoisDeGravar(DestinoMemoria):
        def __init__(self):
            super().__init__()
            self.falhou = False

        async def gravar(self, lote):
            self.recebidas.extend(lote)
            if not self.falhou:
                self.falhou = True
                raise ConnectionError("confirmação perdida")

    destino = DestinoQueFalhaDepoisDeGravar()

    async def roteiro():
        saf = montar(tmp_path, destino)
        await saf.gravar(leituras(3))
        await saf.fechar()

    asyncio.run(roteiro())
    ids = [l.id for l in destino.recebidas]
    assert len(ids) == 6 and len(set(ids)) == 3  # cada leitura chegou duas vezes


def test_destino_com_falha_simulada_pelo_arquivo(tmp_path):
    destino = DestinoMemoria()
    gatilho = tmp_path / "FORA"
    simulado = DestinoComFalhaSimulada(destino, gatilho)

    async def roteiro():
        gatilho.touch()
        try:
            await simulado.gravar(leituras(1))
        except ConnectionError:
            pass
        else:
            raise AssertionError("deveria falhar com o arquivo presente")
        gatilho.unlink()
        await simulado.gravar(leituras(1))

    asyncio.run(roteiro())
    assert len(destino.recebidas) == 1


# ------------------------------------------------------------------ integração com o coletor
def test_coletor_com_buffer_nao_descarta_com_destino_fora(tmp_path):
    """Mesmo cenário do exercício 4 de 24/11 (fila pequena), agora com o destino
    fora: com o buffer no meio, a fila em memória não enche e nada é descartado."""
    destino = DestinoMemoria()
    destino.fora = True

    async def ler():
        return {0: 0}

    tag = coletor.dicionario.Tag(
        tag="X", nome="X", unidade="", tipo_bruto="UINT16", registrador=0, bit=None,
        ordem_palavras="ABCD", escala=1.0, offset=0.0, frequencia_s=1.0, faixa_min=0.0, faixa_max=10.0,
    )

    async def roteiro():
        saf = montar(tmp_path, destino)

        async def religar():
            await asyncio.sleep(0.4)
            destino.fora = False

        religador = asyncio.create_task(religar())
        contadores = await coletor.coletar(
            ler, [tag], saf, intervalo=0.02, tamanho_fila=5, tamanho_lote=2, espera_lote=0.01, duracao=0.8
        )
        await religador
        return contadores

    contadores = asyncio.run(roteiro())
    assert contadores.descartadas == 0
    assert contadores.perdidas == 0
    assert len(destino.recebidas) == contadores.varreduras


def test_coletor_sem_buffer_conta_lotes_perdidos(tmp_path):
    """Sem buffer, o destino fora faz lotes se perderem, mas agora isso aparece
    na conta (antes a exceção matava o consumidor em silêncio)."""
    destino = DestinoMemoria()
    destino.fora = True

    async def ler():
        return {0: 0}

    tag = coletor.dicionario.Tag(
        tag="X", nome="X", unidade="", tipo_bruto="UINT16", registrador=0, bit=None,
        ordem_palavras="ABCD", escala=1.0, offset=0.0, frequencia_s=1.0, faixa_min=0.0, faixa_max=10.0,
    )
    contadores = asyncio.run(
        coletor.coletar(ler, [tag], destino, intervalo=0.02, tamanho_lote=5, espera_lote=0.01, duracao=0.3)
    )
    assert contadores.perdidas > 0
    assert contadores.perdidas + contadores.descartadas == contadores.varreduras


def test_situacao_conta_encaminhadas_so_do_periodo(tmp_path):
    saf = montar(tmp_path, DestinoMemoria())
    saf.encaminhadas = 33
    assert saf.situacao() == "buffer 0 pendentes, 33 encaminhadas"
    saf.encaminhadas = 40
    assert saf.situacao() == "buffer 0 pendentes, 7 encaminhadas"
    assert saf.encaminhadas == 40  # o total continua no atributo (e no resumo do fechamento)
    saf.buffer.fechar()
