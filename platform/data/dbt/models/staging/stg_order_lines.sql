-- Generated from platform/data/models.yaml by `make meaning`. Do not edit by hand.
WITH ranked AS (
    SELECT e.*, row_number() OVER (PARTITION BY event_id ORDER BY kafka_offset) AS copy_number
    FROM {{ source('retail_raw', 'events') }} e
    WHERE type IN ('retail.oms.order.reserved', 'retail.oms.order.backordered')
)
SELECT
    json_extract_scalar(data, '$.order') AS order_id,
    json_extract_scalar(data, '$.sku') AS sku,
    json_extract_scalar(data, '$.location') AS location,
    json_extract_scalar(data, '$.channel') AS channel,
    CAST(json_extract_scalar(data, '$.quantity') AS integer) AS quantity,
    CASE type WHEN 'retail.oms.order.reserved' THEN 'reserved' WHEN 'retail.oms.order.backordered' THEN 'backordered' END AS status,
    event_time AS event_time,
    event_id AS event_id
FROM ranked
WHERE copy_number = 1
