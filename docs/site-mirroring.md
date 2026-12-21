# Site mirroring design

## Deployment roles

- Scribbitt guest 123 is the primary controller and authoritative model store. Give it a dedicated 2 TiB thin-provisioned volume on NJ's `bulk` datastore, mounted separately from its 16 GiB system disk. Back up controller state but exclude redownloadable model bytes from backup; mirroring remains a separate availability mechanism.
- Rippy runs a secondary controller and a client of Scribbitt. Its local clients (Dumpy, the Mac mini, and other lab hosts) talk to Rippy, not across the WAN. Rippy mirrors only models explicitly selected for replication. Its existing `llm-cold` Olah cache is not a durable mirror and must not be treated as the sole copy of model bytes.
- The laptop is a client of Rippy over Tailscale. Local hosts prefer Rippy's LAN address. Rippy prefers Scribbitt's direct Tailscale address. Multiple routes belong to a single paired environment identity; a route change must not create a new identity or silently fall back to a different controller.

Controller host JSON accepts `routes` (preferred URL order) and `controller_identity` for each host. After an authenticated check-in, the client adopts those routes and identity for subsequent check-ins; CLI routes remain the bootstrap fallback. The UI shows configured routes and the last active route.

## Connection and replication contract

Pairing URLs contain a short-lived, one-use code. Redeeming the code exchanges it for a revocable, scoped, long-lived machine credential. Persist only a credential hash on the controller, and keep the client's credential out of the Nix store. A preset pairing code must be supplied from a runtime secret, never a world-readable Nix option or generated configuration file. The UI and JSON export show the connection, its routes, role, and status without exposing secrets. Controller startup merges declarative defaults into persisted state rather than replacing operator edits.

For each selected model, the primary publishes a manifest of immutable content digests, sizes, and file paths. A secondary downloads to temporary files, verifies size and digest, then atomically publishes the model. It reports its own inventory and replication lag. Deletion is never inferred from a missing upstream response; explicit removal requires a separate policy. Replication must not depend on the Hugging Face origin remaining online.

Hosts can declare multiple allowed storage roots, plus a per-model placement override. The selected path must remain within an allowed root, and existing unmanaged files must never be deleted. A controller may manage imported files by indexing them in place without moving them. Ollama's native blob store requires a separate adapter and must not be treated as a Hugging Face directory.

## Rollout gates

1. Add the primary volume and persistent mount; verify guest 123's controller state remains on its existing disk and the new mount is writable.
2. Implement and test pairing, route selection, multi-root placement, immutable manifests, and verified opt-in replication before enabling cross-site transfer.
3. Convert Rippy's cold-store container into a dual-role secondary without touching its existing Olah data. Pair it to Scribbitt, then enroll local clients and the laptop.
4. Verify a selected model survives loss of the upstream Hugging Face service and is available from Rippy while the Scribbitt site is unreachable.
