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
import { channelNumberTicks } from './channelNumber';
import { sameChannelNumber } from './channelNumberPlan';
import { channelNumberSlot } from './channelNumberShift';

describe('shared vectors: tenths ticks round half to even (bead 0l16v)', () => {
  it.each(vectors.tenthsTicks)('channelNumberTicks($value) is $tick', ({ value, tick }) => {
    // `+ 0` folds -0 into 0: a tick is an integer, and -0 is the same slot.
    expect(channelNumberTicks(value) + 0).toBe(tick);
  });

  it.each(vectors.tenthsTicks)('the shift planner puts $value on tick $tick', ({ value, tick }) => {
    expect(channelNumberSlot(value) + 0).toBe(tick);
  });

  it.each(vectors.sameSlot)('sameChannelNumber($a, $b) is $same', ({ a, b, same }) => {
    expect(sameChannelNumber(a, b)).toBe(same);
  });
});

describe('shared vectors: baseline comparison (bead caulm)', () => {
  it.each(vectors.baselineComparisons)(
    'numbersAgree($current, $baseline) is $agree',
    ({ current, baseline, agree }) => {
      expect(numbersAgree(current, baseline)).toBe(agree);
    },
  );
});
