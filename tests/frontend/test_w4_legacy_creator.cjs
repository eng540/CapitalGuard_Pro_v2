const assert = require('node:assert/strict');
const {readFileSync, existsSync} = require('node:fs');
const test = require('node:test');
const path = 'src/capitalguard/interfaces/api/static/';
const launch = readFileSync(path+'creator_launch.html','utf8');
const app = readFileSync('src/capitalguard/interfaces/api/main.py','utf8');
const router = readFileSync('frontend/client/src/App.tsx','utf8');
const destinations = readFileSync('frontend/shared/workspace-access.ts','utf8');

test('compatibility launch has one ordinary destination, the guarded React workspace', () => {
  assert.equal(existsSync(path+'create_trade.html'), false);
  assert.match(launch, /CANONICAL_CREATOR_LINK/);
  assert.match(app, /html\.escape\(origin, quote=True\)\}\/analyst\/workspace/);
  assert.match(destinations, /id:\s*"create",\s*path:\s*"\/analyst\/workspace"/);
  assert.match(router, /path=\{workspacePaths\.create\}><WorkspaceAccess destination="create"><AnalystWorkspace/);
  assert.doesNotMatch(launch, /marketBandFields|leverageToggle|channelGrid|\bfetch\(|<form/);
});

test('isolated paper-only Mini App retains the signed Telegram runtime and its own gated controls', () => {
  assert.match(launch,/telegram\.org\/js\/telegram-web-app\.js/);
  assert.match(launch,/id="paper-breakout" hidden/);
  assert.match(launch,/id="paper-confirm" disabled/);
  assert.match(launch,/\/static\/paper_breakout\.js/);
  const script=readFileSync(path+'paper_breakout.js','utf8');
  assert.match(script,/paper_breakout_armed === true/);
  assert.match(script,/\/api\/webapp\/channels\?initData=/);
  assert.doesNotMatch(script,/native_spot_sequence_armed|fetch\('\/ready'/);
  assert.match(script,/queued_delivery_count !== 0/);
  assert.match(script,/channel_ids:Object\.freeze\(\[\]\)/);
});
