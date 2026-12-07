-- Useful ClickHouse queries over the gateway request log.

-- Latency percentiles and error rate per customer
SELECT
    customer,
    count() AS requests,
    round(quantile(0.50)(latency_ms), 1) AS p50_ms,
    round(quantile(0.95)(latency_ms), 1) AS p95_ms,
    round(quantile(0.99)(latency_ms), 1) AS p99_ms,
    round(countIf(status >= 500) / count() * 100, 2) AS error_pct,
    round(countIf(status = 429) / count() * 100, 2) AS rate_limited_pct
FROM gateway_requests
GROUP BY customer
ORDER BY requests DESC;

-- Requests per second over the last 5 minutes, per model
SELECT
    toStartOfInterval(ts, INTERVAL 10 SECOND) AS bucket,
    model,
    count() / 10 AS rps
FROM gateway_requests
WHERE ts > now() - INTERVAL 5 MINUTE
GROUP BY bucket, model
ORDER BY bucket, model;

-- Gateway overhead: time spent outside the model
SELECT
    model,
    round(avg(latency_ms - model_ms), 2) AS avg_gateway_overhead_ms
FROM gateway_requests
WHERE status = 200
GROUP BY model;
