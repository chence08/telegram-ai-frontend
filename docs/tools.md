# Connect a tool service to a group

The frontend can delegate specific functions to an HTTP service you operate. Shared chats, voice notes and the built-in parallel team work without that service. Group tool access starts disabled. The frontend never starts a tool server.

## Connect and verify

1. Run a trusted service on loopback. Inspect its catalog with `curl --fail http://127.0.0.1:8400/tools`. It should return the JSON array described below. Offer only capabilities that every member may use.
2. Stop any existing poller for this token. From the checkout, choose one of the following commands and follow the pairing prompts if the group is new.

    ```bash
    # One conversation and controls shared by all members
    scripts/start --shared --tools-url http://127.0.0.1:8400/tools

    # Independent conversations and controls for each member
    scripts/start --group --tools-url http://127.0.0.1:8400/tools
    ```

3. Select a chat model that supports structured function calls. Open `/tools` to check availability and choose the functions to use. Try `/ask Search for the Python tutorial and cite the official page` if the service provides search. A reply lists the functions the model attempted. Check the service result before relying on any side effect.
4. To revoke access, stop the poller and run `scripts/start --no-tools`. Include `--service` when managing the bot as a systemd user service.

The URL identifies the catalog itself. Use HTTP with an explicit port on `127.0.0.1`, `localhost` or `[::1]`. A custom path such as `/api/functions` works. Forward remote services to loopback over a trusted tunnel. Credentials, query strings, fragments and redirects are unsupported. Only the operator can set the service URL or grant the bound group access. Enrollment must finish before the first catalog request.

**Granting access lets group members use every supported capability the service advertises**, including capabilities added later. Any member can re-enable a function in Telegram. Enforce permanent restrictions at the service. Shared mode saves the group's choices across restarts. Separate mode keeps member controls distinct, but the swarm board, memory and task list still belong to the group.

## HTTP contract

`GET /tools` must return a JSON array of function definitions. This minimal catalog exposes one tool.

```json
[
  {
    "type": "function",
    "function": {
      "name": "web_search",
      "description": "Find public pages and return titles, excerpts and URLs.",
      "parameters": {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"]
      }
    }
  }
]
```

The frontend ignores unknown names, malformed definitions and duplicate valid names. It passes the selected definitions to the model with `tool_choice` set to `auto`. Only structured `tool_calls` can trigger requests. Text resembling DeepSeek tool markup is filtered from previews and leads to a fresh synthesis attempt.

For each accepted call, append `/<name>` to the catalog URL. The frontend sends the argument object as the entire JSON body of the POST. A successful service returns an object with a `result` key. For example, a service implementing the catalog above could accept this request and return the response below.

```bash
curl --fail http://127.0.0.1:8400/tools/web_search \
  -H 'Content-Type: application/json' \
  -d '{"query":"Python tutorial"}'
```

```json
{"result":[{"title":"The Python Tutorial","url":"https://docs.python.org/3/tutorial/"}]}
```

A string result goes directly to the model. Other JSON values are serialized. Each result is clipped to 14,000 characters. Use a non-success HTTP status for errors. The frontend supplies a generic error to the model. Catalog requests use a four-second timeout and invocations use a 220-second timeout. Each request has a budget of 16 calls, shared across swarm workers. Each worker can make up to six model rounds before a final tool-free synthesis. The planner and writer receive no functions.

## Supported functions

These examples follow the reference service. The catalog controls the exact argument schema for your implementation.

| Name | Purpose | Example arguments |
| --- | --- | --- |
| `web_search` | Find sources | `{"query":"Python tutorial","max_results":3}` |
| `fetch_page` | Read a page or document | `{"url":"https://example.org/","max_chars":2000}` |
| `view_image` | Ask about an image URL | `{"url":"https://example.org/chart.png","question":"What is on each axis?"}` |
| `browse` | Interact with a browser | `{"url":"https://example.org/","session":"research"}` |
| `run_code` | Calculate in an operator-provided sandbox | `{"code":"print(sum(range(10)))","session":"math"}` |
| `swarm_memory` | Store or retrieve a group note | `{"action":"get","key":"topic"}` |
| `swarm_tasks` | Track shared work | `{"action":"list"}` |
| `swarm_board` | Read or post group updates | `{"action":"read","channel":"research","limit":5}` |

For `browse` and `run_code`, a nonempty session alias becomes an opaque name scoped to the tool, conversation and worker. Use ephemeral sessions when the argument is absent. For all three `swarm_*` functions, the frontend supplies `swarm` and `agent`, replacing model-provided values. The service must enforce these boundaries.

## Deployment checks

- Validate arguments and restrict outbound network destinations in the service. Run code and browser workers in isolated environments with resource limits, no host secrets and no privileged sockets. Keep code execution offline. The frontend provides routing and access checks. Your service implements the sandbox.
- Tool inputs and results may reach third parties, the selected model and everyone in the group. Treat all returned text as untrusted. Configure retention and deletion in the external service. Deleting a local chat leaves external data and Telegram messages intact.
- An unavailable catalog or incompatible chat API can leave the model answering without tools. Check the `/tools` panel and confirm the model emits structured calls. Run `scripts/start --test` for offline connector and protocol checks. See [security guidance](../SECURITY.md) and [the connector implementation](../frontend/group_tools.py).
