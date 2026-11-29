/**
 * The shared channel-number vectors, asserted on the browser side.
 *
 * `channelNumberVectors.json` is read by this file AND by
 * `backend/tests/unit/test_channel_number_vectors.py`, so a rule the two halves
 * must agree on is pinned once and checked twice.
 */
import { describe, it, expect } from 'vitest';
import vectors from './channelNumberVectors.json';
import { numbersAgree } from './channelNumberConcurrency';

describe('shared vectors: baseline comparison (bead caulm)', () => {
  it.each(vectors.baselineComparisons)(
    'numbersAgree($current, $baseline) is $agree',
    ({ current, baseline, agree }) => {
      expect(numbersAgree(current, baseline)).toBe(agree);
    },
  );
});
