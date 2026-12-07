"""Batched request logging into ClickHouse.

The request path only appends a row to an in-memory queue. A background task
inserts rows in batches, so a slow or unavailable database never slows the API.
If ClickHouse is down, rows are dropped and counted, because losing a log row is
better than failing a customer request.
"""
import asyncio
import os
from datetime import datetime, timezone

from prometheus_client import Counter, Gauge

CLICKHOUSE_HOST = os.getenv("CLICKHOUSE_HOST", "localhost")
CLICKHOUSE_PORT = int(os.getenv("CLICKHOUSE_PORT", "8123"))
BATCH_SIZE = int(os.getenv("SINK_BATCH_SIZE", "500"))
FLUSH_SECONDS = float(os.getenv("SINK_FLUSH_SECONDS", "1.0"))
MAX_QUEUE = int(os.getenv("SINK_MAX_QUEUE", "50000"))

COLUMNS = [
    "ts", "request_id", "customer", "model", "status",
    "latency_ms", "model_ms", "tokens", "prompt_chars",
]

DDL = """
CREATE TABLE IF NOT EXISTS gateway_requests (
    ts           DateTime64(3, 'UTC'),
    request_id   String,
    customer     LowCardinality(String),
    model        LowCardinality(String),
    status       UInt16,
    latency_ms   Float32,
    model_ms     Float32,
    tokens       UInt32,
    prompt_chars UInt32
) ENGINE = MergeTree
PARTITION BY toYYYYMM(ts)
ORDER BY (customer, ts)
"""

SINK_ROWS = Counter("sink_rows_written_total", "Rows written to ClickHouse")
SINK_DROPPED = Counter("sink_rows_dropped_total", "Rows dropped (queue full or insert failed)")
SINK_QUEUE = Gauge("sink_queue_depth", "Rows waiting to be written", multiprocess_mode="livesum")


class ClickHouseSink:
    def __init__(self) -> None:
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=MAX_QUEUE)
        self._client = None
        self._task: asyncio.Task | None = None
        self.enabled = False

    async def start(self) -> None:
        try:
            self._client = await asyncio.to_thread(self._connect)
            self.enabled = True
        except Exception as exc:  # ClickHouse is optional for local runs
            print(f"clickhouse sink disabled: {exc}", flush=True)
            return
        self._task = asyncio.create_task(self._run())

    def _connect(self):
        import clickhouse_connect

        client = clickhouse_connect.get_client(host=CLICKHOUSE_HOST, port=CLICKHOUSE_PORT)
        client.command(DDL)
        return client

    def log(self, **row) -> None:
        if not self.enabled:
            return
        row["ts"] = datetime.now(timezone.utc)
        try:
            self._queue.put_nowait([row[c] for c in COLUMNS])
            SINK_QUEUE.set(self._queue.qsize())
        except asyncio.QueueFull:
            SINK_DROPPED.inc()

    async def _run(self) -> None:
        while True:
            batch = []
            try:
                batch.append(await asyncio.wait_for(self._queue.get(), FLUSH_SECONDS))
            except asyncio.TimeoutError:
                continue
            while len(batch) < BATCH_SIZE and not self._queue.empty():
                batch.append(self._queue.get_nowait())
            SINK_QUEUE.set(self._queue.qsize())
            await self._flush(batch)

    async def _flush(self, batch: list) -> None:
        try:
            await asyncio.to_thread(
                self._client.insert, "gateway_requests", batch, column_names=COLUMNS
            )
            SINK_ROWS.inc(len(batch))
        except Exception as exc:
            SINK_DROPPED.inc(len(batch))
            print(f"clickhouse insert failed, dropped {len(batch)} rows: {exc}", flush=True)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        # Best-effort final flush of whatever is still queued.
        rest = []
        while not self._queue.empty():
            rest.append(self._queue.get_nowait())
        if rest and self.enabled:
            await self._flush(rest)
