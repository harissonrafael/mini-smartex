-- Consultas do TimescaleDB (atividade de 01/12). Rode depois do sql/002_timescale.sql.
-- DBeaver: conexão localhost:5433, banco/usuário/senha smartex.

-- 1. Os chunks: um por dia, com o período de cada um e se já está no columnstore.
--    Os dias são em UTC. Como o banco mostra no fuso de São Paulo, range_start e
--    range_end aparecem às 21:00 (meia-noite UTC). Leituras depois das 21h locais
--    já caem no chunk do dia seguinte: por isso pode haver um chunk a mais do que
--    os dias em que você coletou.
SELECT chunk_name, range_start, range_end, is_compressed
FROM timescaledb_information.chunks
WHERE hypertable_schema = 'smartex' AND hypertable_name = 'leitura'
ORDER BY range_start;

-- 2. Exclusão de chunks: com filtro de tempo, o plano só lê o chunk de hoje.
--    Procure no plano quantos "_hyper_..._chunk" aparecem. Se rodar entre 21:00
--    e 21:10 (horário local), os 10 minutos atravessam a virada do chunk e
--    aparecem dois: continua certo, só o período mudou de chunk.
EXPLAIN ANALYZE
SELECT tag, avg(valor)
FROM smartex.leitura
WHERE ts >= now() - INTERVAL '10 minutes'
GROUP BY tag;

-- 3. time_bucket: o date_bin de 30/11, com mais opções. Janela de 15 s:
SELECT time_bucket(INTERVAL '15 seconds', ts) AS janela,
       round(avg(valor)::numeric, 3) AS diametro_medio,
       count(*) AS amostras
FROM smartex.leitura
WHERE tag = 'LIN01_DIAMETRO' AND ts >= now() - INTERVAL '1 hour'
GROUP BY 1
ORDER BY 1 DESC
LIMIT 12;

-- 4. Dia "de verdade" no fuso da fábrica: sem o fuso, o balde de 1 dia
--    começa à meia-noite UTC (21h em São Paulo). O turno e o dia de produção
--    seguem o relógio local.
SELECT time_bucket(INTERVAL '1 day', ts, 'America/Sao_Paulo') AS dia_local,
       time_bucket(INTERVAL '1 day', ts)                       AS dia_utc,
       count(*)
FROM smartex.leitura
GROUP BY 1, 2
ORDER BY 1, 2;

-- 5. O agregado contínuo por minuto, pronto: compare o tempo com a mesma conta
--    feita no bruto (consulta 2 de 30/11). Com materialized_only = false, o
--    minuto atual também aparece (vem direto do bruto).
SELECT minuto, round(media::numeric, 2) AS media, minimo, maximo,
       leituras, leituras_good,
       round(100.0 * leituras / 60, 1) AS pct_completo
FROM smartex.leitura_minuto
WHERE tag = 'EXT01_TEMP_ZONA1'
ORDER BY minuto DESC
LIMIT 20;

-- 6. Buracos visíveis: time_bucket_gapfill cria os minutos que NÃO têm dado
--    (com NULL), e locf ("last observation carried forward") repete o último
--    valor conhecido. É a P05 na prática: o buraco vira uma linha explícita
--    na hora da consulta, sem gravar nada. O período vai nos dois últimos
--    argumentos e também no WHERE.
SELECT time_bucket_gapfill(INTERVAL '1 minute', ts, now() - INTERVAL '3 hours', now()) AS minuto,
       avg(valor)        AS media,             -- NULL no buraco
       locf(avg(valor))  AS media_repetida,    -- último valor repetido
       count(valor)      AS leituras           -- 0 no buraco
FROM smartex.leitura
WHERE tag = 'EXT01_TEMP_ZONA1'
  AND ts >= now() - INTERVAL '3 hours' AND ts < now()
GROUP BY 1
ORDER BY 1 DESC;

-- 7. Espaço: total da hypertable e por chunk (compare antes e depois do columnstore).
SELECT pg_size_pretty(hypertable_size('smartex.leitura')) AS hypertable_total;

SELECT chunk_name,
       pg_size_pretty(total_bytes) AS total,
       pg_size_pretty(table_bytes) AS dados,
       pg_size_pretty(index_bytes) AS indices
FROM chunks_detailed_size('smartex.leitura')
ORDER BY chunk_name;

-- 8. Converter já os chunks antigos para o columnstore (sem esperar a política).
--    Converte todos os chunks que terminam antes do começo de hoje.
DO $$
DECLARE c regclass;
BEGIN
    FOR c IN SELECT show_chunks('smartex.leitura', older_than => date_trunc('day', now())) LOOP
        CALL convert_to_columnstore(c);  -- chunk já convertido é pulado
    END LOOP;
END $$;
-- Depois rode de novo a 1 (is_compressed) e a 7 (espaço).

-- 9. Os "jobs" que o Timescale agenda sozinho: columnstore, atualização do
--    agregado e retenção. E como foi a última execução de cada um.
SELECT j.job_id, j.proc_name, j.schedule_interval, j.config,
       s.last_run_status, s.last_successful_finish, s.next_start
FROM timescaledb_information.jobs j
LEFT JOIN timescaledb_information.job_stats s USING (job_id)
WHERE j.job_id >= 1000  -- abaixo de 1000 são jobs internos do Timescale
ORDER BY j.job_id;

-- 10. Dado atrasado x agregado: o agregado só se atualiza sozinho na janela
--     da política (2 dias). Para recalcular um período mais antigo, à mão:
-- CALL refresh_continuous_aggregate('smartex.leitura_minuto', '2026-12-02', '2026-12-03');
