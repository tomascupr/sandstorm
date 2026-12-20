# Connect Claude Managed Agents to Sandstorm

A useful handoff is a session waiting for a human decision. An existing
[Claude Managed Agents](https://platform.claude.com/docs/en/managed-agents/sessions)
deployment can ask Sandstorm to prepare a short review. The handoff needs
a relay you operate. Sandstorm includes a generic webhook receiver and a
scheduler. You supply the relay, permissions and any tools that read or
update a Managed Agents session.

## Send an idle session to Sandstorm

Anthropic signs deliveries using the Standard Webhooks format. Sandstorm's
generic [webhook triggers](triggers.md) check a shared secret in the
`X-Sandstorm-Trigger-Secret` header. Keep the two credentials separate.

1. In the Claude Console, subscribe your relay to `session.status_idled`
   for the relevant workspace. An idle session can be waiting for approval
   or another message. Check its current state before treating work as
   complete. [Anthropic documents the event types and payloads.](https://platform.claude.com/docs/en/managed-agents/webhooks)
2. At the relay, verify the original request body and headers with the
   [SDK's webhook helper](https://platform.claude.com/docs/en/managed-agents/webhooks).
   Reject invalid deliveries, deduplicate on `event.id` and check the
   workspace and event type before forwarding. Deliveries can arrive out of
   order. Use `event.data.id` to look up the session if further detail is
   needed.
3. Put a new random value in `MA_RELAY_SECRET` on both the relay and the
   Sandstorm server. Add this trigger to the server's `sandstorm.json`
   and restart the server.

   ```json
   {
     "triggers": [
       {
         "name": "ma-session-idle",
         "type": "webhook",
         "path": "/triggers/ma-idle",
         "secret": "${MA_RELAY_SECRET}",
         "prompt": "Session {{body.session_id}} is waiting. Draft a review question using this approved summary as evidence. {{body.summary}} Leave decisions to the reviewer."
       }
     ]
   }
   ```

4. Have the relay POST only the fields needed for the review. This example
   exercises the Sandstorm side with synthetic data. It **starts a real
   agent run**. Use the [offline preview](triggers.md) to check the
   template first.

   ```bash
   curl --fail-with-body https://your-host.example/triggers/ma-idle \
     -H "X-Sandstorm-Trigger-Secret: $MA_RELAY_SECRET" \
     -H "Content-Type: application/json" \
     -d '{"session_id":"example-session","summary":"A change to the launch date needs approval."}'
   ```

A `202` response means Sandstorm accepted the request. The run is
asynchronous. Its rendered prompt is recorded in run history. The trigger
has no Slack recipient and no automatic approval step. Restrict its tools
and arrange delivery separately. For a synchronous integration that reads
the answer, consume the stream from [`POST /query`](api.md) instead.

## Start a Managed Agents session from Sandstorm

For the reverse handoff, expose a narrow tool through an [MCP
server](configuration.md) you control. The tool should choose the allowed
agent and environment, create the session, send its first message and
return the session ID. Follow Anthropic's [session
guide](https://platform.claude.com/docs/en/managed-agents/sessions) for
provider credentials, access to tools and lifecycle events.

A Slack request or a [cron trigger](triggers.md) can then invoke that
tool. Keep the Anthropic credentials on the MCP server. Give the
integration a stable job ID so a retry can find the existing session
before creating another one. Sandbox and model charges apply on each side.
