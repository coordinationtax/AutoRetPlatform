-- Generated from platform/data/models.yaml by `make meaning`. Do not edit by hand.
SELECT l.order_id, l.sku, l.location, l.channel, l.quantity, l.status, l.event_time,
       p.category, p.unit_price, p.unit_cost, p.unit_price - p.unit_cost AS unit_margin
FROM {{ ref('stg_order_lines') }} l
JOIN {{ source('retail_master', 'products') }} p ON p.sku = l.sku
