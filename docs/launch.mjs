const settings = new URL('./', import.meta.url);
const release = new URL(import.meta.url).search;
const workspaceId = crypto.randomUUID();
const status = document.querySelector('#status');
const title = document.querySelector('#title');
const frame = document.querySelector('#workspace');
const retry = document.querySelector('#retry');
const progress = document.querySelector('#progress');
const storage = document.querySelector('#storage');

retry.addEventListener('click', () => location.reload());
navigator.serviceWorker?.addEventListener('message', event => {
  if (event.data?.kind === 'energopochta-find' && event.data.workspace === workspaceId) {
    event.ports[0]?.postMessage(true);
  }
});

function showError(message) {
  title.textContent = 'Демо не загрузилось';
  status.textContent = message;
  progress.hidden = true;
  retry.hidden = false;
}

function waitForController() {
  if (navigator.serviceWorker.controller) return Promise.resolve();
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error('Браузер заблокировал обработчик страниц.')), 12000);
    navigator.serviceWorker.addEventListener('controllerchange', () => {
      clearTimeout(timer);
      resolve();
    }, { once: true });
  });
}

async function acquireStorage() {
  if (!navigator.locks || !('indexedDB' in window)) return false;
  return new Promise(resolve => {
    navigator.locks.request(`energopochta:${settings.pathname}`, { ifAvailable: true }, lock => {
      resolve(Boolean(lock));
      if (lock) return new Promise(() => {});
    }).catch(() => resolve(false));
  });
}

function startPython(save) {
  const worker = new Worker(new URL('./python-worker.mjs' + release, settings), { type: 'module', name: 'ЭнергоПочта' });
  navigator.serviceWorker.addEventListener('message', event => {
    if (event.data?.kind !== 'energopochta-request' || event.data.workspace !== workspaceId || !event.ports[0]) return;
    worker.postMessage(event.data, [event.ports[0], event.data.body]);
  });
  return new Promise((resolve, reject) => {
    let active = true;
    const timer = setTimeout(() => {
      active = false;
      worker.terminate();
      reject(new Error('Запуск занял слишком много времени. Проверьте соединение и повторите.'));
    }, 140000);
    const finish = (done, value) => {
      if (!active) return;
      active = false;
      clearTimeout(timer);
      done(value);
    };
    worker.addEventListener('error', event => {
      console.error(event.message);
      finish(reject, new Error('Браузер не смог запустить Python. Попробуйте обновить браузер.'));
    });
    worker.addEventListener('message', ({ data }) => {
      if (data.kind === 'progress') status.textContent = data.label;
      if (data.kind === 'storage-error') storage.textContent = 'Демоданные · изменения только в этой вкладке';
      if (data.kind === 'ready') finish(resolve, data.save);
      if (data.kind === 'error') finish(reject, new Error(data.message));
    });
    const prefix = `${settings.pathname}app/${workspaceId}`;
    worker.postMessage({ kind: 'start', save, prefix, origin: location.origin, databaseName: `${settings.pathname}energo-sandbox-v1` });
  });
}

async function launch() {
  if (!('serviceWorker' in navigator) || !('WebAssembly' in window)) {
    throw new Error('Откройте ссылку по HTTPS в актуальном Chrome, Edge или Firefox.');
  }
  await navigator.serviceWorker.register(new URL('./bridge.js', settings), { scope: settings.pathname });
  await navigator.serviceWorker.ready;
  await waitForController();
  navigator.serviceWorker.controller.postMessage({ kind: 'energopochta-bind', workspace: workspaceId });
  const save = await startPython(await acquireStorage());
  storage.textContent = save ? 'Демоданные · изменения сохраняются в этом браузере' : 'Демоданные · изменения только в этой вкладке';
  frame.addEventListener('load', () => {
    frame.hidden = false;
    document.querySelector('#loading').hidden = true;
  }, { once: true });
  frame.src = new URL(`app/${workspaceId}/`, settings);
}

launch().catch(error => showError(error.message));
