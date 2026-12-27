import assert from 'node:assert/strict';
import test from 'node:test';

test('split words', () => assert.deepEqual('a b'.split(' '), ['a', 'b']));
