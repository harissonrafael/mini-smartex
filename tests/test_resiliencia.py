"""Testes da resiliência (25/11): backoff, reconectador e LeitorModbus.

Sem rede e sem pymodbus: relógio, sorteio e cliente Modbus são falsos.
"""

import asyncio
import logging

import pytest

from mini_smartex import coletor
from mini_smartex.resiliencia import Backoff, Reconectador


# ------------------------------------------------------------------ Backoff
def test_backoff_sem_jitter_dobra_ate_o_teto():
    b = Backoff(base=1, teto=30, jitter=0)
    assert [b.proximo() for _ in range(8)] == [1, 2, 4, 8, 16, 30, 30, 30]


def test_backoff_jitter_fica_entre_metade_e_o_valor():
    # sortear=0 -> espera cheia; sortear~1 -> metade (jitter=0.5)
    assert Backoff(base=8, teto=30, jitter=0.5, sortear=lambda: 0.0).proximo() == 8
    assert Backoff(base=8, teto=30, jitter=0.5, sortear=lambda: 1.0).proximo() == 4


def test_backoff_full_jitter_pode_chegar_perto_de_zero():
    assert Backoff(base=8, teto=30, jitter=1.0, sortear=lambda: 1.0).proximo() == 0


def test_backoff_reiniciar_volta_para_a_base():
    b = Backoff(base=1, teto=30, jitter=0)
    for _ in range(5):
        b.proximo()
    b.reiniciar()
    assert b.tentativas == 0
    assert b.proximo() == 1


def test_backoff_muitas_tentativas_nao_estoura():
    b = Backoff(base=1, teto=30, jitter=0)
    b.tentativas = 10_000
    assert b.proximo() == 30


@pytest.mark.parametrize(
    "kwargs", [dict(base=0), dict(base=10, teto=5), dict(fator=0.5), dict(jitter=1.5)]
)
def test_backoff_rejeita_parametros_invalidos(kwargs):
    with pytest.raises(ValueError):
        Backoff(**kwargs)


# ------------------------------------------------------------------ Reconectador
class Relogio:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def conexao_falsa(resultados):
    """conectar() que devolve os resultados em sequência e conta as chamadas."""
    resultados = list(resultados)
    chamadas = []

    async def conectar():
        chamadas.append(1)
        return resultados.pop(0)

    return conectar, chamadas


def test_reconectador_respeita_o_backoff():
    relogio = Relogio()
    conectar, chamadas = conexao_falsa([False, False, True])
    r = Reconectador(conectar, Backoff(base=1, teto=30, jitter=0), relogio)

    async def roteiro():
        assert await r.tentar() is False  # 1ª tentativa falha: próxima em 1 s
        relogio.t += 0.5
        assert await r.tentar() is False  # ainda no backoff: nem tenta
        assert len(chamadas) == 1
        relogio.t += 0.5
        assert await r.tentar() is False  # 2ª falha: próxima em 2 s
        relogio.t += 1.9
        assert await r.tentar() is False  # ainda no backoff
        relogio.t += 0.1
        assert await r.tentar() is True  # 3ª tentativa conecta

    asyncio.run(roteiro())
    assert len(chamadas) == 3
    assert r.tentativas_falhas == 2
    assert r.backoff.tentativas == 0  # reiniciado ao conectar


def test_reconectador_primeira_conexao_nao_conta_como_reconexao():
    conectar, _ = conexao_falsa([True, True])
    r = Reconectador(conectar, Backoff(jitter=0), Relogio())

    async def roteiro():
        assert await r.tentar()
        r.perdeu_conexao()
        assert await r.tentar()

    asyncio.run(roteiro())
    assert r.reconexoes == 1


# ------------------------------------------------------------------ LeitorModbus
class Resposta:
    def __init__(self, registers=None, erro=False):
        self.registers = registers or []
        self._erro = erro

    def isError(self):
        return self._erro


class ClienteFalso:
    """Cliente Modbus falso. `roteiro` é uma lista de: lista de registradores,
    uma exceção (levantada) ou "erro" (resposta de exceção do CLP)."""

    def __init__(self, roteiro, conecta=True):
        self.roteiro = list(roteiro)
        self.connected = False
        self.conecta = conecta
        self.fechamentos = 0

    async def connect(self):
        self.connected = self.conecta
        return self.connected

    def close(self):
        self.connected = False
        self.fechamentos += 1

    async def read_holding_registers(self, inicio, count, device_id):
        item = self.roteiro.pop(0)
        if isinstance(item, BaseException):
            raise item
        if item == "erro":
            return Resposta(erro=True)
        return Resposta(item)


def montar_leitor(cliente, limite_falhas=3):
    reconectador = Reconectador(cliente.connect, Backoff(base=1, jitter=0), Relogio())
    return coletor.LeitorModbus(
        cliente, reconectador, 0, 2, timeout=0.5, limite_falhas=limite_falhas,
        erros=(TimeoutError, OSError),
    )


def test_leitor_conecta_e_le():
    leitor = montar_leitor(ClienteFalso([[10, 20]]))
    assert asyncio.run(leitor.ler()) == {0: 10, 1: 20}


def test_leitor_sem_conexao_devolve_none_sem_esperar():
    leitor = montar_leitor(ClienteFalso([], conecta=False))

    async def roteiro():
        assert await leitor.ler() is None  # tenta e falha
        assert await leitor.ler() is None  # no backoff: nem tenta

    asyncio.run(roteiro())
    assert leitor.reconectador.tentativas_falhas == 1


def test_leitor_fecha_conexao_zumbi_apos_falhas_seguidas():
    cliente = ClienteFalso([TimeoutError(), TimeoutError(), TimeoutError()])
    leitor = montar_leitor(cliente, limite_falhas=3)

    async def roteiro():
        for _ in range(3):
            assert await leitor.ler() is None

    asyncio.run(roteiro())
    assert cliente.fechamentos == 1
    assert leitor.conexoes_zumbis == 1
    assert not cliente.connected


def test_leitor_sucesso_zera_falhas_seguidas():
    cliente = ClienteFalso([TimeoutError(), TimeoutError(), [1, 2], TimeoutError(), TimeoutError()])
    leitor = montar_leitor(cliente, limite_falhas=3)

    async def roteiro():
        for _ in range(5):
            await leitor.ler()

    asyncio.run(roteiro())
    assert cliente.fechamentos == 0  # nunca 3 seguidas


def test_leitor_resposta_de_erro_do_clp_nao_fecha_conexao():
    cliente = ClienteFalso(["erro"] * 5)
    leitor = montar_leitor(cliente, limite_falhas=3)

    async def roteiro():
        for _ in range(5):
            assert await leitor.ler() is None

    asyncio.run(roteiro())
    assert cliente.fechamentos == 0  # o CLP respondeu: reconectar não resolve


# ------------------------------------------------------------------ varreduras puladas
def test_leitura_lenta_conta_varreduras_puladas():
    """Uma leitura de 0,35 s com intervalo de 0,1 s pula horários, e eles
    entram na conta (antes ficavam invisíveis)."""

    async def ler_lento():
        await asyncio.sleep(0.35)
        return {}

    class Nada:
        async def gravar(self, lote): pass
        async def fechar(self): pass

    contadores = asyncio.run(
        coletor.coletar(ler_lento, [], Nada(), intervalo=0.1, duracao=1.0)
    )
    total = contadores.varreduras + contadores.falhas_leitura + contadores.puladas
    assert contadores.puladas >= 6
    assert 8 <= total <= 12  # ~1,0 s / 0,1 s


# ------------------------------------------------------------------ situação (linha de status)
def test_reconectador_situacao_mostra_tempo_fora_e_proxima_tentativa():
    relogio = Relogio()
    conectar, _ = conexao_falsa([False])
    r = Reconectador(conectar, Backoff(base=8, jitter=0), relogio)
    asyncio.run(r.tentar())  # caiu em t=100, próxima em t=108
    relogio.t = 103
    assert r.situacao() == "CLP fora há 3 s (1 tentativa(s) falha(s), próxima em 5 s)"


def test_leitor_situacao_conectado_e_com_falhas_seguidas():
    leitor = montar_leitor(ClienteFalso([[10, 20], TimeoutError()]))
    asyncio.run(leitor.ler())
    assert leitor.situacao() == "CLP conectado (0 reconexões, 0 zumbis)"
    asyncio.run(leitor.ler())
    assert leitor.situacao().endswith(", 1 falha(s) seguida(s)")


def test_leitor_situacao_sem_conexao_usa_o_reconectador():
    leitor = montar_leitor(ClienteFalso([], conecta=False))
    asyncio.run(leitor.ler())
    assert leitor.situacao().startswith("CLP fora há")


# ------------------------------------------------------------------ conexão em segundo plano
def test_conexao_lenta_nao_segura_quem_chama():
    liberar = None

    async def conectar_lento():
        await liberar.wait()  # só conecta quando o teste deixar
        return True

    r = Reconectador(conectar_lento, Backoff(jitter=0), Relogio(), espera_max=0.01)

    async def roteiro():
        nonlocal liberar
        liberar = asyncio.Event()
        relogio = asyncio.get_running_loop()
        inicio = relogio.time()
        assert await r.tentar() is False  # conexão segue em segundo plano
        assert relogio.time() - inicio < 0.1  # e não segurou o chamador
        assert r.conectando
        assert r.situacao().endswith("conectando...)")
        assert await r.tentar() is False  # ainda em andamento: não abre outra
        liberar.set()
        assert await r.tentar() is True  # agora vê o resultado
        assert not r.conectando

    asyncio.run(roteiro())


def test_conexao_recusada_em_segundo_plano_conta_falha_e_aplica_backoff():
    async def recusar():
        await asyncio.sleep(0.05)  # como o connect que espera o timeout
        raise OSError("conexão recusada")

    relogio = Relogio()
    r = Reconectador(recusar, Backoff(base=1, jitter=0), relogio, espera_max=0.01)

    async def roteiro():
        assert await r.tentar() is False  # em andamento
        await asyncio.sleep(0.1)
        assert await r.tentar() is False  # terminou com erro
        assert r.tentativas_falhas == 1
        assert r.proxima_tentativa == relogio.t + 1  # backoff aplicado
        assert await r.tentar() is False  # fora da hora: nem tenta
        assert not r.conectando

    asyncio.run(roteiro())


def test_encerrar_cancela_a_tentativa_em_andamento():
    async def nunca_conecta():
        await asyncio.sleep(3600)
        return True

    r = Reconectador(nunca_conecta, Backoff(jitter=0), Relogio(), espera_max=0.01)

    async def roteiro():
        await r.tentar()
        tarefa = r._tentativa
        await r.encerrar()
        assert tarefa.cancelled()
        assert not r.conectando

    asyncio.run(roteiro())


def test_leitor_ve_a_conexao_que_abriu_em_segundo_plano():
    """Corrida: o client já está conectado, mas o Reconectador ainda não viu."""

    class ClienteLento(ClienteFalso):
        async def connect(self):
            await self.liberar.wait()
            self.connected = True
            return True

    cliente = ClienteLento([[10, 20]])
    reconectador = Reconectador(cliente.connect, Backoff(base=1, jitter=0), Relogio(), espera_max=0.01)
    leitor = coletor.LeitorModbus(cliente, reconectador, 0, 2, timeout=0.5, erros=(TimeoutError, OSError))

    async def roteiro():
        cliente.liberar = asyncio.Event()
        assert await leitor.ler() is None  # conectando em segundo plano
        cliente.liberar.set()
        await asyncio.sleep(0.01)  # a conexão abre antes da próxima varredura
        assert cliente.connected and reconectador.conectando
        assert await leitor.ler() == {0: 10, 1: 20}
        assert reconectador.ja_conectou and not reconectador.conectando

    asyncio.run(roteiro())


def test_inicio_de_cada_tentativa_aparece_no_log(caplog):
    caplog.set_level(logging.INFO, logger="resiliencia")
    relogio = Relogio()
    conectar, _ = conexao_falsa([False, True])
    r = Reconectador(conectar, Backoff(base=1, jitter=0), relogio)

    async def roteiro():
        await r.tentar()  # tentativa 1 falha
        await r.tentar()  # fora da hora: não tenta, não loga
        relogio.t += 1
        await r.tentar()  # tentativa 2 conecta

    asyncio.run(roteiro())
    inicios = [m.getMessage() for m in caplog.records if m.getMessage().startswith("Tentando")]
    assert inicios == ["Tentando conectar ao CLP (tentativa 1)...", "Tentando conectar ao CLP (tentativa 2)..."]


def test_leitor_situacao_conta_reconexoes_e_zumbis_so_do_periodo():
    leitor = montar_leitor(ClienteFalso([[10, 20]]))
    asyncio.run(leitor.ler())
    leitor.reconectador.reconexoes, leitor.conexoes_zumbis = 3, 1
    assert leitor.situacao() == "CLP conectado (3 reconexões, 1 zumbis)"
    assert leitor.situacao() == "CLP conectado (0 reconexões, 0 zumbis)"  # nada novo desde o último status
    assert (leitor.reconectador.reconexoes, leitor.conexoes_zumbis) == (3, 1)  # os totais continuam
