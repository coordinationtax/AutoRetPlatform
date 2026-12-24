-- Chapter 7: the analytical truth answers a question about the past.
-- Units of HOME-114 reserved at each location between the snapshot (08:00) and 09:00 Monday,
-- by event time. Add the snapshot's reserved count to get the position at 09:00:
-- the Python projection reports 82 at DC-CENTRAL (20 in the snapshot, 62 reserved since).
SELECT
    json_extract_scalar(data, '$.location')                          AS location,
    sum(CAST(json_extract_scalar(data, '$.quantity') AS integer))    AS reserved_since_snapshot
FROM iceberg.retail_raw.events
WHERE type = 'retail.oms.order.reserved'
  AND json_extract_scalar(data, '$.sku') = 'HOME-114'
  AND event_time >  TIMESTAMP '2026-06-01 08:00:00 -05:00'
  AND event_time <= TIMESTAMP '2026-06-01 09:00:00 -05:00'
GROUP BY 1
ORDER BY 1;
