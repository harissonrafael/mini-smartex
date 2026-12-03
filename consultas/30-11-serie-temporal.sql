-- Consultas de série temporal no Postgres (atividade de 30/11).
-- Rode uma de cada vez no DBeaver (conexão localhost:5433, banco/usuário/senha smartex)
-- ou no psql: docker compose exec banco psql -U smartex

-- 1. Última leitura de cada tag ("painel agora"). DISTINCT ON fica com a
--    primeira linha de cada tag na ordem pedida: a mais recente.
SELECT DISTINCT ON (tag) tag, ts, valor, qualidade, status
FROM smartex.leitura
ORDER BY tag, ts DESC;

-- 2. Média, mínimo e máximo por minuto de uma tag, só com leituras Good (D05).
--    date_trunc corta o horário no minuto; "amostras" mostra se o minuto está completo (60).
SELECT date_trunc('minute', ts) AS minuto,
       round(avg(valor)::numeric, 2) AS media,
       min(valor), max(valor),
       count(*) AS amostras
FROM smartex.leitura
WHERE tag = 'EXT01_TEMP_ZONA1'
  AND qualidade = 'Good'
  AND ts >= now() - interval '1 hour'
GROUP BY 1
ORDER BY 1 DESC
LIMIT 20;

-- 3. Janelas que não são "redondas": date_bin agrupa em blocos de 15 s
--    (date_trunc só sabe segundo, minuto, hora...). É o que o TimescaleDB
--    chama de time_bucket (amanhã, 01/12).
SELECT date_bin('15 seconds', ts, timestamptz '2026-01-01') AS janela,
       round(avg(valor)::numeric, 3) AS diametro_medio,
       count(*) AS amostras
FROM smartex.leitura
WHERE tag = 'LIN01_DIAMETRO'
GROUP BY 1
ORDER BY 1 DESC
LIMIT 12;

-- 4. Completude e qualidade por hora e tag. O coletor lê todas as tags a cada
--    1 s, então uma hora completa tem 3600 leituras por tag. É o indicador
--    "% de dados válidos por hora" do P1 (e o ponto da P05: um buraco no dado
--    some da contagem; uma linha Bad aparece como "não Good").
SELECT date_trunc('hour', ts) AS hora,
       tag,
       count(*) AS leituras,
       round(100.0 * count(*) / 3600, 1) AS pct_completo,
       round(100.0 * count(*) FILTER (WHERE qualidade = 'Good') / count(*), 1) AS pct_good
FROM smartex.leitura
GROUP BY 1, 2
ORDER BY 1 DESC, 2;

-- 5. Buracos: intervalos maiores que 1,5 s entre leituras seguidas da mesma
--    tag. LAG pega a linha anterior dentro da "janela" de cada tag.
SELECT tag, anterior AS caiu_em, ts AS voltou_em, ts - anterior AS duracao
FROM (
    SELECT tag, ts, lag(ts) OVER (PARTITION BY tag ORDER BY ts) AS anterior
    FROM smartex.leitura
) AS x
WHERE ts - anterior > interval '1.5 seconds'
ORDER BY duracao DESC
LIMIT 20;

-- 6. Atraso de chegada: quanto tempo entre a coleta (ts) e a gravação no banco
--    (recebido_em). Com o store-and-forward ou o `importar`, aparecem atrasos
--    grandes: é o "dado atrasado" (late data) da P02.
SELECT date_trunc('minute', ts) AS minuto,
       max(recebido_em - ts) AS maior_atraso,
       round(avg(extract(epoch FROM recebido_em - ts))::numeric, 1) AS atraso_medio_s
FROM smartex.leitura
GROUP BY 1
ORDER BY 1 DESC
LIMIT 20;

-- 7. Formato largo: uma coluna por tag, montado na hora pela view.
SELECT * FROM smartex.leitura_larga ORDER BY ts DESC LIMIT 10;

-- 8. Fuso: o banco guarda o instante; o fuso da sessão só muda a exibição.
SELECT ts,                                     -- no fuso da sessão (America/Sao_Paulo, D02)
       ts AT TIME ZONE 'UTC' AS em_utc,        -- vira timestamp "sem fuso", em UTC
       to_char(ts, 'YYYY-MM-DD HH24:MI:SS OF') AS com_offset
FROM smartex.leitura
ORDER BY ts DESC
LIMIT 3;
-- Teste: SET timezone = 'UTC'; e rode de novo. A hora muda; o instante, não.
-- Volte com: RESET timezone;

-- 9. Quanto espaço ocupa? Compare com a estimativa de ~950 mil linhas/dia (11 tags a 1 s).
SELECT count(*) AS linhas,
       pg_size_pretty(pg_total_relation_size('smartex.leitura')) AS total_com_indices,
       pg_size_pretty(pg_relation_size('smartex.leitura')) AS so_tabela,
       pg_size_pretty(pg_relation_size('smartex.leitura_pkey')) AS chave_primaria,
       pg_size_pretty(pg_relation_size('smartex.leitura_ts_brin')) AS brin,
       round(pg_total_relation_size('smartex.leitura')::numeric / greatest(count(*), 1)) AS bytes_por_linha
FROM smartex.leitura;

-- 9b. O mesmo, por minuto, projetado para um dia e um ano, sem precisar coletar
--     um dia inteiro (uns 10 a 15 minutos de coleta bastam).
--     A conta é: bytes por linha (medido) × linhas esperadas por minuto (cada
--     tag do banco é lida a cada 1 s: tags × 60). Ela não depende de os minutos
--     estarem completos: execuções curtas e minutos pela metade não distorcem.
--     linhas_por_minuto_medido é só conferência: abaixo do esperado = minutos
--     incompletos ou buracos (normal com execuções curtas).
--     Com pouco dado a projeção sai um pouco ALTA: os índices e as páginas de
--     8 kB têm um tamanho mínimo, que pesa mais quando a tabela é pequena.
WITH medida AS (
    SELECT count(*)                                  AS linhas,
           count(DISTINCT date_trunc('minute', ts))  AS minutos_com_dados,
           pg_total_relation_size('smartex.leitura') AS bytes_total,
           (SELECT count(*) FROM smartex.tag) * 60   AS linhas_esperadas_por_minuto
    FROM smartex.leitura
), conta AS (
    SELECT *, bytes_total::numeric / greatest(linhas, 1) AS bytes_por_linha
    FROM medida
)
SELECT linhas,
       minutos_com_dados,
       round(linhas::numeric / greatest(minutos_com_dados, 1))                    AS linhas_por_minuto_medido,
       linhas_esperadas_por_minuto,
       round(bytes_por_linha)                                                       AS bytes_por_linha,
       pg_size_pretty(bytes_por_linha * linhas_esperadas_por_minuto)                AS por_minuto,
       pg_size_pretty(bytes_por_linha * linhas_esperadas_por_minuto * 60 * 24)      AS por_dia_estimado,
       pg_size_pretty(bytes_por_linha * linhas_esperadas_por_minuto * 60 * 24 * 365) AS por_ano_estimado
FROM conta;

-- 10. Plano de execução: uma tag num período usa a chave primária (tag, ts).
EXPLAIN ANALYZE
SELECT avg(valor) FROM smartex.leitura
WHERE tag = 'EXT01_TEMP_ZONA1' AND ts >= now() - interval '10 minutes';
-- E todas as tags num período? Compare o plano (BRIN em ts ou varredura sequencial).
EXPLAIN ANALYZE
SELECT tag, avg(valor) FROM smartex.leitura
WHERE ts >= now() - interval '10 minutes'
GROUP BY tag;
