/**
 * Inline review of a validated patch (READY_FOR_HUMAN_REVIEW).
 *
 * Each file touched by the patch is opened in a read-only review tab that shows
 * the real file with the patch interleaved:
 *   - green lines  = new code the patch adds
 *   - red lines    = old code the patch removes / replaces (struck through)
 * Every change carries "✔ Approve" / "✘ Reject" CodeLens buttons; the same
 * actions are on the editor title bar and the status bar.
 *
 * The real source file is never touched here: the caller applies the patch
 * (through the pipeline's --apply-source path) only after "Accept".
 */
const vscode = require('vscode');
const fs = require('fs');
const path = require('path');

const SCHEME = 'aiclreview';
const CONTEXT_KEY = 'assemblyLine.reviewing';
const VIEW_CONTEXT_KEY = 'assemblyLine.viewingFailed';

let initialized = false;
let addedDecoration;
let removedDecoration;
let statusMain;
let statusApprove;
let statusReject;
let statusClose;
const codeLensChanged = new vscode.EventEmitter();

/**
 * The one review in progress: { id, files: Map<uriString, FileView>, resolve, readOnly, reason, decisionLabel }.
 * readOnly = a patch that did NOT pass the gates, shown only so a developer can see what the
 * model proposed: no Approve, only Close.
 */
let session;

// ── Unified diff parsing ─────────────────────────────────────────────────────

function cleanDiffPath(raw) {
  let p = raw.split('\t')[0].trim();
  if (p.startsWith('"') && p.endsWith('"')) {
    p = p.slice(1, -1);
  }
  if (p === '/dev/null') {
    return null;
  }
  if (p.startsWith('a/') || p.startsWith('b/')) {
    p = p.slice(2);
  }
  return p.replace(/\\/g, '/');
}

/**
 * `recount` ignores the line counts in "@@" headers (like `git apply --recount`,
 * which the engine uses): a hunk runs until the next "@@" or file header.
 * Models often get those counts wrong.
 */
function parseUnifiedDiff(text, { recount = false } = {}) {
  const files = [];
  let file;
  let hunk;
  let oldLeft = 0;
  let newLeft = 0;
  let normalized = text.replace(/\r\n/g, '\n');
  if (recount) {
    normalized = normalized.replace(/\n+$/, ''); // no header counts to stop at: drop the final empty "line"
  }
  const lines = normalized.split('\n');
  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i];
    if (line.startsWith('--- ') && i + 1 < lines.length && lines[i + 1].startsWith('+++ ')) {
      file = {
        oldPath: cleanDiffPath(line.slice(4)),
        newPath: cleanDiffPath(lines[i + 1].slice(4)),
        hunks: [],
      };
      files.push(file);
      hunk = undefined;
      i += 1;
      continue;
    }
    const header = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/.exec(line);
    if (header && file) {
      hunk = {
        oldStart: Number(header[1]),
        oldCount: header[2] === undefined ? 1 : Number(header[2]),
        lines: [],
      };
      oldLeft = hunk.oldCount;
      newLeft = header[4] === undefined ? 1 : Number(header[4]);
      file.hunks.push(hunk);
      continue;
    }
    if (!hunk || line.startsWith('\\')) {
      continue; // outside a hunk, or "\ No newline at end of file"
    }
    if (!recount && oldLeft <= 0 && newLeft <= 0) {
      hunk = undefined; // hunk complete per its header counts
      continue;
    }
    // Some generators drop the leading space of empty context lines.
    const op = line === '' ? ' ' : line[0];
    if (op !== ' ' && op !== '-' && op !== '+') {
      continue;
    }
    hunk.lines.push({ op, text: line.slice(1) });
    if (op !== '+') { oldLeft -= 1; }
    if (op !== '-') { newLeft -= 1; }
  }
  return files.filter(f => f.hunks.length);
}

// ── Preview construction ─────────────────────────────────────────────────────

function sameLine(a, b) {
  return (a || '').trimEnd() === (b || '').trimEnd();
}

/**
 * 0-based line where the hunk's old lines (context + removed) start, or -1.
 * Like `git apply`, the stated line number is only a hint: models often get it
 * slightly wrong, so search outwards from it for the first exact match.
 */
function locateHunk(orig, hunk, minStart) {
  const expected = hunk.oldCount === 0 ? hunk.oldStart : hunk.oldStart - 1;
  const old = hunk.lines.filter(l => l.op !== '+').map(l => l.text);
  if (!old.length) {
    return expected >= minStart && expected <= orig.length ? expected : -1;
  }
  const fits = p => p >= minStart && p + old.length <= orig.length
    && old.every((text, k) => sameLine(orig[p + k], text));
  for (let offset = 0; expected - offset >= minStart || expected + offset + old.length <= orig.length; offset += 1) {
    if (fits(expected - offset)) { return expected - offset; }
    if (offset && fits(expected + offset)) { return expected + offset; }
  }
  return -1;
}

/**
 * Lenient start for a hunk whose context does not match exactly: the first line of
 * its first context/removed line, searched near the stated position (like the
 * engine's Python fallback applier).
 */
function locateHunkLenient(orig, hunk, minStart) {
  const anchorLine = hunk.lines.find(l => l.op !== '+');
  const expected = Math.max(minStart, hunk.oldStart - 1);
  if (!anchorLine) {
    return Math.min(expected, orig.length);
  }
  for (let offset = 0; offset <= 200; offset += 1) {
    for (const p of offset ? [expected - offset, expected + offset] : [expected]) {
      if (p >= minStart && p < orig.length && sameLine(orig[p], anchorLine.text)) {
        return p;
      }
    }
  }
  return -1;
}

/**
 * Interleave the patch into the original text.
 * Returns { text, added: number[], removed: number[], changes: number[] } with
 * 0-based line numbers in the preview text; `changes` = first changed line of each hunk.
 * `lenient` mirrors the engine's fallback applier: context lines the model dropped
 * (often blank lines) are kept as-is and unmatched removed lines are ignored.
 * Used only to show patches that failed the gates; approvals stay exact.
 */
function buildPreview(originalText, fileDiff, { lenient = false } = {}) {
  const eol = originalText.includes('\r\n') ? '\r\n' : '\n';
  const orig = originalText.length ? originalText.split(/\r?\n/) : [];
  if (orig.length && orig[orig.length - 1] === '') {
    orig.pop();
  }

  const out = [];
  const added = [];
  const removed = [];
  const changes = [];
  let cursor = 0;

  for (const hunk of fileDiff.hunks) {
    let start = locateHunk(orig, hunk, cursor);
    if (start < 0 && lenient) {
      start = locateHunkLenient(orig, hunk, cursor);
    }
    if (start < 0) {
      throw new Error(`hunk @@ -${hunk.oldStart} does not match the current file (file changed since validation?)`);
    }
    while (cursor < start) {
      out.push(orig[cursor]);
      cursor += 1;
    }
    let firstChange = -1;
    for (const { op, text } of hunk.lines) {
      if (op === '+') {
        if (firstChange < 0) { firstChange = out.length; }
        added.push(out.length);
        out.push(text);
        continue;
      }
      if (!sameLine(orig[cursor], text)) {
        const found = lenient ? findForward(orig, cursor, text) : -1;
        if (found < 0) {
          if (lenient && op === '-') {
            continue; // the line to remove is not there; show the additions anyway
          }
          throw new Error(`line ${cursor + 1} differs from the patch context (file changed since validation?)`);
        }
        while (cursor < found) {
          out.push(orig[cursor]); // lines the model left out of its context
          cursor += 1;
        }
      }
      if (op === '-') {
        if (firstChange < 0) { firstChange = out.length; }
        removed.push(out.length);
      }
      out.push(orig[cursor]);
      cursor += 1;
    }
    if (firstChange >= 0) {
      changes.push(firstChange);
    }
  }
  while (cursor < orig.length) {
    out.push(orig[cursor]);
    cursor += 1;
  }
  return { text: out.join(eol) + eol, added, removed, changes };
}

function findForward(orig, cursor, text) {
  for (let i = cursor + 1; i < Math.min(orig.length, cursor + 40); i += 1) {
    if (sameLine(orig[i], text)) {
      return i;
    }
  }
  return -1;
}

// ── VS Code plumbing ─────────────────────────────────────────────────────────

function lineRanges(lines) {
  return lines.map(n => new vscode.Range(n, 0, n, 0));
}

function viewFor(uri) {
  return session && uri.scheme === SCHEME ? session.files.get(uri.toString()) : undefined;
}

function decorate(editor) {
  const view = viewFor(editor.document.uri);
  if (!view) {
    return;
  }
  editor.setDecorations(addedDecoration, lineRanges(view.preview.added));
  editor.setDecorations(removedDecoration, lineRanges(view.preview.removed));
}

function decorateVisible() {
  for (const editor of vscode.window.visibleTextEditors) {
    decorate(editor);
  }
}

async function closeReviewTabs() {
  const tabs = [];
  for (const group of vscode.window.tabGroups.all) {
    for (const tab of group.tabs) {
      if (tab.input instanceof vscode.TabInputText && tab.input.uri.scheme === SCHEME) {
        tabs.push(tab);
      }
    }
  }
  if (tabs.length) {
    try {
      await vscode.window.tabGroups.close(tabs, true);
    } catch (_) {
      // Tab already gone.
    }
  }
}

async function showFiles(focusFirstChange) {
  if (!session) {
    return;
  }
  const views = [...session.files.values()];
  for (let i = views.length - 1; i >= 0; i -= 1) {
    const doc = await vscode.workspace.openTextDocument(views[i].uri);
    const editor = await vscode.window.showTextDocument(doc, { preview: false, preserveFocus: i !== 0 });
    decorate(editor);
    const first = views[i].preview.changes[0];
    if (focusFirstChange && typeof first === 'number') {
      const range = new vscode.Range(first, 0, first, 0);
      editor.revealRange(range, vscode.TextEditorRevealType.InCenterIfOutsideViewport);
      editor.selection = new vscode.Selection(range.start, range.start);
    }
  }
}

/** Status bar items, context keys and CodeLenses all follow from `session`. */
async function syncUi() {
  const approving = Boolean(session && !session.readOnly);
  const viewing = Boolean(session && session.readOnly);
  const visibility = [
    [statusMain, approving || viewing],
    [statusApprove, approving],
    [statusReject, approving],
    [statusClose, viewing],
  ];
  for (const [item, visible] of visibility) {
    if (visible) { item.show(); } else { item.hide(); }
  }
  await vscode.commands.executeCommand('setContext', CONTEXT_KEY, approving);
  await vscode.commands.executeCommand('setContext', VIEW_CONTEXT_KEY, viewing);
  codeLensChanged.fire();
}

async function finish(decision) {
  if (!session) {
    return;
  }
  const current = session;
  session = undefined;
  await syncUi();
  await closeReviewTabs();
  current.resolve(decision);
}

function init(context) {
  if (initialized) {
    return;
  }
  initialized = true;

  addedDecoration = vscode.window.createTextEditorDecorationType({
    isWholeLine: true,
    backgroundColor: new vscode.ThemeColor('diffEditor.insertedLineBackground'),
    overviewRulerColor: new vscode.ThemeColor('editorOverviewRuler.addedForeground'),
    overviewRulerLane: vscode.OverviewRulerLane.Left,
  });
  removedDecoration = vscode.window.createTextEditorDecorationType({
    isWholeLine: true,
    backgroundColor: new vscode.ThemeColor('diffEditor.removedLineBackground'),
    textDecoration: 'line-through',
    opacity: '0.8',
    overviewRulerColor: new vscode.ThemeColor('editorOverviewRuler.deletedForeground'),
    overviewRulerLane: vscode.OverviewRulerLane.Left,
  });

  statusMain = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 1000);
  statusMain.command = 'assemblyLine.review.show';
  statusApprove = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 999);
  statusApprove.text = '$(check) Approve';
  statusApprove.tooltip = 'Apply the validated AI patch to the source';
  statusApprove.command = 'assemblyLine.review.approve';
  statusReject = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 998);
  statusReject.text = '$(close) Reject';
  statusReject.tooltip = 'Discard the AI patch; the source stays unchanged';
  statusReject.command = 'assemblyLine.review.reject';
  statusClose = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 999);
  statusClose.text = '$(close) Close';
  statusClose.tooltip = 'Close the read-only view of the failed AI patch';
  statusClose.command = 'assemblyLine.review.close';

  context.subscriptions.push(
    addedDecoration,
    removedDecoration,
    statusMain,
    statusApprove,
    statusReject,
    statusClose,
    codeLensChanged,
    vscode.workspace.registerTextDocumentContentProvider(SCHEME, {
      provideTextDocumentContent(uri) {
        const view = viewFor(uri);
        return view ? view.preview.text : '# This AI review has ended.\n';
      },
    }),
    vscode.languages.registerCodeLensProvider({ scheme: SCHEME }, {
      onDidChangeCodeLenses: codeLensChanged.event,
      provideCodeLenses(document) {
        const view = viewFor(document.uri);
        if (!view) {
          return [];
        }
        const total = view.preview.changes.length;
        return view.preview.changes.flatMap((line, i) => {
          const range = new vscode.Range(line, 0, line, 0);
          const commands = session.readOnly
            ? [
              {
                title: `⚠ Not validated (${session.decisionLabel}) · change ${i + 1}/${total} · ${shorten(session.reason, 120)}`,
                command: '',
              },
              { title: '✕ Close', command: 'assemblyLine.review.close' },
            ]
            : [
              { title: '✔ Approve', command: 'assemblyLine.review.approve' },
              { title: '✘ Reject', command: 'assemblyLine.review.reject' },
              {
                title: `AI change ${i + 1}/${total} · file ${view.index + 1}/${session.files.size} · approves the whole patch`,
                command: '',
              },
            ];
          return commands.map(command => new vscode.CodeLens(range, command));
        });
      },
    }),
    vscode.window.onDidChangeVisibleTextEditors(decorateVisible),
    vscode.commands.registerCommand('assemblyLine.review.approve', () => finish('Accept')),
    vscode.commands.registerCommand('assemblyLine.review.reject', () => finish('Reject')),
    vscode.commands.registerCommand('assemblyLine.review.close', () => finish('Closed')),
    vscode.commands.registerCommand('assemblyLine.review.show', () => showFiles(true)),
  );
}

function shorten(text, max) {
  const flat = String(text || '').replace(/\s+/g, ' ').trim();
  return flat.length > max ? `${flat.slice(0, max - 1)}…` : flat;
}

/**
 * Open the inline review for `patchText`.
 * Resolves to { decision: Promise<'Accept'|'Reject'|'Closed'>, decide(d), files: string[] }.
 * With `readOnly`, the patch failed the gates: it is shown green/red with `reason`
 * and only a Close action; the decision is always 'Closed'.
 * Throws when the patch cannot be shown inline (caller falls back to patch.diff).
 */
async function startInlineReview({ projectRoot, patchText, title, readOnly = false, reason = '', decisionLabel = '' }) {
  if (!initialized) {
    throw new Error('inline review not initialised');
  }
  if (session) {
    await finish('Reject');
  }

  const diffs = parseUnifiedDiff(patchText || '', { recount: readOnly });
  if (!diffs.length) {
    throw new Error('patch has no hunks');
  }

  const id = Date.now().toString(36);
  const files = buildFileViews(diffs, projectRoot, id, readOnly);

  let resolve;
  const decision = new Promise(r => { resolve = r; });
  session = {
    id, files, resolve, readOnly,
    reason: reason || 'did not pass the gates',
    decisionLabel: decisionLabel || 'NEED_DEVELOPER_REVIEW',
  };

  const mode = readOnly
    ? {
      status: '$(eye) Failed AI patch (read-only)',
      tooltip: `Not validated: ${shorten(session.reason, 300)}`,
      notify: (...args) => vscode.window.showWarningMessage(...args),
      message: `AI patch for ${title} did NOT pass the gates (${session.decisionLabel}): ${shorten(session.reason, 200)} `
        + 'Shown read-only: green = what the model added, red = what it removed. Nothing will be applied.',
      buttons: { '✕ Close': 'Closed' },
    }
    : {
      status: '$(diff) AI patch',
      tooltip: 'Show the AI patch waiting for review',
      notify: (...args) => vscode.window.showInformationMessage(...args),
      message: `AI patch for ${title} passed every gate (READY_FOR_HUMAN_REVIEW). `
        + 'Green = new code, red = code it replaces. The source changes only after Approve.',
      buttons: { '✔ Approve': 'Accept', '✘ Reject': 'Reject' },
    };

  const views = [...files.values()];
  const added = views.reduce((n, v) => n + v.preview.added.length, 0);
  const removed = views.reduce((n, v) => n + v.preview.removed.length, 0);
  statusMain.text = `${mode.status}: ${files.size} file(s) +${added} -${removed}`;
  statusMain.tooltip = mode.tooltip;
  await syncUi();
  await showFiles(true);

  const isCurrent = () => session && session.id === id; // a later review may have replaced this one
  mode.notify(mode.message, ...Object.keys(mode.buttons)).then(choice => {
    if (choice && isCurrent()) { finish(mode.buttons[choice]); }
  });

  return {
    decision,
    decide: d => {
      if (isCurrent()) {
        finish(readOnly ? 'Closed' : (d === 'Accept' ? 'Accept' : 'Reject'));
      }
    },
    files: views.map(v => v.rel),
  };
}

/** Preview of every file in the patch; throws when one cannot be shown. */
function buildFileViews(diffs, projectRoot, id, lenient) {
  const files = new Map();
  diffs.forEach((diff, index) => {
    const rel = diff.newPath || diff.oldPath;
    if (!rel) {
      throw new Error('patch entry without a file path');
    }
    const abs = path.resolve(projectRoot, diff.oldPath || rel);
    const original = diff.oldPath && fs.existsSync(abs) ? fs.readFileSync(abs, 'utf8') : '';
    const preview = buildPreview(original, diff, { lenient });
    const uri = vscode.Uri.from({ scheme: SCHEME, path: '/' + rel, query: id });
    files.set(uri.toString(), { uri, rel, index, preview });
  });
  return files;
}

module.exports = { init, startInlineReview, parseUnifiedDiff, buildPreview, shorten, SCHEME };
