// UI iframe code — handles file download and clipboard copy.

const statusEl = document.getElementById('status')!;
const actionsEl = document.getElementById('actions')!;
const downloadBtn = document.getElementById('download-btn')! as HTMLButtonElement;
const copyBtn = document.getElementById('copy-btn')! as HTMLButtonElement;
const sizeInfoEl = document.getElementById('size-info')!;
const startBtn = document.getElementById('start-btn')! as HTMLButtonElement;
const scaleSelect = document.getElementById('scale-select')! as HTMLSelectElement;
const errorLogBtn = document.getElementById('error-log-btn')! as HTMLButtonElement;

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

function showActions(data: string, frameName: unknown) {
  errorLog = '';
  errorLogBtn.style.display = 'none';
  jsonData = data;
  jsonFileName = frameNameToFileName(frameName);
  actionsEl.style.display = 'block';
  const sizeMB = (data.length / 1024 / 1024).toFixed(1);
  sizeInfoEl.textContent = `File size: ${sizeMB} MB`;
}

function resetForRetry() {
  startBtn.disabled = false;
  scaleSelect.disabled = false;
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
  statusEl.textContent = `Saved ${jsonFileName}. You can close this plugin.`;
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

  switch (msg.type) {
    case 'progress':
      statusEl.textContent = msg.message;
      break;

    case 'export-complete':
      statusEl.textContent = msg.warnings?.length
        ? `Export complete. Warning: ${msg.warnings.join('; ')}` : 'Export complete!';
      showActions(msg.data, msg.frameName);
      break;

    case 'export-chunk':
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
      statusEl.textContent = msg.warnings?.length
        ? `Export complete. Warning: ${msg.warnings.join('; ')}` : 'Export complete!';
      showActions(chunks.join(''), msg.frameName);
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
  startBtn.disabled = true;
  scaleSelect.disabled = true;
  statusEl.textContent = 'Starting export...';
  parent.postMessage({ pluginMessage: { type: 'start-export', scale: selectedScale } }, '*');
});
