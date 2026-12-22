import test from 'node:test';
import assert from 'node:assert/strict';
import { ivVerdict } from '../src/tabs/scanner/ivVerdict.js';

test('两项一致时才判断贵或便宜', () => {
  assert.equal(ivVerdict(90.8, 1.35), 'rich');
  assert.equal(ivVerdict(5.2, 0.61), 'cheap');
});

test('两项互相矛盾时算适中', () => {
  assert.equal(ivVerdict(86.9, 0.85), 'neutral');
  assert.equal(ivVerdict(10, 1.3), 'neutral');
});

test('缺少任何一项时不下判断', () => {
  assert.equal(ivVerdict(10, null), 'neutral');
  assert.equal(ivVerdict(null, 0.6), 'neutral');
});
