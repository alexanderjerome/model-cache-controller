# Model Cache Controller

Stage local model weights on multiple inference hosts. A controller serves an administrative UI and CLI API. Outbound-only clients download and report models, apply retention locally, and accept jobs only for their own host.

LiteLLM caches inference responses. vLLM and Ollama already download and reuse weights on their own hosts. This project manages placement, retention and visibility across hosts and delegates downloads to the upstream clients. It does not start inference servers or proxy prompts.

## Install

```sh
nix run github:alexanderjerome/model-cache-controller -- --help
nix profile add github:alexanderjerome/model-cache-controller#client
```

The default Nix package provides the controller and CLI. The client package also provides the Hugging Face `hf` and Ollama CLIs. For other installations, use `pip install .` and install those tools on the clients as needed.

## Configure and run

Write an administrator token to a mode-0600 file. Create a configuration JSON:

```json
{
  "hosts": {
    "gpu-a": {
      "directory": "/var/lib/model-cache",
      "idle_seconds": 604800,
      "hf_endpoint": "http://model-mirror.example.internal:8090",
      "ollama_url": "http://127.0.0.1:11434"
    }
  }
}
```

Only `directory` is required. Use `idle_seconds: 0` to disable automatic eviction. Leave out `hf_endpoint` to use the default Hugging Face endpoint, or set it to an Olah mirror backed by the central storage volume. Ollama uses its native registry protocol. Set `ollama_url` to the dedicated **local** Ollama service on clients that stage Ollama models.

```sh
model-cache --token-file admin.token serve --state ./state/controller.json --config hosts.json
```

Open `http://127.0.0.1:8185`. In token mode the UI keeps the administrator token in memory until reload. The CLI uses the same API. Put `--url` and `--token-file` before the command, or set `MODEL_CACHE_URL` and `MODEL_CACHE_TOKEN_FILE`.

```sh
model-cache --token-file admin.token token-create gpu-a gpu-a-client
model-cache --token-file admin.token search qwen
model-cache --token-file admin.token add gpu-a huggingface org/model --include '*Q4_K_M.gguf'
model-cache --token-file admin.token add gpu-a ollama qwen3:8b
model-cache --token-file admin.token status
model-cache --token-file admin.token touch gpu-a huggingface org/model
model-cache --token-file admin.token remove gpu-a ollama qwen3:8b
model-cache --token-file admin.token config-export
model-cache --token-file admin.token config-apply hosts.json
model-cache --token-file admin.token token-revoke gpu-a-client
```

Copy the minted token to a protected file on the client. The controller stores only its hash. Tokens are scoped to one host and can only check in, report inventory and receive that host's jobs.

```sh
model-cache --url https://cache.example.org --token-file /run/secrets/model-cache-token \
  client --root /var/lib/model-cache --state /var/lib/model-cache-client/outbox.json
```

Run one client daemon per host under a dedicated local user, with persistent storage for its outbox. `--root` bounds the directories the controller may choose. Put it on a mounted data volume before starting the client. Run Ollama with its own `OLLAMA_MODELS` directory on that volume. The controller sets the Hugging Face staging path. Ollama stores its own blobs and the client records the native identifier. Do not point the client at a shared Ollama instance that holds models you want to manage outside this application.

Nix deployments can render `hosts.json` with `builtins.toJSON` and provide it with `--config`. Passing that argument replaces the host configuration at startup, so UI edits take effect immediately and should be exported back into the deployment source if you want them to persist across a declarative restart. Without `--config`, the UI/CLI configuration persists in the state file. Keep the state file on a private persistent volume. Change cache locations only after draining or migrating files at the old path. The controller does not delete old directories when you edit paths or remove hosts.

## Retention and inference

The agent records staging and use timestamps. Wrap consumers that read Hugging Face weights in `model-cache use /var/lib/model-cache huggingface org/model -- COMMAND …`. It sets `MODEL_CACHE_LOCATION` to the local weights directory and holds a lease during execution. Use a long-lived runner's startup/exit or call `touch` from your integration to refresh its activity timestamp. For Ollama, the agent also checks the native loaded-model list before removing a tag. Explicit remove and expiration act only on managed artifacts. An expired model can be staged again through search, the CLI or the API.

A model selected by identifier downloads the whole Hugging Face repository unless you specify file patterns. Use a pattern that includes every required shard. Ollama search reads its public catalog page, so its result discovery depends on the page continuing to expose library links.

## Authentik

Run the controller on loopback with `--identity-header X-Authentik-Username` and a private administrator token file for CLI access. Put a reverse proxy and an Authentik forward-auth outpost in front. Require HTTPS. Strip the identity header on **every** public request before routing it. Copy the header from a successful Authentik response only. Restrict the outpost application to the users you want to allow. Every authenticated browser user has identical access.

Example Caddy routing. Replace the hostnames and Authentik outpost address:

```caddy
cache.example.org {
    route {
        request_header -X-Authentik-Username
        request_header -X-Authentik-Groups
        handle /outpost.goauthentik.io/* {
            reverse_proxy authentik-outpost.example.internal:9000
        }
        @apiToken {
            path /api/* /mcp
            header Authorization "Bearer *"
        }
        handle @apiToken {
            reverse_proxy 127.0.0.1:8185
        }
        handle {
            forward_auth authentik-outpost.example.internal:9000 {
                uri /outpost.goauthentik.io/auth/caddy
                copy_headers X-Authentik-Username X-Authentik-Groups
            }
            reverse_proxy 127.0.0.1:8185
        }
    }
}
```

Bearer requests bypass the browser redirect and still require the controller's administrator or host token. Keep the controller listener private and untrusted local users off the controller machine when trusting forward-auth headers. An authenticated client is responsible for the accuracy of its own inventory.

## Development

Run `python -m unittest discover -s tests -v` and `node --check model_cache_controller/app.js`. The integration tests exercise HTTP authorization, CLI, job routing, client staging, Ollama's loaded-model guard, leases and eviction.

## Agent tools and approvals

When configuring Authentik forward-auth, copy both `X-Authentik-Username` and
`X-Authentik-Groups`, after removing both incoming headers. Run the controller
with `--identity-header X-Authentik-Username --admin-group platform-admins`.
Select the users allowed to sign in through Authentik's application policy.
Members see inventory and their requests, and may request stage, remove, or
touch operations. The Requests tab lets administrators approve or deny them.
An approved request becomes a client job. Administrator actions are immediate.

The Access tokens tab issues member tokens for tools. An administrator using
the CLI can mint one with `model-cache agent-token-create NAME AUTHENTIK_USERNAME`.
Connect an MCP client to `https://cache.example.org/mcp` using
`Authorization: Bearer TOKEN`. Route `/mcp` alongside `/api/*` in the proxy's
bearer route. The streamable HTTP endpoint exposes `search_models`,
`list_cache`, and `request_model_action`; it does not expose host configuration,
token issuance, or approvals. Treat member tokens as credentials and revoke
them when the user or agent no longer needs access.

## Search engines

`--search-engines search-engines.example.json` replaces the built-in catalog.
Each engine defines its HTTPS endpoint, query parameter, fixed parameters,
response format, dotted path to the result array, and a map from normalized
fields to response paths. JSON API engines need no Python adapter. Ollama
catalog HTML has a built-in adapter. A provider is discovery-only unless
`stage_provider` identifies an installed download adapter.

Search can use a Hugging Face task label and a maximum known artifact size.
Unknown metrics are JSON null. Hugging Face download counts and Ollama pull
counts have different meanings and should not be compared as identical
measurements. Hugging Face may expose individual artifact sizes without a
single unambiguous model size. Ollama's size is calculated from the `latest`
manifest layers and does not describe other tags. Registry metadata may be
missing, gated, transiently unavailable, or incomplete.

For Codex using a protected token file, register the bundled stdio bridge:

```sh
codex mcp add model-cache -- model-cache --url https://cache.example.org \
  --token-file /path/to/member.token mcp-stdio
```
