# AI Code Assembly Line

> **A validation harness that prevents AI-generated code from entering a codebase without human-controlled checkpoints.**

Every patch proposed by an AI model must pass a chain of gates before it earns a `READY_FOR_HUMAN_REVIEW` stamp:

```
Context → Reproduction → Patch → Static → Test → Coverage → Regression → Evidence
```

**At a glance:** 102 engine tests pass in 15.6 s · the banking and inventory demos self-heal to
`READY_FOR_HUMAN_REVIEW` in 2 attempts (~0.7 s per run) · symbol slicing sends 11% fewer context tokens
across 7 targets (up to 18.8% per file). Details in [Results](#results).

![Test results: engine suite 102 passed; demo pipelines reach READY_FOR_HUMAN_REVIEW in 2 attempts](docs/images/test-results.svg)

![Context tokens before and after slicing, and pipeline run time per target](docs/images/token-savings.svg)

---

## The Problem

AI coding assistants generate code fast — but teams can't blindly merge AI patches:

- **Hallucination** — the model may miss edge cases
- **Context overload** — sending a whole codebase to an LLM is wasteful and unreliable
- **No audit trail** — who approved the patch? Which tests passed?
- **No self-correction** — if the patch breaks tests, a human has to step in

## The Solution

```
┌──────────────────────────────────────────────────────────────────────┐
│                         AI Code Assembly Line                         │
│                                                                      │
│  [0] Localizer       ──► (no --file) BM25 + vector + SBFL, RRF       │
│  [1] Sandbox         ──► copy project, baseline tests, graph-        │
│                          based test selection                        │
│  [2] Project Graph   ──► deps (imports) + callers (reverse)          │  Context
│  [3] Context Builder ──► AST symbol slicing, failing tests           │  Gate
│                          (read-only), firewall, prune, tokens        │
│      Reproduction    ──► baseline must fail; else warn / generate a  │  Reproduction
│                          failing test (Claude) / stop                │  Gate
│  [4] LLM Backend     ──► mock / Claude / Copilot / VS Code bridge,   │
│                          N candidates per attempt (optional)         │
│      Patch Validator ──► diff format, paths, policy, size limits     │  Patch Gate
│      Static checks   ──► compile + ruff / mypy (new findings only)   │  Static Gate
│  [5] Test Runner     ──► FRESH sandbox per candidate, pytest + line  │  Test Gate
│                          tracing                                     │
│      Coverage        ──► changed lines executed by the tests?        │  Coverage Gate
│      Regression      ──► broader suite: no new failures vs baseline  │  Regression Gate
│       │ FAIL                                                         │
│  [6] Self-Healing    ──► detailed failure + the previous patch back  │
│       │ PASS              to the model (max_attempts, default 3)     │
│  [7] Evidence Report ──► patch.diff + report.md + run_log.json       │  Evidence Gate
└──────────────────────────────────────────────────────────────────────┘
```

**Key properties**

- The source tree is never modified unless all gates pass **and** `--apply-source` is given (the VS Code extension asks the user first).
- Each attempt is applied to a fresh copy of the original source, so every patch is evaluated exactly as the model proposed it.
- A baseline test run on the unpatched code proves the tests actually reproduce the bug.
- The Patch Gate blocks path traversal, `.env`/keys/secrets, tests, configs and anything outside `patch.allowed_target_files` and the run scope.
- The context is **symbol-sliced**: dependencies contribute only the functions/methods the target uses,
  callers only the functions that reference the target, and failing tests are shown **read-only**.
- Without `--file`, the engine **locates the faulty file** by fusing hybrid code search
  (BM25 + vectors) with spectrum-based fault localisation (Ochiai) using Reciprocal Rank Fusion.
- Model output is normalised (markdown fences and prose are stripped) before validation.
- Full audit trail (gates, per-attempt history, timed trace, patch SHA-256) in `outputs/`.
- A passing patch must also not break tests that passed before it (**Regression Gate**: the broader suite
  is run before and after; pre-existing failures are reported, not blamed on the patch).
- The tests must actually execute the changed lines (**Coverage Gate**, reusing the SBFL line tracer during
  the normal test run). `warn` by default, `enforce` to reject and self-heal.
- If the tests already pass on unpatched code they prove nothing: the **Reproduction Gate** warns, or asks the
  model for a failing reproduction test (sandbox only), or stops the run (`reproduction.mode`).
- Self-healing sends the model the `--tb=short` failure details **and its own previous patch**.
- Optional multi-candidate mode: N patches per attempt, evaluated in parallel, the smallest passing one wins.
- Deterministic mock LLM for reproducible demos; real backends via Claude (Anthropic SDK), Copilot API or a
  local VS Code Language Model bridge.

---

## Results

Measured on 2026-12-03 on Linux, Python 3.14, with the deterministic mock LLM (charts at the
[top of this page](#ai-code-assembly-line)).

| Target | Raw context | Sent after slicing | Saved | Pipeline time | Decision |
|---|---:|---:|---:|---:|---|
| `demo_project` banking/payment_service | 851 | 691 | 18.8% | 0.72 s | READY_FOR_HUMAN_REVIEW (attempt 2) |
| `demo_project` inventory/order_service | 1,041 | 933 | 10.4% | 0.73 s | READY_FOR_HUMAN_REVIEW (attempt 2) |
| `demo_concurrency` seat_inventory | 832 | 759 | 8.8% | 1.68 s | NEED_DEVELOPER_REVIEW* |
| `demo_concurrency` wallet_ledger | 833 | 703 | 15.6% | 3.19 s | NEED_DEVELOPER_REVIEW* |
| `demo_concurrency` order_queue | 779 | 702 | 9.9% | 1.96 s | NEED_DEVELOPER_REVIEW* |
| `demo_concurrency` price_cache | 599 | 555 | 7.3% | 0.22 s | NEED_DEVELOPER_REVIEW* |
| `demo_concurrency` batch_processor | 548 | 539 | 1.6% | 0.37 s | NEED_DEVELOPER_REVIEW* |
| **Total** | **5,483** | **4,882** | **11.0%** | | |

- **Tokens** are the estimate the Context Gate logs (`len // 4`): the whole target, dependencies, callers and
  failing tests (raw) versus the symbol-sliced context that is actually sent. The demos are small files, so
  the saving is modest; it grows with the size of the dependencies and callers that slicing can drop.
- **Time** is the whole pipeline run: sandbox copy, baseline tests, graph and context, patch, gates and
  self-healing. With a real model, add the model's response time for each attempt.
- \* The mock LLM has no canned fix for `demo_concurrency`, so those runs stop after 3 attempts. Run them with a
  real backend to see whether a model can fix them; the token numbers still show what would be sent.

Reproduce: `LLM_BACKEND=mock assembly-line --project <demo> --file <file> --task "<task>"`, then read
`token_stats` and `duration_seconds` in `outputs/run_log.json`.

## Project Structure

```
├── src/assembly_line/
│   ├── main.py                    # CLI entry point (exit code 0 = ready for review)
│   ├── orchestrator.py            # 7-step pipeline + self-healing loop
│   ├── attempt.py                 # one candidate through Patch/Static/Test/Coverage/Regression gates
│   ├── cache.py                   # per-file analysis cache (mtime/size keyed, outside the project)
│   ├── gates/
│   │   ├── static_gate.py         # compile + optional ruff/mypy, new findings only
│   │   └── coverage_gate.py       # changed executable lines vs. traced lines
│   ├── graph/
│   │   ├── import_scanner.py      # AST multi-hop import scan (regex fallback on SyntaxError)
│   │   └── project_graph.py       # project-wide forward/reverse import graph, test selection
│   ├── context/
│   │   ├── context_firewall.py    # keep secrets / outside files out of the prompt
│   │   ├── symbol_slicer.py       # AST slicing: used symbols, callers, failing tests, focus
│   │   ├── context_builder.py     # assemble raw + optimized context
│   │   └── token_meter.py         # token estimate (len // 4)
│   ├── llm/
│   │   ├── factory.py             # backend selection + diff extraction from model output
│   │   ├── mock_client.py         # deterministic mock returning real unified diffs
│   │   ├── claude_client.py       # Claude via the Anthropic SDK (+ reproduction tests)
│   │   ├── copilot_client.py      # Copilot chat completions API
│   │   └── proxy_client.py        # local proxy-command backend (VS Code LM bridge)
│   ├── patch/
│   │   ├── patch_validator.py     # Patch Gate rules + normalize_patch (CRLF, trailing whitespace)
│   │   └── patch_applier.py       # git apply, pure-Python all-or-nothing fallback
│   ├── sandbox/
│   │   ├── test_runner.py         # pytest runner + error summary for self-healing
│   │   ├── docker_runner.py       # optional Docker sandbox (network disabled)
│   │   └── workspace.py           # disposable project copies, no bytecode written
│   ├── retrieval/
│   │   ├── chunker.py             # AST chunks (function / method / class / module)
│   │   └── search.py              # tokenizer, BM25, embedders, RRF, HybridSearcher
│   ├── localize/
│   │   ├── sbfl_plugin.py         # pytest plugin: per-test line coverage (sys.settrace)
│   │   ├── sbfl.py                # Ochiai suspiciousness -> lines / functions / files
│   │   ├── locate.py              # fuse retrieval + SBFL + name heuristic (weighted RRF)
│   │   └── __main__.py            # python -m assembly_line.localize
│   ├── report/evidence_report.py  # audit artefacts
│   └── mcp/                       # { tool, input } adapters for IDE / agent integrations
├── tests/                         # engine test suite (102 tests)
├── demo_project/                  # buggy banking + inventory demo with tests
├── demo_concurrency/              # multithreaded ticketing demo: 10 hard concurrency bugs
├── tools/
│   ├── auto_fix_project.py        # run pytest, detect failing files, fix each one
│   ├── benchmark.py               # mutation benchmark for localisation (+ pipeline pass rate)
│   ├── lm_proxy_http_client.py    # stdin JSON -> VS Code LM bridge -> stdout patch
│   ├── package_vsix.py            # build the bridge extension .vsix (stdlib only)
│   └── copilot-lm-bridge-extension/  # bridge + inline green/red review (inline_review.js)
├── configs/policy.yaml
└── outputs/                       # generated artefacts (git-ignored)
```

---

## Quick Start

Requires Python 3.11+ (git optional — used for exact patch application).

```bash
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\Activate.ps1
pip install -e .                     # or: pip install -r requirements.txt
```

### Run the demos

```bash
# Banking: transfer ignores the fee when checking the balance
assembly-line --project demo_project \
  --file app/banking/payment_service.py \
  --task "Fix payment transfer when balance cannot cover amount plus fee"

# Inventory: three bugs across three files (multi-file patch)
assembly-line --project demo_project \
  --file app/inventory/order_service.py \
  --task "Fix inventory reservation, release and commit bugs"
```

Without installing, use `PYTHONPATH=src python -m assembly_line.main ...`
(PowerShell: `$env:PYTHONPATH="src"`). In VS Code, **Ctrl+Shift+B** runs the banking demo.

Expected output (banking):

```
[1/7] Preparing sandbox
       Baseline tests on unpatched code: FAILED
[2/7] Scanning related files
       Found 2 related file(s): ['account_store.py', 'fee_calculator.py']
[3/7] Building optimized context
[4/7] Generating patch
[5/7] Running tests -> Result: TESTS_FAILED (FAILED tests/test_payment_service.py::... AssertionError: assert 'success' == 'declined')
[6/7] Self-healing attempt 1/2
[5/7] Running tests -> Result: PASSED
       Coverage of changed lines: PASS: 1/1 changed executable line(s) executed by tests (100%)
       Regression (tests): no new failures, 1 fixed, 4 still failing (pre-existing)
[7/7] Generating evidence report

Final decision: READY_FOR_HUMAN_REVIEW
```

Mock behaviour (intentional): attempt 1 checks `amount` and `fee` separately (still wrong);
attempt 2 receives the failing assertion and switches to `amount + fee`. For any file the mock
has no canned answer for, it returns an empty patch, which the Patch Gate rejects.

### Let the engine find the file (no `--file`)

```bash
assembly-line --project demo_project \
  --task "Reserved stock stays stuck and release can make it negative"
# [0/7] Locating target file (BM25 + vector search + SBFL)
#        1. app/inventory/inventory_store.py ...

# Localisation only:
python -m assembly_line.localize --project demo_project \
  --query "Fix payment transfer when balance cannot cover amount plus fee"
```

### Multithreaded demo (`demo_concurrency/`)

A ticket-booking system with five modules and two concurrency bugs each: check-then-act races,
lock-ordering and non-reentrant-lock deadlocks, lost updates, `if` instead of `while` around
`Condition.wait()`, a missing `notify_all()` on close, cache stampedes and stale writes after
invalidation, out-of-order results and swallowed worker exceptions. The mock LLM has no canned fix
for them, so use a real backend (Claude, Copilot API or the VS Code bridge).

```bash
cd demo_concurrency && pytest -q     # 10 failed, 7 passed
python tools/auto_fix_project.py --project demo_concurrency --output outputs --no-apply-source
```

The tests are deterministic: simulated I/O latency forces the bad interleavings, and the
`run_concurrently` fixture in `demo_concurrency/conftest.py` fails a test whose threads are still
blocked after 1.5 s (deadlock) instead of hanging pytest. The demo lives outside `demo_project/` so
that the engine tests and the benchmark keep running against a fast, single-threaded project.

### Run the engine tests

```bash
pytest            # runs tests/ only; demo_project/ and demo_concurrency/ tests are intentionally failing
```

---

## CLI Reference

```
assembly-line --project PROJECT --file FILE --task TASK
              [--llm-mode {auto,external-patch}] [--patch-file PATCH_FILE]
              [--tests TEST [TEST ...]] [--output OUTPUT] [--apply-source]
```

| Option | Meaning |
|---|---|
| `--project` | Target project root |
| `--file` | File to fix, relative to the project root |
| `--task` | Natural-language description of the fix |
| `--llm-mode` | `auto` (generate with configured backend) or `external-patch` (validate a given diff, 1 attempt) |
| `--patch-file` | Unified diff used with `external-patch` |
| `--tests` | Override pytest targets (default: mapped from the file, or `tests/test_<stem>.py`, or `tests`) |
| `--output` | Evidence directory (default `outputs`) |
| `--apply-source` | Apply the validated patch to the real source after all gates pass |

Exit codes: `0` all gates passed · `1` needs developer review · `2` invalid input (missing project/file/patch).

### Environment variables

| Variable | Effect |
|---|---|
| `LLM_BACKEND` | `mock`, `proxy_command` or `copilot_api` (default: auto-detect) |
| `LLM_PROXY_COMMAND` | Command for the proxy backend, e.g. `python tools/lm_proxy_http_client.py` |
| `ALLOW_MOCK_FALLBACK` | `0` to fail instead of falling back to the mock when the proxy fails |
| `GITHUB_TOKEN`, `COPILOT_MODEL` | Copilot API token / model (default `gpt-4o`) |
| `ANTHROPIC_API_KEY` | Selects the Claude backend when no proxy / Copilot backend is configured |
| `CLAUDE_MODEL`, `CLAUDE_EFFORT`, `CLAUDE_FALLBACKS` | Claude model (default `claude-opus-5-5`), effort (default `high`), `0` disables server-side refusal fallback |
| `NUM_CANDIDATES`, `PARALLEL_WORKERS` | Patches per attempt (default 1) and concurrency (default 4) |
| `REPRODUCTION_MODE` | `off`, `warn` (default), `generate`, `require` |
| `COVERAGE_GATE`, `REGRESSION` | `0` disables the Coverage / Regression Gate |
| `AIC_CACHE`, `AIC_CACHE_DIR` | `0` disables the analysis cache; cache location (default `~/.cache/assembly_line`) |
| `USE_DOCKER`, `SANDBOX_STRICT` | Run tests in Docker (`--network none`); strict = no local fallback |
| `DOCKER_IMAGE` | Image for the Docker sandbox (default `python:3.11-slim`). It has no network, so it must already contain pytest and the project's dependencies |
| `POLICY_FILE` | Policy path (default `./configs/policy.yaml`, then the engine's own) |
| `MAX_ATTEMPTS`, `GRAPH_MAX_DEPTH`, `TEST_TIMEOUT_SECONDS` | Override policy values |
| `PASS_LABEL`, `FAIL_LABEL` | Override decision labels |
| `CONTEXT_SLICING` | `0` sends whole files instead of symbol slices |
| `CONTEXT_FULL_TARGET_MAX_LINES` | Targets longer than this are focus-sliced (default 300) |
| `CONTEXT_INCLUDE_FAILING_TESTS` | `0` keeps failing tests out of the prompt |
| `EMBEDDING_MODEL` | e.g. `sentence-transformers/all-MiniLM-L6-v2` (needs `pip install sentence-transformers`); default is the dependency-free hashing embedder |

---

## LLM Backends

| Backend | How to enable | Notes |
|---|---|---|
| Mock | default | Deterministic, no credentials |
| Copilot API | `GITHUB_TOKEN=...` or `LLM_BACKEND=copilot_api` | `https://api.githubcopilot.com/chat/completions` |
| Local proxy | `LLM_PROXY_COMMAND="..."` or `LLM_BACKEND=proxy_command` | For Copilot via the VS Code Language Model API |
| Claude | `ANTHROPIC_API_KEY=...` or `LLM_BACKEND=claude_api` (`pip install -e ".[claude]"`) | Streaming Messages API, prompt caching of the context across self-healing attempts, server-side refusal fallback; also generates reproduction tests |

The VS Code LM API lives inside the extension host, so the Python CLI reaches it through a
local bridge command. Contract:

- **stdin**: JSON with `task`, `target_file`, `related_files`, `attempt`, `error_feedback`, `context`, `prompt`
- **stdout**: raw unified diff, or JSON with one of `patch`, `patch_text`, `output` (markdown fences are fine)

### VS Code Language Model bridge

1. Open `tools/copilot-lm-bridge-extension` and press **F5** (or build/install the VSIX via the
   *Build/Install Copilot LM Bridge VSIX* tasks).
2. Sign in to Copilot in that VS Code window and run **Copilot LM Bridge: Request Copilot Consent** once.
3. Run the pipeline with the bridge:

```bash
export LLM_BACKEND=proxy_command
export LLM_PROXY_COMMAND="python tools/lm_proxy_http_client.py"
assembly-line --project demo_project --file app/banking/payment_service.py \
  --task "Fix payment transfer when balance cannot cover amount plus fee"
```

Optional: `LM_BRIDGE_URL` (default `http://127.0.0.1:8765/patch`), `LM_BRIDGE_TIMEOUT` (default 90s).

Extension commands:

- **Run Pipeline Fix For Active File** — precheck → Copilot generates a diff → engine validates it
  in `external-patch` mode → if `READY_FOR_HUMAN_REVIEW`, open the inline review (below).
- **Auto-Detect and Fix Issues** — run pytest, map failures to source files, run the pipeline per file
  (always `--no-apply-source`), write `outputs/auto_fix_summary.json`, then let you review each passing
  patch and, if some failed, browse the failed ones read-only.
- **Select Copilot Model** — lists the Copilot models your account can use and saves the chosen family
  in `copilotLmBridge.family`. An unknown family falls back to the first available model, and the
  sidebar says which one.
- **AI Assembly Line: Show Failed AI Patches (read-only)** — reopen the failed patches of the last
  auto-fix run (or of the last single-file run).

**Inline review.** A patch that passed every gate opens in a read-only tab on top of the real file:
green lines are added, red struck-through lines are removed. **✔ Approve / ✘ Reject** are on each
change (CodeLens), in the editor title bar, in the status bar and in the sidebar. The source file is only
written after Approve, through the engine's `--apply-source` path. If the patch cannot be laid over the
current file, `patch.diff` is opened with an Accept / Reject dialog instead.

**Failed patches (read-only).** A `NEED_DEVELOPER_REVIEW` patch can be shown the same way, with the
reason it was blocked and only a **✕ Close** button; nothing is ever applied. This view tolerates what the
engine's fallback applier tolerates (wrong `@@` line counts, context lines the model dropped). A patch the
engine rejected because it did not apply opens as `patch.diff`.

### Auto-detect from the command line

```bash
python tools/auto_fix_project.py --project path/to/project --output outputs --no-apply-source
```

Note: without `--no-apply-source`, passing patches are promoted to source automatically.

---

## Context & Localisation

### Context Gate (what the model sees)

| Role | Source | What is sent |
|---|---|---|
| target | the file being fixed | full file (focus-sliced if > `full_target_max_lines`; focus = traceback lines + symbols the failing tests use) |
| dependency | forward imports (`graph.max_depth`) | only used functions/classes; inside a used class, full bodies only for called methods, other methods as signature + docstring |
| caller | reverse imports (who imports the target) | only functions/methods that reference the target's symbols |
| failing test | parsed from the baseline run | only the failing test functions, marked **READ-ONLY** (the Patch Gate still forbids editing tests) |

Slices are copied verbatim, so context lines quoted in the model's diff still match the file.
Per-file roles, modes and kept symbols are recorded in `run_log.json → context_details`.

Tests to run are selected from the reverse import graph (test files that transitively import the
target), falling back to `tests/test_<stem>.py` or `tests/`.

### Fault localisation

| Signal | How | Strength / weakness |
|---|---|---|
| retrieval | AST chunks → BM25 (identifier-aware tokenizer, light stemming) + vector similarity, fused by RRF | works from a bug description; depends on wording |
| sbfl | per-test line coverage via a pytest plugin → Ochiai `ef / sqrt(F·(ef+ep))` → functions → files | uses real execution; on small suites it ties or over-ranks helpers |
| name | `test_payment_service.py` ↔ `payment_service.py`, plus the test's imports | precise when naming conventions hold (weight 1.5) |

The signals are combined with weighted, tie-aware Reciprocal Rank Fusion. On the banking demo, SBFL
alone ranks `fee_calculator.py` first (only the failing input reaches `round(fee, 2)`); fusion
correctly picks `payment_service.py`. `tools/auto_fix_project.py` uses the same fusion per failing
test group (`--no-localize` to disable).

The default embedder hashes word and character-trigram features: no dependencies, tolerant of
identifier variants, but lexical rather than semantic. Set `EMBEDDING_MODEL` to use a real
sentence-embedding model.

MCP: `codegraph_mcp` exposes `find_callers`, `search_code` and `localize_fault`.

## Gates After the Patch

| Gate | Fails when | Notes |
|---|---|---|
| Static | a changed file no longer compiles, or ruff/mypy report a finding the original file did not have | ruff/mypy are used only if installed; findings compared without line numbers |
| Test | a selected test (or the reproduction test) fails | each candidate in its own fresh sandbox |
| Coverage | `mode: enforce` and the tests executed less than `min_changed_line_coverage` of the executable added lines | `warn` by default; `N/A` for deletions / comment-only patches; `SKIPPED` in Docker |
| Regression | a test in `regression.targets` that passed before the patch now fails | baseline run once per pipeline, lazily; skipped when identical to the selected tests |

When a gate fails, the model receives the reason, the detailed pytest failure and its own previous patch.

Every patch, whatever its source (model output, `--patch-file`, MCP), is normalised before the Patch
Gate: CRLF → LF and trailing whitespace removed. Models often end lines with a markdown hard break
(`"  "`), which made `git apply` look for a file named `payment_service.py  `. The pure-Python fallback
applier also ignores trailing whitespace when matching context lines.

## Benchmark

```bash
python tools/benchmark.py --project demo_project --prepare-demo --tune
```

Builds a bug-free copy of the demo, injects one mutation at a time (comparison / arithmetic / boolean swap,
integer ±1, `not` removal), keeps the mutants the tests catch and localises each from the failing tests and
their messages. Reports top-1/3/5 and MRR per signal and for the fusion; `--tune` grid-searches the fusion
weights (on the same mutants, so an upper bound); `--pipeline` also measures the end-to-end pass rate with the
configured backend. Surviving mutants are listed as test-suite gaps.

On the demo (22 mutants, 9 caught), the fusion reaches top-1 78% / top-3 100% where the best single signal
reaches top-1 67%. The demo is small, so treat these numbers as a smoke test, not a claim.

## GitHub Issue Automation

`.github/workflows/assembly-line-issue.yml`: label an issue `ai-fix` and the pipeline runs with the Claude
backend (`REPRODUCTION_MODE=generate`). If every gate passes, a pull request is opened with the evidence report
as its description; either way the result is commented on the issue. Needs the `ANTHROPIC_API_KEY` secret and
permission for Actions to create pull requests. Merging stays manual.

## Output Artefacts

| File | Contents |
|---|---|
| `patch.diff` | The final patch, exactly as validated |
| `evidence_report.md` | Gates table, context/token stats, per-attempt history with the feedback sent to the model, final test output, patch |
| `run_log.json` | Machine-readable log: `decision`, `attempts`, `token_stats`, `changed_files`, plus `run_id`, `llm_backend`, `gates`, `baseline`, `attempt_history`, `trace` (timed steps), `patch_sha256`, `failure_reason`, `duration_seconds`, `callers`, `failing_tests`, `context_details`, `test_selection`, `localization`, `reproduction`, `coverage`, `regression`, `regression_targets`, `num_candidates` (per-attempt `status`, `llm_feedback`, `candidates`, `static`) |

---

## Policy (`configs/policy.yaml`)

```yaml
pipeline: { max_attempts: 3 }
graph:    { max_depth: 2 }
sandbox:  { test_timeout_seconds: 120, docker_test_timeout_seconds: 180, strict_mode: false }
context:
  symbol_slicing: true
  full_target_max_lines: 300
  include_failing_tests: true
  forbidden_files: ["**/.env", "**/*.pem", "**/*.key", "**/secrets/*", "configs/*"]
patch:
  allowed_target_files: ["app/*.py", "src/*.py", "lib/*.py"]   # '*' also matches '/'
  forbidden_files: ["tests/*", "configs/*", "**/conftest.py", "**/.env", "**/*.pem", ...]
pipeline:     { num_candidates: 1, parallel_workers: 4 }
reproduction: { mode: warn }                       # off | warn | generate | require
patch:        { max_files: 10, max_changed_lines: 200 }
static:       { ruff: true, ruff_select: "E9,F63,F7,F82", mypy: false }
coverage:     { enabled: true, min_changed_line_coverage: 1.0, mode: warn }   # or enforce
regression:   { enabled: true, targets: ["tests"] }
decisions: { pass_label: READY_FOR_HUMAN_REVIEW, fail_label: NEED_DEVELOPER_REVIEW }
```

`context.forbidden_files` lists files never sent to the model; `patch.forbidden_files` lists files
never modified. Tests are in the second list only, so they can be read but not patched. Adjust `allowed_target_files`
when pointing the engine at a project with a different layout.

---

## Why a Mock LLM?

The mock makes the demo 100% reproducible — no API keys, rate limits or flaky responses — while
still exercising the real Patch Gate and applier, because it returns genuine unified diffs.
Swapping in a real model only means selecting another backend in `llm/factory.py`.
