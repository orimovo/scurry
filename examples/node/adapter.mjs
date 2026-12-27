// One task per test file. Include process startup in the recorded duration.
import { execFileSync } from 'node:child_process';
import { readdirSync, readFileSync, writeFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

const tests = fileURLToPath(new URL('./tests/', import.meta.url));
const files = readdirSync(tests).filter(name => name.endsWith('.test.mjs')).sort();
if (process.argv[2] === 'list') {
  console.log(JSON.stringify(Object.fromEntries(files.map(name => [name, {}]))));
} else {
  const plan = JSON.parse(readFileSync(process.env.SCURRY_PLAN, 'utf8'));
  const times = {};
  for (const name of plan[Number(process.env.SCURRY_INDEX)]) {
    if (!files.includes(name)) throw new Error('Unknown test file: ' + name);
    const start = performance.now();
    const tap = execFileSync(process.execPath, ['--test', '--test-reporter=tap', './' + name],
      { cwd: tests, encoding: 'utf8' });
    process.stdout.write(tap);
    if (!/^# pass [1-9]\d*$/m.test(tap) || /^# (skipped|todo) [1-9]/m.test(tap)) {
      throw new Error('No active tests or some skipped in ' + name);
    }
    times[name] = (performance.now() - start) / 1000;
  }
  writeFileSync(process.env.SCURRY_RESULT, JSON.stringify(times));
}
