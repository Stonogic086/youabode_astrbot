import { pathToFileURL } from 'node:url';

const [, , entry, dataDir] = process.argv;
let stopping = false;
let sidecar;
const pendingRequests = new Set();

const write = payload => process.stderr.write(JSON.stringify(payload) + '\n');

async function stop() {
  stopping = true;
  process.stdin.destroy();
  try { await sidecar?.close(); }
  catch { write({ level: 'error', summary: 'close_failed' }); }
}

process.stdin.once('end', stop);
process.once('SIGTERM', stop);
process.once('SIGINT', stop);
process.stdin.resume();

try {
  const { createHouseSidecar } = await import(pathToFileURL(entry).href);
  sidecar = await createHouseSidecar({
    host: '127.0.0.1',
    port: 0,
    dataDir,
    token: process.env.HOUSE_API_TOKEN,
    features: ['cmd', 'move', 'l2'],
    log(entry) {
      // Old packages only support request logs. The structured callback runs
      // immediately after the compatibility callback on newer builds.
      if (entry.status < 400) return;
      const req = entry.requestId?.slice(0, 8);
      const marker = req || Symbol();
      pendingRequests.add(marker);
      queueMicrotask(() => {
        if (!pendingRequests.delete(marker)) return;
        write({ level: entry.status >= 500 ? 'error' : 'warn', status: entry.status,
          req, scope: entry.scopeHash?.slice(0, 8) });
      });
    },
    onLog(entry) {
      if (entry.level !== 'warn' && entry.level !== 'error') return;
      if (entry.module === 'http') pendingRequests.delete(entry.req);
      write({ level: entry.level, module: entry.module, req: entry.req, scope: entry.scope,
        status: entry.meta?.status, code: entry.meta?.code });
    },
  });
  if (stopping) await stop();
  else process.stdout.write(`${sidecar.url}\n`);
} catch (error) {
  const cause = error?.cause?.code ?? error?.code;
  const code = ['EADDRINUSE', 'EACCES', 'EBUSY', 'ENOENT', 'ERR_SQLITE_ERROR'].includes(cause) ? cause : undefined;
  write({ level: 'error', code, summary: 'startup_failed' });
  process.stdin.destroy();
  process.exitCode = 1;
}
