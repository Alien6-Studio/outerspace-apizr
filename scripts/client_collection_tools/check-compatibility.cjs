/* Exercise the vendor call sites affected by the reviewed security overrides. */
const assert = require('node:assert/strict');
const { createRequire } = require('node:module');
const { readFileSync, existsSync, readdirSync } = require('node:fs');
const { join, dirname } = require('node:path');

function installedVersion(vendorRequire, dependency) {
  let directory = dirname(vendorRequire.resolve(dependency));
  while (dirname(directory) !== directory) {
    const metadata = join(directory, 'package.json');
    if (existsSync(metadata)) {
      const value = JSON.parse(readFileSync(metadata));
      if (value.name === dependency) return value.version;
    }
    directory = dirname(directory);
  }
  throw new Error(`No installed metadata for ${dependency}`);
}

function locate(modules, name, version) {
  const direct = join(modules, name, 'package.json');
  if (existsSync(direct) && JSON.parse(readFileSync(direct)).version === version) return direct;
  for (const entry of existsSync(modules) ? readdirSync(modules) : []) {
    const packages = entry.startsWith('@') ? readdirSync(join(modules, entry)).map((n) => join(entry, n)) : [entry];
    for (const pkg of packages) {
      const found = locate(join(modules, pkg, 'node_modules'), name, version);
      if (found) return found;
    }
  }
  return null;
}

async function main() {
  const manifest = require('./package.json');
  const checked = {};
  for (const [parent, dependencies] of Object.entries(manifest.overrides)) {
    const split = parent.lastIndexOf('@');
    const name = parent.slice(0, split);
    const expected = parent.slice(split + 1);
    const parentFile = locate(join(__dirname, 'node_modules'), name, expected);
    assert.ok(parentFile, `${name}@${expected} is not installed`);
    const vendorRequire = createRequire(parentFile);
    for (const [dependency, version] of Object.entries(dependencies)) {
      assert.equal(installedVersion(vendorRequire, dependency), version);
      checked[`${parent} -> ${dependency}`] = version;
    }
  }

  // Bruno's actual callback parser: BOM, Unicode, quoted delimiters and blanks.
  const cliRequire = createRequire(join(__dirname, 'node_modules/@usebruno/cli/package.json'));
  const { parseCSV } = cliRequire('./src/utils/filesystem.js');
  assert.deepEqual(await parseCSV('\uFEFFname,value\n"café,one", 2\n\n'), [
    { name: 'café,one', value: '2' }
  ]);

  const jsRequire = createRequire(join(__dirname, 'node_modules/@usebruno/js/package.json'));
  const uuid = jsRequire('uuid');
  assert.equal(uuid.version(uuid.v4()), 4);
  assert.equal(uuid.version(uuid.v7()), 7);
  const id = uuid.v5('apizr', uuid.v5.DNS);
  assert.equal(uuid.stringify(uuid.parse(id)), id);
  assert.throws(() => uuid.v5('apizr', uuid.v5.DNS, new Uint8Array(1)));
  assert.equal(jsRequire('handlebars').compile('{{name}}')({ name: '<apizr>' }), '&lt;apizr&gt;');

  // Faker 10 is ESM; Node 22.22.2 must support Bruno's CommonJS interop.
  const requestsRequire = createRequire(join(__dirname, 'node_modules/@usebruno/requests/package.json'));
  const { faker } = requestsRequire('@faker-js/faker');
  faker.seed(45);
  assert.equal(typeof faker.number.int({ min: 1, max: 3 }), 'number');
  assert.equal(typeof faker.number.float({ min: 0, max: 1000, precision: 0.01 }), 'number');
  assert.equal(typeof faker.datatype.boolean(), 'boolean');
  assert.equal(typeof faker.lorem.word(), 'string');
  assert.equal(typeof faker.string.alpha({ length: { min: 5, max: 10 } }), 'string');

  // Bruno's WebSocket client (src/ws/ws-client.js) uses ws 8; round-trip on loopback.
  const WebSocket = requestsRequire('ws');
  const server = new WebSocket.WebSocketServer({ host: '127.0.0.1', port: 0 });
  await new Promise((resolve) => server.once('listening', resolve));
  server.on('connection', (socket) => socket.on('message', (data) => socket.send(`echo:${data}`)));
  const socket = new WebSocket(`ws://127.0.0.1:${server.address().port}`);
  await new Promise((resolve, reject) => { socket.once('open', resolve); socket.once('error', reject); });
  const echoed = new Promise((resolve) => socket.once('message', (data) => resolve(String(data))));
  socket.send('apizr');
  assert.equal(await echoed, 'echo:apizr');
  socket.close();
  await new Promise((resolve) => server.close(resolve));

  const value = { name: 'café', values: [0, false, ''] };
  const yaml = jsRequire('yaml');
  assert.deepEqual(yaml.parse(yaml.stringify(value)), value);
  const jsYaml = cliRequire('js-yaml');
  assert.deepEqual(jsYaml.load(jsYaml.dump(value)), value);
  const FormData = cliRequire('form-data');
  const form = new FormData();
  form.append('name', 'apizr');
  assert.match(form.getHeaders()['content-type'], /^multipart\/form-data; boundary=/);
  assert.match(form.getBuffer().toString(), /name="name"/);
  assert.equal(typeof cliRequire('axios').create().request, 'function');

  // Azure Identity pins MSAL 6. Exercise its real client-credential adapter with
  // MSAL 7 and an in-memory transport; no account or network access is needed.
  const identityRequire = createRequire(join(__dirname, 'node_modules/@azure/identity/package.json'));
  const { ClientSecretCredential } = identityRequire('@azure/identity');
  const { createHttpHeaders } = identityRequire('@azure/core-rest-pipeline');
  const tenant = '11111111-1111-1111-1111-111111111111';
  const client = '22222222-2222-2222-2222-222222222222';
  const authority = `https://login.microsoftonline.com/${tenant}`;
  const scope = 'https://management.azure.com/.default';
  let tokenRequests = 0;
  const httpClient = {
    async sendRequest(request) {
      const url = new URL(request.url);
      assert.equal(url.origin, 'https://login.microsoftonline.com');
      let body;
      if (request.method === 'GET' && url.pathname === `/${tenant}/v2.0/.well-known/openid-configuration`) {
        body = {
          issuer: `${authority}/v2.0`,
          authorization_endpoint: `${authority}/oauth2/v2.0/authorize`,
          token_endpoint: `${authority}/oauth2/v2.0/token`,
          jwks_uri: `${authority}/discovery/v2.0/keys`,
          end_session_endpoint: `${authority}/oauth2/v2.0/logout`
        };
      } else {
        assert.equal(request.method, 'POST');
        assert.equal(url.pathname, `/${tenant}/oauth2/v2.0/token`);
        const parameters = new URLSearchParams(request.body);
        assert.equal(parameters.get('grant_type'), 'client_credentials');
        assert.equal(parameters.get('client_id'), client);
        assert.equal(parameters.get('client_secret'), 'apizr-test-secret');
        assert.equal(parameters.get('scope'), scope);
        tokenRequests += 1;
        body = { token_type: 'Bearer', access_token: 'apizr-offline-token', expires_in: 3600 };
      }
      return {
        request, status: 200,
        headers: createHttpHeaders({ 'content-type': 'application/json' }),
        bodyAsText: JSON.stringify(body)
      };
    }
  };
  const credential = new ClientSecretCredential(tenant, client, 'apizr-test-secret', {
    disableInstanceDiscovery: true, httpClient, retryOptions: { maxRetries: 0 }
  });
  const token = await credential.getToken(scope);
  assert.equal(token.token, 'apizr-offline-token');
  assert.equal(token.tokenType, 'Bearer');
  assert.ok(token.expiresOnTimestamp > Date.now());
  assert.equal(tokenRequests, 1);

  // Real HTTP/YAML/CLI execution is qualified separately by client_collections_proof.py.
  process.stdout.write(JSON.stringify({ node: process.version, overrides: checked, compatibility: 'passed' }, null, 2) + '\n');
}
main().catch((error) => { console.error(error); process.exitCode = 1; });
