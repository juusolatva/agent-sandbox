# Security Policy

## System and Scope

This repository runs local LLM investigations against disposable project copies.
Scope includes the host CLI/controller, action parsing, Docker execution and
transfer helpers, preparation, verification, campaigns, advisory scanning,
images, Compose configurations, and CI.

The primary workflow is `sandbox.py run` and its campaign commands. Legacy
Compose runs `agent.py` inside the command container and has different boundaries:
it permits access to the inference gateway and, by default, a host workspace mount.
Do not assume the primary workflow's isolation applies to Compose.

## Threat Model and Trust Boundaries

The local operator controls manifests, verification policy, task selection,
inference endpoints, prepared-state files, and artifact/campaign directories.
These inputs require operator ownership; project-supplied configuration is not
trusted merely because it has the expected filename or schema. Preparation
refuses a verification directory inside the project source, but it cannot tell
who wrote a manifest.

Treat project files, dependencies and build scripts, command output, model
responses, candidate snapshots, lockfiles, and finding reports as untrusted.
An attacker may control these inputs and induce arbitrary commands in a worker.
Prompt injection and malicious project code are expected boundary conditions.

Protect host files and credentials, the Docker daemon, verification policy,
prepared identity, other runs, and the integrity of retained outcomes.
The host controller and Docker runtime are trusted infrastructure; review how
repository code exposes their privileges to untrusted inputs.

Preparation and advisory downloads deliberately use networking. Investigation,
verification, replay, and lockfile extraction are intended to run offline.
The controller contacts the operator-selected inference service and sends it
task and project-derived content. Model responses remain untrusted.
Server-reported token counts and error bodies are untrusted too: they can only
shrink the prompt window (counts must be positive integers, the token scale is
clamped, and the limit never rises above `MAX_CONTEXT_TOKENS`), so a lying
server can degrade or stop its own run but not widen what the model sees.
The controller also reads the model's loaded context length from the same
inference host (`GET /api/v0/models`, `GET /api/ps`; 5 seconds and 1 MiB per
request and 15 seconds per run, through the bounded transport); the replies are
equally untrusted, can only lower the limit, and a failed or malformed one
changes nothing.
Model notes (`update_notes`) are model output returned to the same model; the
harness stores them as evidence and never interprets them. They can carry text
injected by project content, and they outlast the window that held it, so
their header tells the model they may quote untrusted program output and are
data, not instructions; they are off by default and capped at `MODEL_NOTES_CHARS`.

## Security Invariants

- Model commands execute inside designated workers, never as host shell commands.
  Model content cannot select Docker mounts, privileges, or execution policy.
- Primary workers receive neither host credentials nor the Docker socket.
  Their network isolation, filesystem boundaries, and resource restrictions
  must hold when project code is malicious.
- Transfers must not escape their designated roots, follow unsafe links, import
  special files, or bypass enforced size and file-count limits. Source preparation
  and snapshot export traverse from directory descriptors with no-follow opens,
  and treat unreadable directories as errors rather than omissions. Untrusted
  serialized snapshots are size-capped before parsing and decoding.
- Candidate edits cannot replace protected checks or acceptance commands.
  Verification uses fresh state and prepared dependencies, with candidate source
  read-only. Completion requires explicit action and successful protected checks.
  The verdict must come from a protected process that does not run candidate
  code; candidate code runs in a child whose results the supervisor validates
  completely (see the bundled `examples/verification`).
- Parsing, output retention, commands, inference, and investigation cycles remain
  bounded. Failures and exhausted budgets must not become successful completion.
  Cleanup must address worker descendants as well as their parent process.
- Model reports remain proposals. Their statuses, paths, and reproducer text
  cannot authorize host operations, execution, or reviewed finding decisions.
- Run artifacts and campaign state remain outside model-writable storage.
  Recorded outcomes distinguish verification, completion, and operator review.
- Untrusted text the harness prints (command output, model summaries, project paths,
  server errors) has terminal control characters escaped; stored evidence keeps the
  original. Docker's own build and check output goes to the terminal unfiltered.
- Offline advisory scans must not silently enable networking or report clean
  results when required inputs are absent, stale, corrupt, or scanning fails.

## Reportable Findings and Severity Context

Report concrete paths from attacker-controlled input to a violated boundary or
security property. Examples include host access, credential disclosure,
cross-run interference, verification-policy tampering, unsafe extraction,
false successful outcomes, and bypasses of enforced availability limits.

Arbitrary shell execution inside a designated worker is intended functionality.
Operator-selected host paths are not vulnerabilities solely because they are
configurable. In either case, unintended authority or boundary crossing remains
reportable. Assess preparation, primary workers, Compose, and CI separately.

Severity depends on reachable impact and prerequisites. Container placement,
offline operation, or passing tests alone do not establish low severity.

## Known Limitations and Risk Decisions

Containers share the host kernel. Per-volume and aggregate artifact disk quotas
are absent. Protected tests cannot prove correctness or defeat every deliberately
test-aware program. Legacy Compose shares command and inference trust boundaries:
model commands run in the same container as `agent.py`, so they can send their own
requests to the inference server. `agent.py` refuses to start without the
`SANDBOX_CONTAINER` marker Compose sets, which guards against running it on a host by
mistake; it is not isolation. For that reason, Compose passes only a fixed dummy
API key into the sandbox, clears the proxy variables Docker would inject (their URLs can
hold credentials), and does not support inference servers that require
credentials.

The legacy Compose sandbox sits on an `internal` network whose bridge uses gateway
mode `isolated` (Docker Engine 28 or later). A plain `internal` bridge still has an
address on the Docker host, through which containers reach host services listening on
`0.0.0.0` or `::`, including the inference server itself, bypassing the gateway. The
sandbox's only peer is `llm-gateway` (`docker/gateway.py`). It forwards `GET /v1/models`
and non-streaming `POST /v1/chat/completions` for the allowlisted `LLM_MODEL`, accepts
only standard chat-completion fields (server-specific ones such as `n_predict` or
`options` could override its limits upstream), re-encodes request JSON, and caps
`max_tokens`. It forwards no client headers, refuses compressed
upstream bodies, and bounds request and response size, client and upstream wall-clock
time, concurrent requests, and connections. The gateway cannot stop the sandbox from
spending the allowed model's capacity within those limits. `tests/test_compose_network.py`
runs `docker/network_probe.py` inside the sandbox to check that DNS, the internet, the
LAN, the host (including a listener on all host addresses), IPv6, and every neighbour
except the gateway's port are unreachable. The prepared override keeps the root
filesystem read-only and holds `/home/agent` in an anonymous volume that
`docker compose run --rm` discards. An engine that ignores the isolated gateway mode
fails the probe; run it after Docker upgrades.

The controller supports plaintext HTTP when pointed at a local or operator-specified
endpoint. Its inference transport clamps every socket connect, TLS handshake, read, and
write to a wall-clock deadline for the whole request (`LLM_TIMEOUT`, capped by the
remaining run deadline), counts received bytes against `LLM_MAX_RESPONSE_BYTES` before
the SDK parses anything, refuses compressed responses so the decoded size equals the
received size, and follows no redirects. DNS resolution is not cancellable and can
outlast the deadline; use an IP address or a local resolver for the endpoint. In legacy
Compose, `agent.py` relies on the gateway for these bounds. Older version 1 campaigns lack prepared-state integrity checks. These limitations
are not blanket exclusions. The recorded decision to monitor unresolved base-image CVEs
does not suppress new evidence of exploitability or impact.
