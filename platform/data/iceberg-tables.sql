-- Generated from platform/data/truths.yaml by `make truths`. Do not edit by hand.
-- The analytical truth: every business event, kept forever, partitioned by day and type.
-- Loaded from the topics 'retail.oms', 'retail.wms', 'retail.procurement', 'retail.tms'.

CREATE SCHEMA IF NOT EXISTS iceberg.retail_raw;

CREATE TABLE IF NOT EXISTS iceberg.retail_raw.events (
    event_id     varchar   NOT NULL,
    source       varchar   NOT NULL,
    type         varchar   NOT NULL,
    subject      varchar   NOT NULL,
    event_time   timestamp(6) with time zone NOT NULL,
    topic        varchar   NOT NULL,
    kafka_offset bigint    NOT NULL,
    data         varchar   NOT NULL
)
WITH (
    format = 'PARQUET',
    partitioning = ARRAY['day(event_time)', 'type']
);
