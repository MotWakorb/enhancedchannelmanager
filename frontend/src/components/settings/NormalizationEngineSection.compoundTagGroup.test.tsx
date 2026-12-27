/**
 * The compound condition picker offers only the types the engine evaluates
 * (enhancedchannelmanager-zduak). A compound entry carries no tag group id or
 * match position, so the engine never evaluates "Tag Group" there; the option
 * is gone from the picker, and a stored rule that already has one shows it
 * plainly instead of a blank select.
 */
import { beforeEach, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, within } from '@testing-library/react';
import { NormalizationEngineSection } from './NormalizationEngineSection';
import * as api from '../../services/api';
import type { NormalizationRule } from '../../types';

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

function rule(overrides: Partial<NormalizationRule>): NormalizationRule {
  return {
    id: 10, group_id: 1, name: 'Legacy compound', description: null, enabled: true,
    priority: 0, condition_type: 'contains', condition_value: 'HD', case_sensitive: false,
    tag_group_id: null, tag_match_position: null, require_delimiter: false,
    tag_group_name: null, conditions: null, condition_logic: 'AND',
    action_type: 'remove', action_value: null, else_action_type: null,
    else_action_value: null, stop_processing: false, is_builtin: false,
    created_at: '', updated_at: '',
    ...overrides,
  } as NormalizationRule;
}

function mockGroup(rules: NormalizationRule[]) {
  vi.mocked(api.getNormalizationRules).mockResolvedValue({ groups: [{
    id: 1, name: 'Clippers', description: null, enabled: true, priority: 0,
    is_builtin: false, created_at: '', updated_at: '', rules,
  }] });
}

beforeEach(() => {
  vi.clearAllMocks();
  mockGroup([]);
  vi.mocked(api.getTagGroups).mockResolvedValue({ groups: [] });
  vi.mocked(api.testNormalizationRule).mockResolvedValue({
    matched: false, before: '', after: '', match_start: null, match_end: null,
    matched_tag: null, else_applied: false,
  });
});

async function openNewRuleInCompoundMode() {
  render(<NormalizationEngineSection />);
  fireEvent.click(await screen.findByText('Clippers'));
  fireEvent.click(screen.getByRole('button', { name: /Add Rule/ }));
  fireEvent.click(screen.getByRole('button', { name: 'Compound (AND/OR/NOT)' }));
}

function optionLabels(trigger: HTMLElement): string[] {
  fireEvent.click(trigger);
  const listbox = screen.getByRole('listbox');
  return within(listbox).getAllByRole('option').map((o) => o.textContent?.trim() ?? '');
}

it('does not offer Tag Group as a compound condition type', async () => {
  await openNewRuleInCompoundMode();

  const labels = optionLabels(screen.getByRole('button', { name: 'Condition 1 type' }));

  expect(labels).toEqual(['Starts With', 'Ends With', 'Contains', 'Regex', 'Always']);
});

it('does not carry a simple Tag Group condition into compound mode', async () => {
  render(<NormalizationEngineSection />);
  fireEvent.click(await screen.findByText('Clippers'));
  fireEvent.click(screen.getByRole('button', { name: /Add Rule/ }));
  fireEvent.change(screen.getByRole('combobox', { name: 'Condition Type' }), {
    target: { value: 'tag_group' },
  });
  fireEvent.click(screen.getByRole('button', { name: 'Compound (AND/OR/NOT)' }));

  expect(screen.getByRole('button', { name: 'Condition 1 type' }).textContent).toContain('Contains');
});

it('shows a stored compound Tag Group condition as not evaluated, not as a blank select', async () => {
  mockGroup([rule({
    conditions: [
      { type: 'contains', value: 'HD', negate: false, case_sensitive: false },
      { type: 'tag_group', value: '', negate: false, case_sensitive: false },
    ],
  })]);
  render(<NormalizationEngineSection />);
  fireEvent.click(await screen.findByText('Clippers'));
  fireEvent.click(screen.getByRole('button', { name: 'Edit rule' }));

  const legacy = screen.getByRole('button', { name: 'Condition 2 type' });
  expect(legacy.textContent).toContain('Tag Group (not evaluated in compound mode)');

  // The other row still cannot pick it.
  const labels = optionLabels(screen.getByRole('button', { name: 'Condition 1 type' }));
  expect(labels).not.toContain('Tag Group');
  expect(labels.some((l) => l.startsWith('Tag Group'))).toBe(false);
});
