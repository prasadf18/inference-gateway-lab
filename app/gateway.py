"""Inference API gateway.

Authenticates callers by API key, rate limits per key, forwards the request to a
model worker over gRPC, records Prometheus metrics, and logs every request to
ClickHouse.
"""
import asyncio
import os
import time
from contextlib import asynccontextmanager

import grpc
from fastapi import FastAPI, Header, HTTPException, Request, Response
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, make_asgi_app, multiprocess
from pydantic import BaseModel, Field

import inference_pb2
import inference_pb2_grpc
from middleware import RequestIdMiddleware
from ratelimit import RateLimiter
from sink import ClickHouseSink

WORKER_ADDR = os.getenv("WORKER_ADDR", "localhost:50051")
WORKER_TIMEOUT = float(os.getenv("WORKER_TIMEOUT_SECONDS", "2.0"))
READY_TIMEOUT = float(os.getenv("READY_TIMEOUT_SECONDS", "1.0"))

# API_KEYS="key:customer:requests_per_second:burst,..."
DEFAULT_KEYS = "demo-key:acme:100:200,free-key:freeloader:5:10"


def load_keys() -> dict[str, dict]:
    keys = {}
    for item in os.getenv("API_KEYS", DEFAULT_KEYS).split(","):
        key, customer, rate, burst = item.strip().split(":")
        keys[key] = {"customer": customer, "rate": float(rate), "burst": float(burst)}
    return keys


API_KEYS = load_keys()

REQUESTS = Counter(
    "gateway_requests_total", "Requests handled", ["customer", "model", "status"]
)
LATENCY = Histogram(
    "gateway_request_seconds",
    "End-to-end request latency",
    ["model"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5),
)
INFLIGHT = Gauge(
    "gateway_inflight_requests", "Requests currently being served", multiprocess_mode="livesum"
)
RATE_LIMITED = Counter("gateway_rate_limited_total", "Requests rejected by the limiter", ["customer"])
UPSTREAM_ERRORS = Counter("gateway_upstream_errors_total", "Worker call failures", ["code"])

limiter = RateLimiter()
sink = ClickHouseSink()


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.channel = grpc.aio.insecure_channel(WORKER_ADDR)
    app.state.stub = inference_pb2_grpc.InferenceStub(app.state.channel)
    await sink.start()
    yield
    await sink.stop()
    await app.state.channel.close()


def build_metrics_app():
    """Serve metrics. With several gateway processes (uvicorn --workers N) each
    process keeps its own counters, so aggregate them through prometheus_client's
    multiprocess mode, enabled by setting PROMETHEUS_MULTIPROC_DIR."""
    if os.getenv("PROMETHEUS_MULTIPROC_DIR"):
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)
        return make_asgi_app(registry=registry)
    return make_asgi_app()


app = FastAPI(title="inference-gateway-lab", lifespan=lifespan)
app.add_middleware(RequestIdMiddleware)
app.mount("/metrics", build_metrics_app())


class InferBody(BaseModel):
    model: str = Field(default="small")
    prompt: str = Field(min_length=1, max_length=8000)


@app.get("/healthz")
async def healthz():
    return {"ok": True, "clickhouse_sink": sink.enabled}


@app.get("/readyz")
async def readyz():
    """Readiness, as opposed to liveness: only report ready when the worker is reachable,
    so a load balancer stops sending traffic to a gateway that cannot serve it."""
    try:
        await asyncio.wait_for(app.state.channel.channel_ready(), timeout=READY_TIMEOUT)
    except asyncio.TimeoutError:
        raise HTTPException(status_code=503, detail="worker not reachable")
    return {"ready": True}


@app.post("/v1/infer")
async def infer(
    body: InferBody,
    request: Request,
    response: Response,
    x_api_key: str | None = Header(default=None),
):
    started = time.perf_counter()
    request_id = request.state.request_id

    account = API_KEYS.get(x_api_key or "")
    if account is None:
        REQUESTS.labels("unknown", body.model, "401").inc()
        raise HTTPException(status_code=401, detail="missing or invalid API key")
    customer = account["customer"]

    allowed, retry_after = limiter.check(x_api_key, account["rate"], account["burst"])
    if not allowed:
        RATE_LIMITED.labels(customer).inc()
        REQUESTS.labels(customer, body.model, "429").inc()
        raise HTTPException(
            status_code=429,
            detail="rate limit exceeded",
            headers={"Retry-After": f"{max(retry_after, 0.001):.3f}"},
        )

    INFLIGHT.inc()
    status, tokens, model_ms = 200, 0, 0.0
    try:
        reply = await app.state.stub.Infer(
            inference_pb2.InferRequest(model=body.model, prompt=body.prompt),
            timeout=WORKER_TIMEOUT,
        )
        tokens, model_ms = reply.tokens, reply.model_ms
        result = {"id": request_id, "text": reply.text, "tokens": tokens}
    except grpc.aio.AioRpcError as exc:
        code = exc.code()
        UPSTREAM_ERRORS.labels(code.name).inc()
        if code == grpc.StatusCode.NOT_FOUND:
            status = 404
        elif code == grpc.StatusCode.DEADLINE_EXCEEDED:
            status = 504
        else:
            status = 503
        result = None
        error = f"worker error: {code.name}"
    finally:
        INFLIGHT.dec()
        elapsed = time.perf_counter() - started
        LATENCY.labels(body.model).observe(elapsed)
        REQUESTS.labels(customer, body.model, str(status)).inc()
        sink.log(
            request_id=request_id,
            customer=customer,
            model=body.model,
            status=status,
            latency_ms=elapsed * 1000,
            model_ms=model_ms,
            tokens=tokens,
            prompt_chars=len(body.prompt),
        )

    if result is None:
        raise HTTPException(status_code=status, detail=error)
    return result
