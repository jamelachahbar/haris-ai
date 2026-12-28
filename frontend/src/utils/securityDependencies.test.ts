import { createRequire } from 'node:module';
import { createServer, type IncomingHttpHeaders, type Server } from 'node:http';
import type { AddressInfo } from 'node:net';
import { runInNewContext } from 'node:vm';
import { describe, expect, it } from 'vitest';

const require = createRequire(import.meta.url);
const redirectHttp = require('follow-redirects').http as typeof import('node:http');

async function listen(server: Server, host: string): Promise<number> {
  await new Promise<void>((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, host, resolve);
  });
  return (server.address() as AddressInfo).port;
}

async function close(server: Server): Promise<void> {
  await new Promise<void>((resolve, reject) => server.close(error => error ? reject(error) : resolve()));
}

describe('redirect credential protection', () => {
  it('strips cross-realm custom sensitive headers on cross-origin redirects', async () => {
    let received: IncomingHttpHeaders = {};
    const destination = createServer((request, response) => {
      received = request.headers;
      response.end('ok');
    });
    const destinationPort = await listen(destination, '127.0.0.1');
    const origin = createServer((_request, response) => {
      response.writeHead(302, { Location: `http://127.0.0.1:${destinationPort}/` });
      response.end();
    });
    const originPort = await listen(origin, '127.0.0.2');
    try {
      const options = {
        hostname: '127.0.0.2',
        port: originPort,
        sensitiveHeaders: runInNewContext("['X-Private-Test']") as string[],
        headers: { 'X-Private-Test': 'synthetic-value', 'X-Harmless': 'retained' },
      };
      await new Promise<void>((resolve, reject) => {
        const request = redirectHttp.get(`http://127.0.0.2:${originPort}/`, options, response => {
          response.resume();
          response.on('end', resolve);
        });
        request.on('error', reject);
      });
      expect(received['x-private-test']).toBeUndefined();
      expect(received['x-harmless']).toBe('retained');
    } finally {
      await Promise.all([close(origin), close(destination)]);
    }
  });
});