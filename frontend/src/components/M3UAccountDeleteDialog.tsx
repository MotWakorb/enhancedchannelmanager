/**
 * Confirmation for deleting an M3U account (bead h7xxj.1).
 *
 * Deleting an account also deletes every channel Dispatcharr auto-created
 * from it (Dispatcharr 0.35); channels made by hand are kept, though they
 * lose this account's streams. ECM then deletes the account's channel groups
 * that no other M3U account uses. The dialog reads the delete preview and
 * says so, with the count of auto-created channels when Dispatcharr gave one.
 *
 * A count that could not be taken (older Dispatcharr, a failed or slow
 * request) is shown as unknown with its reason, never as 0, and the delete
 * stays allowed. The Delete button is `aria-disabled` only while the count is
 * being checked, for at most {@link DELETE_PREVIEW_TIMEOUT_MS}.
 */
import { useCallback, useEffect, useId, useState } from 'react';
import { ModalOverlay } from './ModalOverlay';
import { useOwnedDialog } from '../hooks/useOwnedDialog';
import * as api from '../services/api';
import type { M3UAccountDeletePreview } from '../services/api';
import './ModalBase.css';

/** How long the preview may take before the dialog stops waiting for it. */
export const DELETE_PREVIEW_TIMEOUT_MS = 10_000;

type PreviewState =
  | { status: 'loading' }
  | { status: 'failed' }
  | { status: 'loaded'; preview: M3UAccountDeletePreview };

interface M3UAccountDeleteDialogProps {
  account: { id: number; name: string };
  onCancel: () => void;
  onConfirm: () => void;
  /** Overridable for tests; defaults to {@link DELETE_PREVIEW_TIMEOUT_MS}. */
  previewTimeoutMs?: number;
}

const UNREAD_REASON = 'ECM could not read it from Dispatcharr.';

/** The sentence about auto-created channels, for a settled preview. */
function autoCreatedChannelsSentence(state: PreviewState): string {
  if (state.status === 'loading') {
    return 'Checking how many channels Dispatcharr auto-created from this account…';
  }
  const info = state.status === 'loaded' ? state.preview.auto_created_channels : undefined;
  const count = info?.count;
  if (info?.status === 'counted' && typeof count === 'number') {
    if (count === 0) {
      return 'Dispatcharr auto-created no channels from this account, so none are deleted with it.';
    }
    const noun = count === 1 ? 'channel' : 'channels';
    const names = (info.sample_names ?? []).filter((n) => typeof n === 'string');
    const examples = names.length > 0 ? ` (for example ${names.join(', ')})` : '';
    return `Dispatcharr also deletes the ${count} ${noun} it auto-created from this account${examples}.`;
  }
  const reason = info?.reason || UNREAD_REASON;
  return `Channels Dispatcharr auto-created from this account are deleted with it. How many is unknown: ${reason}`;
}

export function M3UAccountDeleteDialog({
  account,
  onCancel,
  onConfirm,
  previewTimeoutMs = DELETE_PREVIEW_TIMEOUT_MS,
}: M3UAccountDeleteDialogProps) {
  const { titleId, containerRef } = useOwnedDialog();
  const statusId = useId();
  const [state, setState] = useState<PreviewState>({ status: 'loading' });

  useEffect(() => {
    let settled = false;
    const settle = (next: PreviewState) => {
      if (settled) return;
      settled = true;
      setState(next);
    };
    setState({ status: 'loading' });
    const timer = window.setTimeout(() => settle({ status: 'failed' }), previewTimeoutMs);
    Promise.resolve()
      .then(() => api.getM3UAccountDeletePreview(account.id))
      .then((preview) => settle(preview ? { status: 'loaded', preview } : { status: 'failed' }))
      .catch(() => settle({ status: 'failed' }));
    return () => {
      settled = true;
      window.clearTimeout(timer);
    };
  }, [account.id, previewTimeoutMs]);

  const loading = state.status === 'loading';
  const handleConfirm = useCallback(() => {
    if (!loading) onConfirm();
  }, [loading, onConfirm]);

  return (
    <ModalOverlay
      onClose={onCancel}
      role="dialog"
      aria-modal="true"
      aria-labelledby={titleId}
      aria-describedby={statusId}
    >
      <div className="modal-container modal-sm m3u-delete-confirm" ref={containerRef}>
        <div className="modal-header">
          <h2 id={titleId}>Delete M3U account</h2>
        </div>
        <div className="modal-body">
          <p className="modal-description">
            Delete <strong>{account.name}</strong> and all of its streams?
          </p>
          {/* Always mounted, so screen readers announce the settled count. */}
          <p className="modal-description" id={statusId} role="status" aria-live="polite">
            {autoCreatedChannelsSentence(state)}
          </p>
          <p className="modal-description">Channels you created yourself are kept, but lose this account&apos;s streams.</p>
          <p className="modal-description">ECM also deletes this account&apos;s channel groups that no other M3U account uses.</p>
        </div>
        <div className="modal-footer">
          <button type="button" className="btn-secondary" onClick={onCancel}>
            Cancel
          </button>
          <button
            type="button"
            className="btn-danger"
            onClick={handleConfirm}
            aria-disabled={loading}
          >
            Delete M3U account
          </button>
        </div>
      </div>
    </ModalOverlay>
  );
}
