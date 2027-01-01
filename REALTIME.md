# Realtime and Voices guide (v1.3.0)

[README](README.md) | [日本語](REALTIME.ja.md)

The gateway provides a cascade-based Realtime engine, combining independently deployed STT, LLM and TTS services with server-side voice activity detection (VAD). It implements a subset of the OpenAI Realtime GA WebSocket protocol, not full compatibility.

## Installation and setup

Back up the SQLite database using the administration dashboard before upgrading. The installer preserves the existing database. The installer includes all runtime Python dependencies (Realtime, MCP and Trafilatura). The Silero VAD model is still installed separately:

```bash
sudo ./install.sh
curl -fL https://raw.githubusercontent.com/snakers4/silero-vad/master/src/silero_vad/data/silero_vad.onnx -o silero_vad.onnx
sudo install -m 0644 silero_vad.onnx /opt/openai-compat-gateway/silero_vad.onnx
sudo systemctl restart openai-compat-gateway
```

Verify the downloaded model before installation. Use the standard 8/16 kHz ONNX model with `state` and `sr` inputs. The model is not bundled. Set `GATEWAY_VAD_MODEL` in a systemd service override to use another path. ONNX Runtime is unnecessary for manual audio commits with VAD disabled; ordinary HTTP proxying does not require these ML libraries.

## Voices

Register and publish a TTS model supporting `POST /v1/audio/speech` first. In the Voices tab, register a public voice ID (e.g. `sakura-calm`), published TTS model (`irodori-tts`), upstream voice ID (`voice_001`), and optional extra JSON parameters:

```json
{"irodori":{"caption":"Speak gently and calmly."}}
```

Use the public voice ID with an Integration Key in `/v1/audio/speech` or Realtime. Multiple public voices can share an upstream voice with different synthesis parameters. Unregistered voice IDs are passed through unchanged; a registered voice belonging to a different TTS model is rejected. Explicit request fields override profile defaults at the top level. Passthrough Keys do not perform voice rewriting.

## Realtime profiles

Register published STT, LLM and TTS models supporting `/v1/audio/transcriptions`, `/v1/chat/completions` and `/v1/audio/speech`, respectively. In the Realtime tab, create a public virtual model ID such as `realtime-fast`, select these three models and a default voice, and configure VAD.

- For transcription-only profiles, leave both LLM and TTS empty.
- Set the TTS PCM sample rate to the actual upstream rate (default 24000; use 48000 if the server returns 48 kHz PCM). Realtime output is converted to 24 kHz mono signed 16-bit little-endian PCM.
- Reasoning Effort: `auto`, `none`, `low`, `medium`, `high`. `auto` omits `reasoning_effort`; all other choices send the corresponding value to the LLM. Start with `none` for voice conversations if supported. Legacy empty, `minimal`, `xhigh` and `max` settings are treated as `auto`. Start a new session after changing a profile.
- Grant the Integration Key `WS /v1/realtime` and the public Realtime model ID. The virtual model authorizes its configured upstreams without separate direct-access permissions. Existing all-model/all-endpoint keys can access new Realtime profiles.

## WebSocket protocol

Connect to `wss://ai.example.com/v1/realtime?model=realtime-fast` with `Authorization: Bearer <integration-key>`. Passthrough Keys support HTTP only.

```json
{"type":"session.update","session":{"type":"realtime","instructions":"Answer concisely.","audio":{"output":{"voice":"sakura-calm"}}}}
```

Send base64-encoded 24 kHz mono PCM16 via `input_audio_buffer.append`. The server runs VAD in 32 ms frames. Set `session.audio.input.turn_detection` to `null` for manual commits; send `input_audio_buffer.commit` and `response.create` for a conversation response. Audio is delivered in `response.output_audio.delta`; synthesis text is delivered in `response.output_audio_transcript.delta`. Clients must stop and discard queued playback on interruptions. AEC is the responsibility of the client or audio hardware.

For transcription-only connections use `?intent=transcription` if exactly one authorized transcription profile exists, or `?intent=transcription&model=<ID>` to select one explicitly. Results arrive as `conversation.item.input_audio_transcription.completed`. Recognition runs after each speech segment; partial transcription while speaking is not implemented.

## Input transcription lifecycle

Each accepted microphone-buffer commit emits `input_audio_buffer.committed` and `conversation.item.added` with the same item ID. The placeholder is excluded from LLM input until recognition finishes. The item is finalized with `conversation.item.done`, then exactly one transcription terminal event when client-visible transcription is enabled and the connection remains usable:

| Outcome | Terminal event | History / automatic response |
|---|---|---|
| Nonempty transcript | `conversation.item.input_audio_transcription.completed` | Retained; VAD `create_response` controls automatic response |
| Empty or whitespace-only transcript (including a null STT text result for legacy backends) | `conversation.item.input_audio_transcription.completed` with `transcript: ""` | `conversation.item.deleted` follows; no automatic response; an already performed VAD-onset interruption is not undone |
| STT failure | `conversation.item.input_audio_transcription.failed` | Item deleted; no automatic response |
| Client deletes a committed item while STT is pending | `conversation.item.input_audio_transcription.failed`, code `transcription_cancelled` | Item deleted; later STT result cannot restore it |

Use `item_id` and `content_index` to correlate events. Clearing the input buffer with `input_audio_buffer.clear` only discards uncommitted audio; it emits `input_audio_buffer.cleared` and does not cancel committed items. `response.cancel` cancels model output, not STT. On disconnect, queued and running STT jobs are cancelled locally; no terminal notification can be delivered over a closed connection. A rejected commit produces `error`, not a transcription event. With `create_response: false` or manual commit, clients can send `response.create`; the default-conversation request waits for queued STT before generating. An explicit response request after an empty transcript can still generate a proactive response (it is not an automatic response).

Compatibility notes: automatic removal of empty/failed audio, the cancellation error code, serialized recognition, and waiting for STT before default-conversation generation are local cascade policies. The default response handler waits inline for outstanding STT, so subsequent WebSocket events may be delayed during that wait; clients needing to delete pending audio should do so before requesting a default response. No partial transcription, ASR logprobs/usage, raw microphone item retrieval, semantic VAD, or native speech-to-speech processing is provided. Microphone STT remains required internally even if the session transcription setting is null; client-visible transcription events and item transcripts are then suppressed. Direct recorded-audio input is a separate feature. Response usage and rate-limit updates are not synthesized. The implementation uses GA `conversation.item.added` / `conversation.item.done` rather than emitting duplicate legacy `conversation.item.created` events. Model-generated items currently use `response.output_item.added` / `response.output_item.done` without the additional default-conversation item lifecycle notifications described by the official API. Standard VAD interruption happens at confirmed speech onset; only legacy clients explicitly sending `speech_start_ms` retain deferred interruption. `idle_timeout_ms` is not implemented. These are scope limits, not full OpenAI protocol parity.

## Browser test conversation

Open the API Test tab and choose Realtime (or open `/admin/realtime-test` directly). Select a model and voice and start the conversation. No API key is required. HTTPS (or a browser-trusted local secure context) and microphone permission are required. Chrome or Edge is recommended.

Browser-native AEC, noise suppression and automatic gain control are enabled by default. AudioWorklet converts microphone input to 24 kHz PCM16, and Web Audio handles playback. Device selection and AEC effectiveness depend on the browser and acoustic environment.

The private `/admin/realtime-test/ws` endpoint validates the administrator session and CSRF token and uses the same Realtime engine as the public endpoint. The public endpoint still requires an Integration Key. Enable WebSocket Upgrade for this admin path if using a reverse proxy.

## Apache reverse proxy

Apache 2.4.47 or later supports WebSocket Upgrade through `mod_proxy_http`. For a deployment already forwarding to an HTTPS reverse proxy on port 18765, add `upgrade=websocket` to the existing rule in the TLS virtual host:

```apache
SSLProxyEngine On
ProxyPreserveHost On
ProxyPass        /v1/ https://127.0.0.1:18765/v1/ upgrade=websocket
ProxyPassReverse /v1/ https://127.0.0.1:18765/v1/
```

```bash
sudo apache2ctl configtest
sudo systemctl reload apache2
```

The upstream port is an example, not a gateway default. Preserve existing TLS verification settings and the upstream address. If proxying directly to the default gateway, use `http://127.0.0.1:8765/v1/` instead. Allow Upgrade on the admin test path separately when needed. HTTP APIs and Realtime were verified at the same HTTPS base URL in the deployment described above.

## Open WebUI

In audio settings, select Realtime call mode and the OpenAI / OpenAI-compatible provider (labels vary by version).

| Setting | Example |
|---|---|
| API base URL | `https://ai.example.com/v1` |
| API key | Integration Key authorized for Realtime |
| Voice model | `realtime-fast` (public Realtime profile ID) |
| Voice | `sakura-calm` (public voice ID) |
| Input transcription model | Profile default or another authorized published STT model |

`session.update` can select a published STT public ID using `session.audio.input.transcription.model`. The initial value is the profile default; omitting the field in an update preserves the current value. To restore the default, explicitly select its ID. Selecting an alternate STT requires its ID (or `*`) in the same Realtime API key's model allowlist; direct REST transcription permission is not required. Unavailable, unpublished, non-STT and unauthorized choices are rejected without changing the session. Committed audio retains its transcription model, language and prompt at commit time; alternate-model authorization is checked again at recognition time. `transcription: null` disables client-visible transcription events and hides the transcript in conversation item notifications, while internal cascade STT still uses the default model. It is rejected for transcription-only profiles. The supported transcription fields are `model`, `language` and `prompt`; unsupported options (including `languages` and `keywords`) return an error rather than silently being ignored.

Use the virtual Realtime model ID, not the TTS model ID. The LLM must support function calling for Open WebUI's tool-based conversation flow. Configure the appropriate tool parser and automatic tool choice on vLLM where required. Voice calls have been verified with Open WebUI in the user's deployment; individual tool workflows and full event compatibility have not been exhaustively tested.

## Official Python SDK: interactive text chat

```bash
pip install -U 'openai[realtime]'
export GATEWAY_API_KEY='your-key'
```

```python
import asyncio
import os
from openai import AsyncOpenAI

client = AsyncOpenAI(
    base_url="https://ai.example.com/v1",
    api_key=os.environ["GATEWAY_API_KEY"],
)

async def main():
    async with client.realtime.connect(model="realtime-fast") as conn:
        await conn.session.update(session={
            "type": "realtime",
            "output_modalities": ["text"],
            "instructions": "Answer concisely.",
        })
        while True:
            text = await asyncio.to_thread(input, "User > ")
            if text.strip() == "/exit":
                break
            if not text.strip():
                continue
            await conn.conversation.item.create(item={
                "type": "message", "role": "user",
                "content": [{"type": "input_text", "text": text}],
            })
            await conn.response.create()
            print("AI > ", end="", flush=True)
            async for event in conn:
                if event.type == "response.output_text.delta":
                    print(event.delta, end="", flush=True)
                elif event.type == "response.done":
                    print()
                    break
                elif event.type == "error":
                    print(event)
                    return

asyncio.run(main())
```

Replace the URL and model ID. Conversation history is session-local and is not automatically restored after disconnecting. This example waits for each response; it is not an interruptible keyboard client.

## MCP server integration (initial implementation)

Register a trusted Streamable HTTP endpoint in **Tools → External MCP Servers**, inspect its tools with **Tools**, explicitly allow selected tools (or opt in to all tools), enable the server, and assign it to a Realtime profile. Select **None** or **API key** authentication. Enter the key directly; the default header and prefix are `Authorization` and `Bearer`. For `X-API-Key`, set the header accordingly and leave the prefix empty. The key is stored in plaintext in SQLite and is never returned by the admin API. Leave the key blank when editing an existing authenticated server to retain it (a changed URL requires re-entry). Selecting None removes the stored credential. Changes apply to subsequent discovery and tool calls without restarting Gateway; changed credentials invalidate the session discovery cache on its next use. In-flight MCP operations are not revoked. Use HTTPS for authenticated endpoints. Environment-variable authentication is no longer supported; existing unauthenticated servers continue to work. All tools are denied by default. Profiles with neither built-in tools nor MCP assignments retain the legacy response path; standard HTTP APIs are unchanged.

The conversation LLM must support Chat Completions function calling. The Gateway discovers tools, maps their names to unique upstream function names, executes allowed calls, inserts results into the conversation, and continues text/audio generation in the same response. Client-owned `function` calls are still emitted for client execution; when mixed with MCP calls, the client must submit all function outputs before sending `response.create`.

An optional `tools` entry such as `{"type":"mcp","server_label":"fusionvrm","require_approval":"never"}` selects an administrator-registered server from the profile. `server_url`, if supplied, must match the registered URL. An `allowed_tools` array can further narrow the administrator's allowlist. Client-supplied credentials and arbitrary endpoints are rejected. Without explicit MCP entries, enabled profile servers are used automatically; `tool_choice: "none"` disables tools for the response.

This initial subset uses MCP SDK v1 and Streamable HTTP only, with administrator preapproval (no interactive approval events, OAuth, legacy SSE transport or stdio). It emits basic `mcp_list_tools.*`, `response.mcp_call_arguments.*`, `response.mcp_call.*` events and `mcp_call` items. Calls are sequential, limited to eight MCP rounds and sixteen calls in MCP-containing rounds, with a configurable timeout (default 30 seconds) and 64 KiB result limit. Identical failed calls are not retried within the same response. Binary content is omitted from model-visible results. Discovery and each tool call use separate SDK sessions, so server session-local state is not preserved. Cancelling a request does not undo an external side effect. Only trusted MCP servers and tools should be enabled. Full official API/SDK/client interoperability is not yet established.

### MCP availability and recovery

Realtime discovery runs in parallel across selected servers, with a deadline of the smaller of the configured timeout and 3 seconds per server. Successful tool lists are cached for 30 seconds within the Realtime session. A discovery or execution exception invalidates the affected cache and temporarily excludes that server for 30 seconds. The next response after the cooldown probes it again; there is no background reconnect task. A changed server configuration is treated separately. Actual tool execution retains the configured timeout.

With `tool_choice: "auto"`, an unavailable MCP server does not prevent normal text/audio replies, healthy MCP calls, built-in tools, or client-owned function calls. The LLM receives an instruction to explain the limitation when a missing tool is needed. The `mcp_list_tools.failed` event includes a Gateway-specific `server_label` diagnostic field. Server ID, stage and exception type are logged without raw exception messages or credentials. Explicitly forced unavailable MCP tools, or `required` with no available tools, fail explicitly rather than silently overriding the requested tool choice. Existing authorization and allowlist checks remain in effect.

## Function calling and chat template compatibility

The engine converts function `tools` and `tool_choice` from `session.update` or `response.create` to Chat Completions parameters. It emits function call items and argument delta/done events. Execute functions on the client, submit `function_call_output` using `conversation.item.create`, then send `response.create`. Upstream LLM tool support is required.

Before sending an LLM request, the engine combines session instructions and system messages in encounter order into one leading system message. Other roles retain their relative order and the original session history remains unchanged. The original positions of later system instructions are lost in the upstream request. This normalization does not apply to ordinary Chat Completions passthrough/integration requests.

## Troubleshooting

```bash
sudo journalctl -u openai-compat-gateway -f
```

| Symptom | Check |
|---|---|
| WebSocket HTTP 403 | Integration Key, Realtime permission, public model ID |
| HTTP works but Realtime fails | Proxy WebSocket Upgrade configuration |
| Provider rejected voice configuration | Model, voice, session settings and supported events |
| Voice provider rejected a request | Upstream STT/LLM/TTS HTTP errors |
| System message must be at the beginning | Use a version with Realtime system-message normalization |
| Incorrect voice pitch or speed | Actual upstream PCM sample rate |
| AI interrupts itself | Browser AEC, headphones or AEC-enabled audio hardware |
| Slow responses | Reasoning Effort, VAD silence duration and backend latency |

For Realtime responses without a user message, the Gateway adds a nonempty synthetic user trigger only to the upstream Chat Completions request, preserving the leading system instructions and assistant/tool order. This avoids strict chat-template failures (for example, `No user query found in messages.`). The trigger is never written to conversation history or emitted as a conversation item. Requests with a user message are unchanged. `tool_choice: "none"` omits upstream tools and tool_choice, and bypasses server-owned tools.

Upstream HTTP errors are logged by stage and status code. LLM error bodies are now logged by default (up to 4096 bytes read, 2000 characters displayed, with common credential and media patterns redacted), alongside the response ID and message structure (roles, text lengths, content-part types and tool configuration, not prompt bodies). DEBUG logging also emits request structure for successful LLM requests. Set `REALTIME_LOG_UPSTREAM_ERRORS=0` to suppress error-body logging, or `=1` to enable it for STT/TTS as well. Provider errors may contain conversation text or sensitive information despite best-effort redaction; protect logs. For LLM HTTP failures, the bounded redacted detail is also returned to the originating client through the standard `error` event and `response.done.response.status_details.error.message`; disabling body logging does not disable client error details. No new client event is required.

## Scope and limitations

- WebSocket GA subset only; WebRTC, client secrets, SIP, semantic VAD and arbitrary `response.input` are not implemented.
- STT runs after speech segments. LLM streaming overlaps sentence-level TTS, but the complete upstream audio response for each sentence is received before its chunks are sent. TTS is triggered by sentence-ending punctuation (`。．！？!?`), not commas, newlines, or a fixed character count. Any unfinished text is synthesized when LLM generation ends. True streaming PCM from the TTS backend is not implemented.
- Cancellation stops gateway tasks; stopping upstream inference depends on the backend. `conversation.item.truncate` validates the assistant audio item and emitted duration, retains its item ID and removes its transcript from the LLM context. Exact played audio reconstruction/retrieval is not implemented.
- Official SDK text conversation, browser test conversation and Open WebUI voice calls have been reported working in the user's deployment. Mock tests cover basic connection, STT, LLM, TTS, voice mapping, authorization and function calling. Two pre-existing tests for old Irodori/Kokoro custom endpoints via Integration Keys remain failing in the dev6 baseline. This documentation update does not rerun the tests.
- Actual sample rates, VAD models, response latency, concurrent-user capacity and security should be validated in each deployment before public exposure.

References: [OpenAI Realtime guide](https://developers.openai.com/api/docs/guides/realtime) · [Silero VAD](https://github.com/snakers4/silero-vad)

### Diagnosing consecutive speech turns

Set `Environment="REALTIME_DEBUG=1"` in the systemd service override and restart the service. Inspect `journalctl -u openai-compat-gateway -f` for event types, IDs and response state. Audio chunks and conversation text are excluded. Disable this setting after diagnosis.

### Speech onset and interruption

The Realtime profile's `speech_start_ms` (32–1000 ms, default 160) requires consecutive voiced frames, rounded up to 32 ms. It is an internal VAD setting, not included in the default `session.created`/`session.updated` turn detection object. The pre-roll buffer holds `prefix_padding_ms` (profile: `prefix_ms`) plus the effective onset duration (460 ms by default). With standard `interrupt_response: true`, a confirmed VAD onset emits `input_audio_buffer.speech_started` and cancels the active default response without waiting for STT; independent responses are unaffected. The WebSocket client should stop playback, discard queued audio and truncate the assistant item to its played duration. Empty transcripts are discarded but do not undo an onset cancellation. Older queued transcriptions still complete and remain in context, but a newer confirmed interrupting onset supersedes their automatic response. With interruption disabled, automatic responses wait for existing generation to complete (a local cascade policy).

Migration: old clients that explicitly send the legacy `speech_start_ms` field in `session.audio.input.turn_detection` retain ASR-confirmed interruption and their onset override. New clients should not send that field; reconnect with a standard session update to use the standard policy. The legacy behavior is temporary, not required for new clients. Enable `REALTIME_DEBUG=1` for server diagnostics and the test-page debug checkbox for browser playback-stop reasons.

## Built-in tools

Configure and enable tools in **Tools → Built-in Tools**, then select them in the Realtime profile. For SearXNG, enter the base URL without `/search`, save settings, and run the single-tool test.

Select names in the Realtime profile `builtin_tools` array and enable them individually in admin settings. Admin endpoints `POST /admin/api/builtin-tools/{name}` (settings) and `POST /admin/api/builtin-tools/{name}/test` (JSON arguments, saved settings) require admin authentication and CSRF. Built-ins are exposed to the upstream model as `builtin__` functions; the Gateway reuses `mcp_call` events with `server_label: builtin` as a local extension, not an actual MCP connection. The client does not submit tool results. Built-ins and external MCP share the eight-round and sixteen-call limits. Profiles selecting built-ins have a 120-second cumulative tool execution budget, excluding discovery, LLM and TTS. External content is untrusted; prompt injection is not fully prevented.

### HTTPS and private certificate authorities

The default systemd service sets `SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt`. Register private CAs in the OS trust store. Web search and web fetch explicitly use the Python default SSL context without environment-derived HTTP proxies. Certificate and hostname verification remain enabled.

### Tool execution latency

Server-owned tools start once the LLM finishes generating their arguments, overlapping with TTS for preceding speech. The next inference round waits for both tool execution and preceding audio delivery to preserve audio order. External MCP tool definitions are cached for 30 seconds within each Realtime session. Configuration or credential changes trigger fresh discovery, and execution-time authorization checks remain in place. Administrative discovery bypasses this cache. MCP connections are still established per call, and tools execute sequentially.

### Tool argument streaming

Function calls, external MCP calls and built-in tools share one argument event pipeline. `response.output_item.added` starts with empty `arguments`; each upstream argument fragment is forwarded as the corresponding `response.function_call_arguments.delta` or `response.mcp_call_arguments.delta` once the registered tool name is unambiguous. Earlier fragments are buffered and replayed in order. If a name is also a prefix of another registered name, classification may wait until generation ends. Output indices are assigned when items are announced; item IDs and client function call IDs remain stable. Concatenated deltas equal the final `arguments` in the corresponding `.done` event. Clients should treat `.done` as the final value, not append it, and check item/response status before executing a client function. On interruption, announced calls are finalized with incomplete status; unresolved names are not published as executable calls. Server tools execute only after upstream generation completes and existing permission and argument checks succeed. Tool results are still sent as complete output items. TTS overlap and the session-local discovery cache are unchanged. The browser test page displays argument fragments and flags mismatches.

### TTS reading filter

The authenticated standard key's settings are captured at connection time. Sentence conversion and synthesis run in separate ordered tasks and are cancelled together on interruption. Display text, audio transcript, history and tool arguments remain unchanged. Reconnect to apply setting changes. See README.md for details.

## Image input (Vision)

Enable **Image input (Vision)** in the Realtime profile and select an image-capable Chat Completions LLM. Existing profiles default to disabled. Send a standard Realtime client event (no FusionVRM-specific extension):

```json
{"type":"conversation.item.create","item":{"id":"image_1","type":"message","role":"user","content":[{"type":"input_image","image_url":"data:image/jpeg;base64,...","detail":"auto"}]}}
```

Replace `...` with actual base64-encoded JPEG bytes. PNG is also supported. The server emits `conversation.item.added` and `conversation.item.done` without invoking the LLM. Wait for `conversation.item.done` before the next voice question or `response.create`. Images and text may share a message, and consecutive user items containing images are combined into one multimodal Chat Completions message upstream. Item IDs remain separate. Subsequent turns and tool rounds retain images until `conversation.item.delete` or session close. An image arriving after a request starts is not guaranteed to affect that request.

Gateway-specific decoded-image defaults: 5 MiB per image, 32 images and 32 MiB total per session (configurable up to 10 MiB, 64 images and 64 MiB respectively). WebSocket/proxy frame limits also apply. No remote URL fetch, resizing, automatic eviction or disk persistence. Base64 and image signatures are checked; full image decoding is left to the upstream model. Image contents are not included in normal Gateway debug logs. An upstream error log enabled explicitly may still expose provider-echoed content. The backend must support image inputs and, for tool-enabled sessions, tools with image inputs. The browser Realtime test supports JPEG/PNG registration, deletion and a text question; microphone forwarding is paused during image registration, so speak after acknowledgment.

This is a Realtime API subset, not full protocol emulation. Assistant audio history, direct function-call item creation through `conversation.item.create` remain unsupported. Custom `response.create.input` is supported as described below. For live microphone audio use `input_audio_buffer.append` and `input_audio_buffer.commit` or server VAD. Unsupported item/content types now produce more specific errors. For explicit insertion use `previous_item_id` (message items only); avoid inserting within a tool-call/result sequence. For visual-triggered VAD, disable automatic response creation if necessary and send `response.create` only after the image acknowledgment and audio commit.

Reference: https://developers.openai.com/api/reference/resources/realtime/client-events

## Recorded audio input

Enable `audio_enabled` (default false) in the Realtime profile and select an audio-capable LLM. Send a user `conversation.item.create` with `input_audio` containing base64 raw 24 kHz mono signed PCM16 little-endian (no WAV header). Gateway validates and retains the audio as a lossless PCM WAV in Chat Completions `input_audio` format. Registration emits `conversation.item.added` and `conversation.item.done` without STT, LLM inference or playback interruption. No transcription event is emitted for registered audio. Send `response.create` or a subsequent spoken question after acknowledgment. The upstream must support `input_audio` with WAV and streaming, and tools if used; unsupported audio is not silently transcribed. Images, audio and text may be mixed. Delete items using `conversation.item.delete`.

Each part must be at least 100 ms, with at most 120 seconds total per item and 32 MiB raw PCM per session (Gateway-specific limits). Audio is retained in session memory, not persisted. The browser decodes supported files to 24 kHz mono PCM16; source files are limited to 32 MiB. Codec support varies by browser. The file selector follows the profile permissions. Microphone input continues to use the existing STT path; TTS, Yomi filters and tool streaming remain unchanged. Audio playback/retrieval and full native Realtime audio processing are not implemented.

## Proactive responses and independent inference

The following standard Realtime client events can be used without a microphone turn. See [OpenAI Realtime client events](https://developers.openai.com/api/reference/resources/realtime/client-events) and [server events](https://developers.openai.com/api/reference/resources/realtime/server-events).

```json
{"type":"response.create","response":{"instructions":"Tell the user that the timer has expired.","output_modalities":["audio"],"tool_choice":"none"}}
```

The response uses the session's conversation by default (`conversation: "auto"`). Per-response `instructions`, `output_modalities`, `tools`, `tool_choice`, and `max_output_tokens` do not change session defaults. `tool_choice` supports `auto`, `none`, `required`, a named client function, or a registered MCP server/tool selection (`{"type":"mcp","server_label":"demo","name":"echo"}`). Explicit `tools: []` disables all tools for this response, including profile-provided server tools. Server tool access is still restricted to administrator-approved tools. Some upstream chat templates require a user message; supply a user item in `input` if a system-only prompt is rejected.

```json
{"type":"response.create","response":{"conversation":"none","output_modalities":["text"],"instructions":"Analyze the image. Do not address the user.","tool_choice":"none","metadata":{"purpose":"vision"},"input":[{"type":"item_reference","id":"existing_image_item"},{"type":"message","role":"user","content":[{"type":"input_text","text":"Is anything unusual?"}]}]}}
```

`input` replaces the response context; `[]` explicitly clears it. Omission uses the current default conversation context. Input accepts messages with text, image and direct audio (subject to the existing profile permissions and limits), references to existing default-conversation items, and explicit function-call/result pairs. Developer text is mapped to system text for compatibility with local Chat Completions templates. Input is not itself appended to the default conversation. An independent response (`conversation: "none"`) keeps all assistant outputs and server tool results private to that response. To continue an independent client-function call, submit its function-call item and corresponding `function_call_output` in the next `response.input` (along with the desired original context); do not submit the output into the default conversation. Independent responses can run concurrently with the default response; the Gateway caps active independent responses at four per session and `input` at 100 items. No additional inference is performed automatically by the Gateway; the client supplies the trigger.

Use `response.created.response.id` and `response.done.response.id` to track responses and each delta's `response_id` to route streaming output. `metadata` is echoed in the response object, and `conversation_id` is null for independent responses. A second explicit default-conversation response while one is active returns an error rather than starting a second writer. Standard VAD interruption cancels the default response at confirmed speech onset, not independent inference. Explicit legacy clients retain ASR-confirmed interruption. If automatic response creation is enabled, do not also issue `response.create` for the same turn. With automatic creation disabled, send `response.create` after committing audio. If STT is still pending, the Gateway immediately reserves the default response and emits `response.created`; only the response task waits for the already committed transcriptions. The WebSocket continues receiving events, including `response.cancel`, audio append/clear/commit, item deletion and session updates. Cancellation (including standard VAD onset) terminates the response with `response.done` / `cancelled`, not the transcription itself. Independent responses do not wait on this barrier. An accepted explicit response supersedes automatic response scheduling for the pending committed audio, even if the explicit response is subsequently cancelled. Do not send a duplicate explicit response for the same turn. Audio committed after the request does not extend the barrier. If STT fails, is deleted or produces no text, the existing policy of discarding that item and using remaining conversation context is unchanged; the client still receives the applicable transcription events. STT jobs themselves remain ordered and retain their existing upstream timeout.

```json
{"type":"response.cancel","response_id":"resp_to_cancel"}
```

Omit `response_id` to cancel the default response. An inactive/unknown response produces an error without closing the connection. Wait for `response.done` with `status: "cancelled"` before starting replacement speech. A cancel stops Gateway LLM/TTS/yomi tasks and drains their completion events; upstream inference or tool side effects may continue depending on the backend. Independent responses may still emit their own events; clients must route by ID and stop/discard queued local playback. A new response can be created on the same connection after failure/cancellation.

```json
{"type":"conversation.item.truncate","item_id":"assistant_audio_item","content_index":0,"audio_end_ms":500}
```

The client must report its actual played duration. The Gateway rejects unknown/non-audio items, nonzero content indices and durations beyond the audio already sent. Truncation cancels the active default response if it owns that audio item, records the truncated duration and removes its transcript (including text associated with tool calls) from future LLM context. The item ID remains addressable. This local cascade does not retain assistant PCM or reconstruct the spoken prefix from word timestamps; it therefore cannot replay the retained portion or reproduce native audio-context semantics exactly. The client must clear its own audio playback buffer. Independent audio outputs are not conversation items and cannot be truncated through the default conversation.

The ordinary microphone STT, sentence-wise TTS and yomi filtering paths remain in place. Concurrent independent inference may compete for compute on the same backend; no real-device latency guarantee is implied. Usage statistics are not synthesized. This is a subset of the official Realtime API, not a native speech-to-speech implementation.

### MCP credential backup

MCP API keys are stored in plaintext in SQLite and included in database backups. Protect both the database and backups as credentials. The standard service uses a dedicated service account, database mode 0600, state directory mode 0700 and UMask=0077. No separate key file is required. Restore the SQLite backup using the existing restore procedure.

### TTS Yomi emoji control

The TTS Yomi profile assigned to the API key can enable emoji filtering and automatic expression annotation. Only sentence-level synthesis input is changed, not conversation history or original response transcripts. On timeout, the original text is filtered according to the removal setting. Empty filtered segments skip synthesis. No custom events are added.


### Irodori-TTS v5 expression format

The Yomi profile also supports `expression_format: "tags"` (v5), `"emoji"` (legacy), and `"none"`. v5 annotations are applied to the existing synthesis segment only; scoped tags must close within that segment. No additional Realtime events or model calls are introduced.

For v4/v4.1 expression mode, `emoji_source: "irodori"` automatically selects the built-in 39 emoji definitions; Legacy custom definitions are ignored in favor of the built-in list. No Realtime event changes are required.

### STT language and model discovery

Set `stt_language` in a Realtime profile to a two-letter ISO 639-1 code (e.g. `ja`, `en`), or leave it blank (default) for upstream automatic detection. Override per session via `session.update` at `session.audio.input.transcription.language`; an empty string or null resets detection to automatic. The STT Transcription API Test also exposes the language field.

Model discovery is isolated per backend. Failed discovery preserves the last successful model list and suppresses automatic retries for 30 seconds; manual refresh retries immediately. Normal inference routes using saved model settings rather than polling every backend. Use the model-list API or admin refresh to discover changes. A successful discovery still reflects removed models.

The built-in test page now interrupts playback on speech_started and truncates using estimated Web Audio playout time. Speech onset duration is a read-only profile setting.
