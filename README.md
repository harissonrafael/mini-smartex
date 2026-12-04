# mini-SMARTEX

Versão de estudo, em escala reduzida, do pipeline de dados do projeto SMARTEX (extrusão de cabos, MPT Cable). O plano completo está em `../../../docs/plano-de-estudos.md`, seção 8.

**Etapas feitas**

| Atividade | Feita em | Etapa | Seção |
|---|---|---|---|
| 19/11 | 19/11 | Simulador da extrusora v1 e tipos de dados no Modbus | [Atividades de 19/11](#atividades-de-1911-tipos-de-dados-no-modbus) |
| 20/11 | 19/11 e 23/11 | Sinal analógico 4–20 mA (NAMUR NE43, fio rompido e curto em 19/11; convenção Siemens em 23/11) | [Atividades de 20/11](#atividades-de-2011-sinal-analógico-420-ma) |
| 23/11 | 23/11 | OPC-UA com StatusCode e timestamps | [Atividades de 23/11](#atividades-de-2311-opc-ua-em-produção) |
| 24/11 | 02/12 | Coletor v1 com asyncio produtor/consumidor | [Atividades de 24/11](#atividades-de-2411-coletor-v1-asyncio-produtorconsumidor) |
| 25/11 | 02/12 | Resiliência: backoff com teto e jitter, conexão zumbi e status periódico | [Atividades de 25/11](#atividades-de-2511-resiliência-backoff-com-jitter-e-conexão-zumbi) |
| 26/11 | 02/12 e 03/12 | Store-and-forward: buffer local em SQLite, entrega pelo menos uma vez e o comando `conferir` | [Atividades de 26/11](#atividades-de-2611-store-and-forward-buffer-local-em-sqlite) |
| 30/11 | 03/12 | Série temporal no PostgreSQL: tabela no formato longo, destino idempotente (`ON CONFLICT`), comando `importar` e consultas | [Atividades de 30/11](#atividades-de-3011-série-temporal-no-postgresql) |
| 01/12 | 03/12 e 04/12 | TimescaleDB: hypertable, columnstore, agregado contínuo por minuto e retenção | [Atividades de 01/12](#atividades-de-0112-timescaledb) |

Dúvidas em aberto e decisões já tomadas ficam centralizadas em [Perguntas e decisões](#perguntas-e-decisões).

## Como rodar

Requisitos: Python 3.13+ e [uv](https://docs.astral.sh/uv/).

```bash
uv sync
```

Terminal 1, o "CLP" simulado:

```bash
uv run simulador                  # Modbus TCP em 127.0.0.1:5020 + OPC-UA em 127.0.0.1:4840
uv run simulador --semente 42     # mesma sequência de valores toda vez
uv run simulador --sem-falhas     # desliga falhas aleatórias
uv run simulador --fio-rompido 30 # transmissor de pressão com fio rompido nos primeiros 30 s
uv run simulador --curto 30       # transmissor de pressão em curto (22 mA) nos primeiros 30 s
uv run simulador --sem-opcua      # só Modbus
uv run simulador --desvio-relogio 90  # relógio do "CLP" 90 s adiantado (sem NTP)
```

Terminal 2, o leitor (Modbus ou OPC-UA, ou os dois em terminais separados):

```bash
uv run leitor                     # lê e decodifica a cada 1 s
uv run leitor --uma-vez           # lê uma vez e sai
uv run leitor --ordem-forcada CDAB  # exercício: lê os FLOAT32 na ordem errada
uv run leitor --reconexao 2       # tenta reconectar a cada 2 s (padrão: 5 s)

uv run leitor-opcua               # OPC-UA por polling: valor, StatusCode, SourceTimestamp e ServerTimestamp
uv run leitor-opcua --uma-vez     # lê uma vez e sai
uv run leitor-opcua --assinatura  # subscription: o servidor avisa só quando algo muda
```

Se o simulador cair (ou ainda não estiver rodando), os dois leitores avisam e tentam reconectar sozinhos, sem precisar ser reiniciados. Com `--uma-vez`, cada um tenta conectar uma única vez e sai. O intervalo padrão fica na constante `INTERVALO_RECONEXAO_S`, no topo de `leitor.py` e de `leitor_opcua.py`.

Os timestamps dos logs e do leitor usam o fuso definido em `tempo.py` (hoje `America/Sao_Paulo`). Para trocar, altere só a constante `FUSO` lá.

Testes (não precisam do simulador rodando):

```bash
uv run pytest
```

## Como funciona

```
docs/dicionario-de-dados.csv  ──►  dicionario.py  (lê as tags Modbus)
                                        │
             ┌──────────────────────────┴──────────────────────────┐
             ▼                                                     ▼
processo.py (modelo da extrusora)                         leitor.py (cliente Modbus)
             │  valores de engenharia                              ▲  registradores
             ▼                                                     │
mapa.py + codec.py  ──►  registradores  ──►  simulador.py  ──Modbus TCP──┘
                         (float32, uint16      (servidor, pymodbus)
                          escalado, bits)           │
                                │                   │ mesma memória
                                ▼                   ▼
                    opcua_comum.py  ──►  servidor_opcua.py  ──OPC-UA──►  leitor_opcua.py
                    (valor de engenharia     (asyncua: DataValue com
                     + StatusCode)            StatusCode e 2 timestamps)
```

| Arquivo | Papel |
|---|---|
| `dicionario.py` | Lê o CSV do dicionário. Valida endereços Modbus e OPC-UA (`endereco_opcua`) e a sobreposição de registradores e de nós |
| `codec.py` | Converte valores ↔ registradores de 16 bits: float32 (ABCD/CDAB), inteiro escalado, bits e sinal 4–20 mA (escala, saturação e diagnóstico NAMUR NE43). Feito à mão com `struct`, para entender o que acontece por baixo |
| `mapa.py` | Monta todos os registradores a partir das tags (simulador), decodifica de volta (leitor) e diagnostica os sinais 4–20 mA |
| `processo.py` | Modelo simples da linha: inércia térmica, rampas, diâmetro ligado a rotação/velocidade, pressão de massa, falhas aleatórias de processo e de sensor (fio rompido, curto) |
| `simulador.py` | Servidor Modbus TCP (`SimDevice` + `server.async_setValues`, API do pymodbus 3.16) e, junto, o servidor OPC-UA |
| `leitor.py` | Cliente que lê tudo numa requisição só, reconecta sozinho se o servidor cair, carimba o timestamp e decodifica pelo dicionário |
| `opcua_comum.py` | Parte do OPC-UA sem rede: NodeIds, severidade do StatusCode (Good/Uncertain/Bad), diagnóstico NE43 → StatusCode, relógio do CLP com desvio e atraso entre timestamps |
| `servidor_opcua.py` | Servidor OPC-UA (asyncua): uma variável por tag, com unidade (`EngineeringUnits`) e faixa (`EURange`), publicada a partir da mesma memória do Modbus |
| `leitor_opcua.py` | Cliente OPC-UA: polling com uma requisição Read para todos os nós, ou subscription; mostra StatusCode e os dois timestamps; reconecta sozinho |
| `tempo.py` | Fuso horário único do projeto (`FUSO`) e logging com timestamp nesse fuso, usados pelo simulador e pelo leitor |

O **dicionário é a fonte única da verdade**: o simulador e o leitor usam o mesmo arquivo. Para mudar um endereço, uma escala ou a ordem de palavras, edite só o CSV. Esse CSV fica em `docs/dicionario-de-dados.csv`, **fora desta pasta** (no diretório do projeto SMARTEX), e precisa conter a tag `EXT01_PRESSAO_MASSA` e as colunas `faixa_instrumento_min/max`.

## Mapa de registradores (hipótese do dicionário)

| HR | Tag | Tipo | Observação |
|---|---|---|---|
| 0–1 | EXT01_TEMP_ZONA1 | FLOAT32 ABCD | °C |
| 2–3 | EXT01_TEMP_ZONA3 | FLOAT32 ABCD | °C |
| 4–5 | EXT01_TEMP_COLAR | FLOAT32 ABCD | °C |
| 6–7 | EXT01_TEMP_CABECA | FLOAT32 ABCD | °C |
| 10 | EXT01_ROSCA_RPM | UINT16 × 0,1 | 1234 = 123,4 rpm |
| 11 | LIN01_VELOCIDADE | UINT16 | m/min |
| 12–13 | LIN01_DIAMETRO | FLOAT32 ABCD | mm |
| 14 | EXT01_PRESSAO_MASSA | 4–20 mA em µA | 12000 = 12 mA = 250 bar (faixa 0–500 bar) |
| 20 | bit 0: EXT01_FALHA · bit 1: LIN01_FALHA_PUXADOR · bit 2: LIN01_EMERGENCIA | bits | 3 sinais no mesmo registrador |

Os registradores 8–9 e 15–19 ficam vagos e são lidos como 0. Num CLP real também há buracos assim, e ler o bloco inteiro ainda compensa.

## Perguntas e decisões

Registro central das dúvidas que surgem nas atividades e das definições adotadas no mini-SMARTEX. Cada item guarda **onde** surgiu (atividade e exercício) e **quando** (data real em que apareceu, que pode ser diferente da data planejada da atividade).

**Como usar**
- Dúvida nova: acrescente uma linha em *Perguntas* com o próximo número (`P08`, `P09`...), a origem, a data e o status `Aberta`. No exercício onde ela surgiu, deixe a referência `(→ P08)`.
- Respondida: mude o status para `Respondida` e escreva a resposta com a data. Se a resposta virar regra do projeto, crie também uma linha em *Decisões*.
- Decisões com `D` (`D01`, `D02`...). Uma decisão que depende do cliente fica como `Hipótese` até o alinhamento.
- As perguntas para o **cliente** ficam na seção 7 do `docs/plano-de-estudos.md` (pauta do alinhamento). Aqui ficam as perguntas de estudo e de projeto.

### Perguntas

| # | Surgiu em | Data | Pergunta | Status | Resposta |
|---|---|---|---|---|---|
| P01 | 23/11 · OPC-UA, exercício 6 | 23/11 | Para ler OPC-UA de um CLP real, a coluna de NodeId seria `ns=<i>;s=...`? O índice do namespace pode ser fixo? | Respondida | 23/11: não. O índice muda entre servidores e reinícios; a URI não. Virou a D04 |
| P02 | 24/11 · coletor v1, exercício 7 | 02/12 | O `ts` é a hora do coletor. E se o coletor ficar 10 minutos sem conseguir gravar? | Respondida | 02/12 (26/11): as leituras ficam no buffer local (SQLite) e são enviadas quando o destino volta. O `ts` continua sendo a hora da coleta (D03): o dado chega **atrasado**, mas com o horário certo. Tratar dado atrasado (*late data*) é tema da carga incremental no P1. Viraram a D12 e a D13 |
| P03 | 24/11 · coletor v1, resultado do exercício 4 | 02/12 | Com a fila cheia, o descarte é por leitura e sobram varreduras pela metade (2 ou 10 de 11 tags). Descartar a varredura inteira ou não descartar e guardar em disco? | Respondida | 02/12 (26/11): não descartar. Com o buffer, a fila em memória não enche por causa do destino; o descarte só volta se o buffer passar do limite (D14) |
| P04 | 25/11 · resiliência, exercício 2 | 02/12 | Qual teto de backoff propor para a planta? O que perguntar ao time de automação antes de decidir? | Aberta | Aguarda a sua resposta |
| P05 | 25/11 · resiliência, exercício 7 | 02/12 | Numa queda, deixar um buraco de horário no dado ou gravar uma linha `Bad`/`BadNoCommunication` por horário perdido? Qual facilita o "% de dados válidos por hora" e qual gasta menos espaço? | Aberta | Aguarda a sua resposta; pesa no P1 (qualidade) |
| P06 | 25/11 · resiliência, resultado do exercício 3 | 02/12 | O jitter espalha as tentativas, mas um coletor ficou até 30 s a mais sem dados depois de o CLP voltar. Quanto atraso de retomada é aceitável? | Aberta | Liga com a P04 e com a meta de latência < 5 s do documento |
| P07 | 25/11 · resiliência, exercício 8 | 02/12 | O `leitor` (19/11) tem duas reconexões disputando a conexão: a do pymodbus e a própria. Vale migrar para o `Reconectador`? | Aberta (opcional) | Fica para depois; o coletor já usa a política nova |
| P08 | 25/11 · resiliência, exercício 4 | 02/12 | Com o simulador suspenso, a reconexão "funciona" (o Windows aceita a conexão na fila do socket mesmo com o processo parado), as leituras voltam a dar timeout e o ciclo se repete sem o backoff crescer. Como mudar o `Reconectador` para só considerar a conexão de volta depois da primeira **leitura** bem-sucedida? | Aberta | — |
| P09 | 26/11 · store-and-forward, exercício 8 | 02/12 | Quanto tempo de destino fora o buffer precisa aguentar (disco do coletor)? Ao encher, descartar as leituras mais antigas ou as mais novas? | Aberta | Define o limite da D14; vale levar ao time |
| P10 | 30/11 · série temporal, exercício 8 | 03/12 | O FINDER traz dados de texto (`FIN_PRODUTO`, `FIN_LOTE_ID`). Eles não cabem na coluna `valor` numérica. Onde guardar? | Aberta | Liga com o modelo de lote (fato por lote, P2) |
| P11 | 30/11 · série temporal, exercício 7 | 03/12 | Com ~165 bytes por linha (medido com dados sintéticos), 950 mil linhas por dia dão ~150 MB/dia e ~55 GB/ano sem compressão. Quanto tempo de dado bruto guardar, e a partir de quando só agregados? | Aberta | 04/12: com os dados reais, a tabela tinha ~160 bytes por linha (6.744 kB para ~43 mil linhas), perto da estimativa. Converter os chunks antigos para o columnstore reduziu o total em 33 %, mas com chunks pequenos; a taxa real se mede com um dia completo. A retenção (D25) segue para decidir com o time |
| P12 | 01/12 · TimescaleDB, exercício 8 | 03/12 | O agregado por minuto só se atualiza sozinho numa janela de 2 dias. Se o buffer segurar dado por mais que isso (banco fora num feriado longo), como esses minutos entram no agregado? | Aberta | Opções: janela maior na política, uma atualização manual depois de grandes atrasos ou uma DAG do Airflow que recalcula por período (P2) |

### Decisões

| # | Surgiu em | Data | Decisão | Por quê | Status |
|---|---|---|---|---|---|
| D01 | 18/11 · dicionário de dados | 18/11 | O `docs/dicionario-de-dados.csv` é a fonte única: simulador, leitores, coletor e a DAG do Airflow leem dele | Um endereço ou escala muda num lugar só | Adotada |
| D02 | 19/11 · ajuste seu no simulador e no leitor | 19/11 | Todo timestamp é *timezone-aware*, num fuso único configurável (`tempo.FUSO`, hoje `America/Sao_Paulo`); no Postgres, `timestamptz` | Horário "solto" vira ambiguidade na troca de fuso e no horário de verão | Adotada |
| D03 | 23/11 · OPC-UA | 23/11 | O coletor carimba o `ts` com o próprio relógio; o `SourceTimestamp` do OPC-UA vai numa coluna à parte (`ts_fonte`) | Sem garantia de NTP no CLP, o relógio do coletor é o único confiável | Hipótese (relógios, seção 7 do plano) |
| D04 | 23/11 · OPC-UA, P01 | 23/11 | Endereço OPC-UA no dicionário sempre pela URI do namespace (`nsu=<URI>;s=<id>`), resolvida para o índice a cada conexão | O índice `ns=` muda entre servidores; a URI não | Adotada |
| D05 | 23/11 · OPC-UA | 23/11 | Qualidade: Good entra normal; Uncertain entra com flag; Bad entra com valor nulo e fica fora dos cálculos | Registrar a ocorrência sem contaminar médias | Adotada |
| D06 | 24/11 · coletor v1 | 02/12 | Leituras Modbus usam os nomes de qualidade do OPC-UA (`Good`, `Uncertain`, `Bad` + motivo, ex.: `BadSensorFailure` pelo NAMUR NE43) | As duas fontes chegam ao banco no mesmo formato | Adotada |
| D07 | 24/11 · coletor v1 | 02/12 | Leitura no formato longo, com `id = tag@timestamp` | Mesmo formato da tabela `leitura`; o `id` é a base para gravar sem duplicar | Adotada |
| D08 | 24/11 · ajuste seu no `DestinoJsonl` | 02/12 | Um arquivo JSONL por execução, com nome pela hora da primeira leitura e arquivo novo na virada do dia | Execuções diferentes não se misturam; um arquivo nunca tem mais de um dia | Adotada |
| D09 | 25/11 · resiliência | 02/12 | A reconexão automática e os retries do pymodbus ficam desligados; a política fica no `Reconectador` | Duas políticas disputando a conexão confundem a análise; aqui há log, contadores e testes | Adotada |
| D10 | 25/11 · resiliência | 02/12 | Backoff exponencial de 1 s a 30 s, com jitter de 0,5 | Ponto de partida; o teto real depende da P04 | Provisória |
| D11 | 25/11 · ajuste seu no `Reconectador` | 02/12 | A conexão roda em segundo plano, e o produtor espera no máximo 50 ms por ela | No Windows, uma conexão recusada leva ~2 s, e o produtor perderia horários | Adotada |
| D12 | 26/11 · store-and-forward | 02/12 | Entre o coletor e o destino há um buffer local em SQLite (WAL, `synchronous=NORMAL`); um encaminhador envia na ordem de chegada, com backoff | O destino pode cair sem perder leituras, inclusive com o coletor reiniciado | Adotada |
| D13 | 26/11 · store-and-forward | 02/12 | Entrega **pelo menos uma vez**: o buffer só apaga depois de o destino aceitar; o destino descarta repetições pelo `id` | Exatamente uma vez exigiria transação entre o buffer e o destino; idempotência pelo `id` é mais simples e robusta | Adotada |
| D14 | 26/11 · store-and-forward | 02/12 | Buffer de até 1 milhão de leituras (~1 dia), descartando as mais antigas | Ponto de partida; o limite real depende da P09 | Provisória |
| D15 | 30/11 · série temporal | 03/12 | Tabela `smartex.leitura` no formato longo; o formato largo só como view (`leitura_larga`) | Tag nova não muda a tabela; cada leitura carrega a própria qualidade | Adotada |
| D16 | 30/11 · série temporal | 03/12 | Chave primária `(tag, ts)` e gravação com `ON CONFLICT DO NOTHING`, em lote com `unnest` | Fecha a entrega "pelo menos uma vez" (D13): reenvio vira "repetida", sem erro | Adotada |
| D17 | 30/11 · série temporal | 03/12 | Bits gravados como 0/1 na coluna numérica `valor` | No formato longo, todas as tags dividem a mesma coluna | Adotada |
| D18 | 30/11 · série temporal | 03/12 | Coluna `recebido_em` (padrão `now()`) ao lado do `ts` da coleta | Mede o atraso de chegada (dado atrasado, P02) | Adotada |
| D19 | 30/11 · série temporal | 03/12 | Banco do mini-SMARTEX em container próprio (`timescale/timescaledb:latest-pg17`, porta 5433), separado do Postgres do Airflow | O banco de metadados do Airflow não deve guardar dado de processo; a imagem já traz o Timescale para 01/12 | Adotada |
| D20 | 25/11 · ajuste seu na linha de status | 03/12 | A linha de status mostra só o que aconteceu no período (varreduras, falhas, reconexões, encaminhadas, inseridas); fila, buffer pendente e "CLP fora há X s" são o estado de agora; o total fica no Resumo do encerramento | Num coletor que roda por dias, o total desde a partida perde sentido; quem lê o log quer saber o agora | Adotada |
| D21 | 01/12 · TimescaleDB | 03/12 | `smartex.leitura` vira hypertable com chunks de 1 dia, cortados à meia-noite UTC (21h em Brasília); o dia de produção é calculado com `time_bucket` no fuso local | Consulta por período só lê os chunks do período; apagar um dia antigo é um DROP de chunk. Chunk é armazenamento, não regra de negócio | Adotada |
| D22 | 01/12 · TimescaleDB | 03/12 | Columnstore com `segmentby = tag` e `orderby = ts DESC` | As consultas filtram por tag; valores vizinhos de uma tag comprimem bem | Adotada |
| D23 | 01/12 · TimescaleDB | 03/12 | Conversão para columnstore depois de 1 dia no estudo (~7 dias em produção) | O dado recente ainda recebe atrasos do buffer e grava mais rápido no formato de linhas | Provisória |
| D24 | 01/12 · TimescaleDB | 03/12 | Agregado contínuo `leitura_minuto` (média, mín. e máx. só de Good, contagens), em tempo real, atualizado a cada 5 min numa janela de 2 dias | Resumo para painéis e relatórios sem voltar ao bruto; a janela cobre os atrasos do buffer | Adotada |
| D25 | 01/12 · TimescaleDB | 03/12 | Retenção do bruto em 90 dias; o agregado por minuto não é apagado | Depende da P11; a janela do agregado fica dentro da retenção | Provisória |

## Atividades de 19/11: tipos de dados no Modbus

1. **Rode simulador e leitor** e compare o log do simulador com a tabela do leitor. Os valores precisam bater.
2. **Leia os testes de `test_codec.py`.** Eles mostram, com números, como 25,5 vira `[0x41CC, 0x0000]` em ABCD e `[0x0000, 0x41CC]` em CDAB.
3. **Ordem errada:** rode `uv run leitor --uma-vez --ordem-forcada CDAB`. As temperaturas viram números absurdos, mas repare no `EXT01_TEMP_CABECA`: ele pode aparecer como `0.0` e **passar na checagem de faixa**. A ordem errada nem sempre se denuncia. Por isso, na integração real, sempre confira alguns valores com a IHM do CLP.
4. **Mude a ordem no dicionário:** troque `big-endian (ABCD)` por `CDAB` numa temperatura do CSV e rode os dois de novo. Como os dois usam o mesmo dicionário, continua batendo.
5. **Inteiro escalado:** mude a escala do RPM de `0,1` para `1` no CSV e veja o que perde (casas decimais) e o que ganha (faixa até 65535).
6. **Bits:** rode `uv run simulador --sem-falhas` e provoque uma falha pelo código (`extrusora.forcar_falha(...)` em `executar`). Veja o registrador 20 mudar: `0b001`, `0b100` etc.
7. **Compare com o pymodbus:** no leitor, decodifique uma temperatura também com `client.convert_from_registers(regs, data_type=client.DATATYPE.FLOAT32)` e confira que dá o mesmo valor do `codec.py`.

## Atividades de 20/11: sinal analógico 4–20 mA

O projeto vai instalar "cartões de entrada analógica". Um transmissor converte a grandeza física (pressão, temperatura) numa corrente de 4 a 20 mA, e o cartão do CLP mede essa corrente. Aqui o cartão entrega a corrente em **µA** num registrador (4000 a 20000).

Para o exemplo entrou uma tag nova no dicionário, `EXT01_PRESSAO_MASSA` (pressão de massa no cabeçote, faixa 0–500 bar). Ela está marcada como **sugestão**, porque não aparece no documento do projeto.

**Conceitos**

- **Conversão em duas etapas:** registrador → mA (`µA ÷ 1000`) → unidade de engenharia (`mín + (mA − 4) ÷ 16 × (máx − mín)`). A faixa do transmissor (`faixa_instrumento_min/max`) é uma coluna nova do dicionário, diferente da faixa válida.
- **Por que 4 mA e não 0:** é o "zero vivo". 0 mA passa a significar "sem sinal" (fio rompido, transmissor desligado), e isso permite diagnosticar o instrumento.
- **NAMUR NE43**, o padrão de fato:
  - 3,8 a 20,5 mA: faixa de medição. Abaixo de 4 ou acima de 20, o valor está saturado.
  - Abaixo de 3,6 mA ou acima de 21 mA: falha do sensor.
  - Entre essas faixas: zona indefinida.
- **Falha de sensor ≠ falha de processo.** Fio rompido (0 mA) ou curto (22 mA) não param a linha, só estragam a medição. Por isso o leitor mostra `—` em vez de um número: converter 0 mA daria −125 bar, lixo com cara de valor. Em dado de produção, isso vira flag de qualidade, não alerta de processo.

**Exercícios**

1. Rode `uv run leitor` e confira a coluna de qualidade da pressão: a corrente em mA aparece ao lado do valor em bar. Faça a conta de cabeça: 12 mA ≈ 250 bar.
2. Rode `uv run simulador --fio-rompido 30` e veja o leitor mostrar `FALHA: CORRENTE BAIXA` por 30 s e depois voltar sozinho. Repita com `--curto 30` e compare: agora a corrente é 22 mA e o diagnóstico é `FALHA: CORRENTE ALTA`. As duas opções não podem ser usadas juntas.
3. Repare que a pressão cai quando a extrusora para (a rosca para de girar) e sobe um pouco quando o cabeçote esfria (material mais viscoso). Provoque uma falha da extrusora e observe.
4. **Faixa que não começa em zero:** mude `faixa_instrumento_min` da pressão para `50` no CSV e rode os dois de novo. O que muda na corrente para a mesma pressão?
5. **Outra convenção de cartão:** CLPs Siemens costumam entregar 4–20 mA como contagem de 0 a 27648, e não em µA. Escreva em `codec.py` uma função `contagem_siemens_para_ma` e um teste para ela. *Feito em 23/11:* `contagem_siemens_para_ma`, o inverso `ma_para_contagem_siemens` (satura em −4864..32511, o under/overrange do cartão) e `registrador_para_int16` (a contagem tem sinal, mas o Modbus entrega uint16). Testes no fim de `tests/test_analogico.py`.
6. Leia `tests/test_analogico.py`: ele cobre escala, saturação, NE43 e os casos de fio rompido e curto.

## Atividades de 23/11: OPC-UA em produção

O simulador agora faz o que muitos CLPs modernos fazem: expõe a mesma memória por Modbus e por OPC-UA. O servidor OPC-UA lê os registradores montados para o Modbus e os decodifica pelo dicionário, então as duas interfaces mostram sempre o mesmo valor. Espaço de endereços: `Objects/LinhaExtrusao01/<tag>`, com NodeId `ns=<i>;s=<tag>` no namespace `urn:mini-smartex:extrusora`.

**O que muda em relação ao Modbus**

| | Modbus | OPC-UA |
|---|---|---|
| O que chega | Registradores de 16 bits crus | `DataValue`: valor já em unidade de engenharia, com tipo (Double, Boolean) |
| Quem sabe endereço, escala e ordem de palavras | O cliente, pelo dicionário | O servidor. O cliente só precisa do NodeId |
| Qualidade | Nenhuma. O leitor deduz pela corrente (NE43) | `StatusCode`, dito pela própria fonte |
| Hora | Nenhuma. O coletor carimba ao ler | `SourceTimestamp` (fonte) e `ServerTimestamp` (servidor) |
| Mudanças | Só por polling | Polling ou subscription (o servidor avisa) |

**StatusCode.** É um inteiro de 32 bits. Os 2 bits mais altos dão a severidade: `00` Good, `01` Uncertain, `10` Bad. O resto é o motivo. O diagnóstico NE43 da pressão vira StatusCode assim:

| Corrente | Diagnóstico NE43 | StatusCode |
|---|---|---|
| 4–20 mA | ok | `Good` |
| 3,8–4 ou 20–20,5 mA | saturado | `UncertainEngineeringUnitsExceeded` |
| 3,6–3,8 ou 20,5–21 mA | indefinido | `UncertainSensorNotAccurate` |
| < 3,6 ou > 21 mA | falha (fio rompido ou curto) | `BadSensorFailure`, com **valor nulo** |
| antes do primeiro passo | — | `BadWaitingForInitialData` |

Com StatusCode Bad, a especificação (Parte 4, §7.7.1) manda o servidor entregar o valor como nulo. O asyncua aplica isso sozinho, e por isso o servidor nem tenta repetir o último valor. Regra para o coletor: **Good** entra normal, **Uncertain** entra com flag de qualidade e **Bad** registra a ocorrência, mas não entra em cálculo.

**SourceTimestamp × ServerTimestamp.** O primeiro é a hora em que a fonte amostrou o valor, no relógio da fonte. O segundo é a hora em que o servidor OPC-UA recebeu ou publicou o valor, no relógio do servidor. Num CLP com servidor embutido, os dois relógios são o mesmo. Num gateway separado, não são. O leitor mostra a diferença na coluna `Δ ms`. Os timestamps trafegam em UTC, e o leitor os exibe no fuso de `tempo.FUSO`.

**Exercícios**

1. Rode `uv run simulador` e, em dois terminais, `uv run leitor` e `uv run leitor-opcua`. Confira que os valores batem e compare o que cada um precisa saber para chegar a eles.
2. Rode `uv run simulador --curto 30` com o `leitor-opcua`. A pressão aparece como `BadSensorFailure`, com valor `—`, e volta a `Good` sozinha. Compare com a coluna de qualidade do leitor Modbus.
3. **Relógio sem NTP:** rode `uv run simulador --desvio-relogio 90`. O `Δ ms` fica em −90000: a fonte está 90 s adiantada. Se o coletor gravasse o SourceTimestamp, as leituras iriam para o futuro, e cruzá-las com outra fonte daria errado. É a hipótese "Relógios" do plano (§7): sem NTP garantido, o coletor carimba a própria hora e guarda o SourceTimestamp numa coluna à parte, para auditoria.
4. Rode `uv run leitor-opcua --assinatura`. Os bits de falha não aparecem a cada segundo: o servidor só notifica quando o valor ou o StatusCode mudam (`DataChangeTrigger StatusValue`). Em 11 tags, quantas notificações chegam por segundo? Compare com o polling, que lê as 11 sempre.
5. Derrube o simulador com o `leitor-opcua --assinatura` rodando. O leitor recebe `BadShutdown` na assinatura, avisa a queda e recria a assinatura quando o simulador volta.
6. **Para pensar:** o dicionário só tinha endereços Modbus (`HR 0–1`). Para o coletor ler OPC-UA de um CLP real, ele precisa de uma coluna de NodeId. Ele seria `ns=<i>;s=...`? E o índice do namespace pode ser fixo? *Resolvido em 23/11,* veja abaixo. (→ P01)

**Resposta do exercício 6: a coluna `endereco_opcua`**

O índice **não pode** ser fixo. Em `ns=2;s=...`, o `2` é só a posição da URI na tabela de namespaces do servidor, e essa posição muda quando o CLP é atualizado, quando entra um namespace novo antes do seu ou quando a leitura passa por um gateway. A URI não muda. Por isso o dicionário guarda o NodeId na forma `nsu=` da especificação:

```
nsu=urn:mini-smartex:extrusora;s=EXT01_TEMP_ZONA1
```

- **`dicionario.py`** lê a coluna e recusa `ns=<número>`, explicando por quê. Também recusa formato inválido e o mesmo nó usado por duas tags.
- **`leitor_opcua.py`** lê a tabela de namespaces a cada conexão (`get_namespace_array`) e troca a URI pelo índice (`resolver_node_id`). Se o dicionário citar uma URI que o servidor não tem, ele para com um erro de configuração em vez de ficar reconectando: reconectar não resolve.
- **`servidor_opcua.py`** cria cada nó exatamente no endereço do dicionário e registra toda URI citada lá. Sem a coluna, vale `nsu=urn:mini-smartex:extrusora;s=<tag>`.

O identificador só é o nome da tag no simulador. Num CLP real, quem define é o fabricante: `nsu=<URI do S7>;s="DB_Extrusora"."TempZona1"` no Siemens S7-1500 (as aspas fazem parte do identificador), `s=MAIN.fTempZona1` no Beckhoff, `i=1042` em servidores com identificador numérico. A `tag` continua sendo a chave estável do pipeline; o NodeId é só o endereço na origem, como o `HR 0–1`.

Para ver na prática: copie o dicionário, troque o endereço da pressão por `nsu=http://exemplo/simatic-s7-opcua;s="DB_Extrusora"."PressaoMassa"` e rode `uv run simulador --dicionario <cópia>` e `uv run leitor-opcua --dicionario <cópia>`. O servidor cria o namespace 3 para essa URI e o leitor acha o nó por ela. Depois rode só o leitor com a cópia, contra o simulador com o dicionário original, e veja o erro de namespace desconhecido.

Os testes ficam em `tests/test_opcua.py`. O último sobe um servidor OPC-UA de verdade numa porta livre e lê dele com um cliente de verdade.

**Segurança.** O servidor roda sem criptografia nem login (`NoSecurity`), só para estudo, e o asyncua avisa disso no log. Na rede OT de verdade, use `Basic256Sha256` com certificados.

## Observação sobre o pymodbus

O código do servidor segue a API documentada do pymodbus 3.16. Em 23/11, o simulador rodou com o pymodbus real e o leitor Modbus leu dele normalmente. Se algo falhar depois de uma atualização do pymodbus, o ponto a olhar é `criar_dispositivo()` e a chamada `server.async_setValues` em `simulador.py`.

## Atividades de 24/11: coletor v1 (asyncio produtor/consumidor)

O `leitor` lê e imprime na mesma volta do loop. Se imprimir (ou, no futuro, gravar no banco) demorar, a próxima leitura do CLP atrasa. O `coletor` separa as duas coisas com uma fila:

```
┌──────────┐   asyncio.Queue   ┌────────────┐
│ produtor │ ────────────────► │ consumidor │ ──► dados/leituras-AAAA-MM-DDTHH-MM-SS.jsonl
│ (Modbus) │   (com limite)    │ (em lotes) │     (no P1: RabbitMQ)
└──────────┘                   └────────────┘
```

```bash
uv run simulador                  # terminal 1
uv run coletor                    # terminal 2: grava em ./dados (Ctrl+C para parar)
uv run coletor --duracao 30       # roda 30 s e sai sozinho
```

Cada linha do JSONL é uma leitura no formato **longo**, o mesmo da tabela `leitura` do guia do dicionário:

```json
{"id": "EXT01_TEMP_ZONA1@2026-12-01T18:39:32.604421-03:00", "ts": "2026-12-01T18:39:32.604421-03:00", "tag": "EXT01_TEMP_ZONA1", "valor": 170.34, "qualidade": "Good", "status": null}
```

**Decisões de projeto (e por quê)**

| Decisão | Por quê |
|---|---|
| Produtor e consumidor em tarefas separadas, ligados por `asyncio.Queue` | O ritmo de leitura do CLP não depende da velocidade do destino |
| Fila **com limite** (`--fila`, padrão 1000) e `put_nowait` | Se o destino parar, a memória não cresce até travar. O produtor descarta e conta (`descartadas`). Não perder nada é o tema do store-and-forward (26/11) |
| Gravação em **lotes** (`--lote`, padrão 50, ou o que chegar em 1 s) | Gravar uma leitura por vez é caro, seja em disco, fila ou banco |
| Ritmo de **taxa fixa** | Com `sleep(1)` depois de cada leitura, a volta dura 1 s + o tempo da leitura, e o horário escorrega ao longo do dia. Aqui a próxima varredura é marcada a partir da anterior |
| `asyncio.timeout` em cada leitura (2 s) | Uma leitura travada não pode segurar o coletor para sempre |
| Gravação em disco com `asyncio.to_thread` | Escrever em arquivo bloqueia. Numa thread, o loop do asyncio continua livre |
| **Parada limpa**: para de ler → esvazia a fila → fecha o destino | No Ctrl+C, o que já foi lido é gravado antes de sair |
| Qualidade com os nomes do OPC-UA (`Good`, `Uncertain`, `Bad` + motivo) | Leituras Modbus e OPC-UA chegam ao banco no mesmo formato. O diagnóstico NE43 da pressão vira `BadSensorFailure` |
| `id` = `tag@timestamp` | Identifica cada leitura de forma única. É a base para gravar sem duplicar no store-and-forward e no banco |

**Exercícios**

1. Rode `uv run simulador` e `uv run coletor --duracao 20`. No fim, o resumo deve fechar a conta: as leituras gravadas devem ser iguais a varreduras × 11 tags. Confira com `wc -l dados/*.jsonl` no Git Bash.
2. Rode `uv run simulador --curto 30` com o coletor. Procure as linhas da pressão com `"qualidade": "Bad"` e `"valor": null`.
3. **Derrube o simulador** com o coletor rodando e suba de novo. Repare nas "falhas de leitura" no log e no resumo, e no buraco de horário no JSONL. A reconexão ainda é de intervalo fixo: o backoff exponencial é o tema de 25/11.
4. **Destino lento:** em `DestinoJsonl.gravar`, acrescente `await asyncio.sleep(2)` e rode com `--fila 50 --lote 10`. Veja o aviso "Fila cheia" e o total de descartadas no resumo, e confirme que as varreduras continuaram no ritmo. Depois desfaça a mudança.
5. **Ritmo fixo × `sleep` simples:** troque o fim de `produzir` por um `await asyncio.sleep(intervalo)` e compare quantas varreduras saem em 60 s, com o simulador rodando. Depois desfaça.
6. Leia `tests/test_coletor.py`: os testes cobrem lotes, parada limpa, falha de leitura, destino lento e ritmo, todos sem rede.
7. **Para pensar:** o `ts` é a hora do coletor. E se o coletor ficar 10 minutos sem conseguir gravar? A resposta é o store-and-forward (26/11). (→ P02)

**Resultados (02/12)**, medidos nos arquivos de `dados/`:

| Exercício | Resultado |
|---|---|
| 1. Conta fechada | 20 varreduras × 11 tags = 220 linhas, 220 `id` únicos, intervalo médio de 1,0004 s |
| 2. Curto na pressão | 27 linhas `Bad`/`BadSensorFailure` com `valor` nulo, só em `EXT01_PRESSAO_MASSA` |
| 3. Simulador derrubado | Um buraco de 29 s no JSONL e nenhuma varredura duplicada na volta. Com backoff (25/11), a volta deve continuar rápida sem martelar o CLP |
| 4. Destino lento | Gravadas 660 de cerca de 1.330 leituras em 121 s. O destino dava conta de ~5 leituras/s contra 11/s lidas, e o resto foi descartado |
| 5. `sleep` simples | Intervalo médio de 1,0095 s contra 1,0004 s da taxa fixa: perto de 0,9 % a menos, ou cerca de 800 varreduras perdidas por dia |

Dois pontos para levar adiante:
- **No exercício 4 sobraram varreduras incompletas** (2 ou 10 tags em vez de 11): o descarte é por leitura, então a fila enche no meio de uma varredura. Para análise isso atrapalha, porque um "retrato" da máquina fica pela metade. Alternativas: descartar a varredura inteira ou, melhor, não descartar e guardar em disco (store-and-forward, 26/11). (→ P03)
- **Um arquivo por execução:** `DestinoJsonl` passou a nomear o arquivo pela hora da primeira leitura (`leituras-AAAA-MM-DDTHH-MM-SS.jsonl`), com arquivo novo na virada do dia. Execuções diferentes não se misturam, e os testes cobrem os dois casos.

## Atividades de 25/11: resiliência (backoff com jitter e conexão zumbi)

Até o 24/11, o coletor reconectava num intervalo fixo e **bloqueava o produtor** enquanto tentava. Agora a política fica em `resiliencia.py` e no `LeitorModbus` do `coletor.py`:

```bash
uv run simulador                                        # terminal 1
uv run coletor                                          # terminal 2 (padrão: 1 s a 30 s, jitter 0,5)
uv run coletor --reconexao-min 1 --reconexao-max 30 --jitter 0.5
```

**Decisões de projeto (e por quê)**

| Decisão | Por quê |
|---|---|
| **Backoff exponencial com teto**: 1, 2, 4, 8, 16, 30, 30... s | Tenta rápido numa queda curta e não martela o CLP numa queda longa. O teto limita o atraso para perceber que o CLP voltou |
| **Jitter**: cada espera é sorteada entre 50 % e 100 % do valor (`--jitter 0.5`) | Quando vários coletores perdem a conexão juntos (switch, CLP reiniciado), sem jitter todos voltam no mesmo instante, em ondas. `--jitter 1` é o *full jitter* (de 0 ao valor) |
| O `Reconectador` **não bloqueia**: fora da hora, devolve "sem leitura" na hora; na hora, a conexão roda em segundo plano e o produtor espera no máximo 50 ms por ela | O produtor continua no ritmo, e cada horário perdido fica contado em `falhas_leitura`. Uma conexão recusada pode levar o timeout inteiro (~2 s no Windows): esperando por ela, o produtor perderia horários. No log, a retomada aparece com o tempo que ficou fora |
| A reconexão automática do pymodbus fica **desligada** (`reconnect_delay=0`, `retries=0`) | O pymodbus 3.16 já reconecta sozinho em segundo plano (exponencial, sem jitter) e repete cada requisição 3 vezes. Duas políticas disputando a mesma conexão confundem: quem reconectou? Quantas vezes? A política fica num lugar só, com log e contadores |
| **Conexão zumbi**: 3 falhas de comunicação seguidas com a conexão "aberta" → fecha e reconecta | Um switch ou firewall no caminho pode derrubar a sessão sem avisar. O socket parece aberto, e todas as leituras dão timeout para sempre |
| Resposta de **erro do CLP** (ex.: endereço inválido) não conta como zumbi | O CLP respondeu, então reconectar não resolve. É erro de configuração (dicionário), não de rede |
| **Varreduras puladas** no resumo | Enquanto uma leitura espera o timeout, os horários seguintes passam. Antes eles sumiam da conta. Agora: varreduras + falhas + puladas ≈ duração ÷ intervalo |

O resumo do fim mostra tudo:

```
Resumo: 8 varreduras, 3 falhas de leitura, 9 varreduras puladas, 0 leituras descartadas
Conexão: 1 reconexões, 0 tentativas falhas, 1 conexões zumbis fechadas
```

**Status periódico:** em produção, o coletor quase nunca é encerrado, então os contadores também saem no log a cada 60 s (`--status`, `0` desliga). Cada linha traz só o que aconteceu no período, inclusive reconexões e zumbis, e depois as encaminhadas do buffer e as inseridas e repetidas no Postgres. O total desde a partida fica no "Resumo" do encerramento: num coletor que roda por dias, ele perde sentido rápido. Já a ocupação da fila, os pendentes do buffer e o "CLP fora há X s" são o **estado de agora**, não contagens:

```
Status (últimos 60 s): 0 varreduras, 58 falhas, 3 puladas, 0 descartadas | fila 0/1000 | CLP fora há 47 s (5 tentativa(s) falha(s), próxima em 12 s)
```

`0 varreduras` num período já indica problema, e a fila enchendo avisa do destino lento antes de começarem os descartes. Nos exercícios, use `--status 5`.

**Exercícios**

1. **Queda longa:** com o coletor rodando, derrube o simulador por uns 60 s e suba de novo. No log, anote as esperas sorteadas e quanto tempo passou entre o simulador voltar e a mensagem "Conexão restabelecida". Esse atraso de retomada pode chegar ao teto.
2. **Teto:** repita o exercício 1 com `--reconexao-max 5` e com `--reconexao-max 60`. Compare o atraso de retomada e o número de tentativas no log. Qual valor você proporia para a planta, e o que perguntaria ao time de automação antes de decidir? (→ P04)
3. **Jitter:** rode dois coletores ao mesmo tempo (dois terminais, `--saida dados1` e `--saida dados2`), derrube o simulador e compare os horários das tentativas. Depois repita com `--jitter 0` nos dois. Com jitter, as tentativas se espalham; sem jitter, saem juntas.
4. **Conexão zumbi:** com o coletor rodando, abra o Monitor de Recursos do Windows (`resmon`), ache o processo Python do simulador na aba CPU, clique com o botão direito e escolha "Suspender processo". A conexão continua aberta, mas ninguém responde. Veja as 3 falhas seguidas e o fechamento forçado, depois retome o processo. Repare num detalhe: com o simulador suspenso, a reconexão "funciona", porque o Windows aceita a conexão na fila do socket mesmo sem o processo rodar. As leituras voltam a dar timeout e o ciclo se repete sem o backoff crescer. Como você mudaria o `Reconectador` para só considerar a conexão de volta depois da primeira **leitura** bem-sucedida? (→ P08)
5. **A conta fecha:** num teste de 60 s com uma queda no meio, confira se varreduras + falhas de leitura + varreduras puladas ficam perto de 60.
6. Leia `tests/test_resiliencia.py`. O relógio, o sorteio e o cliente Modbus são falsos, então o teste do backoff roda em milissegundos e dá sempre o mesmo resultado.
7. **Para pensar:** durante uma queda, o JSONL fica com um **buraco** de horário. A alternativa é gravar, para cada horário perdido, uma linha `Bad` com motivo `BadNoCommunication` (o nome vem do OPC-UA). Qual das duas facilita mais calcular "% de dados válidos por hora" (P1, qualidade)? E qual gasta menos espaço? (→ P05)
8. **Opcional:** o `leitor` (19/11) ainda usa o cliente pymodbus com a reconexão automática ligada **e** o laço próprio de reconexão. Troque-o para usar o `Reconectador`. (→ P07)

**Resultados (02/12)**, medidos nos JSONL de `dados/`, `dados1/` e `dados2/` (esperas, tentativas e zumbis só aparecem no log):

| Exercício | Resultado |
|---|---|
| 1 e 2. Queda de ~60 s, com tetos diferentes | Três execuções com buracos de 64, 62,5 e 62 s |
| 3. Jitter, dois coletores | **Com jitter**, os dois caíram juntos, mas voltaram com 18 s e 30 s de diferença (17:55:09 × 17:55:27 e 17:57:49 × 17:58:19). **Sem jitter**, voltaram no mesmo instante, com 0,2 s de diferença (18:00:28) |
| 4. Conexão zumbi | Buraco de 35 s na execução das 18:05, compatível com o simulador suspenso |
| 5. A conta fecha | Teste de 58 s, já com a conexão em segundo plano: 46 varreduras e um buraco de 14 s, ou seja, cerca de 60 horários |

O exercício 3 mostra os dois lados do jitter. Ele espalha as tentativas, que é o objetivo, mas um dos coletores ficou até 30 s a mais sem dados depois de o simulador voltar. O custo do jitter é o atraso de retomada, limitado pelo teto. (→ P06)

## Atividades de 26/11: store-and-forward (buffer local em SQLite)

Até 25/11, se o destino caísse ou ficasse lento, a fila em memória enchia e as leituras eram **descartadas**. Agora, por padrão, o coletor passa as leituras por um **buffer local em SQLite** antes do destino:

```
produtor → fila em memória → consumidor → BUFFER (buffer/coletor.sqlite)
                                              │
                                encaminhador ─┘→ destino (JSONL hoje; RabbitMQ no P1)
```

```bash
uv run simulador                               # terminal 1
uv run coletor --status 5                      # terminal 2: com buffer (padrão)
uv run coletor --status 5 --destino-fora-se FORA   # o destino "cai" enquanto o arquivo FORA existir
uv run coletor --sem-buffer                    # como em 25/11, para comparar
uv run conferir                                # confere os JSONL de ./dados (novo)
```

No Git Bash, `touch FORA` derruba o destino e `rm FORA` traz de volta. O `conferir` mostra leituras, varreduras, **duplicadas**, **fora de ordem**, **buracos** e qualidade de cada arquivo. É a conferência que fizemos à mão nos exercícios anteriores.

**Decisões de projeto (e por quê)**

| Decisão | Por quê |
|---|---|
| O consumidor grava no **disco local**; uma tarefa separada (o **encaminhador**) envia ao destino | O disco local está sempre lá. Se o destino cair, a fila em memória não enche e nada é descartado (resolve a P03) |
| **SQLite** em modo WAL, `synchronous=NORMAL` | Arquivo único, transacional e já vem com o Python. Sobrevive à queda do processo; numa queda de energia, pode perder só a última transação |
| O encaminhador lê **na ordem de chegada** e só apaga do buffer **depois** de o destino aceitar | Se o processo morrer entre "o destino gravou" e "o buffer apagou", o lote é reenviado. A entrega é **pelo menos uma vez**: o destino precisa descartar a repetição pelo `id` (no Postgres, `ON CONFLICT DO NOTHING`) |
| `id` único no buffer (`INSERT OR IGNORE`) | A mesma leitura não entra duas vezes no buffer |
| Destino fora → o mesmo `Backoff` de 25/11 | Não martela um destino caído; os parâmetros são os mesmos do CLP (`--reconexao-min/max`, `--jitter`) |
| O buffer **sobrevive a um reinício** | Na próxima execução, o encaminhador envia primeiro o que ficou ("Buffer com N leituras de uma execução anterior") |
| Limite de 1 milhão de leituras (`--buffer-max`, ~1 dia de 11 tags a 1 s), descartando as **mais antigas** | O disco do coletor é finito. O limite certo depende de quanto tempo o destino pode ficar fora (→ P09) |
| Na parada, até 5 s para esvaziar o buffer, **mesmo com o destino fora** | O destino pode voltar dentro do prazo. O que não sair fica no disco para a próxima execução |
| Sem buffer (`--sem-buffer`), um lote recusado pelo destino aparece como **perdidas** no resumo | Antes, a exceção matava o consumidor em silêncio, e a fila enchia sem aviso |

A linha de status ganhou o buffer:

```
Status (últimos 5 s): 5 varreduras, 0 falhas, 0 puladas, 0 descartadas | fila 0/1000 | CLP conectado (0 reconexões, 0 zumbis) | buffer 132 pendentes, 33 encaminhadas (destino fora)
```

**Exercícios**

1. **Destino fora:** rode o simulador e `uv run coletor --status 5 --destino-fora-se FORA`. Com ele rodando, `touch FORA`, espere uns 30 s e `rm FORA`. Acompanhe o buffer crescer e esvaziar na linha de status. Depois rode `uv run conferir`: o arquivo deve ter **0 buracos** e **0 duplicadas**.
2. **Sem buffer:** repita o exercício 1 com `--sem-buffer`. Compare as "perdidas" no resumo e os buracos no `conferir`.
3. **Reinício:** `touch FORA`, rode o coletor por 20 s e pare com Ctrl+C. Ele espera até 5 s e avisa quantas leituras "ficaram no buffer". Faça `rm FORA` e rode de novo: a primeira linha do log mostra o que veio da execução anterior. No `conferir`, o único buraco deve ser o intervalo entre as duas execuções.
4. **Queda sem parada limpa.** Simula o coletor morrendo de repente (queda de energia, travamento, processo encerrado pelo sistema). Ao contrário do Ctrl+C, nenhum código de saída roda: o coletor não espera o buffer esvaziar e não escreve o resumo.

   1. **Prepare:** com o simulador rodando, deixe o destino fora e comece com o buffer vazio. Confira que não há outro coletor rodando.
   2. **Colete:** rode o coletor com a linha de status ligada e espere uns 20 s, até ver o buffer crescendo.
   3. **Derrube à força:** encerre o processo do coletor de forma forçada, sem dar chance de ele reagir, e anote a hora exata. O log deve parar no meio, sem o resumo final.
   4. **Veja o que sobreviveu:** antes de rodar de novo, olhe no buffer quantas leituras ficaram e o horário da última.
   5. **Retome:** traga o destino de volta e rode o coletor de novo. Ele deve começar encaminhando o que ficou da execução anterior.
   6. **Confira:** verifique os arquivos de saída. O esperado é nenhuma duplicada, nada fora de ordem e um único buraco, entre a última leitura que sobreviveu e o reinício.

   **O que foi perdido?** Compare a hora da queda com a última leitura que estava no buffer. O que foi lido nesse intervalo ainda estava em memória (na fila ou no lote do consumidor) e se perdeu: menos de ~1 s, no máximo uma ou duas varreduras. Tudo o que chegou ao disco sobreviveu. O buraco nos arquivos, sozinho, não separa "perdido na queda" de "coletor parado": só a comparação dos horários mostra.
5. **Olhe dentro do buffer:** com o destino fora, abra `buffer/coletor.sqlite` no DBeaver (conexão SQLite) e rode `SELECT COUNT(*), MIN(seq), MAX(seq) FROM pendente;` algumas vezes. Veja também a coluna `dado`: é o mesmo JSON do arquivo final.
6. **Destino lento, de novo:** repita o exercício 4 de 24/11 (`await asyncio.sleep(2)` em `DestinoJsonl.gravar`, `--fila 50 --lote 10`), agora com o buffer. Compare as descartadas e o tamanho do buffer. Depois desfaça.
7. Leia `tests/test_buffer_local.py`, principalmente `test_pelo_menos_uma_vez_pode_duplicar`: o destino grava, a confirmação se perde, e o lote chega duas vezes com o mesmo `id`.
8. **Para pensar:** quanto tempo de destino fora o buffer precisa aguentar? E, ao encher, é melhor descartar as leituras mais antigas (como hoje) ou as mais novas? (→ P09)

**Resultados (03/12)**, medidos com o `conferir` nos arquivos de `dados/` (de 02/12 22:25 a 03/12 09:54):

| Exercício | Resultado |
|---|---|
| 1. Destino fora, com buffer | Execuções de 50 s, 184 s e 70 s com **0 buracos, 0 duplicadas e 0 fora de ordem**: a queda do destino não deixou marca no dado |
| 2. Sem buffer | Buracos de 43 s e 21 s (22:35 e 22:37): as leituras recusadas pelo destino se perderam |
| 3 e 4. Reinício, com parada limpa e à força | O arquivo `leituras-2026-12-03T09-04-31.jsonl` junta **três execuções** (09:04:31–09:04:59, 09:24:00–09:24:22 e 09:35:38–09:44:32): cada uma começou enviando o que tinha ficado no buffer. Os únicos buracos são os intervalos entre as execuções, todas as varreduras têm as 11 tags e não há duplicadas |
| 6. Destino lento, com buffer | Execução de 60 s (09:53:10) sem descartes nem buracos. Duas leituras da última varredura ficaram no buffer e saíram na execução seguinte, num arquivo próprio |
| Buffer no fim | Vazio (0 pendentes) |

Dois comportamentos que valem anotar:
- **O backlog vai para o arquivo da primeira leitura enviada.** O `DestinoJsonl` nomeia o arquivo pela primeira leitura que recebe. Na volta, essa leitura é o atraso da execução anterior, então as execuções encadeadas caem no mesmo arquivo. É o esperado: o arquivo reflete o horário da coleta, não o do envio.
- **Uma varredura pode chegar dividida.** A varredura das 09:54:10 chegou com 9 tags num arquivo e 2 no seguinte, porque o lote do buffer não respeita a fronteira da varredura. Nada se perdeu (as 11 estão lá), mas quem consome não pode supor que uma varredura chega inteira de uma vez. No banco (P1), isso não importa: cada leitura é uma linha com o seu `ts`.

## Atividades de 30/11: série temporal no PostgreSQL

As leituras agora podem ir para uma tabela no Postgres, em vez dos arquivos JSONL. O banco roda em Docker, com a imagem do TimescaleDB, que traz o Postgres 17 e a extensão do Timescale (só vamos usar a extensão em 01/12).

```
produtor → fila → consumidor → buffer (SQLite) → encaminhador → Postgres (smartex.leitura)
```

| Arquivo | O que é |
|---|---|
| `docker-compose.yaml` | Sobe o banco na porta **5433** (a 5432 é do Postgres do Airflow) |
| `sql/001_schema.sql` | Schema `smartex`: tabelas `tag` e `leitura`, índice BRIN e a view `leitura_larga`. Roda sozinho na primeira subida |
| `src/mini_smartex/banco.py` | `DestinoPostgres` (usado pelo coletor) e o comando `importar` |
| `consultas/30-11-serie-temporal.sql` | 10 consultas de série temporal para os exercícios |

**Subir o banco** (no WSL, dentro da pasta do projeto):

```bash
cd "/mnt/c/Users/harisson_maia/MPT - SMARTEX/workspaces/python/mini-smartex"
docker compose up -d
docker compose ps          # espere o "healthy"
```

**No Windows** (Git Bash, na mesma pasta):

```bash
uv sync                                        # instala o psycopg (driver do Postgres)
uv run importar dados dados1 dados2            # carrega os JSONL antigos no banco
uv run coletor --destino postgres --status 5   # coletor gravando no banco (via buffer)
```

No DBeaver, crie uma conexão PostgreSQL com `localhost:5433`, banco `smartex`, usuário `smartex` e senha `smartex`.

Se o `uv sync` falhar no `psycopg-binary` por falta de pacote pronto para o Python 3.15, fixe o projeto no 3.14 com `uv python pin 3.14` e rode `uv sync` de novo. O `requires-python` (>= 3.13) já aceita.

**Decisões de projeto (e por quê)**

| Decisão | Por quê |
|---|---|
| Tabela no formato **longo**: `(ts, tag, valor, qualidade, status, ts_fonte, recebido_em)` | Uma tag nova é só uma linha a mais, sem mudar a tabela. Cada leitura carrega a própria qualidade. É o mesmo formato do JSONL e o que o TimescaleDB espera |
| O formato **largo** (uma coluna por tag) existe só como **view** (`smartex.leitura_larga`) | Bom para olhar e para o pandas, ruim para guardar: cada tag nova muda a tabela, e a qualidade de cada valor não cabe numa linha só |
| Chave primária `(tag, ts)`, a mesma do `id` do coletor; gravação com `ON CONFLICT (tag, ts) DO NOTHING` | Fecha a garantia "pelo menos uma vez" do store-and-forward (D13): o reenvio é contado como **repetida** e ignorado, sem erro |
| Um `INSERT ... SELECT FROM unnest(arrays)` por lote | Uma ida ao banco por lote, em vez de uma por leitura, e o `rowcount` diz exatamente quantas entraram. O `COPY`, ainda mais rápido, fica para 08/12 |
| Bits (falhas, emergência) viram 0/1 na coluna `valor` | No formato longo, todas as tags dividem a coluna `valor`, que é numérica |
| `recebido_em` (padrão `now()`) | Mede o atraso entre a coleta e a gravação: é como se vê o "dado atrasado" da P02 |
| Índice **BRIN** em `ts`, além da chave primária | A chave serve para "uma tag num período"; o BRIN serve para "todas as tags num período" e ocupa quase nada (24 kB contra 6 MB da chave, com 78 mil linhas) |
| Tags no banco são uma **cópia** do dicionário: o coletor faz upsert ao conectar | O dicionário continua sendo a fonte única (D01); a chave estrangeira `leitura.tag → tag.tag` barra tag desconhecida |
| `ALTER DATABASE ... SET timezone = 'America/Sao_Paulo'` | O banco guarda o instante (`timestamptz`); o fuso só muda a exibição, como o `tempo.FUSO` (D02) |
| No Windows, o coletor com `--destino postgres` e o `importar` usam o `SelectorEventLoop` | O psycopg assíncrono não funciona com o loop padrão do asyncio no Windows (Proactor) |

**O que conferi aqui:** subi um Postgres 16 de verdade, rodei o schema duas vezes (é idempotente) e carreguei 2 horas de leituras sintéticas do simulador, com um buraco de 60 s e um curto de 30 s na pressão. As 10 consultas rodaram. Reenviar um lote já gravado deu `INSERT 0 0`. Com as 78.540 linhas, a tabela com índices ficou em **165 bytes por linha**.

**Exercícios**

1. **Suba o banco** e conecte o DBeaver. Abra `smartex.tag`: ela fica vazia até o primeiro `importar` ou coletor.
2. **Importe o histórico:** `uv run importar dados dados1 dados2`. Anote as inseridas de cada arquivo. Rode **de novo**: tudo deve sair como repetidas, porque o `importar` é idempotente. Isso é um *backfill* seguro.
3. **Coletor no banco:** com o simulador rodando, `uv run coletor --destino postgres --status 5`. Acompanhe "inseridas" na linha de status e rode as consultas 1 e 2 de `consultas/30-11-serie-temporal.sql`.
4. **O banco cai de verdade:** com o coletor rodando, `docker compose stop banco` no WSL, espere uns 30 s e `docker compose start banco`. O buffer guarda e reenvia, sem precisar do arquivo `FORA`. Depois rode a consulta 5 (buracos) e a 6 (atraso de chegada): o que mostram para o período da queda?
5. **Completude e qualidade:** rode a consulta 4. Simule um curto (`uv run simulador --curto 30`) e um buraco (derrube o simulador por 30 s) e veja como cada um aparece: o curto baixa o `pct_good`, o buraco baixa o `pct_completo`. Isso ajuda a responder a P05.
6. **Fuso:** rode a consulta 8, depois `SET timezone = 'UTC';` e rode de novo. A hora mostrada muda, o instante não. Volte com `RESET timezone;`.
7. **Espaço e plano:** rode a consulta 9 para ver quanto os seus dados ocupam hoje. Depois, com uns 10 a 15 minutos de coleta no banco, rode a 9b: ela mede o espaço por minuto e projeta quanto ocupa um dia (11 tags a 1 s = 950 mil linhas) e um ano, sem precisar coletar um dia inteiro. Depois rode a consulta 10 e compare os dois planos. Guarde os números: em 01/12 a compressão do TimescaleDB vai reduzir isso. (→ P11)
8. **Para pensar:** no dicionário de dados, três variáveis vêm do FINDER: `FIN_LOTE_ID` e `FIN_PRODUTO` (texto) e `FIN_CONSUMO_KG` (número), todas registradas **uma vez por lote**, e não a cada segundo como as do CLP. A "tabela lote" que aparece na coluna `endereco` dessas linhas é a **origem**, no sistema FINDER do cliente; no nosso banco ainda não existe lugar para esses dados. Eles caberiam na nossa tabela `smartex.leitura`, cuja coluna `valor` é numérica (`double precision`)? Se não, onde guardá-los, e como ligá-los às leituras do CLP que aconteceram durante cada lote? (→ P10)

**Resultados (03/12)**, medidos no banco com uma consulta de resumo por dia:

| Dia | Linhas | Tags | Primeira | Última | Não Good | Maior atraso (`recebido_em − ts`) | Buracos (por tag) |
|---|---|---|---|---|---|---|---|
| 02/12 | 13.761 | 11 | 14:58:11 | 22:38:30 | 27 | 1 dia 05:48 | 931 |
| 03/12 | 29.018 | 11 | 08:50:36 | 21:28:15 | 49 | 11:55 | 110 |

- **Importar (exercício 2):** as 13.761 linhas de 02/12 são **exatamente** as leituras distintas dos JSONL desse dia, e as 27 "não Good" são o curto do exercício 2 de 24/11. O maior atraso de 1 dia e 5 h é a marca do *backfill*: dado de ontem gravado hoje. Como a chave é `(tag, ts)`, importar de novo não muda a contagem.
- **Coletor no banco (exercícios 3 a 5):** em 03/12, 8.283 linhas vieram dos JSONL da manhã, e as outras **20.735** (cerca de 31 minutos de coleta) chegaram pelo coletor com `--destino postgres`. As 49 "não Good" são todas dessas execuções, já que os JSONL do dia eram 100 % Good: é o curto do exercício 5.
- **Buracos:** a contagem é por tag, então 110 = 10 intervalos sem leitura × 11 tags, somando os intervalos entre as execuções e a queda do simulador no exercício 5. A queda do **banco** (exercício 4) não abre buraco: o buffer guarda e reenvia, e ela aparece só como atraso de chegada.

## Atividades de 01/12: TimescaleDB

A tabela `smartex.leitura` vira uma **hypertable**, e o banco passa a cuidar sozinho de três tarefas do dia a dia de uma série temporal: comprimir o que é antigo, manter um resumo por minuto e apagar o bruto depois de um prazo. O coletor e o `importar` não mudam: para quem grava e consulta, a tabela continua se chamando `smartex.leitura`.

| Arquivo | O que é |
|---|---|
| `sql/002_timescale.sql` | Hypertable, columnstore, agregado contínuo `smartex.leitura_minuto` e retenção. Num banco novo roda sozinho; no seu, roda uma vez à mão (abaixo) |
| `consultas/01-12-timescale.sql` | 10 consultas: chunks, exclusão de chunks, `time_bucket` com fuso, agregado por minuto, `time_bucket_gapfill`, espaço, conversão para o columnstore e os jobs |

**Aplicar no seu banco** (pare o coletor antes: a conversão trava a tabela enquanto move as linhas). No WSL, na pasta do projeto:

```bash
docker compose exec -T banco psql -U smartex -d smartex -v ON_ERROR_STOP=1 < sql/002_timescale.sql
```

O script pode rodar de novo sem estragar nada: cada passo confere se já foi feito.

**Atenção:** aqui não há TimescaleDB, então este script **não foi testado** por mim. A sintaxe segue a documentação atual (versão 2.18 ou mais nova: `by_range`, `enable_columnstore`, `add_columnstore_policy`). Se algum passo der erro, o `ON_ERROR_STOP` para ali: me mande a mensagem.

**Decisões de projeto (e por quê)**

| Decisão | Por quê |
|---|---|
| **Hypertable** com chunks de **1 dia** | Consulta com filtro de tempo só lê os chunks do período, e apagar um dia antigo vira um `DROP` de chunk, instantâneo. Com ~150 MB/dia de bruto (P11), um chunk por dia tem bom tamanho. O dia do chunk é em **UTC** (das 21h às 21h em Brasília): chunk é divisão de armazenamento, e o dia de produção vem do `time_bucket` com fuso (consulta 4). A retenção e a compressão, que trabalham por chunk inteiro, também viram às 21h locais |
| **Columnstore** com `segmentby = tag` e `orderby = ts DESC` | Leituras de uma mesma tag ficam juntas e em ordem de tempo; valores vizinhos parecidos comprimem muito. As consultas quase sempre filtram por tag |
| Converter para columnstore depois de **1 dia** | Curto de propósito, para ver funcionando amanhã. Em produção, ~7 dias: o dado recente, que ainda recebe atrasos do buffer, fica no formato de linhas, mais rápido para gravar |
| **Agregado contínuo** `leitura_minuto`: média, mínimo e máximo só de leituras Good, mais as contagens de leituras e de Good | É o "resumo por minuto" que painéis e relatórios usam; as contagens dão completude (60 por minuto) e qualidade sem voltar ao bruto |
| **Tempo real** ligado (`materialized_only = false`) | O minuto atual aparece na consulta, lido do bruto, sem esperar a próxima atualização |
| Atualização a cada 5 min, na janela de **2 dias** até 1 min atrás | A janela precisa cobrir o maior atraso do buffer (D14). Dado mais atrasado que isso só entra no agregado com uma atualização manual (→ P12) |
| **Retenção** do bruto em 90 dias; o agregado por minuto fica | Provisória até a P11. A janela de atualização (2 dias) fica bem dentro da retenção, para a atualização não "ver" um bruto apagado e apagar os minutos dele |

**Exercícios**

1. **Aplique o script** e rode a consulta 1 de `consultas/01-12-timescale.sql`. Aparece um chunk para cada dia **em UTC** com leituras. Em Brasília, cada chunk vai das 21:00 de um dia às 21:00 do seguinte (meia-noite UTC), e é assim que `range_start` e `range_end` aparecem. Por isso, uma coleta depois das 21h locais já abre o chunk do dia seguinte, e pode haver mais chunks do que os dias em que você coletou. Em 04/12, por exemplo, apareceram três chunks para coletas de 02/12 e 03/12, porque houve coleta depois das 21h de 03/12.
2. **Exclusão de chunks:** rode a consulta 2 (`EXPLAIN ANALYZE` dos últimos 10 minutos) e conte quantos chunks aparecem no plano: o esperado é um, o do dia UTC atual. Entre 21:00 e 21:10 locais aparecem dois, porque os 10 minutos atravessam a virada do chunk. Compare com a consulta 10 de 30/11, que ainda era a tabela comum.
3. **Dia local × dia UTC:** rode a consulta 4. Por que algumas leituras do fim do dia 02/12 caem no "dia" 03/12 em UTC? Para relatórios por dia e por turno, qual dos dois usar?
4. **Agregado por minuto:** com o coletor gravando no banco (`uv run coletor --destino postgres`), rode a consulta 5 algumas vezes. O minuto atual aparece e vai crescendo até 60 leituras. Depois rode a média por minuto de 30/11 (consulta 2) no bruto e compare o tempo das duas.
5. **Buracos como linhas:** derrube o simulador por uns 2 minutos e rode a consulta 6. Os minutos sem dado aparecem com `media` nula e `leituras` 0, e o `locf` repete o último valor. Qual das duas colunas você mostraria num painel? Isso ajuda a responder a P05.
6. **Compressão:** anote o espaço na consulta 7, rode o bloco 8 (converte os chunks de dias anteriores) e rode a 1 e a 7 de novo. Quanto o chunk mais antigo encolheu (lembre que ele é um dia UTC, das 21h às 21h)? Use o número na P11.
7. **Jobs:** rode a consulta 9. Devem aparecer três jobs (columnstore, atualização do agregado e retenção), com o último status e a próxima execução de cada um.
8. **Para pensar:** o buffer do coletor pode segurar dado por mais de 2 dias se o banco ficar fora num feriado longo. Como garantir que esses minutos entrem no agregado quando o dado chegar? (→ P12)

**Resultados (04/12)**

| Exercício | Resultado |
|---|---|
| 1. Script aplicado | Rodou sem erro no banco com os dados de 02/12 e 03/12: três chunks, porque os chunks são dias em UTC (das 21h às 21h em Brasília) |
| 6. Compressão | A hypertable foi de **6.744 kB** para **4.536 kB** depois de converter os chunks antigos (consulta 8): **−33 %**, ou 2,2 MB a menos |

Por que "só" 33 %:
- **Pouco dado por chunk.** São ~43 mil linhas divididas em três chunks, e cada chunk tem um custo fixo (índices, metadados do columnstore, páginas de 8 kB) que pesa muito quando ele é pequeno. Um chunk de um dia inteiro (950 mil linhas) comprime bem mais.
- **Nem tudo foi convertido.** O chunk mais recente (desde as 21h de ontem) continua no formato de linhas, porque o bloco 8 só converte os chunks que terminam antes do começo de hoje.

Para medir a taxa real de compressão, compare **o mesmo chunk** antes e depois na segunda parte da consulta 7, de preferência com um dia completo de coleta. Esse número fecha a conta da P11.
