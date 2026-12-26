# Magpie Custom Provider Plugin Template

A generic, dependency-free Magpie provider plugin template for connecting any **OpenAI-compatible** or **Anthropic-compatible** custom upstream. It is derived from a working custom-provider plugin structure, but every vendor-specific field, account, project, endpoint ID, and URL has been replaced with generic placeholders (`provider-a`, `https://api.example.com/v1`, `your-account-id`, etc.).

> This is a template: replace the placeholder values in `config.json` (or a separate provider config file) with your own upstream URL, model IDs, and API key environment variable.

## Directory layout

```
magpie-custom-provider-template/
├── package.json            # Plugin metadata (ES module, no dependencies)
├── index.mjs               # Public export: CustomProviderPlugin
├── config.example.json     # Generic provider configuration template
├── README.md
└── src/
    ├── catalog.mjs         # Config loading/validation (URL, key env, headers, models)
    ├── models.mjs          # Model metadata mapping for Magpie config/provider hooks
    └── plugin.mjs          # Provider hooks: config, auth, provider.models, fetch routing
```

## Quick start

1. Copy this directory to a stable location, for example:

   ```powershell
   $pluginRoot = Join-Path $env:USERPROFILE '.config\magpie\plugins'
   New-Item -ItemType Directory -Force -Path $pluginRoot | Out-Null
   Copy-Item -Recurse -Force .\magpie-custom-provider-template (Join-Path $pluginRoot 'magpie-custom-provider-template')
   ```

2. Copy `config.example.json` to `config.json` in the same directory (or keep your own JSON config somewhere else and pass its full path during login), then edit:

   ```json
   {
     "providerId": "my-provider",
     "providerName": "My Provider",
     "apiBaseUrl": "https://api.example.com/v1",
     "messagesBaseUrl": "https://api.example.com/v1",
     "apiKeyEnv": "MY_PROVIDER_API_KEY",
     "accountId": "",
     "projectId": "",
     "headerNames": {
       "account": "X-Account-Id",
       "project": "X-Project-Id"
     },
     "extraHeaders": {},
     "models": [
       {
         "id": "my-model",
         "model": "upstream-model-id",
         "alias": "my-model",
         "displayName": "My Model",
         "family": "Custom",
         "protocols": ["chat", "responses", "messages"],
         "context": 128000,
         "output": 16384,
         "input": ["text", "image"],
         "reasoning": true
       }
     ]
   }
   ```

3. Add the plugin and sign in with the Magpie CLI:

   ```powershell
   $magpieExe = Join-Path $env:LOCALAPPDATA 'Programs\magpie\magpie.com'
   & $magpieExe plugin add (Join-Path $pluginRoot 'magpie-custom-provider-template')
   & $magpieExe plugin login my-provider
   ```

   Login prompts for an optional provider config file path (leave blank to use the bundled `config.json` / `config.example.json`) and an API key. The API key is stored by Magpie's own credential store, never in this directory.

## Configuration reference

| Field | Required | Description |
| --- | --- | --- |
| `providerId` | No | Magpie provider ID; defaults to `custom-provider`. Allowed characters: letters, digits, `.`, `_`, `-`. |
| `providerName` | No | Display name shown in Magpie; defaults to `Custom Provider`. |
| `apiBaseUrl` | Yes | Base URL for OpenAI-style endpoints (`/chat/completions`, `/responses`, `/responses/...`). Must be HTTPS; plain HTTP is accepted only for loopback addresses. |
| `messagesBaseUrl` | No | Base URL for Anthropic-style endpoints (`/messages`, `/messages/count_tokens`). Defaults to `apiBaseUrl`. |
| `apiKeyEnv` | No | Environment variable name used as a fallback API key when no Magpie login credential is present. |
| `accountId` | No | Optional account identifier sent via the header configured in `headerNames.account`. |
| `projectId` | No | Optional project identifier sent via the header configured in `headerNames.project`. |
| `headerNames` | No | Header names for `accountId` / `projectId`; empty means those headers are not sent. |
| `extraHeaders` | No | Extra static headers added to every upstream request (for example a tenant or routing header). |
| `websiteUrl` | No | Optional documentation/console URL shown in Magpie auth metadata. |
| `models` | Yes | Non-empty list of model mappings (see below). |

### Model entry fields

| Field | Required | Description |
| --- | --- | --- |
| `model` | Yes* | Actual upstream model ID placed into the outgoing request body. |
| `id` | Yes* | Magpie-facing model ID; defaults to `model`. |
| `alias` | No | Human-readable Magpie model identifier; defaults to `id`. Must not contain spaces or slashes. |
| `displayName` | No | Display name; defaults to `alias`. |
| `family` | No | Grouping tag; defaults to `Custom`. |
| `protocols` | No | Ordered list from `chat`, `responses`, `messages`; first item becomes the default SDK (`@ai-sdk/openai-compatible`, `@ai-sdk/openai`, `@ai-sdk/anthropic`). Defaults to `["chat"]`. |
| `context` / `output` | No | Token limits as non-negative integers; defaults to `0` (unknown). |
| `input` | No | Input modalities from `text`, `image`, `audio`, `video`, `pdf`; defaults to `["text"]`. |
| `reasoning` | No | Whether the upstream model exposes reasoning; defaults to `false`. |

\* At least one of `model` or `id` is required.

## Request routing

| Magpie request path | Upstream URL | Authentication header |
| --- | --- | --- |
| `/v1/chat/completions` | `{apiBaseUrl}/chat/completions` | `Authorization: Bearer <key>` |
| `/v1/responses` and subpaths | `{apiBaseUrl}/responses...` | `Authorization: Bearer <key>` |
| `/v1/messages` | `{messagesBaseUrl}/messages` | `x-api-key: <key>` |
| `/v1/messages/count_tokens` | `{messagesBaseUrl}/messages/count_tokens` | `x-api-key: <key>` |

The plugin:

- strips hop-by-hop headers, client auth headers, cookies, and Magpie/opencode internal headers before forwarding;
- adds `extraHeaders`, plus `headerNames.account` / `headerNames.project` when the matching ID is non-empty;
- maps the client-facing model identifier (from the `x-custom-provider-model` header or request body `model`) to the configured upstream `model`;
- preserves the request method, query string, streaming response body, abort signal, and upstream error status/body;
- resolves the model list locally from the config file without calling upstream `/models`.

## Adapting to your provider

- **OpenAI-compatible upstream**: keep `protocols: ["chat"]` or `["responses", "chat"]`; set `apiBaseUrl` to the base ending in `/v1`; leave `messagesBaseUrl` equal to `apiBaseUrl` or omit it.
- **Anthropic-compatible upstream**: set `protocols: ["messages"]` and point `messagesBaseUrl` to the base that serves `/messages` and `/messages/count_tokens`.
- **Extra tenant/project headers**: set `extraHeaders` or `accountId` / `projectId` with matching `headerNames`.
- **Prefer environment key**: set `apiKeyEnv` in the config and export that variable; Magpie login credentials take precedence when present.
- **Local testing**: loopback URLs (`http://127.0.0.1:...`) are allowed, but never commit real keys or private endpoints.

## Notes and limitations

- This template only forwards requests; it does not implement vendor-specific control-plane APIs, quota queries, or response rewriting.
- Set `context` and `output` to values supported by your upstream. Values larger than the upstream limit can cause upstream 400 errors.
- If the provider list does not refresh after editing config, fully quit Magpie from the tray and reopen it.
