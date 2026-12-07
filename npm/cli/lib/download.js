'use strict';

const fs = require('node:fs');
const https = require('node:https');
const { pipeline } = require('node:stream/promises');

// Follow GitHub's asset redirects, with a deadline and TLS verification intact.
function response(url, redirects = 5) {
  if (new URL(url).protocol !== 'https:') throw new Error('Release downloads require HTTPS.');
  return new Promise((resolve, reject) => {
    const request = https.get(url, { headers: { 'User-Agent': '@ramp/cli' } }, res => {
      if ([301, 302, 303, 307, 308].includes(res.statusCode)) {
        res.resume();
        if (!res.headers.location || !redirects) return reject(new Error('Too many release redirects.'));
        try { resolve(response(new URL(res.headers.location, url).href, redirects - 1)); }
        catch (error) { reject(error); }
      } else if (res.statusCode !== 200) {
        res.resume();
        reject(new Error(`Download failed: HTTP ${res.statusCode} (${url}).`));
      } else {
        // Cover a stalled body as well as connection setup.
        res.on('close', () => clearTimeout(timer));
        resolve(res);
      }
    });
    const timer = setTimeout(() => request.destroy(new Error(`Download timed out (${url}).`)), 120_000);
    request.on('error', error => { clearTimeout(timer); reject(error); });
    request.on('response', res => { if (res.statusCode !== 200) clearTimeout(timer); });
  });
}

async function download(url, destination) {
  const res = await response(url);
  await pipeline(res, fs.createWriteStream(destination, { flags: 'wx' }));
}

const REPO = 'ramp-public/ramp-cli';
// A release tag, never a prerelease (as `ramp update` accepts).
const RELEASE_TAG = /^v\d+\.\d+\.\d+$/;
const RELEASES_API = `https://api.github.com/repos/${REPO}/releases/latest`;
const NOT_GITHUB = "The latest Ramp CLI release lookup got an answer that isn't GitHub's; a proxy or sign-in page on your network may be answering for it.";
const PIN_HINT = '\nTo skip this lookup, set RAMP_CLI_VERSION to a release tag such as v0.2.55.';

class LatestVersionError extends Error {
  constructor(message, options) { super(message + PIN_HINT, options); this.name = 'LatestVersionError'; }
}

// One GET that resolves with the status, headers and (when asked) the body,
// without following redirects. `deadline` bounds connection and body alike.
function get(url, { deadline, headers = {}, body = true }) {
  return new Promise((resolve, reject) => {
    const left = deadline - performance.now();
    if (left <= 0) return reject(new Error('No time left for the release lookup.'));
    let settled = false;
    const finish = (fn, value) => { if (!settled) { settled = true; clearTimeout(timer); fn(value); } };
    const request = https.get(url, { headers: { 'User-Agent': '@ramp/cli', ...headers } }, res => {
      // Close rather than drain: a body that never ends would otherwise keep
      // the process alive after the deadline timer is cleared.
      if (!body) { res.destroy(); return finish(resolve, { status: res.statusCode, headers: res.headers, body: '' }); }
      let text = '';
      res.setEncoding('utf8');
      res.on('data', chunk => {
        text += chunk;
        if (text.length > 2_000_000) request.destroy(Object.assign(new Error('Release metadata is too large.'), { notGitHub: true }));
      });
      res.on('end', () => finish(resolve, { status: res.statusCode, headers: res.headers, body: text }));
      res.on('error', error => finish(reject, error));
      res.on('aborted', () => finish(reject, new Error('Release lookup was interrupted.')));
    });
    const timer = setTimeout(() => request.destroy(new Error('Release lookup timed out.')), left);
    request.on('error', error => finish(reject, error));
  });
}

// The tag GitHub's release page redirects to. Only GitHub's own tag page
// counts: a proxy or captive portal that redirects anywhere else names no
// version, so the lookup falls back to the API.
function tagFromRedirect(page, pageUrl) {
  if (![301, 302, 303, 307, 308].includes(page.status) || !page.headers.location) return null;
  let target;
  try { target = new URL(page.headers.location, pageUrl); } catch { return null; }
  if (target.protocol !== 'https:' || target.host !== 'github.com') return null;
  const prefix = `/${REPO}/releases/tag/`;
  if (target.pathname.slice(0, prefix.length).toLowerCase() !== prefix) return null;
  const tag = target.pathname.slice(prefix.length);
  return RELEASE_TAG.test(tag) ? tag : null;
}

// GitHub's primary limit (403, none remaining) or secondary one (403 or 429
// with Retry-After).
function rateLimited(res) {
  if (res.status === 429) return true;
  return res.status === 403 && (res.headers['x-ratelimit-remaining'] === '0' || 'retry-after' in res.headers);
}

// "; try again in about N minutes" from GitHub's answer, if it gave a time.
// Retry-After comes first: with a secondary limit it is the wait GitHub asks
// for, while x-ratelimit-reset is still the primary limit's window.
function retryHint(res, now = Date.now()) {
  const retryAfter = String(res.headers['retry-after'] ?? '');
  let reset;
  if (/^\d+$/.test(retryAfter)) reset = now + Number(retryAfter) * 1000;
  else if (Number.isFinite(Number.parseFloat(res.headers['x-ratelimit-reset']))) reset = Number.parseFloat(res.headers['x-ratelimit-reset']) * 1000;
  else return '; try again later';
  const minutes = Math.max(1, Math.ceil((reset - now) / 60_000));
  return `; try again in about ${minutes} minute${minutes === 1 ? '' : 's'}`;
}

// The latest public release's tag (for example v0.2.118). Throws a
// LatestVersionError that says why when it can't be found.
async function latestVersion({ timeout = 10_000 } = {}) {
  // One budget for the whole lookup, so a network that drops packets waits for
  // it once, not once for the release page and again for the API.
  const deadline = performance.now() + timeout;
  // The release page redirects to the latest tag. Unlike the API, it isn't
  // limited to 60 unsigned requests an hour per address, which everyone
  // behind one office network, VPN or proxy shares. Release assets download
  // from the same place.
  const pageUrl = `https://github.com/${REPO}/releases/latest`;
  try {
    const tag = tagFromRedirect(await get(pageUrl, { deadline, body: false }), pageUrl);
    if (tag) return tag;
  } catch { /* fall back to the API */ }
  let res;
  try {
    let url = RELEASES_API;
    for (let redirects = 5; ; redirects--) {
      res = await get(url, { deadline, headers: { Accept: 'application/vnd.github+json' } });
      if (![301, 302, 307, 308].includes(res.status) || !res.headers.location || !redirects) break;
      url = new URL(res.headers.location, url).href;
      if (new URL(url).protocol !== 'https:') throw Object.assign(new Error('Release lookups require HTTPS.'), { notGitHub: true });
    }
  } catch (error) {
    // GitHub answered, but not with its release JSON: megabytes of body, or a
    // redirect off HTTPS, are someone else's page.
    if (error.notGitHub) throw new LatestVersionError(NOT_GITHUB, { cause: error });
    throw new LatestVersionError('Could not reach GitHub to find the latest Ramp CLI release. Check your internet connection or proxy.', { cause: error });
  }
  if (res.status === 200) {
    let body;
    try { body = JSON.parse(res.body); } catch { body = null; }
    if (!body || typeof body !== 'object' || Array.isArray(body)) {
      // A proxy or captive portal's page, not GitHub's JSON.
      throw new LatestVersionError(NOT_GITHUB);
    }
    if (typeof body.tag_name === 'string' && RELEASE_TAG.test(body.tag_name)) return body.tag_name;
    throw new LatestVersionError("GitHub's answer named no release version; try again later.");
  }
  if (rateLimited(res)) {
    throw new LatestVersionError(`GitHub's limit on release lookups from your network was reached${retryHint(res)}. It is shared by everyone on the same network, VPN or proxy.`);
  }
  throw new LatestVersionError(`GitHub answered the latest Ramp CLI release lookup with HTTP ${res.status}; try again later.`);
}

module.exports = { download, latestVersion, LatestVersionError, response };
