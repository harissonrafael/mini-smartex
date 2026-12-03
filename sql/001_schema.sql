-- Série temporal do mini-SMARTEX no PostgreSQL (atividade de 30/11).
--
-- Roda sozinho na primeira subida do container (pasta montada em
-- /docker-entrypoint-initdb.d). Para recriar do zero:
--     docker compose down -v && docker compose up -d
--
-- Formato LONGO: uma linha por tag por instante, o mesmo das linhas do JSONL.
-- A tabela de tags é a parte do dicionário de dados que o banco precisa
-- (o coletor a preenche a partir do docs/dicionario-de-dados.csv, D01).

CREATE SCHEMA IF NOT EXISTS smartex;

-- O banco guarda instantes absolutos (timestamptz). O fuso abaixo só muda como
-- eles são MOSTRADOS nas consultas, igual ao tempo.FUSO do Python (D02).
ALTER DATABASE smartex SET timezone TO 'America/Sao_Paulo';

-- Metadados de cada tag. Fonte: dicionário de dados (o coletor faz upsert).
CREATE TABLE IF NOT EXISTS smartex.tag (
    tag           text PRIMARY KEY,
    nome          text NOT NULL,
    unidade       text,
    tipo_bruto    text NOT NULL,          -- FLOAT32, UINT16, BOOL, AI_4_20MA
    frequencia_s  double precision,       -- amostragem esperada (base do % de completude)
    faixa_min     double precision,       -- faixa física válida (regras de qualidade, P1)
    faixa_max     double precision,
    atualizado_em timestamptz NOT NULL DEFAULT now()
);

-- Leituras. Chave (tag, ts): é o mesmo `id` (tag@timestamp) do coletor, então
-- uma leitura reenviada pelo store-and-forward cai no ON CONFLICT e é ignorada.
CREATE TABLE IF NOT EXISTS smartex.leitura (
    ts          timestamptz      NOT NULL,   -- hora da coleta (D03), instante absoluto
    tag         text             NOT NULL REFERENCES smartex.tag (tag),
    valor       double precision,            -- nulo quando a qualidade é Bad (D05); bit vira 0/1
    qualidade   text             NOT NULL DEFAULT 'Good'
                CHECK (qualidade IN ('Good', 'Uncertain', 'Bad')),
    status      text,                        -- motivo: BadSensorFailure, UncertainEngineeringUnitsExceeded...
    ts_fonte    timestamptz,                 -- SourceTimestamp do OPC-UA (auditoria); nulo no Modbus
    recebido_em timestamptz      NOT NULL DEFAULT now(),  -- quando chegou ao banco: mede o atraso
    PRIMARY KEY (tag, ts)
);

-- A chave primária já é um índice B-tree em (tag, ts): serve para "uma tag num
-- período". Para "todas as tags num período", um índice BRIN em ts é minúsculo
-- e funciona bem porque as linhas chegam quase em ordem de tempo.
CREATE INDEX IF NOT EXISTS leitura_ts_brin ON smartex.leitura USING brin (ts);

-- Formato LARGO como VIEW: uma coluna por tag, uma linha por instante. Bom para
-- olhar e para o pandas; ruim para guardar (veja a tabela de decisões no README).
CREATE OR REPLACE VIEW smartex.leitura_larga AS
SELECT
    ts,
    max(valor) FILTER (WHERE tag = 'EXT01_TEMP_ZONA1')    AS temp_zona1,
    max(valor) FILTER (WHERE tag = 'EXT01_TEMP_ZONA3')    AS temp_zona3,
    max(valor) FILTER (WHERE tag = 'EXT01_TEMP_COLAR')    AS temp_colar,
    max(valor) FILTER (WHERE tag = 'EXT01_TEMP_CABECA')   AS temp_cabeca,
    max(valor) FILTER (WHERE tag = 'EXT01_ROSCA_RPM')     AS rosca_rpm,
    max(valor) FILTER (WHERE tag = 'LIN01_VELOCIDADE')    AS velocidade,
    max(valor) FILTER (WHERE tag = 'LIN01_DIAMETRO')      AS diametro,
    max(valor) FILTER (WHERE tag = 'EXT01_PRESSAO_MASSA') AS pressao_massa,
    max(valor) FILTER (WHERE tag = 'EXT01_FALHA')         AS falha_extrusora,
    max(valor) FILTER (WHERE tag = 'LIN01_FALHA_PUXADOR') AS falha_puxador,
    max(valor) FILTER (WHERE tag = 'LIN01_EMERGENCIA')    AS emergencia
FROM smartex.leitura
GROUP BY ts;
