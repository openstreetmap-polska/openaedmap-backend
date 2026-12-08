jsonb_build_object(
           'type', 'Feature',
           'geometry', jsonb_build_object('type', 'Point',
               'coordinates', jsonb_build_array(ST_X(position), ST_Y(position))),
           'properties', jsonb_build_object(
               '@osm_type', 'node', '@osm_id', id, '@osm_version', version
           ) || tags
       )
