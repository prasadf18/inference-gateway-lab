# inference-gateway-lab

A small lab project that models the API layer in front of ML model servers: authenticate a caller, rate limit them, forward the request to a model worker over gRPC, measure everything, and log every request for analysis.

It is a learning project built to practise these pieces together. The "model" is a simulated worker with artificial latency, not a real model.

```
client ──HTTP──▶ gateway (FastAPI) ──gRPC──▶ worker (simulated model)
                    │  │
                    │  └─▶ Prometheus metrics  (/metrics)
                    └────▶ ClickHouse request log (batched, off the request path)
```

## What is in it

| Piece | Where | Notes |
|---|---|---|
| HTTP API with API-key auth | `app/gateway.py` | `POST /v1/infer`, 401 for bad keys |
| Per-key token-bucket rate limiting | `app/ratelimit.py` | 429 with a `Retry-After` header |
| gRPC link to the model worker | `proto/inference.proto`, `app/worker.py` | per-call deadline, gRPC errors mapped to 404/503/504 |
| Prometheus metrics | gateway `/metrics/`, worker `:9101` | request counts, latency histograms, in-flight, rate-limited, upstream errors |
| ClickHouse request log | `app/sink.py`, `queries.sql` | batched async inserts, never blocks a request |
| Load test | `loadtest/load.py` | async client, prints p50/p95/p99 |
| Docker Compose stack | `docker-compose.yml`, `prometheus.yml` | gateway, worker, ClickHouse, Prometheus |

## Status, honestly

| Piece | Status |
|---|---|
| Gateway, auth, rate limiter, gRPC worker | Run end to end locally and load tested |
| Rate limiter | 4 unit tests pass (`pytest tests`); throttling confirmed under load |
| Prometheus metrics endpoints | Verified returning data on gateway and worker |
| ClickHouse sink | **Written but not yet run end to end.** Docker was not available when I built this. The code is meant to degrade safely (sink disables itself if ClickHouse is unreachable). |
| Docker Compose stack | **Not yet run.** Same reason. |
| Grafana dashboards, OpenTelemetry tracing | Not built yet |

## Run it

Local, without Docker (ClickHouse logging is skipped):

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt   # Windows: .venv\Scripts\...
python -m grpc_tools.protoc -I proto --python_out=app --grpc_python_out=app proto/inference.proto
python app/worker.py &
uvicorn gateway:app --app-dir app --port 8000
```

With Docker (starts ClickHouse and Prometheus too):

```bash
docker compose up --build
```

Try it:

```bash
curl -X POST localhost:8000/v1/infer -H "x-api-key: demo-key" \
  -H "content-type: application/json" -d '{"model":"small","prompt":"hello"}'
```

Default keys are `demo-key` (100 req/s, burst 200) and `free-key` (5 req/s, burst 10). Override with `API_KEYS="key:customer:rps:burst,..."`.

## Measured results

Run on a Windows laptop with the load generator, gateway and worker all on the same machine, one gateway process, no tuning. Treat these as a baseline, not a benchmark.

| Run | Requests | Throughput | Latency p50 / p95 / p99 | Status |
|---|---|---|---|---|
| 64 concurrent, `demo-key`, 15 s | 1,064 | 67.8 req/s | 600 / 2,910 / 4,633 ms | all 200 |
| 32 concurrent, `demo-key` + `free-key`, 10 s | 916 | 88.4 req/s | 298 / 1,189 / 1,670 ms | 525 × 200, 391 × 429 |

- The second run shows the limiter doing its job: `free-key` is capped near 5 req/s while `demo-key` is served normally.
- Throughput is low and latency high because everything shares one machine and one Python process. Finding the real bottleneck (gateway CPU, the load generator, or the gRPC client) is the next thing to investigate before drawing any scaling conclusions.

## Design notes and known limits

- **Rate limiter state is in process memory.** Fine for one instance. With several gateway instances each would enforce its own limit, so the buckets would need to move to Redis.
- **Logging is best effort.** Rows go to an in-memory queue and are written in batches. If ClickHouse is slow or down, rows are dropped and counted (`sink_rows_dropped_total`) rather than slowing customers down.
- **Metric labels use the customer name, not the API key,** to keep cardinality bounded.
- **No TLS, no key storage, no real model.** API keys come from an environment variable. This is a lab, not a deployable service.

## Next steps

1. Run the Compose stack and verify the ClickHouse sink with `queries.sql`.
2. Add Grafana dashboards and OpenTelemetry traces across gateway and worker.
3. Profile the gateway to find the actual throughput ceiling, then fix it.
4. Move rate limiting to Redis and test with multiple gateway instances.
