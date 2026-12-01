import { loadPyodide } from './runtime/pyodide.mjs';

const runtime = new URL('./runtime/', import.meta.url);
const release = new URL(import.meta.url).search;
let server;
let python;
let classifyQuestion;
let useNativeSolver;
let analyticsReady;
let persist;
let queue = Promise.resolve();

const progress = label => self.postMessage({ kind: 'progress', label });

function sync(fs, read) {
  return new Promise((resolve, reject) => fs.syncfs(read, error => error ? reject(error) : resolve()));
}

async function start({ save, prefix, origin, databaseName }) {
  progress('Загружаем приложение');
  const data = fetch(new URL('./server-bundle.zip' + release, import.meta.url));
  python = await loadPyodide({ indexURL: runtime.href });
  await python.loadPackage(['jinja2', 'click']);
  progress('Загружаем показания и настройки отделений');
  const bundle = await data;
  if (!bundle.ok) throw new Error(`Пакет приложения недоступен (${bundle.status}).`);
  python.unpackArchive(await bundle.arrayBuffer(), 'zip', { extractDir: '/energopochta' });
  const mountPath = `/mnt/${encodeURIComponent(databaseName)}`;
  python.FS.mkdirTree(mountPath);
  if (save && python.FS.filesystems.IDBFS) {
    python.FS.mount(python.FS.filesystems.IDBFS, {}, mountPath);
    try {
      await sync(python.FS, true);
      persist = async () => {
        try { await sync(python.FS, false); }
        catch (error) {
          console.warn(error);
          persist = undefined;
          self.postMessage({ kind: 'storage-error' });
        }
      };
    } catch (error) {
      console.warn(error);
      python.FS.unmount(mountPath);
    }
  }
  python.globals.set('demo_data_dir', mountPath);
  python.globals.set('demo_origin', origin);
  python.globals.set('demo_prefix', prefix);
  await python.runPythonAsync(python.FS.readFile('/energopochta/browser_bootstrap.py', { encoding: 'utf8' }));
  server = python.globals.get('browser_request');
  classifyQuestion = python.globals.get('classify_question');
  useNativeSolver = python.globals.get('enable_native_optimizer');
  if (persist) await persist();
  self.postMessage({ kind: 'ready', save: Boolean(persist) });
}

async function loadAnalytics() {
  const [response] = await Promise.all([
    fetch(new URL('./ml-models.zip' + release, import.meta.url)),
    python.loadPackage(['pandas', 'scikit-learn']),
  ]);
  if (!response.ok) throw new Error(`Missing models (${response.status})`);
  python.unpackArchive(await response.arrayBuffer(), 'zip', { extractDir: '/energopochta' });
}

function requestedFiles(request) {
  const { path, method } = request;
  if (path === '/analytics' || /^\/branches\/\d+$/.test(path) || path === '/readings/import' || path.startsWith('/export/')) return ['pandas'];
  if (method === 'POST' && (path === '/meter-photos' || /^\/branches\/\d+\/(photo|floorplan)$/.test(path))) return ['pillow'];
  return [];
}

function needsModels(request) {
  if (request.path === '/insights' || request.path === '/impact') return true;
  if (request.path !== '/assistant' || request.method !== 'POST') return false;
  const fields = new URLSearchParams(new TextDecoder().decode(request.body));
  const prompt = fields.get('example_question') || fields.get('question') || '';
  return ['anomalies', 'recommendations', 'forecast'].includes(classifyQuestion(prompt));
}

function responseFromPython(request) {
  const result = server(request.method, request.path, request.query, JSON.stringify(request.headers), new Uint8Array(request.body));
  try {
    const [status, headers, body] = result.toJs();
    return { status, headers: JSON.parse(headers), body: new Uint8Array(body) };
  } finally { result.destroy(); }
}

async function handle(request, port) {
  try {
    if (!server) throw new Error('Python is still starting');
    if (needsModels(request)) {
      analyticsReady ??= loadAnalytics().catch(error => {
        console.warn(error);
        analyticsReady = undefined;
      });
      await analyticsReady;
    }
    const packages = requestedFiles(request);
    if (packages.length) await python.loadPackage(packages);
    let response = responseFromPython(request);
    if (response.status === 0) {
      await python.loadPackage('scipy');
      useNativeSolver();
      response = responseFromPython(request);
    }
    if (persist && !['GET', 'HEAD', 'OPTIONS'].includes(request.method)) await persist();
    port.postMessage(response, [response.body.buffer]);
  } catch (error) {
    console.error(error);
    port.postMessage({ error: true });
  } finally {
    if (request.navigation) self.postMessage({ kind: 'request-settled', requestId: request.requestId });
    port.close();
  }
}

self.addEventListener('message', event => {
  if (event.data.kind === 'start') {
    queue = start(event.data).catch(error => {
      console.error(error);
      self.postMessage({ kind: 'error', message: 'Не удалось запустить рабочее пространство. Попробуйте ещё раз в актуальном браузере.' });
    });
  }
  if (event.data.kind === 'energopochta-request' && event.ports[0]) {
    queue = queue.then(() => handle(event.data, event.ports[0]));
  }
});
