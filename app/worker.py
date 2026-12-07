"""Fake model worker: a gRPC server that simulates model inference latency.

It is not a real model. It exists so the gateway has a realistic downstream
service to call, time, and fail against.
"""
import asyncio
import os
import random
import time

import grpc
from prometheus_client import Counter, Histogram, start_http_server

import inference_pb2
import inference_pb2_grpc

PORT = int(os.getenv("WORKER_PORT", "50051"))
METRICS_PORT = int(os.getenv("WORKER_METRICS_PORT", "9101"))
# Base latency per model, in milliseconds. Larger models are slower.
MODEL_MS = {"small": 15.0, "medium": 40.0, "large": 90.0}
ERROR_RATE = float(os.getenv("WORKER_ERROR_RATE", "0.0"))

INFER_SECONDS = Histogram(
    "worker_infer_seconds",
    "Time the worker spent on one inference",
    ["model"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5),
)
INFER_ERRORS = Counter("worker_infer_errors_total", "Simulated worker failures", ["model"])


class InferenceService(inference_pb2_grpc.InferenceServicer):
    async def Infer(self, request, context):
        base = MODEL_MS.get(request.model)
        if base is None:
            await context.abort(grpc.StatusCode.NOT_FOUND, f"unknown model {request.model!r}")

        started = time.perf_counter()
        # Latency grows a little with prompt length, plus random jitter.
        words = len(request.prompt.split())
        delay_ms = base + words * 0.5 + random.uniform(0, base * 0.4)
        await asyncio.sleep(delay_ms / 1000)

        if ERROR_RATE and random.random() < ERROR_RATE:
            INFER_ERRORS.labels(request.model).inc()
            await context.abort(grpc.StatusCode.UNAVAILABLE, "simulated worker failure")

        elapsed = time.perf_counter() - started
        INFER_SECONDS.labels(request.model).observe(elapsed)
        return inference_pb2.InferReply(
            text=f"[{request.model}] echo: {request.prompt[:80]}",
            tokens=max(1, words),
            model_ms=elapsed * 1000,
        )


async def serve() -> None:
    start_http_server(METRICS_PORT)
    server = grpc.aio.server()
    inference_pb2_grpc.add_InferenceServicer_to_server(InferenceService(), server)
    server.add_insecure_port(f"[::]:{PORT}")
    await server.start()
    print(f"worker listening on :{PORT}, metrics on :{METRICS_PORT}", flush=True)
    await server.wait_for_termination()


if __name__ == "__main__":
    asyncio.run(serve())
