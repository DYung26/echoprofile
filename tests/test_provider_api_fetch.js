const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const test = require('node:test');

const sourcePath = path.join(__dirname, '..', 'echoprofile', 'browser_extension', 'service-worker.js');
const source = fs.readFileSync(sourcePath, 'utf8');
const start = source.indexOf('async function providerApiFetch(payload) {');
const end = source.indexOf('\nasync function execute(action, payload) {', start);
assert.ok(start >= 0 && end > start, 'providerApiFetch function must exist');
const functionSource = source.slice(start, end);

function createContext({ waitForTabComplete = async () => {}, fetchImpl = async () => new Response('{}') } = {}) {
  const removedTabs = [];
  const context = {
    URL,
    Set,
    Number,
    String,
    TextEncoder,
    TextDecoder,
    Response,
    ReadableStream,
    fetch: fetchImpl,
    waitForTabComplete,
    inMainPage: async (_tabId, callback, args) => callback(args[0]),
    chrome: {
      tabs: {
        create: async () => ({ id: 77 }),
        remove: async (id) => { removedTabs.push(id); },
        get: async () => ({ id: 77, url: 'https://chatgpt.com/' }),
      },
    },
  };
  vm.createContext(context);
  vm.runInContext(`${functionSource}\nglobalThis.callProviderApiFetch = providerApiFetch;`, context);
  return { context, removedTabs };
}

test('temporary tab is removed when page-load waiting fails', async () => {
  const { context, removedTabs } = createContext({
    waitForTabComplete: async () => { throw new Error('page load failed'); },
  });
  await assert.rejects(
    context.callProviderApiFetch({ url: 'https://chatgpt.com/backend-api/conversation/12345678' }),
    /page load failed/,
  );
  assert.deepEqual(removedTabs, [77]);
});

test('provider response stream is cancelled as soon as the byte limit is exceeded', async () => {
  let cancelled = false;
  const stream = new ReadableStream({
    start(controller) {
      controller.enqueue(new TextEncoder().encode('123'));
      controller.enqueue(new TextEncoder().encode('45'));
    },
    cancel() { cancelled = true; },
  });
  const { context, removedTabs } = createContext({
    fetchImpl: async () => new Response(stream, { status: 200, headers: { 'content-type': 'application/json' } }),
  });
  const result = await context.callProviderApiFetch({
    url: 'https://chatgpt.com/backend-api/conversation/12345678',
    maxBytes: 4,
  });
  assert.match(result.__echoprofileError, /exceeds 4 bytes/);
  assert.equal(cancelled, true);
  assert.deepEqual(removedTabs, [77]);
});

test('provider response under the limit is returned and the temporary tab is removed', async () => {
  const { context, removedTabs } = createContext({
    fetchImpl: async () => new Response('{"ok":true}', { status: 200, headers: { 'content-type': 'application/json' } }),
  });
  const result = await context.callProviderApiFetch({
    url: 'https://chatgpt.com/backend-api/conversation/12345678',
    maxBytes: 64,
  });
  assert.equal(result.status, 200);
  assert.equal(result.body, '{"ok":true}');
  assert.deepEqual(removedTabs, [77]);
});
