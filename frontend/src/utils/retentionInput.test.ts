import { describe, it, expect } from 'vitest';
import { validateRetentionInteger } from './retentionInput';

describe('validateRetentionInteger', () => {
  it.each([
    ['1', null],
    [' 3650 ', null],
    ['0', 'Enter a number that is at least 1.'],
    ['-3', 'Enter a number that is at least 1.'],
    ['3651', 'Enter a number no larger than 3650.'],
    ['', 'Enter a whole number.'],
    ['2.5', 'Enter a whole number.'],
    ['ten', 'Enter a whole number.'],
  ])('%j -> %j', (raw, expected) => {
    expect(validateRetentionInteger(raw, 3650)).toBe(expected);
  });
});
