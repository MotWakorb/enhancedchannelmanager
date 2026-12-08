import { useEffect, useId, useRef, useState } from 'react';
import * as api from '../../services/api';
import type { M3UChangeGroup } from '../../services/api';
import { ModalOverlay } from '../ModalOverlay';
import { useOwnedDialog } from '../../hooks/useOwnedDialog';
import { coveringPatterns, exactGroupPattern } from '../../utils/regexEscape';
import '../ModalBase.css';

/**
 * Picker for the M3U digest's group pattern lists (GH #1069 follow-up, bead
 * enhancedchannelmanager-jdqpf). Lists recorded M3U groups from
 * GET /api/m3u/changes/groups (server-side search, account filter, paging) and
 * adds an anchored, regex-escaped exact-match pattern for each group chosen.
 * Groups already covered by an anchored literal pattern in the list (however it
 * was escaped, ignoring case) show checked; unticking one removes the pattern(s)
 * that cover it. One pattern matches the name in every account, so unticking a
 * name also unticks it under other accounts.
 */
const PAGE_SIZE = 50;
/** Backend `safe_regex` DEFAULT_MAX_PATTERN_LEN, enforced when settings are saved. */
const MAX_PATTERN_LENGTH = 500;
const SEARCH_DEBOUNCE_MS = 300;

const groupKey = (g: M3UChangeGroup) => `${g.m3u_account_id}:${g.group_name}`;

interface DigestGroupPickerModalProps {
  title: string;
  /** The list's current patterns, to mark groups that are already covered. */
  patterns: string[];
  /** Account id to display name; also enables the account filter. */
  accountNames: Record<number, string>;
  onAdd: (pattern: string) => void;
  /** Every list pattern that covers the unticked group. */
  onRemove: (patterns: string[]) => void;
  onClose: () => void;
}

export function DigestGroupPickerModal({ title, patterns, accountNames, onAdd, onRemove, onClose }: DigestGroupPickerModalProps) {
  const searchRef = useRef<HTMLInputElement>(null);
  const { titleId, containerRef } = useOwnedDialog(true, searchRef);
  const reasonIdPrefix = useId();
  const [searchInput, setSearchInput] = useState('');
  const [search, setSearch] = useState('');
  const [accountId, setAccountId] = useState<number | undefined>(undefined);
  const [groups, setGroups] = useState<M3UChangeGroup[]>([]);
  const [page, setPage] = useState(1);
  const [totalPages, setTotalPages] = useState(1);
  const [loading, setLoading] = useState(true);
  /** The page whose load failed, so Retry re-runs exactly that load. */
  const [failedPage, setFailedPage] = useState<number | null>(null);
  const requestId = useRef(0);
  const listRef = useRef<HTMLDivElement>(null);
  /**
   * Row index to focus once a keyboard-triggered load settles (Retry / Load more unmount while loading).
   * Written only when the load itself settles, never at click time: a passive effect still pending from
   * the previous settle must not be able to consume a request that belongs to the next load.
   */
  const focusRowAfterLoad = useRef<number | null>(null);

  useEffect(() => {
    const timer = setTimeout(() => setSearch(searchInput.trim()), SEARCH_DEBOUNCE_MS);
    return () => clearTimeout(timer);
  }, [searchInput]);

  // A new search or account filter restarts at page 1; "Load more" appends.
  const load = (targetPage: number, focusIndex: number | null = null) => {
    const id = ++requestId.current;
    setLoading(true);
    setFailedPage(null);
    api.getM3UChangeGroups({ page: targetPage, pageSize: PAGE_SIZE, search, m3uAccountId: accountId })
      .then((res) => {
        if (id !== requestId.current) return;
        focusRowAfterLoad.current = focusIndex;
        setGroups((prev) => {
          if (targetPage === 1) return res.results;
          // Offset paging can repeat a row when groups change between pages.
          const seen = new Set(prev.map(groupKey));
          return [...prev, ...res.results.filter((g) => !seen.has(groupKey(g)))];
        });
        setPage(targetPage);
        setTotalPages(res.total_pages);
      })
      .catch(() => {
        if (id !== requestId.current) return;
        focusRowAfterLoad.current = focusIndex;
        setFailedPage(targetPage);
        if (targetPage === 1) {
          setGroups([]);
          setPage(1);
          setTotalPages(1);
        }
      })
      .finally(() => {
        if (id === requestId.current) setLoading(false);
      });
  };

  useEffect(() => {
    if (loading || focusRowAfterLoad.current === null) return;
    const row = listRef.current?.querySelectorAll<HTMLElement>('input[type="checkbox"]')[focusRowAfterLoad.current];
    focusRowAfterLoad.current = null;
    (row ?? searchRef.current)?.focus();
  }, [loading]);

  useEffect(() => {
    load(1);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- reload only when the filters change
  }, [search, accountId]);

  const accountIds = Object.keys(accountNames).map(Number);
  const filtered = search !== '' || accountId !== undefined;

  return (
    <ModalOverlay onClose={onClose} role="dialog" aria-modal="true" aria-labelledby={titleId}>
      <div className="modal-container modal-md" ref={containerRef}>
        <div className="modal-header">
          <h3 id={titleId}>{title}</h3>
          <button className="modal-close-btn" onClick={onClose} aria-label="Close" title="Close">
            <span className="material-icons" aria-hidden="true">close</span>
          </button>
        </div>
        <div className="modal-body">
          <p className="form-description">
            Tick a group to add an exact-match pattern for it; untick to remove it. The pattern
            matches that group name in every account, ignoring case.
          </p>
          <div className="modal-form-group">
            <label htmlFor="digest-group-search">Search groups</label>
            <input
              id="digest-group-search"
              type="search"
              maxLength={255}
              value={searchInput}
              onChange={(e) => setSearchInput(e.target.value)}
              placeholder="Part of a group name"
              ref={searchRef}
            />
          </div>
          {accountIds.length > 1 && (
            <div className="modal-form-group">
              <label htmlFor="digest-group-account">Account</label>
              <select
                id="digest-group-account"
                value={accountId ?? ''}
                onChange={(e) => setAccountId(e.target.value === '' ? undefined : Number(e.target.value))}
              >
                <option value="">All accounts</option>
                {accountIds.map((id) => (
                  <option key={id} value={id}>{accountNames[id]}</option>
                ))}
              </select>
            </div>
          )}
          {failedPage !== null && (
            <div role="alert" className="error-message">
              Could not load groups.{' '}
              <button
                className="modal-btn modal-btn-secondary"
                onClick={() => {
                  load(failedPage, failedPage === 1 ? 0 : groups.length);
                }}
              >
                Retry
              </button>
            </div>
          )}
          {failedPage === null && !loading && groups.length === 0 && (
            <div className="empty-inline">
              {filtered
                ? 'No groups match this search.'
                : 'No recorded groups yet. Groups are recorded when M3U changes are detected.'}
            </div>
          )}
          <div role="group" aria-label="Recorded groups" aria-busy={loading} ref={listRef}>
            {groups.map((group, index) => {
              const pattern = exactGroupPattern(group.group_name);
              const covering = coveringPatterns(patterns, group.group_name);
              const isCovered = covering.length > 0;
              const tooLong = !isCovered && pattern.length > MAX_PATTERN_LENGTH;
              const reasonId = `${reasonIdPrefix}-${index}-reason`;
              return (
                <div key={groupKey(group)}>
                  <label className="modal-checkbox-label">
                    <input
                      type="checkbox"
                      checked={isCovered}
                      aria-disabled={tooLong || undefined}
                      aria-describedby={tooLong ? reasonId : undefined}
                      onChange={() => {
                        if (isCovered) onRemove(covering);
                        else if (!tooLong) onAdd(pattern);
                      }}
                    />
                    <span>{group.group_name}</span>
                    {accountNames[group.m3u_account_id] && (
                      <span className="form-description">{accountNames[group.m3u_account_id]}</span>
                    )}
                  </label>
                  {tooLong && (
                    <span id={reasonId} className="form-description">
                      Name too long for an exact pattern (limit {MAX_PATTERN_LENGTH} characters). Type a shorter pattern instead.
                    </span>
                  )}
                </div>
              );
            })}
          </div>
          {loading && <div className="form-description" role="status">Loading groups...</div>}
          {!loading && failedPage === null && page < totalPages && (
            <button
              className="modal-btn modal-btn-secondary"
              onClick={() => {
                load(page + 1, groups.length);
              }}
            >
              Load more
            </button>
          )}
        </div>
        <div className="modal-footer">
          <button className="modal-btn modal-btn-secondary" onClick={onClose}>Done</button>
        </div>
      </div>
    </ModalOverlay>
  );
}
