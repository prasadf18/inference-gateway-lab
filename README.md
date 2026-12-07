# inference-gateway-lab

A lab project that models the API layer in front of ML model servers: authenticate a caller, rate limit them, forward the request to a model worker over gRPC, measure everything, and log every request for analysis.

The "model" is a simulated worker with artificial latency, not a real model, so the numbers below describe the gateway layer on one laptop and say nothing about real model serving.

```
client ──HTTP──▶ gateway (FastAPI, N processes) ──gRPC──▶ worker (simulated model)
                    │  │
                    │  └─▶ Prometheus metrics  (/metrics, aggregated across processes)
                    └────▶ ClickHouse request log (batched, off the request path)
```

## Results: 1,000,000 requests

| | |
|---|---|
| Requests | 1,000,000 (all HTTP 200, 0 failures, 0 transport errors) |
| Duration | 741 s |
| Throughput | **1,349 requests/s** |
| Latency (client side) | mean 190 ms, p50 177 ms, p90 249 ms, p95 267 ms, **p99 312 ms**, p99.9 390 ms, max 530 ms |
| Prometheus cross-check | `gateway_requests_total` summed over all gateway processes = 1,002,000 (1,000,000 + 2,000 warmup) |

Setup: 256 concurrent connections, 4 gateway processes (`uvicorn --workers 4`), 1 worker process, Python 3.13, Windows 10, Intel i7-8750H (6 cores / 12 threads), 31.5 GB RAM. The Go load generator, the gateway and the worker all ran on the same machine, so they competed for CPU. Raw output is in [`results/`](results/).

How to read these numbers:

- **It is a closed-loop test.** With 256 connections always busy, latency is set by throughput (256 / 1,349 ≈ 190 ms, matching the mean). The simulated model itself accounts for roughly 60 ms of that, so most of the 190 ms is queueing and overhead in the Python gateway and worker under saturation, not model time.
- **This is a single-machine ceiling, not a scaling claim.** I have not yet profiled the stack, so I do not know whether the gateway, the single worker process, or the load generator is the limit. That is the next thing to find out.
- **Rate limiting was effectively off** for this run (the benchmark key has a 1,000,000 req/s allowance), so the limiter was not the bottleneck and was not being measured.
- **ClickHouse logging was not part of this run.**

Reproduce:

```powershell
cd loadtest\go; go build -o ..\..\bin\loadgen.exe .; cd ..\..
powershell -File scripts\bench.ps1 -Requests 1000000 -Concurrency 256 -Workers 4
```

## What is in it

| Piece | Where | Notes |
|---|---|---|
| HTTP API with API-key auth | `app/gateway.py` | `POST /v1/infer`, 401 for bad keys; `X-Request-ID` on every response (a caller-supplied id is reused); `/healthz` liveness and `/readyz` readiness (503 if the worker is unreachable) |
| Per-key token-bucket rate limiting | `app/ratelimit.py` | 429 with a `Retry-After` header |
| gRPC link to the model worker | `proto/inference.proto`, `app/worker.py` | per-call deadline; gRPC errors mapped to 404/503/504 |
| Prometheus metrics | gateway `/metrics/`, worker `:9101` | request counts, latency histograms, in-flight, rate-limited, upstream errors; multi-process aggregation |
| ClickHouse request log | `app/sink.py`, `queries.sql` | batched async inserts that never block a request |
| Load generator | `loadtest/go/` (fast), `loadtest/load.py` (simple Python) | fixed request count, latency percentiles |
| Benchmark runner | `scripts/bench.ps1` | starts the stack, runs the load, saves environment, results and metrics |
| Tests and CI | `tests/`, `.github/workflows/ci.yml` | 19 tests; Go vet/build of the load generator |
| Docker Compose stack | `docker-compose.yml`, `prometheus.yml` | gateway, worker, ClickHouse, Prometheus |

## Status

| Piece | Status |
|---|---|
| Gateway, auth, rate limiter, gRPC worker | Working; load tested at 1M requests |
| Prometheus metrics, including multi-process aggregation | Verified (totals match the request count exactly) |
| Unit and gateway tests | 19 passing |
| ClickHouse sink | **Written but not yet run end to end.** Docker was not running when this was built. The sink disables itself if ClickHouse is unreachable. |
| Docker Compose stack | **Not yet run**, for the same reason |
| Grafana dashboards, OpenTelemetry tracing | Not built yet |

## Run it

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt   # Windows: .venv\Scripts\...
python -m grpc_tools.protoc -I proto --python_out=app --grpc_python_out=app proto/inference.proto
python app/worker.py &
uvicorn gateway:app --app-dir app --port 8000
```

With Docker (also starts ClickHouse and Prometheus):

```bash
docker compose up --build
```

```bash
curl -X POST localhost:8000/v1/infer -H "x-api-key: demo-key" \
  -H "content-type: application/json" -d '{"model":"small","prompt":"hello"}'
```

Default keys: `demo-key` (100 req/s, burst 200) and `free-key` (5 req/s, burst 10). Override with `API_KEYS="key:customer:rps:burst,..."`. When running more than one gateway process, set `PROMETHEUS_MULTIPROC_DIR` so metrics are aggregated.

## Design notes and known limits

- **Rate limiter state is in process memory.** With several gateway processes, each enforces its own limit, so the effective limit is multiplied. A shared store such as Redis is the fix and is the next step for the limiter.
- **Logging is best effort.** Rows go to an in-memory queue and are written in batches. If ClickHouse is slow or down, rows are dropped and counted (`sink_rows_dropped_total`) instead of slowing customers down.
- **Metric labels use the customer name, not the API key,** to keep label cardinality bounded.
- **No TLS, no key storage, no real model.** API keys come from an environment variable. This is a lab, not a deployable service.

## Next steps

1. Profile the gateway and worker to find the real throughput ceiling, then raise it (more worker processes, uvloop, moving the load generator to another machine).
2. Run the Compose stack and verify the ClickHouse sink with `queries.sql`, then repeat the benchmark with logging on.
3. Move rate limiting to Redis and test with multiple gateway instances.
4. Add Grafana dashboards and OpenTelemetry traces across gateway and worker.
