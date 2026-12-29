import { describe, it, expect } from 'vitest';
import type { RestoreReport } from '../services/api';
import { canApplyRestorePreview, preflightRefusalReasons } from './restorePreview';

function report(over: Partial<RestoreReport> = {}): RestoreReport {
  return {
    contract_version: 1,
    is_dry_run: true,
    outcome: null,
    categories: [],
    logo_misses: 0,
    notes: [],
    ...over,
  };
}

describe('canApplyRestorePreview (bead lfv4g)', () => {
  it('offers Apply after a preview that produced a plan, even an empty one', () => {
    // "Nothing differs" is a real answer from a destination that was read.
    expect(canApplyRestorePreview(report())).toBe(true);
  });

  it('never offers Apply after an applied restore', () => {
    expect(canApplyRestorePreview(report({ is_dry_run: false, outcome: 'success' }))).toBe(false);
  });

  it('does not offer Apply after a preview pre-flight refused', () => {
    expect(canApplyRestorePreview(report({ preflight_refused: true }))).toBe(false);
  });

  it('does not offer Apply after a preview that could not read the destination', () => {
    expect(canApplyRestorePreview(report({ destination_unreadable: 'HTTP 401' }))).toBe(false);
  });
});

describe('preflightRefusalReasons', () => {
  it('reads the structured reasons, not the notes (bead 9bspb)', () => {
    const reasons = preflightRefusalReasons(
      report({
        notes: ['apply not confirmed (confirm_apply=False)', 'Pre-flight refused: a note'],
        preflight_refusal_reasons: ['first reason', 'second reason'],
      }),
    );
    expect(reasons).toEqual(['first reason', 'second reason']);
  });

  it('is empty for a report that has no reasons field', () => {
    expect(preflightRefusalReasons(report({ notes: ['pre-flight refused: old'] }))).toEqual([]);
  });
});
