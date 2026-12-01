import { loadPyodide } from './runtime/pyodide.mjs';

const runtime = new URL('./runtime/', import.meta.url);
const release = new URL(import.meta.url).search;
let server;
let python;
let analyticsReady;
let persist;
let queue = Promise.resolve();

const progress = label => self.postMessage({ kind: 'progress', label });

function sync(fs, read) {
  return new Promise((resolve, reject) => fs.syncfs(read, error => error ? reject(error) : resolve()));
}

async function start({ save, prefix, origin, databaseName }) {
  progress('Загружаем Python и модули расчёта');
  const data = fetch(new URL('./server-bundle.zip' + release, import.meta.url));
  python = await loadPyodide({ indexURL: runtime.href });
  await python.loadPackage(['pandas', 'scipy', 'jinja2', 'click', 'pillow']);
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
  if (persist) await persist();
  self.postMessage({ kind: 'ready', save: Boolean(persist) });
}

async function loadAnalytics() {
  const [response] = await Promise.all([
    fetch(new URL('./ml-models.zip' + release, import.meta.url)),
    python.loadPackage('scikit-learn'),
  ]);
  if (!response.ok) throw new Error(`Missing models (${response.status})`);
  python.unpackArchive(await response.arrayBuffer(), 'zip', { extractDir: '/energopochta' });
}

async function handle(request, port) {
  try {
    if (!server) throw new Error('Python is still starting');
    const needsAnalytics = request.path === '/insights' || request.path === '/impact'
      || (request.path === '/assistant' && request.method === 'POST');
    if (needsAnalytics) {
      analyticsReady ??= loadAnalytics().catch(error => {
        console.warn(error);
        analyticsReady = undefined;
      });
      await analyticsReady;
    }
    const result = server(request.method, request.path, request.query, JSON.stringify(request.headers), new Uint8Array(request.body));
    let status, headers, body;
    try {
      const response = result.toJs();
      [status, headers, body] = [response[0], JSON.parse(response[1]), new Uint8Array(response[2])];
    } finally { result.destroy(); }
    if (persist && !['GET', 'HEAD', 'OPTIONS'].includes(request.method)) await persist();
    port.postMessage({ status, headers, body }, [body.buffer]);
  } catch (error) {
    console.error(error);
    port.postMessage({ error: true });
  } finally { port.close(); }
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
