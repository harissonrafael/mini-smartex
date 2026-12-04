-- TimescaleDB no mini-SMARTEX (atividade de 01/12).
--
-- Banco que JÁ EXISTE (o seu, criado em 30/11): pare o coletor e rode, no WSL,
-- dentro da pasta do projeto:
--     docker compose exec -T banco psql -U smartex -d smartex -v ON_ERROR_STOP=1 < sql/002_timescale.sql
--
-- Banco NOVO (docker compose down -v && docker compose up -d): roda sozinho,
-- depois do 001_schema.sql.
--
-- Pode rodar mais de uma vez: cada passo confere se já foi feito.
-- Sintaxe da TimescaleDB 2.18 ou mais nova (a imagem latest-pg17 já é).

-- 1. A extensão. A imagem do Timescale costuma criá-la sozinha no banco
--    smartex; o IF NOT EXISTS cobre os dois casos.
CREATE EXTENSION IF NOT EXISTS timescaledb;

-- 2. Hypertable: a tabela continua se chamando smartex.leitura para quem
--    consulta, mas por baixo vira um conjunto de "chunks", um por dia.
--    Uma consulta com filtro de tempo só lê os chunks do período.
--    Os chunks são dias em UTC: o Timescale corta em múltiplos de 1 dia desde
--    a época Unix, sempre à meia-noite UTC, que é 21h em São Paulo. Cada chunk
--    vai das 21h de um dia às 21h do seguinte, no horário local. Chunk é só
--    divisão de armazenamento: o dia de produção (local) vem do time_bucket
--    com fuso (consulta 4 de consultas/01-12-timescale.sql).
--    migrate_data move as linhas que já existem para os chunks (trava a tabela
--    enquanto isso: por isso o coletor parado).
--    A chave primária (tag, ts) inclui a coluna de tempo, como o Timescale exige.
SELECT create_hypertable(
    'smartex.leitura',
    by_range('ts', INTERVAL '1 day'),
    migrate_data  => true,
    if_not_exists => true
);

-- 3. Columnstore (a compressão do Timescale). Chunks antigos viram colunares:
--    segmentby = tag  → as leituras de cada tag ficam juntas (consultas filtram por tag);
--    orderby   = ts   → dentro de cada tag, em ordem de tempo (valores vizinhos
--                       parecidos comprimem muito).
ALTER TABLE smartex.leitura SET (
    timescaledb.enable_columnstore,
    timescaledb.segmentby = 'tag',
    timescaledb.orderby   = 'ts DESC'
);

-- Converte automaticamente os chunks com mais de 1 dia. É curto de propósito,
-- para você ver funcionando amanhã; em produção, uns 7 dias (D23).
-- Dado atrasado do store-and-forward ainda entra num chunk convertido
-- (o ON CONFLICT continua valendo), só que um pouco mais devagar.
CALL add_columnstore_policy('smartex.leitura', after => INTERVAL '1 day', if_not_exists => true);

-- 4. Agregado contínuo por minuto: uma view materializada que o Timescale
--    mantém atualizada sozinho, só recalculando os minutos que mudaram.
--    Média, mínimo e máximo usam só leituras Good (D05); as contagens mostram
--    completude (60 por minuto, com o coletor a 1 s) e qualidade.
CREATE MATERIALIZED VIEW IF NOT EXISTS smartex.leitura_minuto
WITH (timescaledb.continuous) AS
SELECT time_bucket(INTERVAL '1 minute', ts) AS minuto,
       tag,
       avg(valor) FILTER (WHERE qualidade = 'Good') AS media,
       min(valor) FILTER (WHERE qualidade = 'Good') AS minimo,
       max(valor) FILTER (WHERE qualidade = 'Good') AS maximo,
       count(*)                                      AS leituras,
       count(*) FILTER (WHERE qualidade = 'Good')    AS leituras_good
FROM smartex.leitura
GROUP BY 1, 2
WITH NO DATA;

-- Tempo real: a consulta junta o que já está materializado com os minutos
-- mais recentes, lidos direto da hypertable. Sem isso, o último minuto só
-- aparece depois da próxima atualização da política.
ALTER MATERIALIZED VIEW smartex.leitura_minuto SET (timescaledb.materialized_only = false);

-- Política de atualização: a cada 5 min, recalcula a janela de 2 dias atrás
-- até 1 min atrás. Os 2 dias cobrem o dado atrasado: o buffer do coletor pode
-- segurar leituras por horas (D14). Dado que chega mais atrasado que isso não
-- entra no agregado sozinho (veja o exercício 6 e a P12).
SELECT add_continuous_aggregate_policy(
    'smartex.leitura_minuto',
    start_offset      => INTERVAL '2 days',
    end_offset        => INTERVAL '1 minute',
    schedule_interval => INTERVAL '5 minutes',
    if_not_exists     => true
);

-- Preenche agora o que já existe (o histórico de 02/12 e 03/12).
CALL refresh_continuous_aggregate('smartex.leitura_minuto', NULL, now() - INTERVAL '1 minute');

-- 5. Retenção: chunks do dado BRUTO com mais de 90 dias são apagados inteiros
--    (é um DROP de chunk, instantâneo, e não um DELETE linha a linha).
--    O agregado por minuto NÃO é apagado junto: ele fica como histórico.
--    90 dias é provisório: depende da P11. A janela de atualização do agregado
--    (2 dias) tem de ficar bem dentro da retenção, senão uma atualização
--    "veria" o bruto apagado e apagaria os minutos dele também.
SELECT add_retention_policy('smartex.leitura', drop_after => INTERVAL '90 days', if_not_exists => true);
