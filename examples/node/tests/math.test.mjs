import assert from 'node:assert/strict';
import test from 'node:test';

test('round a decimal', () => assert.equal(Math.round(3.75), 4));
