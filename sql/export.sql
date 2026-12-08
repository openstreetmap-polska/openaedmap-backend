WITH batch AS MATERIALIZED (
    SELECT id, version, tags, position FROM aed
    WHERE id > $1 AND tags IS NOT NULL
      /* COUNTRY_FILTER */
    ORDER BY id LIMIT 1000
)
SELECT max(id) AS next_id, count(*) AS count,
       convert_to(string_agg(/* FEATURE */::text, ',' ORDER BY id), 'UTF8') AS content
FROM batch
