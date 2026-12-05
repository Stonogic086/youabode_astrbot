import { pathToFileURL } from 'node:url';

const [, , entry, dataDir] = process.argv;
let stopping = false;
let sidecar;

async function stop() {
  stopping = true;
  process.stdin.destroy();
  await sidecar?.close();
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
  });
  if (stopping) await sidecar.close();
  else process.stdout.write(`${sidecar.url}\n`);
} catch {
  process.stdin.destroy();
  process.exitCode = 1;
}
