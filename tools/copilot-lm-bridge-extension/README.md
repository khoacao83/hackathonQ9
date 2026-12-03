# Copilot LM Bridge Extension

This extension exposes a local HTTP endpoint that forwards prompts to VS Code Language Model API.

- Endpoint: `POST /patch`
- Health check: `GET /health`
- Default URL: `http://127.0.0.1:8765`

## Request body

```json
{
  "task": "Fix ...",
  "target_file": "app/banking/payment_service.py",
  "related_files": ["..."],
  "attempt": 1,
  "error_feedback": "...",
  "context": "...",
  "prompt": "..."
}
```

## Response body

```json
{
  "patch": "--- a/...\n+++ b/...\n..."
}
```

## Commands

- `Copilot LM Bridge: Start Server`
- `Copilot LM Bridge: Stop Server`
- `Copilot LM Bridge: Request Copilot Consent`
- `Copilot LM Bridge: Select Copilot Model`
- `Copilot LM Bridge: Run Pipeline Fix For Active File`
- `Copilot LM Bridge: Auto-Detect and Fix Issues`
- `AI Assembly Line: Show Failed AI Patches (read-only)`
- `AI Assembly Line: Approve AI Patch` / `Reject AI Patch` / `Show AI Patch Under Review` (while a review is open)

## IDE workflow command

`Run Pipeline Fix For Active File` lets you run the assembly-line pipeline directly from VS Code:

1. Uses the active editor file as `--file` when it is inside the configured project root.
2. Prompts for a natural-language fix task.
3. Runs Precheck Gate (workspace/file scope, python executable, bridge health).
4. Calls Copilot model through the local bridge to generate unified diff patch text.
5. Saves patch to `.tmp/copilot_patch.diff` in the project root.
6. Runs `python -m assembly_line.main` in `external-patch` mode.
7. Reads `outputs/run_log.json` and shows token saving percent in output.
8. If decision is `READY_FOR_HUMAN_REVIEW`, opens the inline review (see below); the source is only
   written after Approve. Otherwise the warning offers **View patch (read-only)**.

## Inline review

- **Passing patch:** each touched file opens in a read-only `aiclreview:` tab showing the real file with
  the patch laid over it: green = added lines, red struck-through = removed lines. Approve / Reject are
  available as CodeLens on every change, in the editor title bar, in the status bar and in the sidebar.
  Approve re-runs the engine with `--apply-source`; Reject leaves the source untouched. When the patch
  cannot be laid over the current file, `patch.diff` opens with a modal Accept / Reject instead.
- **Failed patch (read-only):** shown the same way with the reason it was blocked and only a Close
  action. After **Auto-Detect and Fix Issues** you are offered to browse every failed patch; the
  **Show Failed AI Patches** command reopens them later. Patches the engine could not apply open as
  `patch.diff`.

## Choosing the Copilot model

Run **Select Copilot Model**: it lists the models your Copilot account can use and stores the chosen
family in `copilotLmBridge.family` (workspace settings). If the configured family is not available, the
bridge uses the first Copilot model and says so once in the sidebar log. Some premium models must first be
enabled in the Copilot Chat model picker or in your Copilot settings on github.com.

If precheck fails, command stops immediately (fail-fast, no model call) and writes precheck artefacts:

- `outputs/run_log.json` (stage=`PRECHECK`)
- `outputs/evidence_report.md`

The command automatically sets:

- `LLM_BACKEND=proxy_command`
- `LLM_PROXY_COMMAND=<pythonCommand> <proxyClientPath>`
- `PYTHONPATH=<assemblyLineRoot>/src` when `setPythonPath=true` and the folder exists

And invokes engine args:

- `--llm-mode external-patch`
- `--patch-file <projectRoot>/.tmp/copilot_patch.diff`

Configurable settings:

- `copilotLmBridge.projectRoot` (default: `.`)
- `copilotLmBridge.assemblyLineRoot` (default: empty, means current workspace)
- `copilotLmBridge.outputDir` (default: `outputs`)
- `copilotLmBridge.proxyClientPath` (default: `tools/lm_proxy_http_client.py`)
- `copilotLmBridge.setPythonPath` (default: `true`)
- `copilotLmBridge.pythonCommand` (default: `python`; point it at the venv, e.g. `.venv/bin/python`)
- `copilotLmBridge.family` (default: `gpt-4o`; use **Select Copilot Model**)

Legacy setting:

- `copilotLmBridge.workspaceProjectRoot` (kept for backward compatibility)

## Run on any project window

You can open a completely different project in a new VS Code window and still run this extension.

Example setup for a different project window:

- `copilotLmBridge.projectRoot = .`
- `copilotLmBridge.assemblyLineRoot = C:/OJT/ai-code-assembly-line`
- `copilotLmBridge.proxyClientPath = tools/lm_proxy_http_client.py`

This keeps your target code in the new window, while the engine and bridge client are loaded from the assembly-line repo.

## Local VSIX install

This repo can package the extension without `npm`, `npx`, or `vsce`.

From the workspace root:

```powershell
python tools/package_vsix.py --extension-dir tools/copilot-lm-bridge-extension --output dist/copilot-lm-bridge-extension.vsix
```

Then install it into the main VS Code instance:

```powershell
"$env:LOCALAPPDATA\Programs\Microsoft VS Code\Code.exe" --install-extension "dist/copilot-lm-bridge-extension.vsix" --force
```

You can also run the root workspace tasks:

- `Build Copilot LM Bridge VSIX`
- `Install Copilot LM Bridge VSIX`

After installation, reload VS Code and find these commands in the main instance:

- `Copilot LM Bridge: Start Server`
- `Copilot LM Bridge: Stop Server`
- `Copilot LM Bridge: Request Copilot Consent`
- `Copilot LM Bridge: Select Copilot Model`
- `Copilot LM Bridge: Run Pipeline Fix For Active File`
- `Copilot LM Bridge: Auto-Detect and Fix Issues`
- `AI Assembly Line: Show Failed AI Patches (read-only)`
- `AI Assembly Line: Approve AI Patch` / `Reject AI Patch` / `Show AI Patch Under Review` (while a review is open)

## Troubleshooting

- `proxy client not found: <folder>/tools/lm_proxy_http_client.py` — the opened folder is not the
  assembly-line repo. Open the repo root, or set `copilotLmBridge.assemblyLineRoot` (absolute path).
- `no READY_FOR_HUMAN_REVIEW items found` — no patch passed the gates, so there is nothing to approve.
  Browse the failed ones with **Show Failed AI Patches**, or pick a stronger model.

## Notes

- This bridge depends on GitHub Copilot model availability in VS Code.
- If no model is available, run the consent command and ensure Copilot is signed in.
