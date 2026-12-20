/**
 * Minimal CLI example. Run against a local `ds serve`:
 *
 *   ds serve                           # in one terminal
 *   pnpm install --frozen-lockfile
 *   node examples/chat.ts "your prompt here"
 */
import { SandstormClient } from "../src/index.ts";

async function main() {
  const prompt = process.argv.slice(2).join(" ") || "Say hello";
  const client = new SandstormClient({
    baseUrl: process.env.SANDSTORM_URL ?? "http://localhost:8000",
    apiKey: process.env.SANDSTORM_API_KEY,
  });

  let receivedResult = false;
  for await (const event of client.query({ prompt, output_format: {} })) {
    if (!event.json || typeof event.json !== "object") continue;
    const msg = event.json as {
      type?: string;
      message?: { content?: Array<{ type: string; text?: string }> };
      subtype?: string;
      is_error?: boolean;
      error?: string;
    };
    if (msg.type === "assistant") {
      for (const block of msg.message?.content ?? []) {
        if (block.type === "text" && block.text) {
          process.stdout.write(block.text);
        }
      }
    } else if (msg.type === "error") {
      throw new Error(msg.error ?? "Agent run failed");
    } else if (msg.type === "result") {
      receivedResult = true;
      const subtype = msg.subtype ?? "success";
      if (msg.is_error || !["success", "end_turn"].includes(subtype)) {
        throw new Error(msg.is_error && subtype === "success" ? "Agent run failed" : subtype);
      }
      process.stdout.write(`\n\n--- Result: ${subtype} ---\n`);
    }
  }
  if (!receivedResult) throw new Error("Agent stopped without a result");
}

main().catch((err) => {
  console.error(err);
  process.exitCode = 1;
});
