#!/usr/bin/env node
'use strict';

// Run under the bundled Windows Node runtime to inspect the original N-API bridge.
// Loading and enumerating exports does not initiate pairing or transfer files.
const fs = require('node:fs');
const path = require('node:path');

const [bridgeArgument, reportArgument] = process.argv.slice(2);
if (!bridgeArgument || !reportArgument) {
  console.error('Usage: node probe-native.cjs BRIDGE_PATH REPORT_PATH');
  process.exit(2);
}
const report = {
  platform: process.platform,
  architecture: process.arch,
  node: process.version,
  bridge: path.resolve(bridgeArgument),
  ok: false,
};
try {
  const bridge = require(report.bridge);
  report.exports = Object.getOwnPropertyNames(bridge).sort().map(name => ({
    name,
    type: typeof bridge[name],
  }));
  report.ok = true;
} catch (error) {
  report.error = {code: error.code || null, message: error.message};
}
const reportPath = path.resolve(reportArgument);
fs.mkdirSync(path.dirname(reportPath), {recursive: true});
fs.writeFileSync(reportPath, JSON.stringify(report, null, 2) + '\n');
console.log(report.ok ? `Loaded ${report.exports.length} native exports.` : report.error.message);
process.exit(report.ok ? 0 : 1);
