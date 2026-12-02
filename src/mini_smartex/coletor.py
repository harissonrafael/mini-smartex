"""Coletor v1: lê o CLP (Modbus) e entrega as leituras a um destino, com asyncio.

Atividade de 24/11 do cronograma (asyncio produtor/consumidor). A diferença
para o `leitor`, que lê e imprime na mesma volta do loop:

    ┌──────────┐   asyncio.Queue   ┌────────────┐
    │ produtor │ ────────────────► │ consumidor │ ──► destino (arquivo JSONL)
    │ (Modbus) │   (com limite)    │ (em lotes) │     depois: RabbitMQ / banco
    └──────────┘                   └────────────┘

- O **produtor** só lê o CLP no ritmo certo e coloca leituras na fila. Ele nunca
  espera o destino: se o destino ficar lento, a leitura do CLP continua no horário.
- O **consumidor** tira da fila e grava em **lotes** (gravar uma por uma é caro).
- A **fila tem limite**. Se encher (destino lento ou parado), o produtor descarta
  e conta, em vez de crescer a memória até travar. Não perder nada é o tema do
  store-and-forward (26/11).
- **Parada limpa:** no Ctrl+C, o produtor para, o consumidor esvazia a fila e o
  destino fecha o arquivo. Nada que já foi lido se perde na saída.

Uso:
    uv run coletor                     # grava em ./dados/leituras-AAAA-MM-DDTHH-MM-SS.jsonl
    uv run coletor --duracao 30        # roda 30 s e sai sozinho
    uv run coletor --lote 100 --fila 2000
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Protocol

from mini_smartex import codec, dicionario, mapa, tempo

log = logging.getLogger("coletor")

DEVICE_ID = 1
TIMEOUT_LEITURA_S = 2.0  # uma leitura Modbus que passa disso é tratada como falha

# Qualidade das leituras, nos mesmos nomes do StatusCode do OPC-UA (23/11), para
# que leituras Modbus e OPC-UA cheguem ao banco no mesmo formato.
GOOD, UNCERTAIN, BAD = "Good", "Uncertain", "Bad"
QUALIDADE_POR_DIAGNOSTICO = {
    codec.DIAG_OK: (GOOD, None),
    codec.DIAG_SATURADO: (UNCERTAIN, "UncertainEngineeringUnitsExceeded"),
    codec.DIAG_INDEFINIDO: (UNCERTAIN, "UncertainSensorNotAccurate"),
    codec.DIAG_FALHA_BAIXA: (BAD, "BadSensorFailure"),
    codec.DIAG_FALHA_ALTA: (BAD, "BadSensorFailure"),
}


# --------------------------------------------------------------------------
# Modelo da leitura (formato "longo": uma linha por tag por instante)
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Leitura:
    id: str  # tag@timestamp: único, é o que vai permitir gravar sem duplicar
    ts: datetime  # hora do coletor, com fuso (tempo.FUSO)
    tag: str
    valor: float | bool | None
    qualidade: str  # Good, Uncertain ou Bad
    status: str | None  # motivo, ex.: BadSensorFailure

    def para_json(self) -> str:
        dados = asdict(self)
        dados["ts"] = self.ts.isoformat()
        return json.dumps(dados, ensure_ascii=False)


def montar_leituras(
    tags: list[dicionario.Tag], registradores: dict[int, int], ts: datetime
) -> list[Leitura]:
    """Registradores de uma varredura -> uma Leitura por tag, já com qualidade."""
    valores = mapa.decodificar(tags, registradores)
    diagnosticos = mapa.diagnosticar(tags, registradores)
    leituras = []
    for t in tags:
        qualidade, status = GOOD, None
        if t.tag in diagnosticos:
            _, diag = diagnosticos[t.tag]
            qualidade, status = QUALIDADE_POR_DIAGNOSTICO[diag]
        leituras.append(
            Leitura(
                id=f"{t.tag}@{ts.isoformat()}",
                ts=ts,
                tag=t.tag,
                valor=valores[t.tag],
                qualidade=qualidade,
                status=status,
            )
        )
    return leituras


# --------------------------------------------------------------------------
# Destinos (hoje: arquivo; no P1: RabbitMQ)
# --------------------------------------------------------------------------
class Destino(Protocol):
    async def gravar(self, lote: list[Leitura]) -> None: ...
    async def fechar(self) -> None: ...


class DestinoJsonl:
    """Grava arquivos JSON Lines: uma leitura por linha.

    É o "banco" provisório. Fácil de abrir, de contar linhas e de carregar no
    pandas (`pd.read_json(caminho, lines=True)`).

    Cada execução do coletor grava no próprio arquivo, com nome carimbado pela
    hora da primeira leitura: `leituras-2026-12-01T14-30-05.jsonl`. Se a
    execução passar da meia-noite, o novo dia ganha um arquivo novo, carimbado
    pela primeira leitura daquele dia. Assim, duas execuções no mesmo dia não
    se misturam, e um arquivo nunca tem mais de um dia.
    """

    def __init__(self, pasta: Path) -> None:
        self.pasta = pasta
        self.pasta.mkdir(parents=True, exist_ok=True)
        self.gravadas = 0
        self._arquivo_do_dia: dict[date, Path] = {}

    def caminho_para(self, ts: datetime) -> Path:
        """Arquivo da leitura com horário `ts`: o primeiro horário do dia nomeia o arquivo."""
        dia = ts.date()
        if dia not in self._arquivo_do_dia:
            # ':' não é aceito em nome de arquivo no Windows: a hora vai com '-'.
            self._arquivo_do_dia[dia] = self.pasta / f"leituras-{ts:%Y-%m-%dT%H-%M-%S}.jsonl"
        return self._arquivo_do_dia[dia]

    async def gravar(self, lote: list[Leitura]) -> None:
        # Arquivo de disco é bloqueante: roda numa thread para não travar o loop
        await asyncio.to_thread(self._gravar, lote)
        self.gravadas += len(lote)

    def _gravar(self, lote: list[Leitura]) -> None:
        por_arquivo: dict[Path, list[str]] = {}
        for leitura in lote:
            por_arquivo.setdefault(self.caminho_para(leitura.ts), []).append(leitura.para_json())
        for caminho, linhas in por_arquivo.items():
            with open(caminho, "a", encoding="utf-8") as arquivo:
                arquivo.write("\n".join(linhas) + "\n")

    async def fechar(self) -> None:
        log.info("Destino fechado: %d leituras gravadas em %s", self.gravadas, self.pasta)


# --------------------------------------------------------------------------
# Produtor e consumidor
# --------------------------------------------------------------------------
class Contadores:
    def __init__(self) -> None:
        self.varreduras = 0
        self.falhas_leitura = 0
        self.descartadas = 0


async def produzir(
    ler,  # async () -> dict[int, int] | None (None = falha de leitura)
    tags: list[dicionario.Tag],
    fila: asyncio.Queue[Leitura],
    intervalo: float,
    contadores: Contadores,
) -> None:
    """Lê o CLP a cada `intervalo` segundos e põe as leituras na fila.

    O ritmo é de **taxa fixa**: a próxima varredura é marcada a partir da
    anterior, não a partir do fim do trabalho. Com `sleep(1)` simples, cada volta
    dura 1 s + o tempo da leitura, e o horário vai escorregando ao longo do dia.
    """
    relogio = asyncio.get_running_loop()
    proxima = relogio.time()
    while True:
        registradores = await ler()
        ts = tempo.agora()
        if registradores is None:
            contadores.falhas_leitura += 1
        else:
            contadores.varreduras += 1
            for leitura in montar_leituras(tags, registradores, ts):
                try:
                    fila.put_nowait(leitura)  # nunca espera o consumidor
                except asyncio.QueueFull:
                    contadores.descartadas += 1
            if contadores.descartadas and contadores.descartadas % 100 == 1:
                log.warning("Fila cheia: %d leituras descartadas até agora", contadores.descartadas)

        proxima += intervalo
        atraso = relogio.time() - proxima
        if atraso > 0:  # a volta demorou mais que o intervalo: pula para o próximo horário
            proxima += intervalo * (int(atraso // intervalo) + 1)
        await asyncio.sleep(max(0.0, proxima - relogio.time()))


async def consumir(
    fila: asyncio.Queue[Leitura], destino: Destino, tamanho_lote: int, espera_max: float
) -> None:
    """Junta até `tamanho_lote` leituras (ou o que chegar em `espera_max` s) e grava."""
    while True:
        lote = [await fila.get()]  # espera a primeira leitura sem limite de tempo
        try:
            async with asyncio.timeout(espera_max):
                while len(lote) < tamanho_lote:
                    lote.append(await fila.get())
        except TimeoutError:
            pass  # o lote fecha com o que chegou até aqui
        try:
            await destino.gravar(lote)
        finally:
            for _ in lote:
                fila.task_done()


# --------------------------------------------------------------------------
# Orquestração
# --------------------------------------------------------------------------
async def coletar(
    ler,
    tags: list[dicionario.Tag],
    destino: Destino,
    *,
    intervalo: float = 1.0,
    tamanho_fila: int = 1000,
    tamanho_lote: int = 50,
    espera_lote: float = 1.0,
    duracao: float | None = None,
    tempo_drenagem: float = 5.0,
) -> Contadores:
    """Roda produtor e consumidor até `duracao` acabar ou o Ctrl+C, e para limpo."""
    fila: asyncio.Queue[Leitura] = asyncio.Queue(maxsize=tamanho_fila)
    contadores = Contadores()
    produtor = asyncio.create_task(produzir(ler, tags, fila, intervalo, contadores), name="produtor")
    consumidor = asyncio.create_task(consumir(fila, destino, tamanho_lote, espera_lote), name="consumidor")
    try:
        if duracao is None:
            await produtor  # só termina por cancelamento (Ctrl+C) ou erro
        else:
            await asyncio.wait({produtor}, timeout=duracao)
            if produtor.done():
                produtor.result()  # repassa o erro, se o produtor caiu antes do tempo
    finally:
        # Parada limpa, nesta ordem: 1) para de ler; 2) esvazia a fila; 3) fecha o destino
        produtor.cancel()
        try:
            async with asyncio.timeout(tempo_drenagem):
                await fila.join()
        except TimeoutError:
            log.warning("Drenagem não terminou em %g s: %d leituras perdidas", tempo_drenagem, fila.qsize())
        consumidor.cancel()
        await asyncio.gather(produtor, consumidor, return_exceptions=True)
        await destino.fechar()
        log.info(
            "Resumo: %d varreduras, %d falhas de leitura, %d leituras descartadas",
            contadores.varreduras,
            contadores.falhas_leitura,
            contadores.descartadas,
        )
    return contadores


async def executar(args: argparse.Namespace) -> None:
    from pymodbus.client import AsyncModbusTcpClient
    from pymodbus.exceptions import ModbusException

    from mini_smartex.leitor import conectar

    caminho = Path(args.dicionario) if args.dicionario else dicionario.localizar_dicionario()
    tags = dicionario.carregar(caminho)
    inicio, quantidade = mapa.faixa_de_leitura(tags)

    client = AsyncModbusTcpClient(args.host, port=args.porta)
    await conectar(client, args.reconexao, insistir=True)

    async def ler() -> dict[int, int] | None:
        """Uma varredura. Reconexão aqui ainda é simples (intervalo fixo): o
        backoff exponencial é o tema de 25/11."""
        if not client.connected:
            log.warning("Sem conexão com o CLP; tentando reconectar")
            client.close()
            await conectar(client, args.reconexao, insistir=True)
        try:
            async with asyncio.timeout(TIMEOUT_LEITURA_S):
                resposta = await client.read_holding_registers(inicio, count=quantidade, device_id=DEVICE_ID)
        except (TimeoutError, ModbusException, OSError) as erro:
            log.warning("Falha na leitura: %s", erro)
            return None
        if resposta.isError():
            log.warning("CLP respondeu com erro: %s", resposta)
            return None
        return dict(enumerate(resposta.registers, start=inicio))

    destino = DestinoJsonl(Path(args.saida))
    log.info("Coletando %d tags a cada %g s -> %s (Ctrl+C para parar)", len(tags), args.intervalo, args.saida)
    try:
        await coletar(
            ler,
            tags,
            destino,
            intervalo=args.intervalo,
            tamanho_fila=args.fila,
            tamanho_lote=args.lote,
            duracao=args.duracao,
        )
    finally:
        client.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Coletor v1 do mini-SMARTEX (Modbus -> JSONL)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--porta", type=int, default=5020)
    parser.add_argument("--intervalo", type=float, default=1.0, help="segundos entre varreduras")
    parser.add_argument("--fila", type=int, default=1000, help="tamanho máximo da fila (leituras)")
    parser.add_argument("--lote", type=int, default=50, help="leituras por gravação")
    parser.add_argument("--duracao", type=float, default=None, help="segundos até parar sozinho")
    parser.add_argument("--saida", default="dados", help="pasta dos arquivos JSONL")
    parser.add_argument("--reconexao", type=float, default=5.0, help="segundos entre tentativas de conexão")
    parser.add_argument("--dicionario", default=None)
    args = parser.parse_args()

    tempo.configurar_logging()
    try:
        asyncio.run(executar(args))
    except KeyboardInterrupt:
        print("Coletor encerrado")


if __name__ == "__main__":
    main()
