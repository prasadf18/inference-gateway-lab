"""Gateway behaviour tests with a fake gRPC stub, so no worker process is needed."""
import asyncio
import os
import sys

os.environ["API_KEYS"] = "k-big:acme:1000:1000,k-tiny:tiny:0.001:2"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

import grpc  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import gateway  # noqa: E402
import inference_pb2  # noqa: E402

BODY = {"model": "small", "prompt": "hello there"}


class FakeStub:
    def __init__(self, error: grpc.StatusCode | None = None):
        self.error = error

    async def Infer(self, request, timeout=None):
        if self.error is not None:
            raise grpc.aio.AioRpcError(
                self.error, grpc.aio.Metadata(), grpc.aio.Metadata(), details="boom"
            )
        return inference_pb2.InferReply(text=f"ok {request.model}", tokens=2, model_ms=1.0)


@pytest.fixture()
def client(monkeypatch):
    async def no_clickhouse():
        """Skip the real ClickHouse connection attempt so tests stay fast and offline."""

    monkeypatch.setattr(gateway.sink, "start", no_clickhouse)
    with TestClient(gateway.app) as c:
        gateway.app.state.stub = FakeStub()
        yield c


def post(client, key=None, body=BODY):
    headers = {"x-api-key": key} if key else {}
    return client.post("/v1/infer", json=body, headers=headers)


def test_missing_key_is_rejected(client):
    assert post(client).status_code == 401


def test_unknown_key_is_rejected(client):
    assert post(client, key="nope").status_code == 401


def test_valid_request_is_served(client):
    r = post(client, key="k-big")
    assert r.status_code == 200
    assert r.json()["text"] == "ok small"
    assert r.json()["tokens"] == 2


def test_rate_limit_returns_429_with_retry_after(client):
    codes = [post(client, key="k-tiny").status_code for _ in range(4)]
    assert codes[:2] == [200, 200]  # burst of 2
    assert 429 in codes[2:]
    limited = post(client, key="k-tiny")
    assert limited.status_code == 429
    assert float(limited.headers["retry-after"]) > 0


@pytest.mark.parametrize(
    "grpc_code, http_status",
    [
        (grpc.StatusCode.NOT_FOUND, 404),
        (grpc.StatusCode.DEADLINE_EXCEEDED, 504),
        (grpc.StatusCode.UNAVAILABLE, 503),
    ],
)
def test_worker_errors_are_mapped(client, grpc_code, http_status):
    gateway.app.state.stub = FakeStub(error=grpc_code)
    assert post(client, key="k-big").status_code == http_status


def test_empty_prompt_is_a_validation_error(client):
    r = post(client, key="k-big", body={"model": "small", "prompt": ""})
    assert r.status_code == 422


def test_metrics_endpoint_exposes_request_counters(client):
    post(client, key="k-big")
    text = client.get("/metrics/").text
    assert "gateway_requests_total" in text
    assert "gateway_request_seconds_bucket" in text


def test_response_carries_a_generated_request_id(client):
    r = post(client, key="k-big")
    assert r.headers["x-request-id"] == r.json()["id"]


def test_client_request_id_is_reused(client):
    r = client.post(
        "/v1/infer", json=BODY, headers={"x-api-key": "k-big", "x-request-id": "trace-abc.123"}
    )
    assert r.headers["x-request-id"] == "trace-abc.123"
    assert r.json()["id"] == "trace-abc.123"


def test_unsafe_request_id_is_replaced(client):
    r = client.post(
        "/v1/infer", json=BODY, headers={"x-api-key": "k-big", "x-request-id": "bad id;<script>"}
    )
    assert r.headers["x-request-id"] != "bad id;<script>"
    assert len(r.headers["x-request-id"]) == 12


def test_error_responses_also_carry_a_request_id(client):
    r = post(client)  # no API key -> 401
    assert r.status_code == 401
    assert r.headers.get("x-request-id")


class FakeChannel:
    def __init__(self, ready: bool):
        self.ready = ready

    async def channel_ready(self):
        if not self.ready:
            await asyncio.sleep(10)  # never becomes ready; wait_for times it out

    async def close(self):
        pass


def test_readyz_is_ok_when_worker_channel_is_ready(client):
    gateway.app.state.channel = FakeChannel(ready=True)
    assert client.get("/readyz").json() == {"ready": True}


def test_readyz_is_503_when_worker_is_unreachable(client, monkeypatch):
    monkeypatch.setattr(gateway, "READY_TIMEOUT", 0.05)
    gateway.app.state.channel = FakeChannel(ready=False)
    assert client.get("/readyz").status_code == 503
