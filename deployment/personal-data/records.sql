INSERT INTO warehouse.records (
  source_id,record_type,source_record_id,source_updated_at,source_refreshed_at,retrieved_at,payload
) VALUES ($1,$2,$3,$4,$5,$6,$7::jsonb)
ON CONFLICT (source_id,record_type,source_record_id) DO UPDATE SET
  source_updated_at=excluded.source_updated_at,
  source_refreshed_at=excluded.source_refreshed_at,
  retrieved_at=excluded.retrieved_at,
  ingested_at=now(),
  payload=excluded.payload
WHERE excluded.source_updated_at >= warehouse.records.source_updated_at
  AND excluded.retrieved_at >= warehouse.records.retrieved_at
RETURNING source_record_id;
