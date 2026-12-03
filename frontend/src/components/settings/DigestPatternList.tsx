import { useState } from 'react';

/**
 * An editable list of regex patterns for the M3U digest settings (GH #1069,
 * bead w17a3): chips with a remove button, plus an input and Add button.
 * Matches the markup and classes of the digest's exclude-pattern lists.
 *
 * Patterns are trimmed; a blank, duplicate or browser-invalid pattern is not
 * added (an invalid one calls `onInvalid`). The backend validates again with
 * its own regex engine on save, which is authoritative.
 */
interface DigestPatternListProps {
  label: string;
  description: string;
  /** Missing when the backend predates the field: treated as an empty list. */
  patterns: string[] | undefined;
  onChange: (patterns: string[]) => void;
  onInvalid: (pattern: string) => void;
  /** Accessible name of the input and its Add button, e.g. "Add group include pattern". */
  addLabel: string;
  /** Accessible name prefix of each chip's remove button. */
  removeLabel: string;
  emptyText: string;
  placeholder: string;
}

export function DigestPatternList({
  label, description, patterns, onChange, onInvalid, addLabel, removeLabel, emptyText, placeholder,
}: DigestPatternListProps) {
  const [draft, setDraft] = useState('');
  const current = patterns ?? [];

  const add = () => {
    const trimmed = draft.trim();
    if (!trimmed) return;
    setDraft('');
    if (current.includes(trimmed)) return;
    try {
      new RegExp(trimmed);
    } catch {
      onInvalid(trimmed);
      return;
    }
    onChange([...current, trimmed]);
  };

  return (
    <div className="form-group-vertical">
      <label>{label}</label>
      <span className="form-description">{description}</span>
      <div className="email-recipients-list">
        {current.length === 0 ? (
          <span className="empty-inline">{emptyText}</span>
        ) : (
          current.map((pattern) => (
            <span key={pattern} className="email-recipient-tag">
              <code>{pattern}</code>
              <button
                className="remove-btn"
                onClick={() => onChange(current.filter(p => p !== pattern))}
                title="Remove pattern"
                aria-label={`${removeLabel} ${pattern}`}
              >
                <span className="material-icons" aria-hidden="true">close</span>
              </button>
            </span>
          ))
        )}
      </div>
      <div className="add-email-row">
        <input
          type="text"
          aria-label={addLabel}
          placeholder={placeholder}
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter') add();
          }}
        />
        <button
          className="btn-secondary"
          aria-label={addLabel}
          onClick={add}
          disabled={!draft.trim()}
        >
          <span className="material-icons" aria-hidden="true">add</span>
          Add
        </button>
      </div>
    </div>
  );
}
