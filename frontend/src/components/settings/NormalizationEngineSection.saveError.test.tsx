/**
 * A refused rule save shows the server's reason, not "Request failed"
 * (enhancedchannelmanager-jv882). The 422 body below is the one
 * POST /api/normalization/rules returns for a regex the linter rejects; the
 * real createNormalizationRule -> fetchJson path parses it.
 */
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { NormalizationEngineSection } from './NormalizationEngineSection';
import * as api from '../../services/api';

const notifications = { error: vi.fn(), success: vi.fn() };
vi.mock('../../contexts/NotificationContext', () => ({
  useNotifications: () => notifications,
}));
vi.mock('../../services/api', async (importOriginal) => ({
  ...await importOriginal<typeof import('../../services/api')>(),
  getNormalizationRules: vi.fn(),
  getTagGroups: vi.fn(),
  testNormalizationRule: vi.fn(),
}));

const LINT_MESSAGE =
  'Pattern contains a nested unbounded quantifier followed by a terminator — this can ' +
  'catastrophically backtrack on adversarial input. Rewrite to avoid nesting + and * inside ' +
  'another + or *. See docs/style_guide.md#regex for guidance.';

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(api.getNormalizationRules).mockResolvedValue({ groups: [{
    id: 1, name: 'Clippers', description: null, enabled: true, priority: 0,
    is_builtin: false, created_at: '', updated_at: '', rules: [],
  }] });
  vi.mocked(api.getTagGroups).mockResolvedValue({ groups: [] });
  vi.mocked(api.testNormalizationRule).mockResolvedValue({
    matched: false, before: '', after: '', match_start: null, match_end: null,
    matched_tag: null, else_applied: false,
  });
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify({
    detail: {
      error: {
        code: 'REGEX_VALIDATION_ERROR',
        message: LINT_MESSAGE,
        details: [{
          field: 'condition_value', code: 'REGEX_NESTED_QUANTIFIER', message: LINT_MESSAGE,
          severity: 'error', detail: { reason: 'nested-unbounded-repeat-with-killer' },
        }],
      },
    },
  }), { status: 422, statusText: 'Unprocessable Entity', headers: { 'Content-Type': 'application/json' } }));
});

afterEach(() => {
  vi.restoreAllMocks();
});

it('shows the server lint message when saving a rule is refused', async () => {
  render(<NormalizationEngineSection />);
  fireEvent.click(await screen.findByText('Clippers'));
  fireEvent.click(screen.getByRole('button', { name: /Add Rule/ }));
  fireEvent.change(screen.getByPlaceholderText('e.g., Strip HD suffix'), {
    target: { value: 'Evil' },
  });
  fireEvent.change(screen.getByPlaceholderText('e.g., HD'), {
    target: { value: '(a+)+b' },
  });
  fireEvent.click(screen.getByRole('button', { name: /^(Create|Save)/ }));

  await waitFor(() => expect(notifications.error).toHaveBeenCalled());
  expect(notifications.error).toHaveBeenCalledWith(LINT_MESSAGE, 'Normalization');
  expect(globalThis.fetch).toHaveBeenCalledWith(
    '/api/normalization/rules',
    expect.objectContaining({ method: 'POST' }),
  );
});
