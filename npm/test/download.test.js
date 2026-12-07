'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const https = require('node:https');
const http = require('node:http');
const { once } = require('node:events');
const { setTimeout } = require('node:timers/promises');
const { response, latestVersion, LatestVersionError } = require('../cli/lib/download');

test('download errors include HTTP status and HTTPS cannot be downgraded by a redirect', async t => {
  const server = http.createServer((request, res) => {
    if (request.url === '/redirect') { res.writeHead(302, { location: 'http://insecure.invalid/release' }); res.end(); }
    else { res.writeHead(404); res.end('missing asset'); }
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(() => server.close());
  t.mock.method(https, 'get', (url, options, callback) => http.get(`http://127.0.0.1:${server.address().port}${new URL(url).pathname}`, options, callback));
  await assert.rejects(response('https://fixture.invalid/404'), /HTTP 404/);
  await assert.rejects(response('https://fixture.invalid/redirect'), /require HTTPS/);
  assert.throws(() => response('http://fixture.invalid/asset'), /require HTTPS/);
});

// A fake GitHub: https.get is routed to a loopback server that answers by
// "host/path" and records every request it receives.
async function fakeGitHub(t, routes) {
  const seen = [];
  const server = http.createServer((request, res) => {
    const key = `${request.headers['x-fixture-host']}${request.url}`;
    seen.push(key);
    const route = routes[key];
    if (!route) return request.socket.destroy();
    if (route === 'hang') return;
    res.writeHead(route.status, route.headers || {});
    if (route.keepOpen) res.write(route.body);
    else res.end(route.body || '');
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(() => { server.closeAllConnections(); server.close(); });
  t.mock.method(https, 'get', (url, options, callback) => {
    const { host, pathname } = new URL(url);
    return http.get(`http://127.0.0.1:${server.address().port}${pathname}`, { ...options, headers: { ...options.headers, 'x-fixture-host': host } }, callback);
  });
  return seen;
}

const PAGE = 'github.com/ramp-public/ramp-cli/releases/latest';
const API = 'api.github.com/repos/ramp-public/ramp-cli/releases/latest';
const TAG_PAGE = 'https://github.com/ramp-public/ramp-cli/releases/tag/';
const apiRelease = tag => ({ status: 200, body: JSON.stringify({ tag_name: tag }) });
const redirect = location => ({ status: 302, headers: { location } });

test('latest version comes from the release page redirect without asking the API', async t => {
  for (const location of [`${TAG_PAGE}v0.2.118`, '/ramp-public/ramp-cli/releases/tag/v0.2.118']) {
    const seen = await fakeGitHub(t, { [PAGE]: redirect(location), [API]: apiRelease('v9.9.9') });
    assert.equal(await latestVersion(), 'v0.2.118');
    assert.deepEqual(seen, [PAGE]);
    t.mock.restoreAll();
  }
});

test("a redirect that is not GitHub's tag page falls back to the API", async t => {
  for (const location of [
    'https://evil.example/ramp-public/ramp-cli/releases/tag/v6.6.6',
    'https://github.com/other/repo/releases/tag/v6.6.6',
    'http://github.com/ramp-public/ramp-cli/releases/tag/v6.6.6',
    `${TAG_PAGE}not-a-version`,
    `${TAG_PAGE}v1.2.3/extra`,
    'https://github.com/login',
    `${TAG_PAGE}v9.9.9-rc1`,
    `${TAG_PAGE}v9.0.0-rc.1`,
    '//evil.example/ramp-public/ramp-cli/releases/tag/v6.6.6',
    'https://github.com/ramp-public/ramp-cli/releases',
  ]) {
    const seen = await fakeGitHub(t, { [PAGE]: redirect(location), [API]: apiRelease('v0.2.50') });
    assert.equal(await latestVersion(), 'v0.2.50', location);
    assert.deepEqual(seen, [PAGE, API]);
    t.mock.restoreAll();
  }
});

test('an unreachable or non-redirecting release page falls back to the API', async t => {
  for (const page of [undefined, { status: 200, body: '<html>sign in</html>' }, { status: 404 }]) {
    await fakeGitHub(t, { ...(page && { [PAGE]: page }), [API]: apiRelease('v0.2.51') });
    assert.equal(await latestVersion(), 'v0.2.51');
    t.mock.restoreAll();
  }
});

test('rate limits are reported with how long to wait', async t => {
  const reset = String(Math.floor(Date.now() / 1000) + 1800);
  const cases = [
    [{ status: 403, headers: { 'x-ratelimit-remaining': '0', 'x-ratelimit-reset': reset } }, /limit on release lookups.*try again in about 30 minutes\. It is shared by everyone on the same network, VPN or proxy/],
    [{ status: 403, headers: { 'retry-after': '600', 'x-ratelimit-reset': reset } }, /about 10 minutes/],
    [{ status: 429, headers: { 'retry-after': '30' } }, /about 1 minute\./],
    [{ status: 403, headers: { 'retry-after': '120', 'x-ratelimit-remaining': '42' } }, /limit on release lookups.*about 2 minutes/],
    [{ status: 403, headers: { 'x-ratelimit-remaining': '0' } }, /try again later\./],
  ];
  for (const [answer, message] of cases) {
    await fakeGitHub(t, { [API]: answer });
    await assert.rejects(latestVersion(), error => error instanceof LatestVersionError && message.test(error.message) && /RAMP_CLI_VERSION/.test(error.message));
    t.mock.restoreAll();
  }
});

test('other failures name what happened instead of blaming the connection', async t => {
  const cases = [
    [{ status: 403, body: 'forbidden' }, /HTTP 403/],
    [{ status: 500 }, /HTTP 500/],
    [{ status: 200, body: '<html>captive portal</html>' }, /isn't GitHub's.*proxy or sign-in page/],
    [{ status: 200, body: '[1]' }, /isn't GitHub's/],
    [{ status: 200, body: '{}' }, /named no release version/],
    [apiRelease('latest'), /named no release version/],
    [apiRelease('v9.0.0-rc.1'), /named no release version/],
    [{ status: 301, headers: { location: 'http://api.github.com/elsewhere' } }, /isn't GitHub's/],
    [{ status: 200, body: `{"a":"${'x'.repeat(2_100_000)}"}` }, /isn't GitHub's/],
  ];
  for (const [answer, message] of cases) {
    await fakeGitHub(t, { [API]: answer });
    await assert.rejects(latestVersion(), error => message.test(error.message) && !/internet connection/.test(error.message));
    t.mock.restoreAll();
  }
});

test('an unreachable GitHub is the only failure blamed on the connection', async t => {
  await fakeGitHub(t, {});
  await assert.rejects(latestVersion(), /Could not reach GitHub.*internet connection or proxy/);
});

test('a GitHub answer that stalls mid-body times out as unreachable', async t => {
  await fakeGitHub(t, { [API]: { status: 200, body: '{"tag_', keepOpen: true } });
  await assert.rejects(latestVersion({ timeout: 200 }), /Could not reach GitHub/);
});

test('the release page and the API share one deadline', async t => {
  await fakeGitHub(t, { [PAGE]: 'hang', [API]: 'hang' });
  const started = performance.now();
  await assert.rejects(latestVersion({ timeout: 300 }), /Could not reach GitHub/);
  assert.ok(performance.now() - started < 600, 'a hung page must not get a second full budget for the API');
});

test('a release page whose redirect body stalls is not left holding a socket', async t => {
  let pageSocket;
  const server = http.createServer((request, res) => {
    pageSocket = request.socket;
    res.writeHead(302, { location: '/ramp-public/ramp-cli/releases/tag/v0.2.118' });
    res.write('partial');
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(() => { server.closeAllConnections(); server.close(); });
  t.mock.method(https, 'get', (url, options, callback) => http.get(`http://127.0.0.1:${server.address().port}${new URL(url).pathname}`, options, callback));
  assert.equal(await latestVersion({ timeout: 1000 }), 'v0.2.118');
  const closed = await Promise.race([once(pageSocket, 'close').then(() => true), setTimeout(500).then(() => false)]);
  assert.ok(closed, 'the stalled release page connection must be closed once the redirect is read');
});
