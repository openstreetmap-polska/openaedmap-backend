-- Preserve the WORLD export's JSON representation and compressor boundaries.
WITH features AS (
    SELECT id, (row_number() OVER (ORDER BY id) - 1) / 1000 AS page,
           /* FEATURE */ AS feature
    FROM aed
    WHERE id > 0 AND tags IS NOT NULL AND country_codes @> ARRAY[$1]::varchar(8)[]
)
SELECT convert_to(string_agg(feature::text, ',' ORDER BY id), 'UTF8')
FROM features
GROUP BY page ORDER BY page
