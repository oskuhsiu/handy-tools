// UI iframe code — handles file download and clipboard copy.

const statusEl = document.getElementById('status')!;
const actionsEl = document.getElementById('actions')!;
const downloadBtn = document.getElementById('download-btn')! as HTMLButtonElement;
const copyBtn = document.getElementById('copy-btn')! as HTMLButtonElement;
const sizeInfoEl = document.getElementById('size-info')!;
const startBtn = document.getElementById('start-btn')! as HTMLButtonElement;
const scaleSelect = document.getElementById('scale-select')! as HTMLSelectElement;
const missingFontsCheckbox = document.getElementById('missing-fonts-checkbox')! as HTMLInputElement;
const missingFontsInfoEl = document.getElementById('missing-fonts-info')!;
const errorLogBtn = document.getElementById('error-log-btn')! as HTMLButtonElement;

const frameSelect = document.getElementById('frame-select')! as HTMLSelectElement;
const frameInfoEl = document.getElementById('frame-info')!;
const warningsEl = document.getElementById('warnings')!;
const exportWarningDetailsEl = document.getElementById('export-warning-details')! as HTMLDetailsElement;
const exportWarningsEl = document.getElementById('export-warnings')!;
const refreshBtn = document.getElementById('refresh-btn')! as HTMLButtonElement;
let availableFrames: any[] = [];
let activeRequestId = '';
let requestSequence = 0;
let busy = false;

function updateFrameInfo() {
  const ids = Array.from(frameSelect.selectedOptions).map(option => option.value);
  const chosen = availableFrames.filter(frame => ids.includes(frame.id));
  const totals = chosen.reduce((sum, frame) => ({
    nodes: sum.nodes + frame.counts.nodes, text: sum.text + frame.counts.text,
    assets: sum.assets + frame.counts.assets + (missingFontsCheckbox.checked ? frame.counts.missingFontRasterAssets : 0),
    missingFonts: sum.missingFonts + frame.counts.missingFonts,
  }), {nodes: 0, text: 0, assets: 0, missingFonts: 0});
  frameInfoEl.textContent = chosen.length
    ? `${chosen.length} frames · ${totals.nodes} nodes · ${totals.text} text · ${totals.assets} assets`
      + (chosen.length === 1 ? ` · ${chosen[0].width} × ${chosen[0].height}` : '')
    : 'Select one or more frames from this page.';
  missingFontsInfoEl.textContent = `${totals.missingFonts} text nodes with missing fonts · ${missingFontsCheckbox.checked ? 'images enabled' : 'native text enabled'}`;
  warningsEl.textContent = chosen.flatMap(frame => frame.warnings.map((warning: string) => `${frame.name}: ${warning}`)).join('\n');
  startBtn.disabled = busy || !chosen.length;
}
frameSelect.addEventListener('change', updateFrameInfo);
missingFontsCheckbox.addEventListener('change', updateFrameInfo);
refreshBtn.addEventListener('click', () => parent.postMessage({pluginMessage: {type: 'refresh-frames'}}, '*'));

let jsonData: string = '';
let jsonFileName = 'output.json';
let chunks: string[] = [];
let expectedChunks = 0;
let errorLog = '';

function frameNameToFileName(frameName: unknown): string {
  const name = typeof frameName === 'string' ? frameName.trim() : '';
  const withoutJsonExtension = name
    .replace(/[. ]+$/g, '')
    .replace(/(?:\.json)+$/i, '');
  const safeName = withoutJsonExtension
    .replace(/[<>:"/\\|?*\u0000-\u001F\u007F]/g, '_')
    .replace(/[. ]+$/g, '')
    .trim();

  return `${safeName || 'output'}.json`;
}

function showActions(data: string, frameName: unknown, warnings: string[] = []) {
  errorLog = '';
  errorLogBtn.style.display = 'none';
  jsonData = data;
  jsonFileName = frameNameToFileName(frameName);
  const warningCount = warnings.length;
  statusEl.textContent = warningCount
    ? `Export complete with ${warningCount} ${warningCount === 1 ? 'warning' : 'warnings'}.`
    : 'Export complete!';
  exportWarningDetailsEl.hidden = warningCount === 0;
  exportWarningDetailsEl.open = false;
  exportWarningsEl.textContent = warnings.join('\n');
  actionsEl.style.display = 'block';
  const sizeMB = (data.length / 1024 / 1024).toFixed(1);
  sizeInfoEl.textContent = `File size: ${sizeMB} MB`;
  resetForRetry();
}

function resetForRetry() {
  busy = false;
  startBtn.disabled = false;
  scaleSelect.disabled = false;
  frameSelect.disabled = false;
  refreshBtn.disabled = false;
  missingFontsCheckbox.disabled = false;
  chunks = [];
  expectedChunks = 0;
}

function downloadFile(data: string, fileName: string, mimeType: string) {
  const blob = new Blob([data], { type: mimeType });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = fileName;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
}

downloadBtn.addEventListener('click', () => {
  if (!jsonData) return;
  downloadFile(jsonData, jsonFileName, 'application/json');
  statusEl.textContent = `Download requested for ${jsonFileName}. Confirm the save in the download dialog.`;
});

errorLogBtn.addEventListener('click', () => {
  if (errorLog) downloadFile(errorLog, 'figma-export-error.txt', 'text/plain');
});

copyBtn.addEventListener('click', async () => {
  if (!jsonData) return;
  try {
    await navigator.clipboard.writeText(jsonData);
    statusEl.textContent = 'Copied to clipboard!';
  } catch {
    statusEl.textContent = 'Copy failed — file may be too large for clipboard.';
  }
});

window.onmessage = (event) => {
  const msg = event.data.pluginMessage;
  if (!msg) return;
  if (msg.type === 'frame-list') {
    if (busy) return;
    const previous = Array.from(frameSelect.selectedOptions).map(option => option.value);
    availableFrames = msg.frames;
    frameSelect.textContent = '';
    const ids = msg.selectedIds.length ? msg.selectedIds : previous;
    for (const frame of availableFrames) {
      const option = document.createElement('option');
      option.value = frame.id;
      option.textContent = `[${frame.id}] ${frame.name} (${Math.round(frame.width)} × ${Math.round(frame.height)})`;
      option.selected = ids.includes(frame.id);
      frameSelect.appendChild(option);
    }
    updateFrameInfo();
    return;
  }
  if (msg.type === 'preflight-warning') { warningsEl.textContent = msg.message; return; }
  if (msg.type === 'export-started') {
    if (activeRequestId && busy && activeRequestId !== msg.requestId) return;
    activeRequestId = msg.requestId;
    busy = true;
    frameSelect.disabled = true;
    refreshBtn.disabled = true;
    missingFontsCheckbox.disabled = true;
    return;
  }
  if (msg.requestId && activeRequestId && msg.requestId !== activeRequestId) return;

  switch (msg.type) {
    case 'progress':
      statusEl.textContent = msg.message;
      break;

    case 'export-complete':
      showActions(msg.data, msg.frameName, msg.warnings);
      break;

    case 'export-chunk':
      if (!Number.isInteger(msg.total) || msg.total <= 0 || !Number.isInteger(msg.index)
        || msg.index < 0 || msg.index >= msg.total || typeof msg.chunk !== 'string'
        || (expectedChunks && expectedChunks !== msg.total)) {
        statusEl.textContent = 'Error: Invalid download chunks. Please try again.';
        resetForRetry();
        break;
      }
      expectedChunks = msg.total;
      chunks[msg.index] = msg.chunk;
      statusEl.textContent = `Receiving data... ${msg.index + 1}/${msg.total}`;
      break;

    case 'export-chunks-done': {
      const total = msg.total || expectedChunks;
      const received = chunks.filter(c => c !== undefined).length;
      if (chunks.length !== total || received !== total) {
        statusEl.textContent = `Error: Incomplete data (${received}/${total} chunks). Please try again.`;
        resetForRetry();
        break;
      }
      showActions(chunks.join(''), msg.frameName, msg.warnings);
      chunks = []; // release chunk memory
      break;
    }

    case 'error':
      statusEl.textContent = `Error: ${msg.message}`;
      errorLog = typeof msg.details === 'string' ? msg.details : String(msg.message);
      errorLogBtn.style.display = 'inline-block';
      resetForRetry();
      break;
  }
};

startBtn.addEventListener('click', () => {
  const selectedScale = parseInt(scaleSelect.value, 10) || 2;
  errorLog = '';
  errorLogBtn.style.display = 'none';
  jsonData = '';
  chunks = [];
  expectedChunks = 0;
  actionsEl.style.display = 'none';
  busy = true;
  activeRequestId = `ui-${++requestSequence}`;
  startBtn.disabled = true;
  scaleSelect.disabled = true;
  frameSelect.disabled = true;
  refreshBtn.disabled = true;
  missingFontsCheckbox.disabled = true;
  statusEl.textContent = 'Starting export...';
  parent.postMessage({ pluginMessage: { type: 'start-export', scale: selectedScale, requestId: activeRequestId,
    frameIds: Array.from(frameSelect.selectedOptions).map(option => option.value),
    exportOptions: {rasterizeMissingFonts: missingFontsCheckbox.checked} } }, '*');
});

// Request state after the iframe has installed its message handler.
parent.postMessage({pluginMessage: {type: 'refresh-frames'}}, '*');
