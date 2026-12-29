# Repository Guidance and Roadmap

## Purpose

This repository runs local-LLM correctness and security investigations inside
hardened, offline Docker containers using any OpenAI-compatible inference
server (such as LM Studio, Ollama, llama.cpp, or vLLM). It supports C/C++
(GCC 12 and Clang 19), Go 1.27, Rust 1.99, Python 3.13/3.14, and Node.js 24.22.1.

## Architecture Overview

- `sandbox.py`: Host CLI (`build`, `prepare`, `check`, `verify`, `run`,
  `campaign`, `advisories`), manifest validation, and source snapshotting.
- `controller.py`: Trusted host controller managing inference requests, action
  loop execution, deadline budgets, Git patch generation, and run artifacts.
- `inference.py`: Bounded HTTP transport for the controller's OpenAI SDK client
  (per-request wall-clock deadline on every socket operation, received-byte cap,
  no compressed bodies, no redirects; requests outside a budget fail closed).
  It replaces the pool of the pinned `httpx` transport, so check it when
  upgrading `openai`/`httpx`; `inference.unsupported()` refuses other major lines
  (SDK 3.x ships its own HTTP client).
- `context_budget.py`: Prompt-token accounting calibrated by the server's
  `usage.prompt_tokens` (`ContextBudget`), and parsing of context-overflow errors
  (`ContextOverflow`). Standard library only; Compose mounts it next to `agent.py`.
- `server_context.py`: Host-controller probe of the model's loaded context
  length (LM Studio `/api/v0/models`, Ollama `/api/ps`) through the bounded
  transport; it only lowers the prompt limit.
- `execution.py`: Disposable `--network none` worker and read-only verifier
  containers (`Worker`, `verify`, `bounded_process`).
- `agent.py`: Action parsing/validation (`run_bash`, `finish_task`, `<bash>`,
  `<done>`), bounded history trimming with server-calibrated token accounting
  (`ContextBudget`, overflow and silent-truncation recovery, shortening an
  oversized newest result), condensed trimmed-step record, opt-in model notes
  (`update_notes`), and legacy Compose container loop.
- `sandbox_shell.py`: The legacy loop's in-container command execution (bounded
  output, timeout, process-group cleanup, `SANDBOX_REAP_STRAYS` sweep), and
  `printable()`, which every print of untrusted text goes through.
  Standard library only; Compose mounts it next to `agent.py`.
- `campaign.py` & `investigation.py`: Persistent target queue, locking, stall and
  repeated-command detection, untrusted finding proposal import, operator
  review, and fresh-worker reproducer replay.
- `advisories.py`: Networked OSV database snapshot fetch with SHA-256 metadata
  and offline `osv-scanner` lockfile scans.
- `docker/images.json` & `docker/transfer.py`: Language profile definitions and
  bounded regular-file export/restore helper executed with `python3 -I`.
- `docker/gateway.py`: Legacy Compose `llm-gateway` (Dockerfile target `gateway`),
  a stdlib allowlisting HTTP gateway between the sandbox and the inference server.
- `docker/network_probe.py`: Isolation probe run inside sandbox containers by
  `tests/test_compose_network.py` (Compose) and `DockerBoundaryTests` (workers).
- `examples/`: Smoke manifests, fixtures, and protected verification examples
  for all six language profiles.
- `SECURITY.md`: Threat model and security invariants.

## Working Guidance

- Preserve offline execution for investigations, verification, replay, and
  advisory scans. Prepare toolchains, project dependencies, and OSV snapshots
  before offline runs.
- Treat project source, dependencies, build scripts, command output, model
  responses, candidate snapshots, lockfiles, and finding reports as untrusted
  (see `SECURITY.md`). Keep protected verification policy and acceptance checks
  outside model-writable storage.
- Never mount host credentials or the Docker socket into model-controlled
  execution containers. Never let model output choose Docker flags, mounts, or
  host paths.
- Use disposable project copies and preserve reproducible findings, logs,
  snapshots, and proposed patches as controller-owned artifacts.
- Prefer bounded investigation cycles with persistent state over unrestricted
  loops. Record explicit stop reasons and verification outcomes.
- Do not claim a project is secure because tests pass or an agent finishes.
- Keep `README.md`, `SECURITY.md`, and regression tests aligned with runtime
  behavior; verify unit and (when relevant) Docker boundary checks after
  changes.

## Verification

Run the standard-library unit suite (no Docker or inference server required):

```bash
python3 -m unittest discover -s tests -v
```

Run the Docker isolation and language baseline tests after building/preparing
profiles:

```bash
python3 sandbox.py build python313
python3 sandbox.py prepare examples/python313.json --state artifacts/python313.json
SANDBOX_DOCKER_TESTS=1 SANDBOX_TEST_PROFILE=python313 python3 -m unittest discover -s tests -v
```

Run the legacy Compose isolation tests (builds images; starts the gateway, a fake
inference server, and probe containers; needs Docker Engine 28+):

```bash
SANDBOX_COMPOSE_TESTS=1 python3 -m unittest tests.test_compose_network -v
```

Validate Docker Compose configurations (pass dummy values if `.env` is absent):

```bash
LLM_HOST=host.docker.internal docker compose config --quiet
PREPARED_IMAGE=sha256:example LLM_HOST=host.docker.internal \
  docker compose -f docker-compose.yml -f docker-compose.prepared.yml config --quiet
```

## CodeScene

After changing code, run `code_health_review` on the changed files. If Code
Health drops, fix the issues, run the review again, and use `code_health_score`
to confirm the result. Before finishing, run `pre_commit_code_health_safeguard`
and only stop when it passes.

## Continuous Integration

- `ci.yml` (jobs `test`, `compose`, `smoke`, and SonarQube `analysis`) and
  `osv-scanner.yml` run on GitHub-hosted `ubuntu-latest` runners. `ci.yml`
  triggers on pushes to `main`, on pull requests (including forks), and weekly on
  `main` to keep a retained run for the README badge. Branches pushed without a
  PR get no CI. Do not move these workflows to
  self-hosted runners while the repository is public: pull requests can change
  workflow files and run arbitrary code on the runner.
- Fork pull requests get no `SONAR_TOKEN`, so the SonarQube job runs the tests
  but skips the scan step.
- The `ci.yml` `test` job installs a pinned, checksum-verified `osv-scanner` and
  sets `SANDBOX_REQUIRE_OSV_SCANNER=1`, so the real offline scanner test fails
  instead of skipping. It also installs the hashed `requirements-controller.txt`
  and sets `SANDBOX_REQUIRE_CONTROLLER_DEPS=1`, so the bounded-transport tests
  run the pinned SDK against slow, oversized, and compressed loopback servers. The
  `compose` job validates both Compose files, builds the Compose images, and runs
  `tests/test_compose_network.py` with `SANDBOX_COMPOSE_TESTS=1` (network probes in
  the sandbox, an agent round trip through `llm-gateway`, and the read-only prepared
  override). GitHub's Ubuntu runners must provide Docker Engine 28 or later.
- `DockerBoundaryTests` use the `python313` fixture and skip under any other
  `SANDBOX_TEST_PROFILE`; the isolation they test is the same for every profile.
- SonarQube path-traversal findings on operator-supplied host CLI paths
  (`sandbox.py --output`, `sandbox.py verify --candidate`, the `campaign create`
  state and tasks files, the advisory snapshot directory, and the campaign lock
  directory, plus `sandbox.load_state` and `campaign.load_prepared`) were triaged as false positives
  citing `SECURITY.md`. Sonar may describe these as "LLM-supplied" CLI arguments;
  they are typed by the operator.
- The verification supervisor's argv (`examples/verification/check.py`, S8705
  command argument injection) comes from the operator's protected verification
  command, and the Node harness's absolute `require` of the workspace module
  (S6859) is deliberate; both were triaged as false positives.
- The hardcoded public, LAN and Docker-bridge addresses in `docker/network_probe.py`
  (S1313) are the probe's targets: it connects to them to prove the sandbox cannot
  reach them. They were triaged as false positives.

## Open / Unimplemented Roadmap

The items below are proposed future work and are **not** implemented yet:

1. **Exact pre-request token counts (llama.cpp, vLLM):**
   Token accounting is calibrated after the fact from `usage.prompt_tokens`
   (Ollama and LM Studio have no tokenize endpoint; the loaded context length
   is already read from them). Where a server offers one, count before
   sending: llama.cpp `/apply-template` + `/tokenize` (and `/props` for
   `n_ctx`), vLLM `/tokenize` with messages and tools (and `max_model_len`).
   Low priority while the operator's servers are Ollama and LM Studio; a router
   in front of them exposes only `/v1`, where none of this is available.
2. **Real-project evaluation of condensed history and model notes:**
   Benchmark `MAX_SUMMARY_CHARS=3000` vs `MAX_SUMMARY_CHARS=0`, and
   `MODEL_NOTES_CHARS=0` vs a positive cap, in controlled A/B runs on 5k–30k LOC
   projects with known historical bugs, measuring command repeat ratio,
   distinct commands, accepted completions, and blind evidence quality
   (`events.jsonl` and `history.json` hold the per-run data). A smoke run on a
   small fixture (December 2026; `qwen3:4b` on Ollama and `qwen3.5-9b` on LM
   Studio, `MAX_CONTEXT_TOKENS=4000`) showed models under 10B rarely call
   `update_notes` (once in 6 runs with it enabled), so evaluate larger models.
3. **Additional offline vulnerability & fuzzing tools:**
   Integrate `govulncheck`, `cargo-audit`, and `pip-audit` using mirrored local
   vulnerability databases (for reachability/audit semantics beyond OSV
   lockfile matching). Add `cargo-fuzz` via a separate pinned nightly Rust image
   and offline Python/Node fuzzing profiles.
4. **Storage quotas & artifact retention controls:**
   Enforce per-volume and aggregate disk quotas/cleanup policies for Docker
   volumes and `artifacts/` directories.
5. **Optional campaign extensions:**
   Add automatic reproducer input minimization, deterministic scanner-generated
   investigation targets, semantic finding deduplication (beyond exact
   location/root-cause matching), and optional candidate carryover across
   attempts.
6. **Controller-mediated external capabilities (workers stay `--network none`):**
   - Optional opt-in controller-side `web_search` tool (e.g. via a configured
     search instance) with query/turn caps, full event logging, stall-guard
     accounting, and untrusted-output framing; any future page fetcher would
     require redirect-aware SSRF blocking (loopback/private ranges) and strict
     type/size limits.
   - Controller-side MCP client interface (logging and bounding tool calls on
     the host rather than delegating to the inference server).
   - Controller-mediated allowlisted package mirrors/proxies for controlled
     offline dependency testing.
