/**
 * The digest pattern list's own add rules (bead w17a3, review L5 and I1):
 * Python-only regex syntax the backend accepts is not refused by the
 * browser check, a refused pattern stays in the input for editing with an
 * inline live message, and the visible label names the input.
 */
import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { DigestPatternList } from './DigestPatternList';
import { browserCheckablePattern } from '../../utils/regexEscape';

function renderList(onChange = vi.fn(), onInvalid = vi.fn(), patterns: string[] = []) {
  render(
    <DigestPatternList
      label="Group Include Patterns" description="d" patterns={patterns}
      onChange={onChange} onInvalid={onInvalid}
      addLabel="Add group include pattern" removeLabel="r" emptyText="e" placeholder="p"
    />,
  );
  return screen.getByRole('textbox') as HTMLInputElement;
}

function typeAndAdd(input: HTMLInputElement, value: string) {
  fireEvent.change(input, { target: { value } });
  fireEvent.keyDown(input, { key: 'Enter' });
}

describe('browserCheckablePattern', () => {
  it.each([
    ['(?i)^sports', '^sports'],
    ['(?P<name>HD)(?P=name)', '(?<name>HD)\\k<name>'],
    ['\\ASports\\Z', '^Sports$'],
  ])('rewrites %s for the browser check', (pattern, expected) => {
    expect(browserCheckablePattern(pattern)).toBe(expected);
  });
});

describe('DigestPatternList add', () => {
  it.each(['(?i)^sports', '(?P<q>HD)', '\\ANews\\Z'])('accepts the Python syntax %s', (pattern) => {
    const onChange = vi.fn();
    const onInvalid = vi.fn();
    const input = renderList(onChange, onInvalid);
    typeAndAdd(input, pattern);
    expect(onInvalid).not.toHaveBeenCalled();
    expect(onChange).toHaveBeenCalledWith([pattern]);
    expect(input.value).toBe('');
  });

  it('keeps a refused pattern in the input with an inline live message', () => {
    const onChange = vi.fn();
    const onInvalid = vi.fn();
    const input = renderList(onChange, onInvalid);
    typeAndAdd(input, '^(unclosed');
    expect(onChange).not.toHaveBeenCalled();
    expect(onInvalid).toHaveBeenCalledWith('^(unclosed');
    expect(input.value).toBe('^(unclosed');
    expect(input).toHaveAttribute('aria-invalid', 'true');
    const message = screen.getByText('Not a valid regex: ^(unclosed');
    expect(message).toHaveAttribute('aria-live', 'polite');
    fireEvent.change(input, { target: { value: '^(closed)' } });
    expect(screen.queryByText(/Not a valid regex/)).toBeNull();
    expect(input).not.toHaveAttribute('aria-invalid');
  });

  it('ties the visible label to the input', () => {
    const input = renderList();
    const label = screen.getByText('Group Include Patterns');
    expect(label).toHaveAttribute('for', input.id);
  });
});
