import assert from "node:assert/strict";
import { createRequire } from "node:module";
import test from "node:test";
import { SandstormClient } from "@duvo/sandstorm-client";

const baseUrl = "http://localhost:8000";
const encoder = new TextEncoder();

async function collect(events) {
  const result = [];
  for await (const event of events) result.push(event);
  return result;
}

test("reads sse-starlette frames split at every byte, including CRLF and UTF-8", async () => {
  const data = '{"type":"assistant","text":"čau 🌊"}';
  const wire = encoder.encode(
    "\uFEFF: ping\r\n\r\ndata: " + data + "\r\n\r\n" +
    'event: done\r\ndata: {"type":\r\ndata: "result"}\r\n\r\n',
  );
  const client = new SandstormClient({
    baseUrl,
    fetch: async () => new Response(new ReadableStream({
      start(controller) {
        for (const byte of wire) controller.enqueue(Uint8Array.of(byte));
        controller.close();
      },
    })),
  });
  assert.deepEqual(await collect(client.query({ prompt: "hello" })), [
    { event: undefined, data, json: JSON.parse(data) },
    { event: "done", data: '{"type":\n"result"}', json: { type: "result" } },
  ]);
});

test("accepts mixed line endings, skips comments and discards incomplete events", async () => {
  const client = new SandstormClient({
    baseUrl,
    fetch: async () => new Response(
      ": heartbeat\n\ndata:  raw\n\ndata\r\rdata: 1\r\n\ndata: unfinished\n",
    ),
  });
  assert.deepEqual(await collect(client.query({ prompt: "hello" })), [
    { event: undefined, data: " raw", json: null },
    { event: undefined, data: "", json: null },
    { event: undefined, data: "1", json: 1 },
  ]);
});

test("forwards channel and partial events, and releases a live stream on early exit", async () => {
  const { signal } = new AbortController();
  const request = { prompt: "hello", channel_id: "C123", include_partial_messages: true };
  let cancelled = false;
  const client = new SandstormClient({
    baseUrl: baseUrl + "/",
    apiKey: "test",
    fetch: async (url, init) => {
      assert.equal(url, baseUrl + "/query");
      assert.equal(init.method, "POST");
      assert.equal(init.signal, signal);
      assert.equal(init.headers.get("Authorization"), "Bearer test");
      assert.equal(init.headers.get("Accept"), "text/event-stream");
      assert.deepEqual(JSON.parse(init.body), request);
      return new Response(new ReadableStream({
        start(controller) {
          controller.enqueue(encoder.encode('data: {"type":"stream_event"}\n\n'));
        },
        cancel() { cancelled = true; },
      }));
    },
  });
  for await (const event of client.query(request, { signal })) {
    assert.equal(event.json.type, "stream_event");
    break;
  }
  assert.equal(cancelled, true);
});

test("accepts a full 25 MiB file after the result without truncating its base64 data", async () => {
  const size = 25 * 1024 * 1024;
  const encoded = 4 * Math.ceil(size / 3);
  const client = new SandstormClient({
    baseUrl,
    fetch: async () => new Response(new ReadableStream({
      start(controller) {
        controller.enqueue(encoder.encode('data: {"type":"result","subtype":"success"}\r\n\r\n'));
        controller.enqueue(encoder.encode('data: {"type":"file","data":"'));
        controller.enqueue(new Uint8Array(encoded - 2).fill(65));
        controller.enqueue(encoder.encode('=="}\r\n\r\n'));
        controller.close();
      },
    })),
  });
  const [result, file] = await collect(client.query({ prompt: "make a file" }));
  assert.equal(result.json.type, "result");
  assert.equal(file.json.type, "file");
  assert.equal(file.json.data.length, encoded);
});

test("bounds a single unfinished event and cancels the response", async () => {
  let cancelled = false;
  const client = new SandstormClient({
    baseUrl,
    fetch: async () => new Response(new ReadableStream({
      start(controller) {
        controller.enqueue(new Uint8Array(34 * 1024 * 1024 + 1));
      },
      cancel() { cancelled = true; },
    })),
  });
  await assert.rejects(collect(client.query({ prompt: "hello" })), /exceeds/);
  assert.equal(cancelled, true);
});

test("CommonJS supports health and authenticated run listing and cancellation", async () => {
  const { SandstormClient } = createRequire(import.meta.url)("@duvo/sandstorm-client");
  const client = new SandstormClient({
    baseUrl,
    apiKey: "test",
    fetch: async (url, init) => {
      if (url === baseUrl + "/health") {
        assert.equal(init.headers.has("Authorization"), false);
        return Response.json({ status: "ok", version: "test" });
      }
      assert.equal(init.headers.get("Authorization"), "Bearer test");
      if (url === baseUrl + "/runs?limit=1") {
        return Response.json([{ id: "run1", status: "running" }]);
      }
      assert.equal(init.method, "POST");
      assert.equal(url, baseUrl + "/runs/run1/cancel");
      return Response.json({ status: "cancelling", run_id: "run1" });
    },
  });
  assert.equal((await client.health()).status, "ok");
  await assert.rejects(client.listRuns(0), /limit/);
  const [run] = await client.listRuns(1);
  assert.deepEqual(await client.cancelRun(run.id), { status: "cancelling", run_id: "run1" });
});

test("reports HTTP errors without logging the rejected request body", async () => {
  const client = new SandstormClient({
    baseUrl,
    fetch: async () => new Response("private prompt", { status: 422, statusText: "Invalid" }),
  });
  await assert.rejects(collect(client.query({ prompt: "hello" })), {
    message: "POST /query failed: 422 Invalid",
  });
  await assert.rejects(client.cancelRun("run1"), /422/);
});
