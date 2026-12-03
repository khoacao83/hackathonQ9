# AI Code Assembly Line

> **A validation harness that keeps AI-generated patches out of a codebase until they pass every gate and a human approves them.**

```
Context → Reproduction → Patch → Static → Test → Coverage → Regression → Evidence → Human review
```

**At a glance:** 102 engine tests pass in 15.6 s · the banking and inventory demos self-heal to
`READY_FOR_HUMAN_REVIEW` in 2 attempts (~0.7 s per run) · symbol slicing sends 11% fewer context tokens
across 7 targets (up to 18.8% per file) · a validated fix is reviewed green/red on the real code. See [Results](#results).

![Test results: engine suite 102 passed; demo pipelines reach READY_FOR_HUMAN_REVIEW in 2 attempts](docs/images/test-results.svg)

![Inline review in VS Code: the replaced line is red and struck through, the new line is green, with Approve and Reject buttons](docs/images/inline-review.svg)

![Context tokens before and after slicing, and pipeline run time per target](docs/images/token-savings.svg)

---

## How it works

AI assistants write code fast, but a team cannot merge their patches blindly: the model misses edge cases,
a whole codebase is too much context, nobody can tell which tests passed, and a broken patch needs a human
to retry. The engine wraps every model call in a pipeline:

```
[0] Localizer        (no --file) BM25 + vectors + SBFL, fused with RRF
[1] Sandbox          copy the project, run baseline tests, pick tests from the import graph
[2] Project graph    dependencies (imports) + callers (reverse imports)
[3] Context builder  AST symbol slicing, failing tests read-only, secrets firewall     Context Gate
    Reproduction     the baseline must fail; else warn / generate a failing test / stop Reproduction Gate
[4] LLM backend      mock / Claude / Copilot / VS Code bridge, N candidates per attempt
    Patch validator  format, paths, policy, size limits                                Patch Gate
    Static checks    compile + ruff / mypy, new findings only                          Static Gate
[5] Test runner      fresh sandbox per candidate, pytest + line tracing                Test Gate
    Coverage         are the changed lines executed by the tests?                      Coverage Gate
    Regression       no test that passed before may fail now                           Regression Gate
[6] Self-healing     on failure: detailed pytest output + the previous patch back to the model
[7] Evidence         patch.diff + evidence_report.md + run_log.json                    Evidence Gate
```

- **Source stays untouched** unless every gate passes **and** `--apply-source` is given; the VS Code
  extension only passes it after a human clicks Approve.
- **Every attempt starts from the original source** in a fresh sandbox, so each patch is judged as proposed.
- **The Patch Gate** blocks path traversal, secrets, tests, configs and anything outside
  `patch.allowed_target_files` and the run scope. Patches from any source are normalised first
  (CRLF, trailing whitespace).
- **The context is sliced:** dependencies contribute only the symbols the target uses, callers only the
  functions that reference it, failing tests are shown read-only.
- **Full audit trail:** gates, per-attempt history, timed trace and patch SHA-256 in `outputs/`.

---

## Quick start

Requires Python 3.11+ (git optional, used for exact patch application).

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\Activate.ps1
pip install -e .                                    # or: pip install -r requirements.txt
pytest                                              # engine tests only (tests/)
```

Without installing, use `PYTHONPATH=src python -m assembly_line.main ...`. In VS Code, **Ctrl+Shift+B** runs
the banking demo.

### Demos

| Folder | Bugs | Mock LLM |
|---|---|---|
| `demo_project/` | banking: balance check ignores the fee · inventory: reserve / release / commit bugs across 3 files | canned fixes, self-heals on attempt 2 |
| `demo_concurrency/` | ticketing, 5 modules × 2 bugs: check-then-act race, lock-order and non-reentrant deadlocks, lost updates, `if` instead of `while` around `Condition.wait()`, missing `notify_all()`, cache stampede, stale write after invalidate, out-of-order results, swallowed worker exceptions | no canned fix: use a real backend |

```bash
# Fix a known file
assembly-line --project demo_project --file app/banking/payment_service.py \
  --task "Fix payment transfer when balance cannot cover amount plus fee"

# Let the engine find the file
assembly-line --project demo_project --task "Reserved stock stays stuck and release can make it negative"

# Fix every failing file of a project (passing patches are NOT written to source)
python tools/auto_fix_project.py --project demo_concurrency --output outputs --no-apply-source
```

Banking output, abridged:

```
[1/7] Preparing sandbox          Baseline tests on unpatched code: FAILED
[4/7] Generating patch
[5/7] Running tests -> Result: TESTS_FAILED (... assert 'success' == 'declined')
[6/7] Self-healing attempt 1/2
[5/7] Running tests -> Result: PASSED
       Regression (tests): no new failures, 1 fixed, 4 still failing (pre-existing)
Final decision: READY_FOR_HUMAN_REVIEW
```

`demo_concurrency` tests are deterministic: simulated I/O latency forces the bad interleavings, and the
`run_concurrently` fixture fails a test whose threads are still blocked after 1.5 s instead of hanging pytest.
It lives outside `demo_project/` so the engine tests and the benchmark stay fast.

---

## VS Code extension

`tools/copilot-lm-bridge-extension` runs the engine from VS Code, generates patches with Copilot through the
VS Code Language Model API, and shows the result on the code.

1. Press **F5** on the *Launch Extension* configuration (or build/install the VSIX with the workspace tasks).
2. Sign in to Copilot and run **Copilot LM Bridge: Request Copilot Consent** once.
3. Set `copilotLmBridge.projectRoot` (e.g. `demo_project` or `demo_concurrency`) and
   `copilotLmBridge.pythonCommand` (e.g. `.venv/bin/python`).

| Command | What it does |
|---|---|
| Run Pipeline Fix For Active File | precheck → Copilot diff → engine validates it (`external-patch`) → inline review |
| Auto-Detect and Fix Issues | pytest → map failures to files → pipeline per file → review each passing patch, browse failed ones |
| Select Copilot Model | pick from the models your Copilot account has; saved in `copilotLmBridge.family` |
| AI Assembly Line: Show Failed AI Patches | reopen the failed patches of the last run, read-only |

**Inline review.** A patch that passed every gate opens over the real file: green = added, red struck-through
= removed. **✔ Approve / ✘ Reject** are on each change, in the title bar, the status bar and the sidebar. The
source is written only after Approve. A `NEED_DEVELOPER_REVIEW` patch can be shown the same way with the reason
it was blocked and only **✕ Close**.

Settings, the bridge protocol and troubleshooting: [extension README](tools/copilot-lm-bridge-extension/README.md).

---

## Results

Measured on 2026-12-03 (Linux, Python 3.14, mock LLM).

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

- **Tokens:** the Context Gate's estimate (`len // 4`) of the whole target, dependencies, callers and failing
  tests versus the sliced context actually sent. The demo files are small; the saving grows with the code
  slicing can drop.
- **Time:** the whole pipeline (sandbox, baseline, context, patch, gates, self-healing), without model latency.
- \* The mock has no fix for `demo_concurrency`, so those runs stop after 3 attempts.

Reproduce with `LLM_BACKEND=mock assembly-line ...` and read `token_stats` / `duration_seconds` in `run_log.json`.

---

## Reference

### CLI

```
assembly-line --project PROJECT [--file FILE] --task TASK
              [--llm-mode {auto,external-patch}] [--patch-file PATCH_FILE]
              [--tests TEST [TEST ...]] [--output OUTPUT] [--apply-source]
```

| Option | Meaning |
|---|---|
| `--file` | File to fix, relative to the project; omit to let the localizer find it |
| `--llm-mode` | `auto` (generate with the configured backend) or `external-patch` (validate `--patch-file`, 1 attempt) |
| `--tests` | Override pytest targets (default: from the import graph, `tests/test_<stem>.py`, or `tests`) |
| `--output` | Evidence directory (default `outputs`) |
| `--apply-source` | Write the validated patch to the real source after all gates pass |

Exit codes: `0` all gates passed · `1` needs developer review · `2` invalid input.

### LLM backends

| Backend | Enable with | Notes |
|---|---|---|
| Mock | default | deterministic real diffs, no credentials; makes the demos reproducible |
| Claude | `ANTHROPIC_API_KEY` or `LLM_BACKEND=claude_api` (`pip install -e ".[claude]"`) | streaming, prompt caching across attempts, refusal fallback, generates reproduction tests |
| Copilot API | `GITHUB_TOKEN` or `LLM_BACKEND=copilot_api` | chat completions API |
| Local proxy | `LLM_PROXY_COMMAND` or `LLM_BACKEND=proxy_command` | e.g. `python tools/lm_proxy_http_client.py` → VS Code bridge; stdin JSON in, unified diff (or `{"patch": ...}`) out |

### Environment variables

| Variable | Effect |
|---|---|
| `LLM_BACKEND`, `LLM_PROXY_COMMAND`, `ALLOW_MOCK_FALLBACK` | backend selection; `ALLOW_MOCK_FALLBACK=0` fails instead of using the mock when the proxy fails |
| `GITHUB_TOKEN`, `COPILOT_MODEL` | Copilot API token / model (default `gpt-4o`) |
| `CLAUDE_MODEL`, `CLAUDE_EFFORT`, `CLAUDE_FALLBACKS` | Claude model (default `claude-opus-5-5`), effort (default `high`), `0` disables refusal fallback |
| `LM_BRIDGE_URL`, `LM_BRIDGE_TIMEOUT` | VS Code bridge (default `http://127.0.0.1:8765/patch`, 90 s) |
| `NUM_CANDIDATES`, `PARALLEL_WORKERS` | patches per attempt (default 1), concurrency (default 4) |
| `REPRODUCTION_MODE` | `off`, `warn` (default), `generate`, `require` |
| `COVERAGE_GATE`, `REGRESSION`, `CONTEXT_SLICING`, `CONTEXT_INCLUDE_FAILING_TESTS` | `0` disables the feature |
| `CONTEXT_FULL_TARGET_MAX_LINES` | targets longer than this are focus-sliced (default 300) |
| `MAX_ATTEMPTS`, `GRAPH_MAX_DEPTH`, `TEST_TIMEOUT_SECONDS`, `PASS_LABEL`, `FAIL_LABEL` | override policy values |
| `POLICY_FILE` | policy path (default `./configs/policy.yaml`, then the engine's own) |
| `USE_DOCKER`, `SANDBOX_STRICT`, `DOCKER_IMAGE` | run tests in Docker with no network (image must contain pytest and dependencies); strict = no local fallback |
| `AIC_CACHE`, `AIC_CACHE_DIR` | `0` disables the analysis cache; location (default `~/.cache/assembly_line`) |
| `EMBEDDING_MODEL` | e.g. `sentence-transformers/all-MiniLM-L6-v2`; default is a dependency-free hashing embedder |

### Context Gate

| Role | Source | What is sent |
|---|---|---|
| target | the file being fixed | full file, focus-sliced above `full_target_max_lines` (traceback lines + symbols the failing tests use) |
| dependency | forward imports (`graph.max_depth`) | used functions/classes; unused methods as signature + docstring |
| caller | reverse imports | functions/methods that reference the target's symbols |
| failing test | baseline run | the failing test functions, marked **READ-ONLY** |

Slices are copied verbatim, so the model's diff context still matches the file. Details per file are in
`run_log.json → context_details`.

### Fault localisation

Without `--file`, three signals are fused with weighted, tie-aware Reciprocal Rank Fusion: **retrieval**
(AST chunks → BM25 + vector similarity), **SBFL** (per-test line coverage → Ochiai suspiciousness) and
**name** (`test_x.py` ↔ `x.py`, plus the test's imports). On the banking demo SBFL alone ranks
`fee_calculator.py` first; the fusion picks `payment_service.py`. `python -m assembly_line.localize` runs
localisation only; the MCP server `codegraph_mcp` exposes `find_callers`, `search_code`, `localize_fault`.

### Gates after the patch

| Gate | Fails when | Notes |
|---|---|---|
| Static | a changed file no longer compiles, or ruff/mypy report a new finding | only if installed; compared without line numbers |
| Test | a selected test (or the reproduction test) fails | fresh sandbox per candidate |
| Coverage | `mode: enforce` and the tests ran less than `min_changed_line_coverage` of the added lines | `warn` by default |
| Regression | a test in `regression.targets` that passed before now fails | pre-existing failures are reported, not blamed |

On failure the model gets the reason, the `--tb=short` pytest output and its own previous patch.

### Outputs

| File | Contents |
|---|---|
| `patch.diff` | the final patch |
| `evidence_report.md` | gates, context/token stats, every attempt with the feedback sent to the model, final test output |
| `run_log.json` | `decision`, `attempts`, `token_stats`, `duration_seconds`, `gates`, `attempt_history`, `trace`, `patch_sha256`, `localization`, `coverage`, `regression`, ... |

### Policy (`configs/policy.yaml`)

Main keys: `pipeline.max_attempts` (3), `pipeline.num_candidates`, `graph.max_depth` (2),
`context.symbol_slicing`, `context.forbidden_files` (never sent to the model), `patch.allowed_target_files`
(adjust for other project layouts), `patch.forbidden_files` (never modified; includes tests),
`patch.max_files` / `max_changed_lines`, `reproduction.mode`, `static`, `coverage`, `regression.targets`,
`decisions.pass_label` / `fail_label`.

### Benchmark and automation

- `python tools/benchmark.py --project demo_project --prepare-demo --tune` injects mutations into a bug-free
  copy and reports top-1/3/5 and MRR per localisation signal (demo: fusion top-1 78%, top-3 100% on 9 caught
  mutants; a smoke test, not a claim). `--pipeline` also measures the end-to-end pass rate.
- `.github/workflows/assembly-line-issue.yml`: label an issue `ai-fix` and the pipeline runs with Claude; if
  every gate passes a pull request is opened with the evidence report. Merging stays manual.

### Project layout

```
src/assembly_line/   engine: orchestrator, attempt, gates/, graph/, context/, llm/, patch/,
                     sandbox/, retrieval/, localize/, report/, mcp/
tests/               engine test suite (102 tests)
demo_project/        banking + inventory demo (intentional bugs)
demo_concurrency/    multithreaded ticketing demo (10 intentional bugs)
tools/               auto_fix_project.py, benchmark.py, lm_proxy_http_client.py, package_vsix.py,
                     copilot-lm-bridge-extension/ (bridge + inline review)
configs/policy.yaml  pipeline policy
docs/images/         README images
```
