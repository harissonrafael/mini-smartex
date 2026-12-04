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
    uv run coletor --reconexao-min 1 --reconexao-max 30 --jitter 0.5
    uv run coletor --status 5           # linha de status a cada 5 s (0 desliga)
    uv run coletor --destino-fora-se FORA   # destino "cai" enquanto o arquivo FORA existir

Store-and-forward (26/11): por padrão as leituras passam por um buffer local em
SQLite (`buffer_local.py`, arquivo `buffer/coletor.sqlite`) antes do destino.
Se o destino cair, nada é descartado: o buffer guarda e reenvia depois, mesmo
depois de reiniciar o coletor. `--sem-buffer` volta ao comportamento de 24/11.

Postgres (30/11): `--destino postgres` grava na tabela smartex.leitura (banco
em `docker compose up -d`, schema em `sql/001_schema.sql`). Reenvios do buffer
caem no ON CONFLICT e são contados como repetidos.

Resiliência (25/11): a conexão com o CLP é tratada por `LeitorModbus`, com
backoff exponencial com teto e jitter (`resiliencia.py`) e detecção de conexão
"zumbi" (aberta, mas sem responder).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from collections.abc import Callable
from typing import Protocol

from mini_smartex import codec, dicionario, mapa, tempo
from mini_smartex.buffer_local import BufferSqlite, DestinoComFalhaSimulada, StoreAndForward
from mini_smartex.resiliencia import Backoff, Reconectador

log = logging.getLogger("coletor")

DEVICE_ID = 1
TIMEOUT_LEITURA_S = 2.0  # uma leitura Modbus que passa disso é tratada como falha
# Falhas seguidas (timeout ou erro de comunicação) com a conexão ainda "aberta"
# antes de fechá-la à força para reconectar: é a conexão zumbi, comum quando um
# switch ou firewall no caminho derruba a sessão sem avisar.
FALHAS_SEGUIDAS_PARA_RECONECTAR = 3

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

    @classmethod
    def de_json(cls, texto: str) -> Leitura:
        """Volta de `para_json` (usado pelo buffer local do store-and-forward)."""
        dados = json.loads(texto)
        dados["ts"] = datetime.fromisoformat(dados["ts"])
        return cls(**dados)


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
        # Horários de varredura que passaram sem leitura porque a volta anterior
        # demorou (ex.: esperando um timeout). Com eles a conta fecha:
        # varreduras + falhas_leitura + puladas ≈ duração / intervalo.
        self.puladas = 0
        # Lotes que o destino recusou sem buffer no meio (--sem-buffer): perdidos.
        self.perdidas = 0

    def copia(self) -> dict[str, int]:
        return dict(vars(self))


# (atributo, rótulo) na ordem em que aparecem na linha de status
CAMPOS_STATUS = [
    ("varreduras", "varreduras"),
    ("falhas_leitura", "falhas"),
    ("puladas", "puladas"),
    ("descartadas", "descartadas"),
]


def linha_status(
    atual: dict[str, int],
    anterior: dict[str, int],
    fila_ocupada: int,
    fila_max: int,
    situacao: str | None = None,
) -> str:
    """O que aconteceu só no período: `58 varreduras, 2 falhas, ... | fila 11/1000`.

    O coletor roda por dias, então o total desde a partida perde sentido rápido:
    quem lê o log quer saber o *agora* (`0 varreduras` já é sinal de problema).
    O total continua no "Resumo" do encerramento. A fila enchendo avisa do
    destino lento antes do descarte.
    """
    partes = [f"{atual[campo] - anterior[campo]} {rotulo}" for campo, rotulo in CAMPOS_STATUS]
    perdidas = atual.get("perdidas", 0) - anterior.get("perdidas", 0)
    if perdidas:  # só aparece se houver: sem buffer e com o destino recusando
        partes.append(f"{perdidas} perdidas")
    texto = ", ".join(partes) + f" | fila {fila_ocupada}/{fila_max}"
    return f"{texto} | {situacao}" if situacao else texto


async def relatar(
    contadores: Contadores,
    fila: asyncio.Queue,
    periodo: float,
    situacao: Callable[[], str] | None = None,
) -> None:
    """A cada `periodo` s, escreve uma linha de status no log, sem precisar
    encerrar o coletor. Em produção ele quase nunca é encerrado."""
    anterior = contadores.copia()
    while True:
        await asyncio.sleep(periodo)
        atual = contadores.copia()
        texto = linha_status(atual, anterior, fila.qsize(), fila.maxsize, situacao() if situacao else None)
        log.info("Status (últimos %g s): %s", periodo, texto)
        anterior = atual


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
            puladas = int(atraso // intervalo) + 1
            contadores.puladas += puladas
            proxima += intervalo * puladas
        await asyncio.sleep(max(0.0, proxima - relogio.time()))


async def consumir(
    fila: asyncio.Queue[Leitura],
    destino: Destino,
    tamanho_lote: int,
    espera_max: float,
    contadores: Contadores | None = None,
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
        except Exception as erro:
            # Sem buffer no meio, um lote recusado pelo destino é perdido. Com o
            # store-and-forward (26/11) isso não acontece: o "destino" é o disco local.
            # Antes, a exceção matava o consumidor em silêncio e a fila enchia.
            if contadores is not None:
                contadores.perdidas += len(lote)
            log.error("Destino recusou um lote de %d leituras (perdido): %r", len(lote), erro)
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
    status: float | None = None,
    situacao: Callable[[], str] | None = None,
) -> Contadores:
    """Roda produtor e consumidor até `duracao` acabar ou o Ctrl+C, e para limpo.

    Com `status`, uma terceira tarefa escreve os contadores no log a cada
    `status` s. `situacao` acrescenta um texto à linha (ex.: estado da conexão),
    sem o `coletar` precisar conhecer o Modbus.
    """
    fila: asyncio.Queue[Leitura] = asyncio.Queue(maxsize=tamanho_fila)
    contadores = Contadores()
    produtor = asyncio.create_task(produzir(ler, tags, fila, intervalo, contadores), name="produtor")
    consumidor = asyncio.create_task(consumir(fila, destino, tamanho_lote, espera_lote, contadores), name="consumidor")
    tarefas = [produtor, consumidor]
    if status:
        tarefas.append(asyncio.create_task(relatar(contadores, fila, status, situacao), name="status"))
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
        for tarefa in tarefas[1:]:  # consumidor e status
            tarefa.cancel()
        await asyncio.gather(*tarefas, return_exceptions=True)
        await destino.fechar()
        log.info(
            "Resumo: %d varreduras, %d falhas de leitura, %d varreduras puladas, "
            "%d leituras descartadas, %d perdidas no destino",
            contadores.varreduras,
            contadores.falhas_leitura,
            contadores.puladas,
            contadores.descartadas,
            contadores.perdidas,
        )
    return contadores


class LeitorModbus:
    """Uma varredura por chamada de `ler()`, com a política de resiliência de 25/11.

    - Sem conexão: tenta reconectar **só quando o backoff permite**. Fora da hora,
      devolve None na hora, então o produtor segue no ritmo e a varredura perdida
      fica contada em `falhas_leitura`.
    - Conexão zumbi: depois de `limite_falhas` timeouts ou erros de comunicação
      seguidos, fecha a conexão para forçar uma reconexão limpa.
    - Resposta de erro do CLP (ex.: endereço inválido) **não** conta como zumbi: o
      CLP respondeu, então reconectar não resolve.
    """

    def __init__(
        self,
        client,
        reconectador: Reconectador,
        inicio: int,
        quantidade: int,
        *,
        timeout: float = TIMEOUT_LEITURA_S,
        limite_falhas: int = FALHAS_SEGUIDAS_PARA_RECONECTAR,
        erros: tuple[type[BaseException], ...] | None = None,
    ) -> None:
        if erros is None:  # import tardio: os testes rodam sem o pymodbus
            from pymodbus.exceptions import ModbusException

            erros = (TimeoutError, ModbusException, OSError)
        self.client = client
        self.reconectador = reconectador
        self.inicio, self.quantidade = inicio, quantidade
        self.timeout = timeout
        self._status_anterior = (0, 0)  # (reconexões, zumbis) no último status
        self.limite_falhas = limite_falhas
        self.erros = erros
        self.falhas_seguidas = 0
        self.conexoes_zumbis = 0

    async def ler(self) -> dict[int, int] | None:
        # `conectando` cobre a corrida em que a conexão em segundo plano já abriu,
        # mas o Reconectador ainda não viu o resultado (zerar backoff, contar).
        if not self.client.connected or self.reconectador.conectando:
            if not await self.reconectador.tentar():
                return None
            self.falhas_seguidas = 0
        try:
            # Margem sobre o timeout do próprio pymodbus: quem deve estourar primeiro
            # é ele, que devolve um erro claro. Este é só o cinto de segurança.
            async with asyncio.timeout(self.timeout * 1.5):
                resposta = await self.client.read_holding_registers(
                    self.inicio, count=self.quantidade, device_id=DEVICE_ID
                )
        except self.erros as erro:
            self._falha_de_comunicacao(erro)
            return None
        if resposta.isError():
            log.warning("CLP respondeu com erro: %s", resposta)
            return None
        self.falhas_seguidas = 0
        return dict(enumerate(resposta.registers, start=self.inicio))

    def _falha_de_comunicacao(self, erro: BaseException) -> None:
        self.falhas_seguidas += 1
        log.warning("Falha na leitura (%d seguida(s)): %r", self.falhas_seguidas, erro)
        if self.falhas_seguidas >= self.limite_falhas and self.client.connected:
            log.warning(
                "%d falhas seguidas com a conexão aberta: fechando para reconectar",
                self.falhas_seguidas,
            )
            self.conexoes_zumbis += 1
            self.client.close()
            self.reconectador.perdeu_conexao()
            self.falhas_seguidas = 0

    def situacao(self) -> str:
        """Estado da conexão para a linha de status.

        Reconexões e zumbis contam só o período desde a chamada anterior (cada
        linha de status fecha um período); os totais seguem nos atributos.
        """
        atual = (self.reconectador.reconexoes, self.conexoes_zumbis)
        reconexoes, zumbis = (a - b for a, b in zip(atual, self._status_anterior))
        self._status_anterior = atual
        if not self.client.connected:
            return self.reconectador.situacao()
        texto = f"CLP conectado ({reconexoes} reconexões, {zumbis} zumbis)"
        if self.falhas_seguidas:  # pode estar virando zumbi
            texto += f", {self.falhas_seguidas} falha(s) seguida(s)"
        return texto


async def executar(args: argparse.Namespace) -> None:
    from pymodbus.client import AsyncModbusTcpClient

    caminho = Path(args.dicionario) if args.dicionario else dicionario.localizar_dicionario()
    tags = dicionario.carregar(caminho)
    inicio, quantidade = mapa.faixa_de_leitura(tags)

    # A política de resiliência fica toda aqui, num lugar só:
    # - reconnect_delay=0 desliga a reconexão automática do pymodbus (exponencial,
    #   sem jitter, em segundo plano), que disputaria a conexão com o Reconectador;
    # - retries=0: uma tentativa por varredura; quem repete é a próxima varredura;
    # - timeout vale para conectar e para esperar a resposta.
    client = AsyncModbusTcpClient(
        args.host, port=args.porta, timeout=TIMEOUT_LEITURA_S, retries=0, reconnect_delay=0
    )
    backoff = Backoff(base=args.reconexao_min, teto=args.reconexao_max, jitter=args.jitter)
    reconectador = Reconectador(client.connect, backoff)
    leitor = LeitorModbus(client, reconectador, inicio, quantidade)

    destino_final: Destino
    destino_pg = None
    if args.destino == "postgres":
        from mini_smartex.banco import DestinoPostgres

        destino_final = destino_pg = DestinoPostgres(args.dsn, tags)
        descricao_destino = "Postgres"
    else:
        destino_final = DestinoJsonl(Path(args.saida))
        descricao_destino = args.saida
    if args.destino_fora_se:
        destino_final = DestinoComFalhaSimulada(destino_final, Path(args.destino_fora_se))
    saf: StoreAndForward | None = None
    if args.sem_buffer:
        destino: Destino = destino_final
    else:
        buffer = BufferSqlite(Path(args.buffer), maximo=args.buffer_max)
        saf = StoreAndForward(
            buffer,
            destino_final,
            Leitura.de_json,
            Backoff(base=args.reconexao_min, teto=args.reconexao_max, jitter=args.jitter),
        )
        saf.iniciar()  # já envia o que sobrou de uma execução anterior
        destino = saf

    def situacao() -> str:
        partes = [leitor.situacao()]
        if saf:
            partes.append(saf.situacao())
        if destino_pg:  # inseridas e repetidas (reenvios ignorados pelo ON CONFLICT)
            partes.append(destino_pg.situacao())
        return " | ".join(partes)

    log.info(
        "Coletando %d tags a cada %g s -> %s%s (Ctrl+C para parar)",
        len(tags),
        args.intervalo,
        descricao_destino,
        "" if args.sem_buffer else f" via buffer {args.buffer}",
    )
    try:
        await coletar(
            leitor.ler,
            tags,
            destino,
            intervalo=args.intervalo,
            tamanho_fila=args.fila,
            tamanho_lote=args.lote,
            duracao=args.duracao,
            status=args.status or None,
            situacao=situacao,
        )
    finally:
        await reconectador.encerrar()
        client.close()
        log.info(
            "Conexão: %d reconexões, %d tentativas falhas, %d conexões zumbis fechadas",
            reconectador.reconexoes,
            reconectador.tentativas_falhas,
            leitor.conexoes_zumbis,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Coletor do mini-SMARTEX (Modbus -> JSONL ou Postgres)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--porta", type=int, default=5020)
    parser.add_argument("--intervalo", type=float, default=1.0, help="segundos entre varreduras")
    parser.add_argument("--fila", type=int, default=1000, help="tamanho máximo da fila (leituras)")
    parser.add_argument("--lote", type=int, default=50, help="leituras por gravação")
    parser.add_argument("--duracao", type=float, default=None, help="segundos até parar sozinho")
    parser.add_argument("--destino", choices=["jsonl", "postgres"], default="jsonl", help="para onde vão as leituras")
    parser.add_argument("--saida", default="dados", help="pasta dos arquivos JSONL (destino jsonl)")
    parser.add_argument("--dsn", default=None, help="conexão do Postgres (padrão: SMARTEX_DSN ou o banco do docker-compose)")
    parser.add_argument("--reconexao-min", type=float, default=1.0, help="primeira espera do backoff (s)")
    parser.add_argument("--reconexao-max", type=float, default=30.0, help="teto do backoff (s)")
    parser.add_argument("--jitter", type=float, default=0.5, help="0 = sem sorteio; 1 = espera entre 0 e o valor")
    parser.add_argument("--status", type=float, default=60.0, help="segundos entre linhas de status (0 desliga)")
    parser.add_argument("--buffer", default="buffer/coletor.sqlite", help="arquivo SQLite do store-and-forward")
    parser.add_argument("--buffer-max", type=int, default=1_000_000, help="leituras no buffer antes de descartar as mais antigas")
    parser.add_argument("--sem-buffer", action="store_true", help="grava direto no destino, como em 24/11")
    parser.add_argument("--destino-fora-se", default=None, help="simula o destino fora enquanto este arquivo existir")
    parser.add_argument("--dicionario", default=None)
    args = parser.parse_args()

    tempo.configurar_logging()
    try:
        if args.destino == "postgres":
            from mini_smartex.banco import DSN_PADRAO, rodar

            args.dsn = args.dsn or DSN_PADRAO
            rodar(executar(args))  # no Windows, o psycopg assíncrono precisa do SelectorEventLoop
        else:
            asyncio.run(executar(args))
    except KeyboardInterrupt:
        print("Coletor encerrado")


if __name__ == "__main__":
    main()
