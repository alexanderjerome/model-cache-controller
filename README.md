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
      "directories": ["/var/lib/model-cache", "/mnt/fast-models"],
      "max_cache_bytes": 1099511627776,
      "min_free_bytes": 107374182400,
      "idle_seconds": 604800,
      "hf_endpoint": "http://model-mirror.example.internal:8090",
      "ollama_url": "http://127.0.0.1:11434"
    }
  }
}
```

Only `directory` is required. Optional `directories` lists allowed model locations and must include `directory`, which remains the default. The client `--root` must contain every listed path. Use `idle_seconds: 0` to disable automatic eviction. Leave out `hf_endpoint` to use the default Hugging Face endpoint, or set it to an Olah mirror backed by the central storage volume. Ollama uses its native registry protocol. Set `ollama_url` to the dedicated **local** Ollama service on clients that stage Ollama models.

Optional `max_cache_bytes` caps a host's managed model weights across its configured directories; `min_free_bytes` reserves space on the selected directory's filesystem. The client checks estimated download size before staging and rejects unknown sizes when either limit is set. It checks actual managed size and free space after Hugging Face or mirrored downloads, removing an over-budget download. Ollama estimates count toward the cache budget, but Ollama's shared blob storage may differ from the estimate; use a dedicated Ollama models directory and filesystem quota if a hard limit is required. The UI shows the client's reported managed usage and free space by directory. A model advertised by an inference runtime can be offered for on-demand download only when its estimated size fits these limits; a cache receipt alone does not prove that the runtime can serve it.

```sh
model-cache --token-file admin.token serve --state ./state/controller.json --config hosts.json
```

Open `http://127.0.0.1:8185`. In token mode the UI keeps the administrator token in memory until reload. The CLI uses the same API. Put `--url` and `--token-file` before the command, or set `MODEL_CACHE_URL` and `MODEL_CACHE_TOKEN_FILE`.

```sh
model-cache --token-file admin.token token-create gpu-a gpu-a-client
model-cache --token-file admin.token search qwen
model-cache --token-file admin.token add gpu-a huggingface org/model --directory /mnt/fast-models --include '*Q4_K_M.gguf'
model-cache --token-file admin.token add gpu-a ollama qwen3:8b
model-cache --token-file admin.token status

The web search can fetch artifact sizes for a selected model. Its GPU-memory estimate is a lower-bound heuristic, not a guaranteed fit; context/KV cache and runtime overhead require additional memory. Downloads still stage in the host's configured cold-storage directory. The Operations view refreshes automatically and shows bytes staged while an add job runs.
model-cache --token-file admin.token touch gpu-a huggingface org/model
model-cache --token-file admin.token remove gpu-a ollama qwen3:8b
model-cache --token-file admin.token config-export
model-cache --token-file admin.token config-apply hosts.json
model-cache --token-file admin.token token-revoke gpu-a-client
```

Copy the minted token to a protected file on the client. The controller stores only its hash. Tokens are scoped to one host and can only check in, report inventory and receive that host's jobs.

For a new client, prefer one-use pairing over manually copying a token. Configure the host first, then create a five-minute link with the controller's reachable LAN or Tailscale URL:

```sh
model-cache --url http://controller.tailnet:8185 --token-file admin.token pair-create gpu-a gpu-a-client
model-cache pair-accept 'http://controller.tailnet:8185/pair#CODE' /run/secrets/model-cache-token
```

To supply a prearranged pairing secret, pass `--secret-file /path/to/secret` to `pair-create`. The file must contain 16–256 characters; its value becomes the one-use link code and is returned only when the link is created. Protect the secret file and link. The pairing code is consumed once and exchanged for a revocable host-scoped credential. `pair-accept` creates a mode-0600 credential file and refuses to overwrite one. The browser pairing page can also redeem the link and display the credential once. Use a trusted LAN or encrypted tailnet route; do not expose pairing or credential exchange to the public Internet over plaintext HTTP.

For an explicit Hugging Face copy between clients of one controller, run the controller with `--artifact-host gpu-a`, after staging the source model on `gpu-a`. Then queue `model-cache add gpu-b huggingface org/model --mirror-from gpu-a`. The receiving client downloads a file manifest and checks SHA-256 and size before publishing the weights. A secondary controller can serve its local copy to its own clients using the same mechanism. This is a selected, one-way copy; it does not yet reconcile inventories or automatically mirror future models.

```sh
model-cache --url https://cache.example.org --token-file /run/secrets/model-cache-token \
  client --root /var/lib/model-cache --state /var/lib/model-cache-client/outbox.json
```

For a controller reachable over several routes, set `serve --identity cache-controller-a` and start the client with `--route http://controller.lan:8185 --route http://controller.tailnet:8185 --controller-identity cache-controller-a`. Routes are tried in order at each check-in, followed by `--url`; the client uses the first healthy route with the expected identity. The identity is a routing label, not an authentication secret.

Run one client daemon per host under a dedicated local user, with persistent storage for its outbox. `--root` bounds the directories the controller may choose. Put it on a mounted data volume before starting the client. Run Ollama with its own `OLLAMA_MODELS` directory on that volume. The controller sets the Hugging Face staging path. Ollama stores its own blobs and the client records the native identifier. Do not point the client at a shared Ollama instance that holds models you want to manage outside this application.

Nix deployments can render `hosts.json` with `builtins.toJSON` and provide it with `--config`. Passing that argument replaces the host configuration at startup, so UI edits take effect immediately and should be exported back into the deployment source if you want them to persist across a declarative restart. Without `--config`, the UI/CLI configuration persists in the state file. Keep the state file on a private persistent volume. A staged model stays in its original directory until removed. Specify `add --directory PATH` to place a new model in another configured directory; the UI Stage form also accepts this path. Change cache locations only after draining or migrating files at the old path. The controller does not delete old directories when you edit paths or remove hosts.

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
        handle /outpost.goauthentik.io/* {
            reverse_proxy authentik-outpost.example.internal:9000
        }
        @apiToken {
            path /api/*
            header Authorization "Bearer *"
        }
        handle @apiToken {
            reverse_proxy 127.0.0.1:8185
        }
        handle {
            forward_auth authentik-outpost.example.internal:9000 {
                uri /outpost.goauthentik.io/auth/caddy
                copy_headers X-Authentik-Username
            }
            reverse_proxy 127.0.0.1:8185
        }
    }
}
```

Bearer requests bypass the browser redirect and still require the controller's administrator or host token. Keep the controller listener private and untrusted local users off the controller machine when trusting forward-auth headers. An authenticated client is responsible for the accuracy of its own inventory.

## Development

Run `python -m unittest discover -s tests -v` and `node --check model_cache_controller/app.js`. The integration tests exercise HTTP authorization, CLI, job routing, client staging, Ollama's loaded-model guard, leases and eviction.
