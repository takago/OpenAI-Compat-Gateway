# OpenAI-Compat-Gateway

**OpenAI-Compat-Gateway is a lightweight, self-hosted API access-management gateway for OpenAI-compatible APIs and their provider-specific extensions.** It combines multiple AI servers behind one URL while controlling client access through API keys.

It supports two complementary modes: **Integration** consolidates standard OpenAI endpoints across backends by model ID; **Passthrough** securely routes `/v1/` HTTP requests to one selected backend without requiring the gateway to recognize its custom endpoints. This architecture works with vLLM, SGLang, Irodori-TTS-Server, Kokoro-FastAPI, and other compatible backends. Backends, published models, voice and Realtime profiles, API keys, and usage statistics are managed from a web dashboard.

[日本語版 README](README.ja.md)

Developed by TAKAGO LAB, Kanazawa Institute of Technology. Not an official OpenAI product.


## Features

- Integration of OpenAI-compatible backends, public model IDs, and API key access control.
- **Voice profiles (Voices):** map public voice IDs to upstream voice IDs and configure extra synthesis parameters, shared by standard TTS and Realtime.
- **Realtime API (WebSocket):** virtual models combining VAD, STT, LLM and TTS for voice conversations, text conversations and transcription, with basic function calling and automatic execution of built-in tools (time, calculation, web search and more) and administrator-registered MCP tools.
- Browser-based test conversations with built-in browser AEC, and bilingual administration.

See the [Realtime and Voices guide](REALTIME.md) for setup, official Python SDK and Open WebUI examples, and limitations. WebRTC is not supported.

## API Test (administrator)

Use the **API Test** tab to select published models and exercise Chat Completions, Transcriptions / Translations, Speech, Images (generation, editing, variations), Videos (creation, status, content), Embeddings and Realtime without entering an API key. Advanced settings accept additional JSON parameters. Custom endpoints and API key permission tests are out of scope.

The private routes require an administrator session and CSRF token and reuse standard routing. Public `/v1/` authentication is unchanged. Requests appear as Administrator Test in usage statistics. Conversation and generated output are temporary in the browser; video job mapping uses the existing database mechanism.

Multimodal chat uses `image_url`, `input_audio` and `video_url`. Supported media depend on the backend and model. Microphone recordings are converted to mono 16 kHz PCM WAV in the browser. Uploaded WebM files are also converted for STT. Video jobs are polled every two seconds until completion or failure, and completed videos are loaded automatically. Abort stops the browser request, not necessarily upstream generation.

## Two access modes: Integration and Passthrough

The gateway offers two independent access modes: **Integration Keys** for model-based consolidation of standard OpenAI APIs, and **Passthrough Keys** for transparent access to one selected backend.

| | Integration Key | Passthrough Key |
|---|---|---|
| Routing | By published `model` ID | To one selected backend |
| OpenAI-standard endpoints | Allowed models and endpoint permissions | Available if supported by the selected backend |
| **Custom endpoints** | **Not accessible** | **Accessible**, when the upstream supports them |
| Issued from | API Keys → Add → Integration Key | API Keys → Add → Passthrough Key |

**A Passthrough Key forwards any `/v1/` HTTP path to its assigned backend without inspecting or translating endpoint names or model identifiers.** For example, `GET /v1/audio/voices` is a custom endpoint implemented by Irodori-TTS and Kokoro-FastAPI. Newly added or renamed backend endpoints require no gateway changes, but clients must use the new upstream path.

```text
Same gateway URL (/v1/...)
 ├─ Integration Key → route by published model ID → OpenAI-standard APIs
 │                                          e.g. POST /v1/audio/speech
 └─ Passthrough Key → route to its assigned backend → all /v1/ HTTP APIs
                                               e.g. GET /v1/audio/voices
                                               e.g. POST /v1/audio/voices (Irodori)
                                               e.g. POST /v1/audio/voices/combine (supported Kokoro)
```

Each Passthrough Key is linked to exactly **one registered backend**, regardless of backend type. Multiple keys may target the same backend, or separate keys may target different servers. The gateway controls **which backend** a key may access; it does **not** implement per-endpoint permission rules for Passthrough Keys. Endpoint availability depends on the actual upstream server version.

**Why this matters:** A new or changed `/v1/` endpoint in vLLM, SGLang, Irodori, or Kokoro can be used without updating gateway routing tables. Only the client request path and payload need to match the backend's API. Passthrough is not a compatibility translator: it does not make unsupported endpoints work on a backend.

### WebSocket passthrough

Passthrough keys also forward WebSocket connections under `/v1/` to their assigned backend (HTTP → WS, HTTPS → WSS). Send `Authorization: Bearer <passthrough-key>` during the upgrade. The gateway substitutes the configured upstream bearer key, preserves the path and query, negotiates the requested subprotocol, and relays text and binary messages in both directions. WebSocket redirects are not followed. The maximum message size is 16 MiB (also subject to server and proxy limits). Revoked, expired or disabled keys and disabled or changed backend destinations terminate existing sessions. Integration keys retain the existing integrated `/v1/realtime` API; passthrough keys forward that path to their assigned backend as well.

Authentication must be provided in the upgrade request. No authentication message after upgrade is interpreted by the gateway. Application messages, including JSON, are relayed unchanged. Browser clients that cannot set Authorization headers need a trusted client or server-side bridge.

Apache 2.4.47+ can proxy these connections with `ProxyPass /v1/ http://127.0.0.1:8765/v1/ upgrade=websocket`. Keep the existing proxy configuration if it already supports WebSocket upgrade.

## Installation

Requires Linux (e.g. Ubuntu or Linux Mint), Python 3 with venv support, Git, and systemd. On Ubuntu-based systems, install missing prerequisites with `sudo apt install git python3 python3-venv ca-certificates`.

```bash
git clone https://github.com/takago/OpenAI-Compat-Gateway.git
cd OpenAI-Compat-Gateway
sudo ./install.sh
```

The installer installs all runtime Python dependencies, including Realtime, MCP and Trafilatura, and starts the systemd service. No additional flags are required. Existing databases are preserved. The Silero ONNX model for server-side VAD must still be installed separately; see the [Realtime setup guide](REALTIME.md#installation-and-setup).

The default service uses the OS CA trust store. Register private certificate authorities in the OS trust store before connecting to private HTTPS endpoints.

Open `http://127.0.0.1:8765/admin`, set an administrator password (at least 12 characters), and sign in. Use HTTPS for remote access. Example Caddy configuration:

```caddyfile
ai.example.com {
    reverse_proxy 127.0.0.1:8765
}
```

The API base URL is then `https://ai.example.com/v1`.

### Apache reverse proxy

With Apache 2.4.47 or later, add `upgrade=websocket` to the existing proxy rule to expose Realtime and HTTP APIs at the same base URL. This example targets the default gateway HTTP port; preserve your existing upstream address if different.

```apache
ProxyPass        /v1/ http://127.0.0.1:8765/v1/ upgrade=websocket
ProxyPassReverse /v1/ http://127.0.0.1:8765/v1/
```

```bash
sudo apache2ctl configtest
sudo systemctl reload apache2
```

If exposing the admin test page through the same proxy, allow WebSocket Upgrade for its `/admin/` path as well. See the [guide](REALTIME.md) for an HTTPS upstream example.

## Initial setup

1. **Backends → Add:** register a backend ID and upstream URL (ending in `/v1`). All compatible backends are configured in the same way.
2. **Models:** discover or manually add models, then configure public model IDs and supported endpoints. Irodori and Kokoro models remain visible in this tab.
3. **API Keys → Add:** for an Integration Key, choose allowed models and functions. For a Passthrough Key, choose one registered backend.
4. **Copy the key on issuance:** only a hash is saved, so the full secret cannot be displayed later.

The Backends and Models tabs display only standard endpoints used for integration. Custom endpoints are not enumerated. In the API Keys tab, a lime-colored **Passthrough** badge identifies keys that forward all permitted `/v1/` paths to a single backend.

If the upstream requires authentication, configure its credential in backend settings. Upstream credentials are separate from client-facing gateway API keys.

### Realtime and tools setup

1. **Voices:** register public voice IDs as needed.
2. **Tools → Built-in Tools:** configure and enable the desired tools. For SearXNG search, enter the SearXNG base URL (without `/search`) and ensure JSON output is enabled on SearXNG.
3. **Tools → External MCP Servers:** register trusted MCP endpoints, choose no authentication or enter an API key directly, discover their tools and explicitly allow execution. Credential changes do not require a restart; see [MCP credential backup](REALTIME.md#mcp-credential-backup).
4. **Realtime:** configure STT, LLM, TTS and voice, then select the built-in tools and MCP servers to use. Use a function-calling-capable LLM.
5. **API Test → Realtime:** verify the conversation and tool execution. External clients use an Integration Key permitting the Realtime model and WebSocket endpoint.

See the [Realtime guide](REALTIME.md) for details.

### Managing keys

The **API Keys** tab manages names, expiration dates, enabled status, permissions, rotation, and deletion. The *key name* is an administrative label, *key ID* is an internal numeric identifier, and *API key* is the secret issued to clients.

Issuing a Passthrough Key is sufficient to allow passthrough to that backend; no additional backend ON/OFF switch is required. Disable or delete the key to revoke access. Changing the backend display type does not revoke issued keys.

The **Usage** tab shows request counts and response-start latency for both Integration and Passthrough Keys.

## API examples

The URLs, model names, and environment-variable names below are examples. Replace them with your gateway URL, deployed upstream models, and actual keys.

### Integration Key: speech generation

For a published Irodori model named `irodori-tts`, standard OpenAI speech generation works with an Integration Key, provided the model and endpoint are allowed:

```bash
curl https://ai.example.com/v1/audio/speech \
  -H "Authorization: Bearer $STANDARD_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"model":"irodori-tts","input":"こんにちは","voice":"hadou","response_format":"wav"}' \
  --output speech.wav
```

Integration Keys can also call configured chat, image, and other OpenAI-standard endpoints.

### Passthrough Key: Irodori voice listing and management

A Passthrough Key issued for an Irodori-TTS backend accesses that server's custom endpoints:

```bash
curl https://ai.example.com/v1/audio/voices \
  -H "Authorization: Bearer $IRODORI_KEY"
```

Voice uploads, reads, updates, and deletions follow the Irodori-TTS-Server API. The same Passthrough Key can also call `POST /v1/audio/speech`.

### Passthrough Key: vLLM reranking

When a vLLM server is configured with a compatible reranker model and supports `/v1/rerank`, a Passthrough Key assigned to that vLLM backend can forward the request without gateway-side endpoint registration or model-name rewriting:

```bash
curl https://ai.example.com/v1/rerank \
  -H "Authorization: Bearer $VLLM_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"model":"your-upstream-reranker-model","query":"What is an API gateway?","documents":["An API gateway routes requests.","The weather is sunny."]}'
```

Replace the example model with the actual model served by vLLM. This endpoint depends on the deployed vLLM version and reranker configuration; see the [vLLM serving documentation](https://docs.vllm.ai/en/latest/serving/openai_compatible_server/).

### Passthrough Key: Kokoro voice listing

A Passthrough Key for a Kokoro-TTS backend can retrieve its voices:

```bash
curl https://ai.example.com/v1/audio/voices \
  -H "Authorization: Bearer $KOKORO_KEY"
```

If supported by the installed Kokoro-FastAPI, custom endpoints such as `POST /v1/audio/voices/combine` are also forwarded.

## Upgrade and operations

Back up `/var/lib/openai-compat-gateway/gateway.sqlite3` before upgrading. Existing keys and configuration are preserved through the schema migration.

```bash
git pull
sudo ./install.sh
sudo systemctl status openai-compat-gateway
sudo journalctl -u openai-compat-gateway -f
```

### Security notes

- **A Passthrough Key grants broad access to the assigned backend's `/v1/` API**, including mutating operations such as voice deletion or backend-specific administration APIs exposed under `/v1/`. The gateway does not selectively authorize individual passthrough endpoints. Give these keys only to trusted clients.
- Passthrough Keys support HTTP APIs under `/v1/` only, not WebSockets. Integration Keys support the gateway’s `/v1/realtime` WebSocket endpoint.
- Request bodies are limited to 256 MiB by default; responses support streaming.
- Protect the admin dashboard with HTTPS and access restrictions. Upstream and MCP credentials are stored in SQLite without encryption at rest and are included in database backups. Protect these files as secrets.
- Automated tests use mock upstreams. Validate real Irodori/Kokoro interoperability separately.

## Acknowledgements

Thanks to **Aratako**, developer of [Irodori-TTS-Server](https://github.com/Aratako/Irodori-TTS-Server), and **remsky and contributors**, developers of [Kokoro-FastAPI](https://github.com/remsky/Kokoro-FastAPI).

## License

MIT License. Copyright (c) 2026 TAKAGO LAB.

## Administration interface language

The admin interface supports **English and Japanese**. On first visit, it follows your browser's preferred language. Use the **JA / EN** control at the top right to switch at any time. Your choice is saved in the browser, and it does not change API behavior or stored configuration.

## Built-in Realtime tools

No additional package installation is required. Configure and enable each tool under **Tools / Built-in Tools**, then select it in a Realtime profile. All built-ins default to disabled and existing profiles opt in explicitly.

Tools include get_current_time, get_calendar, calculate and web_search. The single web tool accepts a standalone query or an exact public URL. It replaces separate search and fetch tools. Choose a search provider and a published chat model in Tools. Brave Search API uses up to 20 results per request and tries a second query only if no relevant candidates are found. The optional SearXNG fallback is off by default. The local monthly cap (default 1,000, zero disables requests) counts attempts including failures and admin tests across profiles per UTC calendar month. This is not a billing guarantee. Protect SQLite and its backups, which contain the plaintext Brave key. Leave the key blank to retain it. SearXNG remains the default (base URL, JSON enabled). Direct DuckDuckGo sends only the query to its HTML endpoint, takes up to five results per query and requires no key. SearXNG filters and paging do not apply. HTML changes or rate limits may interrupt access. Auto tries DuckDuckGo first and switches to the configured SearXNG instance on failure, empty results or no relevant candidates. An empty model uses the Realtime conversation model in a separate request. Admin tests use the sole available Realtime conversation model automatically or prompt for a test profile when several models are available. Set reasoning effort to auto to omit it. Enable web_search in the Realtime profile. Existing fetch-only profiles require explicit opt-in.

Research uses fresh requests for query planning, source selection and synthesis. Choose the answer language independently of search languages. Japanese is the default. Other choices are English, Simplified or Traditional Chinese, Korean, French, German and Spanish. Set search language to auto (new default) for up to two languages in parallel, each with up to three pages. Saved languages are retained. A single language uses the second query only as a fallback. Defaults are 50 unique candidates, five parallel public-page reads, 4,000 characters per page, 1,500 summary characters and a 60-second total timeout. These replace the old raw result and request limits. The conversation receives only a summary and source records (page or snippet). Queries reach external engines. Optional administrator history retains up to 20 searches across users per process, including questions, URLs, snippets and timings. It defaults to off. Clear it or save search settings to discard entries.

### HTTPS and private certificate authorities

The default systemd service sets `SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt`. Register private CAs in the OS trust store. Web search and web fetch explicitly use the Python default SSL context without environment-derived HTTP proxies. Certificate and hostname verification remain enabled.

### TTS reading filter (TTS Yomi)

Register reusable reading-filter profiles in the TTS Yomi tab. Choose rules, LLM or hybrid, a registered chat model, independent reasoning effort (default none), a prompt and dictionary (`source=reading`, one per line). SSE conversion has a total deadline of two seconds by default and falls back to the original text on timeout, errors or incomplete output.

Assign a profile in API Keys. Standard keys independently enable speech and Realtime; passthrough keys specify an exact POST path and a top-level JSON or multipart text field. Uploaded file bytes are preserved. Ambiguous multipart fields and multiline replacements are passed through unchanged. Existing per-key configurations are migrated automatically. Assigned profiles cannot be deleted. Edits apply to subsequent HTTP requests; reconnect Realtime sessions.

In API Test > TTS, select a registered profile for reading-only conversion or optional preprocessing before Speech synthesis. The reading-only report includes output, elapsed time, first reasoning/content data times, character counts and fallback status. The unified TTS screen provides reading-only conversion, conversion plus synthesis, and synthesis from the editable conversion result without rerunning the reading filter. Tests use administrator authentication and do not change saved settings.

Realtime profiles can optionally accept JPEG/PNG image messages via the standard `conversation.item.create` / `input_image` event. See [Realtime documentation](REALTIME.md#image-input-vision).

Recorded audio can also be registered with standard Realtime `input_audio` messages when direct audio input is enabled in the Realtime profile. Audio is forwarded to an audio-capable LLM without STT; the test page accepts images and browser-decodable audio files. See [Realtime documentation](REALTIME.md#recorded-audio-input).

#### Emoji and speech expression

Reading correction, removal of emoji outside the allowlist, and automatic annotation can be enabled independently in each TTS Yomi profile. Existing profiles retain their original behavior; both emoji options default to off. The built-in preset contains the 39 IrodoriTTS emoji and meanings supplied for this feature. Automatic annotation shares the existing Yomi LLM call with reading correction; select a chat model even in rule mode if annotation is enabled. Removal alone requires no LLM. Choose subtle, normal or expressive intensity.

Filtering uses Unicode grapheme clusters (including ZWJ sequences, flags, modifiers and keycaps); some pictographic symbols are also considered emoji. Allowed clusters are normalized to their configured spelling. With annotation enabled and removal disabled, newly generated unsupported emoji are discarded, while original unsupported emoji are not explicitly removed. Timeout or failure falls back to the original text with the configured allowlist filtering, never partial LLM output. Both ordinary TTS and Realtime synthesis use the filter without changing conversation history or display text. Empty filtered input returns HTTP 400 for ordinary TTS; Realtime skips synthesis for that segment. Actual expression depends on the installed TTS model. Test with the unified API Test > TTS screen.


### Realtime proactive responses

`response.create` can generate speech without user microphone input. Per-response instructions, modalities and tool selection, isolated `conversation: "none"` inference with custom multimodal `input`, response-ID cancellation and assistant audio truncation are supported. See [Realtime API reference](REALTIME.md#proactive-responses-and-independent-inference) for examples, concurrency limits, playback responsibilities and local cascade limitations.


User-free proactive requests include a backend-only user trigger for strict chat templates. Upstream LLM HTTP error details and message structure are logged and the error detail is returned through standard Realtime events. See the Realtime reference for privacy controls.
Microphone STT now emits a terminal transcription event for every accepted commit on a live connection, including empty transcripts and cancelled items. Empty input never triggers automatic LLM generation. See [Input transcription lifecycle](REALTIME.md#input-transcription-lifecycle).


#### Irodori-TTS v5 tags

Select the expression format in each TTS Yomi profile: `emoji` (v4/v4.1, legacy default), `tags` (v5), or `none`. The existing `emoji_auto` field enables automatic expression annotation in either active format. In `tags` and `none` modes, the removal option removes all emoji; in `emoji` mode it retains the allowlist. v5 tags use short English descriptions and the seven supported scoped tags; generated markup is checked before synthesis. Invalid output or timeout falls back to the original text with the configured emoji removal. Tags are inserted in the same Yomi LLM request, not in the displayed transcript. Select the corresponding format manually for your TTS backend. See [Irodori v5 control guide](https://github.com/Aratako/Irodori-TTS/blob/main/docs/inference.md). Voice/Style captions and backend model installation are outside this feature.

For Irodori v4/v4.1, the default emoji definition source is `irodori`: the server automatically supplies all 39 built-in definitions to the filter and its LLM prompt. No manual definition input is required. Custom definitions are no longer supported; legacy custom values are ignored in favor of the built-in list. Automatic annotation and removal remain independently opt-in.

### STT language and model discovery

Set `stt_language` in a Realtime profile to a two-letter ISO 639-1 code (e.g. `ja`, `en`), or leave it blank (default) for upstream automatic detection. Override per session via `session.update` at `session.audio.input.transcription.language`; an empty string or null resets detection to automatic. The STT Transcription API Test also exposes the language field.

Model discovery is isolated per backend. Failed discovery preserves the last successful model list and suppresses automatic retries for 30 seconds; manual refresh retries immediately. Normal inference routes using saved model settings rather than polling every backend. Use the model-list API or admin refresh to discover changes. A successful discovery still reflects removed models.
