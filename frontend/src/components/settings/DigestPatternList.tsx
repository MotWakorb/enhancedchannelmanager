import { useId, useState } from 'react';
import { browserCheckablePattern } from '../../utils/regexEscape';
import { DigestGroupPickerModal } from './DigestGroupPickerModal';

/**
 * An editable list of regex patterns for the M3U digest settings (GH #1069,
 * bead w17a3): chips with a remove button, plus an input and Add button.
 * Matches the markup and classes of the digest's exclude-pattern lists.
 *
 * Patterns are trimmed; a blank or duplicate pattern is not added. A pattern
 * the browser cannot parse (after `browserCheckablePattern`) is not added
 * either: it stays in the input for editing, an inline message says why, and
 * `onInvalid` is called. The backend validates again with its own regex
 * engine on save, which is authoritative.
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
  /**
   * Adds a "Browse groups" button that picks recorded M3U groups and adds an
   * exact-match pattern for each (bead enhancedchannelmanager-jdqpf). Only for
   * group lists. `accountNames` maps M3U account id to display name.
   */
  groupPicker?: { accountNames: Record<number, string> };
}

export function DigestPatternList({
  label, description, patterns, onChange, onInvalid, addLabel, removeLabel, emptyText, placeholder, groupPicker,
}: DigestPatternListProps) {
  const [draft, setDraft] = useState('');
  const [invalid, setInvalid] = useState('');
  const [pickerOpen, setPickerOpen] = useState(false);
  const inputId = useId();
  const current = patterns ?? [];

  const add = () => {
    const trimmed = draft.trim();
    if (!trimmed) return;
    if (current.includes(trimmed)) {
      setDraft('');
      setInvalid('');
      return;
    }
    try {
      new RegExp(browserCheckablePattern(trimmed));
    } catch {
      // Keep the draft so a typo can be fixed rather than retyped.
      setInvalid(`Not a valid regex: ${trimmed}`);
      onInvalid(trimmed);
      return;
    }
    setDraft('');
    setInvalid('');
    onChange([...current, trimmed]);
  };

  return (
    <div className="form-group-vertical">
      <label htmlFor={inputId}>{label}</label>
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
          id={inputId}
          type="text"
          aria-label={addLabel}
          aria-invalid={invalid ? true : undefined}
          placeholder={placeholder}
          value={draft}
          onChange={(e) => {
            setDraft(e.target.value);
            setInvalid('');
          }}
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
        {groupPicker && (
          <button
            className="btn-secondary"
            aria-label={`Browse groups for ${label.toLowerCase()}`}
            onClick={() => setPickerOpen(true)}
          >
            <span className="material-icons" aria-hidden="true">list</span>
            Browse groups
          </button>
        )}
      </div>
      {/* Always rendered, so the live region exists before a message arrives;
          the class (and its spacing) only while there is one. */}
      <span className={invalid ? 'field-error' : undefined} aria-live="polite">{invalid}</span>
      {groupPicker && pickerOpen && (
        <DigestGroupPickerModal
          title={`Pick groups: ${label}`}
          patterns={current}
          accountNames={groupPicker.accountNames}
          onAdd={(pattern) => {
            if (!current.includes(pattern)) onChange([...current, pattern]);
          }}
          onRemove={(removed) => onChange(current.filter((p) => !removed.includes(p)))}
          onClose={() => setPickerOpen(false)}
        />
      )}
    </div>
  );
}
