const scope = new URL(self.registration.scope);
const basePath = new URL('app/', scope).pathname;
const owners = new Map();
const validId = id => typeof id === 'string' && /^[\da-f-]{36}$/.test(id);
const isLauncher = client => {
  const { pathname } = new URL(client.url);
  return pathname === scope.pathname || pathname === `${scope.pathname}index.html`;
};

self.addEventListener('install', event => event.waitUntil(self.skipWaiting()));
self.addEventListener('activate', event => event.waitUntil(self.clients.claim()));
self.addEventListener('message', event => {
  const { kind, workspace } = event.data || {};
  if (kind === 'energopochta-bind' && validId(workspace) && event.source && isLauncher(event.source)) {
    owners.set(workspace, event.source.id);
  }
});

self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);
  if (url.origin !== scope.origin || !url.pathname.startsWith(basePath)) return;
  const relative = url.pathname.slice(basePath.length);
  const separator = relative.indexOf('/');
  if (separator < 0) return;
  const workspace = relative.slice(0, separator);
  if (!validId(workspace)) return;
  event.respondWith(relay(event.request, url, workspace, relative.slice(separator)));
});

function unavailable(message, status) {
  const html = `<!doctype html><meta charset="utf-8"><title>ЭнергоПочта</title><p>${message}</p><p><a href="${scope.href}" target="_top">Открыть демо заново</a></p>`;
  return new Response(html, { status, headers: { 'Content-Type': 'text/html; charset=utf-8' } });
}

async function findWorkspace(workspace) {
  if (owners.has(workspace)) {
    const owner = await self.clients.get(owners.get(workspace));
    if (owner && isLauncher(owner)) return owner;
    owners.delete(workspace);
  }
  const clients = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
  const candidates = clients.filter(isLauncher);
  if (!candidates.length) return undefined;
  return new Promise(resolve => {
    const channels = candidates.map(() => new MessageChannel());
    const finish = client => {
      clearTimeout(timer);
      channels.forEach(channel => channel.port1.close());
      if (client) owners.set(workspace, client.id);
      resolve(client);
    };
    const timer = setTimeout(finish, 2000);
    candidates.forEach((client, index) => {
      const { port1, port2 } = channels[index];
      port1.onmessage = event => { if (event.data === true) finish(client); };
      client.postMessage({ kind: 'energopochta-find', workspace }, [port2]);
    });
  });
}

async function relay(request, url, workspace, path) {
  const workspaceWindow = await findWorkspace(workspace);
  if (!workspaceWindow) return unavailable('Рабочая вкладка закрыта.', 410);
  const body = await request.arrayBuffer();
  if (body.byteLength > 12 * 1024 * 1024) return unavailable('Файл превышает лимит 12 МБ.', 413);
  const allowed = new Set(['accept', 'authorization', 'content-type', 'if-none-match', 'if-modified-since', 'range']);
  const headers = Object.fromEntries([...request.headers].filter(([key]) => allowed.has(key)));
  const channel = new MessageChannel();
  try {
    const reply = await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error('Browser solver did not respond')), 100000);
      channel.port1.onmessage = event => {
        clearTimeout(timer);
        resolve(event.data);
      };
      const navigation = request.mode === 'navigate';
      workspaceWindow.postMessage({ kind: 'energopochta-request', workspace, method: request.method, path, query: url.search.slice(1), headers, body,
        navigation, requestId: navigation ? crypto.randomUUID() : null }, [channel.port2, body]);
    });
    if (reply.error) return unavailable('Во время обработки страницы произошла ошибка.', 500);
    const outputHeaders = new Headers(reply.headers);
    outputHeaders.set('Cache-Control', 'no-store');
    const responseBody = request.method === 'HEAD' || [204, 205, 304].includes(reply.status) ? null : reply.body;
    return new Response(responseBody, { status: reply.status, headers: outputHeaders });
  } catch (error) {
    console.error(error);
    return unavailable('Рабочее пространство не ответило. Откройте демо заново.', 504);
  } finally {
    channel.port1.close();
  }
}
