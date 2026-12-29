/**
 * Tests for the M3U digest group picker (GH #1069 follow-up, bead
 * enhancedchannelmanager-jdqpf): browse recorded M3U groups and add anchored,
 * regex-escaped exact-match patterns to the group include / exclude lists.
 */
import { useState } from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { DigestPatternList } from './DigestPatternList';
import { coveringPatterns, escapeRegex, exactGroupPattern, isExactLiteralPattern } from '../../utils/regexEscape';

vi.mock('../../services/api', () => ({ getM3UChangeGroups: vi.fn() }));
import * as api from '../../services/api';

const getGroups = vi.mocked(api.getM3UChangeGroups);
const NAMES = { 1: 'Provider One', 2: 'Provider Two' };
const TRICKY = 'US: News (HD) [+1]';

function page(results: { m3u_account_id: number; group_name: string }[], total = results.length, total_pages = 1) {
  return { results, total, total_pages };
}

function Harness({ initial = [] as string[], onChangeSpy = vi.fn() }) {
  const [patterns, setPatterns] = useState<string[]>(initial);
  return (
    <DigestPatternList
      label="Group Include Patterns"
      description="d"
      patterns={patterns}
      onChange={(p) => { onChangeSpy(p); setPatterns(p); }}
      onInvalid={vi.fn()}
      addLabel="Add group include pattern"
      removeLabel="Remove group include pattern"
      emptyText="none"
      placeholder="p"
      groupPicker={{ accountNames: NAMES }}
    />
  );
}

const open = () => fireEvent.click(screen.getByRole('button', { name: /browse groups for group include patterns/i }));

beforeEach(() => {
  vi.clearAllMocks();
  getGroups.mockResolvedValue(page([]));
});

describe('escapeRegex / exactGroupPattern', () => {
  it('escapes every metacharacter and the pattern matches only the exact name', () => {
    expect(escapeRegex('a.b*c+d?e^f$g|h\\i')).toBe('a\\.b\\*c\\+d\\?e\\^f\\$g\\|h\\\\i');
    const pattern = exactGroupPattern(TRICKY);
    expect(pattern).toBe('^US: News \\(HD\\) \\[\\+1\\]$');
    const re = new RegExp(pattern, 'i');
    expect(re.test(TRICKY)).toBe(true);
    expect(re.test(`${TRICKY} extra`)).toBe(false);
    expect(re.test(`x${TRICKY}`)).toBe(false);
    expect(re.test('US: News HD 1')).toBe(false);
    expect(new RegExp(exactGroupPattern('a{2}')).test('a{2}')).toBe(true);
  });
});

describe('isExactLiteralPattern / coveringPatterns', () => {
  it('accepts only anchored patterns made of escaped literals', () => {
    expect(isExactLiteralPattern('^SPORTS$')).toBe(true);
    expect(isExactLiteralPattern('^A\\/B$')).toBe(true);
    expect(isExactLiteralPattern('^US: News \\(HD\\)$')).toBe(true);
    expect(isExactLiteralPattern('Sports')).toBe(false);
    expect(isExactLiteralPattern('^Sports')).toBe(false);
    expect(isExactLiteralPattern('^Sports.*$')).toBe(false);
    expect(isExactLiteralPattern('^(A|B)$')).toBe(false);
    expect(isExactLiteralPattern('^A\\d$')).toBe(false);
    expect(isExactLiteralPattern('^A\\$')).toBe(false);
    expect(isExactLiteralPattern('^A.B$')).toBe(false);
  });

  it('matches case-insensitively and finds every covering pattern', () => {
    expect(coveringPatterns(['^SPORTS$', '^Sports$', '^News$', 'Sp.*'], 'Sports')).toEqual(['^SPORTS$', '^Sports$']);
    expect(coveringPatterns(['^A\\/B$'], 'A/B')).toEqual(['^A\\/B$']);
    expect(coveringPatterns(['^Sports$'], 'Sports HD')).toEqual([]);
    expect(coveringPatterns(['^(unclosed$'], 'x')).toEqual([]);
  });
});

describe('Digest group picker', () => {
  it('does not show a picker button unless groupPicker is provided', () => {
    render(
      <DigestPatternList label="L" description="d" patterns={[]} onChange={vi.fn()} onInvalid={vi.fn()}
        addLabel="a" removeLabel="r" emptyText="e" placeholder="p" />,
    );
    expect(screen.queryByRole('button', { name: /browse groups/i })).toBeNull();
  });

  it('lists groups with account names and adds an escaped exact pattern', async () => {
    getGroups.mockResolvedValue(page([{ m3u_account_id: 1, group_name: TRICKY }]));
    const spy = vi.fn();
    render(<Harness onChangeSpy={spy} />);
    open();
    const dialog = await screen.findByRole('dialog');
    expect(await within(dialog).findByText(TRICKY)).toBeInTheDocument();
    expect(within(within(dialog).getByRole('group', { name: /recorded groups/i })).getByText('Provider One')).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole('checkbox', { name: new RegExp('US: News') }));
    expect(spy).toHaveBeenCalledWith(['^US: News \\(HD\\) \\[\\+1\\]$']);
  });

  it('adds to the list it was opened from (exclude lists are separate instances)', async () => {
    getGroups.mockResolvedValue(page([{ m3u_account_id: 1, group_name: 'Sports' }]));
    const includeSpy = vi.fn();
    const excludeSpy = vi.fn();
    render(
      <>
        <DigestPatternList label="Group Include Patterns" description="d" patterns={[]} onChange={includeSpy}
          onInvalid={vi.fn()} addLabel="Add group include pattern" removeLabel="r" emptyText="e" placeholder="p"
          groupPicker={{ accountNames: NAMES }} />
        <DigestPatternList label="Group Exclude Patterns" description="d" patterns={[]} onChange={excludeSpy}
          onInvalid={vi.fn()} addLabel="Add group exclude pattern" removeLabel="r" emptyText="e" placeholder="p"
          groupPicker={{ accountNames: NAMES }} />
      </>,
    );
    fireEvent.click(screen.getByRole('button', { name: /browse groups for group exclude patterns/i }));
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(await within(dialog).findByRole('checkbox', { name: /Sports/ }));
    expect(excludeSpy).toHaveBeenCalledWith(['^Sports$']);
    expect(includeSpy).not.toHaveBeenCalled();
  });

  it('shows covered groups as checked, adds new ones, and does not add a covered one twice', async () => {
    getGroups.mockResolvedValue(page([
      { m3u_account_id: 1, group_name: 'Sports' },
      { m3u_account_id: 1, group_name: 'News' },
    ]));
    const spy = vi.fn();
    render(<Harness initial={['^Sports$']} onChangeSpy={spy} />);
    open();
    const dialog = await screen.findByRole('dialog');
    const sports = await within(dialog).findByRole('checkbox', { name: /Sports/ });
    expect(sports).toBeChecked();
    expect(sports).not.toBeDisabled();
    const news = within(dialog).getByRole('checkbox', { name: /News/ });
    expect(news).not.toBeChecked();
    fireEvent.click(news);
    expect(spy).toHaveBeenCalledWith(['^Sports$', '^News$']);
    await waitFor(() => expect(within(dialog).getByRole('checkbox', { name: /News/ })).toBeChecked());
  });

  it('unticking a covered row removes exactly that pattern', async () => {
    getGroups.mockResolvedValue(page([{ m3u_account_id: 1, group_name: 'Sports' }]));
    const spy = vi.fn();
    render(<Harness initial={['^Sports$', 'custom.*']} onChangeSpy={spy} />);
    open();
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(await within(dialog).findByRole('checkbox', { name: /Sports/ }));
    expect(spy).toHaveBeenCalledWith(['custom.*']);
    await waitFor(() => expect(within(dialog).getByRole('checkbox', { name: /Sports/ })).not.toBeChecked());
  });

  it('keeps focus on the checkbox after Space, and a covered row stays reachable by Tab', async () => {
    getGroups.mockResolvedValue(page([{ m3u_account_id: 1, group_name: 'Sports' }]));
    const user = userEvent.setup();
    render(<Harness />);
    open();
    const dialog = await screen.findByRole('dialog');
    const box = await within(dialog).findByRole('checkbox', { name: /Sports/ });
    // Let the dialog's initial-focus frame run first, then move focus to the row.
    await waitFor(() => expect(within(dialog).getByRole('searchbox', { name: /search groups/i })).toHaveFocus());
    box.focus();
    await user.keyboard(' ');
    const ticked = within(dialog).getByRole('checkbox', { name: /Sports/ });
    expect(ticked).toBeChecked();
    expect(document.activeElement).toBe(ticked);
    // The covered row is still in the tab order: Tab from the search box lands on it.
    within(dialog).getByRole('searchbox', { name: /search groups/i }).focus();
    await user.tab(); // account filter
    await user.tab();
    expect(document.activeElement).toBe(ticked);
    expect(ticked).toHaveAccessibleName(/Sports/);
  });

  it('marks a name too long for the 500-character pattern limit as not addable', async () => {
    const long = '('.repeat(260);
    getGroups.mockResolvedValue(page([{ m3u_account_id: 1, group_name: long }]));
    const spy = vi.fn();
    render(<Harness onChangeSpy={spy} />);
    open();
    const dialog = await screen.findByRole('dialog');
    const box = await within(dialog).findByRole('checkbox');
    expect(box).toHaveAttribute('aria-disabled', 'true');
    const reason = within(dialog).getByText(/too long for an exact pattern/i);
    expect(box).toHaveAccessibleDescription(reason.textContent ?? '');
    expect(box.closest('label')).not.toHaveTextContent(/too long/i);
    fireEvent.click(box);
    expect(spy).not.toHaveBeenCalled();
  });

  it('focuses the search box when the dialog opens', async () => {
    render(<Harness />);
    open();
    const dialog = await screen.findByRole('dialog');
    await waitFor(() => expect(within(dialog).getByRole('searchbox', { name: /search groups/i })).toHaveFocus());
  });

  it('ticks a group covered by a differently-cased or differently-escaped pattern, and untick removes that pattern', async () => {
    getGroups.mockResolvedValue(page([
      { m3u_account_id: 1, group_name: 'Sports' },
      { m3u_account_id: 1, group_name: 'A/B' },
      { m3u_account_id: 1, group_name: 'News' },
    ]));
    const spy = vi.fn();
    render(<Harness initial={['^SPORTS$', '^A\\/B$', 'News.*']} onChangeSpy={spy} />);
    open();
    const dialog = await screen.findByRole('dialog');
    const sports = await within(dialog).findByRole('checkbox', { name: /Sports/ });
    expect(sports).toBeChecked();
    expect(within(dialog).getByRole('checkbox', { name: /A\/B/ })).toBeChecked();
    // A free-form regex does not count as covering the group.
    expect(within(dialog).getByRole('checkbox', { name: /News/ })).not.toBeChecked();
    fireEvent.click(sports);
    expect(spy).toHaveBeenLastCalledWith(['^A\\/B$', 'News.*']);
    fireEvent.click(within(dialog).getByRole('checkbox', { name: /A\/B/ }));
    expect(spy).toHaveBeenLastCalledWith(['News.*']);
  });

  it('removes every pattern that covers an unticked group', async () => {
    getGroups.mockResolvedValue(page([{ m3u_account_id: 1, group_name: 'Sports' }]));
    const spy = vi.fn();
    render(<Harness initial={['^SPORTS$', '^Sports$', 'keep']} onChangeSpy={spy} />);
    open();
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(await within(dialog).findByRole('checkbox', { name: /Sports/ }));
    expect(spy).toHaveBeenLastCalledWith(['keep']);
  });

  it('retries a failed first page from the Retry button', async () => {
    getGroups.mockRejectedValueOnce(new Error('boom'));
    render(<Harness />);
    open();
    const dialog = await screen.findByRole('dialog');
    const alert = await within(dialog).findByRole('alert');
    expect(alert).toHaveClass('error-message');
    expect(alert).toHaveTextContent(/could not load groups/i);
    expect(within(dialog).queryByRole('button', { name: /load more/i })).toBeNull();
    getGroups.mockResolvedValueOnce(page([{ m3u_account_id: 1, group_name: 'Alpha' }]));
    fireEvent.click(within(alert).getByRole('button', { name: /retry/i }));
    await within(dialog).findByText('Alpha');
    await waitFor(() => expect(within(dialog).getByRole('checkbox', { name: /Alpha/ })).toHaveFocus());
    expect(getGroups).toHaveBeenLastCalledWith(expect.objectContaining({ page: 1 }));
    expect(within(dialog).queryByRole('alert')).toBeNull();
  });

  it('keeps the loaded groups and swaps Load more for Retry when a later page fails', async () => {
    getGroups.mockResolvedValueOnce(page([{ m3u_account_id: 1, group_name: 'Alpha' }], 2, 2));
    render(<Harness />);
    open();
    const dialog = await screen.findByRole('dialog');
    await within(dialog).findByText('Alpha');
    getGroups.mockRejectedValueOnce(new Error('boom'));
    fireEvent.click(within(dialog).getByRole('button', { name: /load more/i }));
    const alert = await within(dialog).findByRole('alert');
    expect(within(dialog).getByText('Alpha')).toBeInTheDocument();
    // Retry is the single control: Load more is hidden while a load has failed.
    expect(within(dialog).queryByRole('button', { name: /load more/i })).toBeNull();
    getGroups.mockResolvedValueOnce(page([{ m3u_account_id: 1, group_name: 'Beta' }], 2, 2));
    fireEvent.click(within(alert).getByRole('button', { name: /retry/i }));
    await within(dialog).findByText('Beta');
    await waitFor(() => expect(within(dialog).getByRole('checkbox', { name: /Beta/ })).toHaveFocus());
    expect(getGroups).toHaveBeenLastCalledWith(expect.objectContaining({ page: 2 }));
    expect(within(dialog).getByText('Alpha')).toBeInTheDocument();
    expect(within(dialog).queryByRole('alert')).toBeNull();
  });

  it('focuses the first new row when Retry is pressed in the same task the failure renders', async () => {
    getGroups.mockResolvedValueOnce(page([{ m3u_account_id: 1, group_name: 'Alpha' }], 2, 2));
    render(<Harness />);
    open();
    const dialog = await screen.findByRole('dialog');
    await within(dialog).findByText('Alpha');
    getGroups.mockRejectedValueOnce(new Error('boom'));
    getGroups.mockResolvedValueOnce(page([{ m3u_account_id: 1, group_name: 'Beta' }], 2, 2));
    // Press Retry the instant the failure commits, before React flushes that commit's passive
    // effects. A focus request taken at click time would be consumed by those effects.
    const observer = new MutationObserver(() => {
      const retry = dialog.querySelector<HTMLButtonElement>('[role="alert"] button');
      if (!retry) return;
      observer.disconnect();
      retry.click();
    });
    observer.observe(dialog, { childList: true, subtree: true });
    fireEvent.click(within(dialog).getByRole('button', { name: /load more/i }));
    await within(dialog).findByText('Beta');
    await waitFor(() => expect(within(dialog).getByRole('checkbox', { name: /Beta/ })).toHaveFocus());
    observer.disconnect();
  });

  it('limits the search box to the backend maximum of 255 characters', async () => {
    render(<Harness />);
    open();
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByRole('searchbox', { name: /search groups/i })).toHaveAttribute('maxLength', '255');
  });

  it('does not repeat a group that offset paging returns twice', async () => {
    getGroups
      .mockResolvedValueOnce(page([{ m3u_account_id: 1, group_name: 'Alpha' }], 3, 2))
      .mockResolvedValueOnce(page([
        { m3u_account_id: 1, group_name: 'Alpha' },
        { m3u_account_id: 2, group_name: 'Alpha' },
      ], 3, 2));
    render(<Harness />);
    open();
    const dialog = await screen.findByRole('dialog');
    await within(dialog).findByText('Alpha');
    fireEvent.click(within(dialog).getByRole('button', { name: /load more/i }));
    await waitFor(() => expect(within(dialog).getAllByRole('checkbox')).toHaveLength(2));
  });

  it('replaces the list on a new search after Load more, and Load more follows the new total_pages', async () => {
    getGroups.mockResolvedValueOnce(page([{ m3u_account_id: 1, group_name: 'Alpha' }], 2, 2));
    render(<Harness />);
    open();
    const dialog = await screen.findByRole('dialog');
    await within(dialog).findByText('Alpha');
    getGroups.mockResolvedValueOnce(page([{ m3u_account_id: 1, group_name: 'Beta' }], 2, 2));
    fireEvent.click(within(dialog).getByRole('button', { name: /load more/i }));
    await within(dialog).findByText('Beta');
    expect(within(dialog).queryByRole('button', { name: /load more/i })).toBeNull();

    getGroups.mockResolvedValueOnce(page([{ m3u_account_id: 1, group_name: 'Gamma' }], 9, 3));
    fireEvent.change(within(dialog).getByRole('searchbox', { name: /search groups/i }), { target: { value: 'g' } });
    await within(dialog).findByText('Gamma');
    expect(within(dialog).queryByText('Alpha')).toBeNull();
    expect(within(dialog).queryByText('Beta')).toBeNull();
    expect(within(dialog).getByRole('button', { name: /load more/i })).toBeInTheDocument();
  });

  it('ignores a slow earlier response that resolves after a newer one', async () => {
    const deferred = <T,>() => {
      let resolve!: (v: T) => void;
      const promise = new Promise<T>((r) => { resolve = r; });
      return { promise, resolve };
    };
    type Res = ReturnType<typeof page>;
    const a = deferred<Res>();
    const b = deferred<Res>();
    getGroups.mockReset();
    getGroups.mockReturnValueOnce(a.promise).mockReturnValueOnce(b.promise);
    render(<Harness />);
    open();
    const dialog = await screen.findByRole('dialog');
    await waitFor(() => expect(getGroups).toHaveBeenCalledTimes(1));
    fireEvent.change(within(dialog).getByRole('searchbox', { name: /search groups/i }), { target: { value: 'b' } });
    await waitFor(() => expect(getGroups).toHaveBeenCalledTimes(2));
    b.resolve(page([{ m3u_account_id: 1, group_name: 'FromB' }]));
    await within(dialog).findByText('FromB');
    a.resolve(page([{ m3u_account_id: 1, group_name: 'FromA' }]));
    await new Promise((r) => setTimeout(r, 20));
    expect(within(dialog).queryByText('FromA')).toBeNull();
    expect(within(dialog).getByText('FromB')).toBeInTheDocument();
  });

  it('searches server-side with the debounced query', async () => {
    getGroups.mockResolvedValue(page([{ m3u_account_id: 1, group_name: 'Sports' }]));
    render(<Harness />);
    open();
    const dialog = await screen.findByRole('dialog');
    await within(dialog).findByText('Sports');
    getGroups.mockClear();
    fireEvent.change(within(dialog).getByRole('searchbox', { name: /search groups/i }), { target: { value: 'new' } });
    fireEvent.change(within(dialog).getByRole('searchbox', { name: /search groups/i }), { target: { value: 'news' } });
    await waitFor(() => expect(getGroups).toHaveBeenCalledWith(expect.objectContaining({ search: 'news', page: 1 })));
    expect(getGroups).toHaveBeenCalledTimes(1);
  });

  it('filters by account', async () => {
    render(<Harness />);
    open();
    const dialog = await screen.findByRole('dialog');
    await waitFor(() => expect(getGroups).toHaveBeenCalled());
    getGroups.mockClear();
    fireEvent.change(within(dialog).getByRole('combobox', { name: /account/i }), { target: { value: '2' } });
    await waitFor(() => expect(getGroups).toHaveBeenCalledWith(expect.objectContaining({ m3uAccountId: 2, page: 1 })));
  });

  it('moves focus to the first new row after Load more, and to the search box when nothing loads', async () => {
    getGroups.mockResolvedValueOnce(page([{ m3u_account_id: 1, group_name: 'Alpha' }], 2, 2));
    render(<Harness />);
    open();
    const dialog = await screen.findByRole('dialog');
    await within(dialog).findByText('Alpha');
    getGroups.mockResolvedValueOnce(page([{ m3u_account_id: 1, group_name: 'Beta' }], 2, 2));
    fireEvent.click(within(dialog).getByRole('button', { name: /load more/i }));
    await waitFor(() => expect(within(dialog).getByRole('checkbox', { name: /Beta/ })).toHaveFocus());

    getGroups.mockResolvedValueOnce(page([{ m3u_account_id: 1, group_name: 'Gamma' }], 9, 3));
    fireEvent.change(within(dialog).getByRole('searchbox', { name: /search groups/i }), { target: { value: 'g' } });
    await within(dialog).findByText('Gamma');
    getGroups.mockRejectedValueOnce(new Error('boom'));
    fireEvent.click(within(dialog).getByRole('button', { name: /load more/i }));
    const alert = await within(dialog).findByRole('alert');
    await waitFor(() => expect(within(dialog).getByRole('searchbox', { name: /search groups/i })).toHaveFocus());
    expect(dialog.contains(document.activeElement)).toBe(true);
    expect(alert).toBeInTheDocument();
  });

  it('loads more pages', async () => {
    getGroups
      .mockResolvedValueOnce(page([{ m3u_account_id: 1, group_name: 'Alpha' }], 2, 2))
      .mockResolvedValueOnce(page([{ m3u_account_id: 1, group_name: 'Beta' }], 2, 2));
    render(<Harness />);
    open();
    const dialog = await screen.findByRole('dialog');
    await within(dialog).findByText('Alpha');
    fireEvent.click(within(dialog).getByRole('button', { name: /load more/i }));
    await within(dialog).findByText('Beta');
    expect(getGroups).toHaveBeenLastCalledWith(expect.objectContaining({ page: 2 }));
    expect(within(dialog).getByText('Alpha')).toBeInTheDocument();
    expect(within(dialog).queryByRole('button', { name: /load more/i })).toBeNull();
  });

  it('shows the empty state when no groups are recorded', async () => {
    render(<Harness />);
    open();
    const dialog = await screen.findByRole('dialog');
    expect(await within(dialog).findByText(/No recorded groups yet/i)).toBeInTheDocument();
    expect(within(dialog).getByText(/recorded when M3U changes are detected/i)).toBeInTheDocument();
  });

  it('shows a no-match message for a search with no results, and an error on failure', async () => {
    render(<Harness />);
    open();
    const dialog = await screen.findByRole('dialog');
    await within(dialog).findByText(/No recorded groups yet/i);
    getGroups.mockResolvedValue(page([]));
    fireEvent.change(within(dialog).getByRole('searchbox', { name: /search groups/i }), { target: { value: 'zzz' } });
    expect(await within(dialog).findByText(/No groups match/i)).toBeInTheDocument();
    getGroups.mockRejectedValue(new Error('boom'));
    fireEvent.change(within(dialog).getByRole('searchbox', { name: /search groups/i }), { target: { value: 'yyy' } });
    expect(await within(dialog).findByRole('alert')).toHaveTextContent(/could not load groups/i);
  });

  it('closes with Done and with Escape', async () => {
    render(<Harness />);
    open();
    await screen.findByRole('dialog');
    fireEvent.click(screen.getByRole('button', { name: /^done$/i }));
    expect(screen.queryByRole('dialog')).toBeNull();
    open();
    await screen.findByRole('dialog');
    fireEvent.keyDown(document, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).toBeNull();
  });
});
