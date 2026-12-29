import { useState, useEffect, useCallback, useId } from 'react';
import * as api from '../../services/api';
import { useNotifications } from '../../contexts/NotificationContext';
import { getDateLocale } from '../../utils/formatting';
import { ModalOverlay } from '../ModalOverlay';
import { TypeToConfirmDialog } from '../TypeToConfirmDialog';
import { useOwnedDialog } from '../../hooks/useOwnedDialog';
import { syncTargetBaseUrlChanged } from '../../utils/outboundBaseUrl';
import '../ModalBase.css';
import './SyncTargetsCard.css';

/**
 * Cross-Instance Sync card (epic i39wu / bead nnl9s) — the first operator-facing
 * surface for one-way config sync from this instance (A) to a managed replica (B).
 *
 * Mirrors the EncryptedBackupCard precedent: a focused card inside Settings ->
 * Backup & Restore, admin-gated by the section it mounts into.
 *
 * Load-bearing operator-expectation copy (ADR-013) is surfaced prominently:
 *   - sync is ONE-WAY — edits on B are overwritten by A on the next apply;
 *   - provider credentials ARE synced, on every cycle (PO ruling 2026-08-22),
 *     so B authenticates and serves without the operator typing anything.
 *
 * THAT SECOND LINE USED TO SAY THE OPPOSITE, and getting it wrong is the whole
 * of bead `…-msqf7`. That bead was not about transmitting credentials; it was
 * about ECM asserting they were stripped while transmitting them anyway. The
 * copy below therefore changes in the same commit as the behaviour, and the
 * `key_off` "credentials are not synced" banner is replaced by a `key` banner
 * that says what actually happens — including the part an operator has to
 * weigh, which is that a target with certificate checking off carries those
 * credentials in clear on every cycle.
 *
 * Logo replication is per-target (`sync_logos`, default ON since bead 2yq19)
 * with its own row toggle — see `handleToggleLogos`. It still does not run
 * every cycle: `logo_sync_interval_hours` throttles the slice instead.
 *
 * Safety model for "Sync now": the default action is a counts-only DRY-RUN
 * preview (confirm_apply:false). Only after a successful preview does an
 * explicit, confirm-gated "Apply" (confirm_apply:true) become available. Apply
 * is a source-wins overwrite of B that also sends provider credentials, so the
 * operator confirms it by typing the target's name.
 *
 * `result.success` is the ONLY thing that unlocks Apply, which makes the
 * backend's TaskResult the whole safety mechanism. It has to be trustworthy: a
 * preview that could not read B used to arrive here as success=true with
 * would-create counts derived purely from A (bead …-jqfxm), so the card offered
 * Apply for a destination nobody had reached. The backend now fails such a
 * preview; this card needs no extra check, only to keep gating on `success`.
 *
 * Correcting a target in place (bead …-a3lby) — see `handleSave`. Every field
 * the create form sets was WRITE-ONCE here, so a mistyped base URL or password
 * meant delete-and-recreate: that resets `sync_logos` to its default and
 * hands the replacement the deleted target's execution history, which is keyed
 * on a REUSABLE target id (bead …-5dp92). The backend PUT and the api.ts client
 * already accepted every one of those fields; only this affordance was absent.
 *
 * A moved target waits for a confirmed Apply (bead lpx5d). Saving a new base
 * URL sets `destination_unconfirmed`, and the backend then refuses every apply
 * to that target, scheduled ones included, until an Apply confirmed here
 * carries `confirm_destination_version`. The row says nothing is sent to the
 * new host, the preview reports which providers' credentials would go there,
 * and the Apply confirmation names the host and those providers.
 */

/** Tri-state badge derived from SyncTarget.last_outcome. */
type OutcomeKind = 'success' | 'partial' | 'failure' | 'none';

function outcomeKind(outcome?: string | null): OutcomeKind {
  if (!outcome) return 'none';
  const o = outcome.toLowerCase();
  if (o.includes('success') || o === 'ok') return 'success';
  if (o.includes('partial') || o.includes('skip')) return 'partial';
  return 'failure';
}

function outcomeLabel(kind: OutcomeKind, raw?: string | null): string {
  if (kind === 'none') return 'Never synced';
  return raw || kind;
}

function formatTimestamp(ts?: string | null): string {
  if (!ts) return 'never';
  const d = new Date(ts);
  if (Number.isNaN(d.getTime())) return ts;
  return d.toLocaleString(getDateLocale());
}

/**
 * What a preview reported about a moved target's unconfirmed destination
 * (bead lpx5d): the host, the providers whose credentials an Apply would send
 * there (names only), and the credential version the preview described.
 */
interface PendingDestination {
  host: string;
  providers: string[];
  credentialVersion: number;
  /**
   * Names of the apply schedules a confirmed Apply re-enables for the new
   * host (bead uue87). Empty when there are none, or the preview predates it.
   */
  schedules: string[];
}

function stringsOf(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((v): v is string => typeof v === 'string') : [];
}

/** The `pending_destination` a sync preview returned, or null. */
function pendingDestinationOf(details: Record<string, unknown> | undefined): PendingDestination | null {
  const raw = details?.pending_destination;
  if (!raw || typeof raw !== 'object') return null;
  const { host, providers, credential_version: version, schedules } = raw as Record<string, unknown>;
  if (typeof host !== 'string' || typeof version !== 'number') return null;
  return {
    host,
    providers: stringsOf(providers),
    credentialVersion: version,
    schedules: stringsOf(schedules),
  };
}

/**
 * `host[:port]` of a stored base URL, for the moved-target note. The read
 * shape already replaces any userinfo; this drops it and the path either way.
 */
function hostOf(baseUrl: string): string {
  try {
    return new URL(baseUrl).host || baseUrl;
  } catch {
    return baseUrl;
  }
}

/** Shape of the create/correct form — one form, two modes (bead …-a3lby). */
interface TargetForm {
  name: string;
  baseUrl: string;
  authMode: 'password' | 'api_key';
  username: string;
  password: string;
  apiKey: string;
  insecure: boolean;
  /**
   * The ONE provider credential that cannot be harvested off this instance —
   * Dispatcharr marks the Schedules Direct password write-only and never
   * returns it. Typed once, stored encrypted on the target, re-sent every
   * cycle. The field is only RENDERED when this instance actually has a
   * Schedules Direct EPG source (`needsSdPassword`), or when the target being
   * edited already stores one.
   */
  schedulesDirectPassword: string;
  /**
   * Remove the stored Schedules Direct password: the update sends `""` (bead
   * ojpre). The only way to withdraw it, since a blank box keeps it.
   */
  removeSdPassword: boolean;
}

const EMPTY_FORM: TargetForm = {
  name: '',
  baseUrl: '',
  authMode: 'password',
  username: '',
  password: '',
  apiKey: '',
  insecure: false,
  schedulesDirectPassword: '',
  removeSdPassword: false,
};

const QUERY_OR_FRAGMENT_MESSAGE =
  'The base URL cannot contain a query (?) or fragment (#): ECM adds the API path ' +
  'after it. Remove everything from the ? or #.';
const BACKSLASH_MESSAGE =
  'The base URL cannot contain a backslash (\\): a browser reads it as / and would ' +
  'show a different host than the one ECM connects to. Use / instead.';
const USERINFO_MESSAGE =
  'The base URL cannot contain a user name or password (user:pass@ before the host): ' +
  'enter the credentials in the boxes below instead.';

/**
 * Whether a URL carries userinfo, as the backend's `urlsplit(base_url).netloc`
 * reads it: an `@` in the part between `scheme://` and the next `/`, `?` or `#`.
 */
function hasUserinfo(url: string): boolean {
  const authority = /^[A-Za-z][A-Za-z0-9+.-]*:\/\/([^/?#]*)/.exec(url);
  return authority !== null && authority[1].includes('@');
}

/**
 * Why the backend would refuse a newly typed base URL, or null. Mirrors
 * `_refuse_new_base_url_shape`: a query or fragment (bead ev1y8; the sync
 * client appends the API path to the base URL), a backslash anywhere (bead
 * er5p5; a browser and ECM read a different host), or a user name or password
 * before the host (bead g1aw4; shown as you type since bead zq888). A stored
 * value that already has one is left alone until changed: the redacted read
 * shape a stored userinfo URL comes back as counts as unchanged.
 */
function baseUrlRefusal(typed: string, saved: string | null): string | null {
  if (typed === saved) return null;
  if (/[?#]/.test(typed)) return QUERY_OR_FRAGMENT_MESSAGE;
  if (typed.includes('\\')) return BACKSLASH_MESSAGE;
  if (hasUserinfo(typed)) return USERINFO_MESSAGE;
  return null;
}

/**
 * Which auth mode a stored target uses, read off its credential KEYS.
 *
 * The read shape masks credential VALUES to last-4 but leaves the keys intact,
 * so the shape of the dict is knowable even though its secrets are not — which
 * is exactly enough to reopen the form on the mode the operator chose.
 */
function authModeOf(target: api.SyncTarget): TargetForm['authMode'] {
  return 'api_key' in target.credentials ? 'api_key' : 'password';
}

/** The credentials dict the form would send for its current auth mode. */
function formCredentials(form: TargetForm): Record<string, string> {
  return form.authMode === 'api_key'
    ? { api_key: form.apiKey }
    : { username: form.username, password: form.password };
}

/**
 * The secrets a correction must carry because it moves the base URL (bead
 * ev1y8, the Settings page's rule from bead ivxuv).
 *
 * The backend keeps a stored secret that a request leaves out, so without the
 * secret a new base URL would have the next sync send the stored replica
 * credentials and Schedules Direct password to the new address. It refuses
 * that save (400); the form asks first. The comparison is the backend's
 * (`syncTargetBaseUrlChanged`): a trailing slash or the case of the scheme or
 * host is not a move; another path, host, port or userinfo is, because a
 * sync target sends every request to `base_url + path`. Stored credentials are judged by their keys,
 * because the read shape masks every value, so the form may ask where the
 * backend would not, never the other way round.
 */
function secretsForMovedBaseUrl(editing: api.SyncTarget | null, form: TargetForm) {
  const typed = form.baseUrl.trim();
  const moved = editing !== null && typed !== '' && syncTargetBaseUrlChanged(typed, editing.base_url);
  const credentialsComplete = Object.values(formCredentials(form)).every((v) => v !== '');
  return {
    moved,
    credentials: moved && Object.keys(editing.credentials).length > 0 && !credentialsComplete,
    sdPassword:
      moved &&
      editing.has_schedules_direct_password &&
      form.schedulesDirectPassword === '' &&
      !form.removeSdPassword,
    sdPasswordStored: moved && editing.has_schedules_direct_password,
  };
}

/** Operator words for the credentials of a target in `mode`. */
function credentialWords(mode: TargetForm['authMode']): string {
  return mode === 'api_key' ? 'API key' : 'username and password';
}

export function SyncTargetsCard() {
  const notifications = useNotifications();
  const [targets, setTargets] = useState<api.SyncTarget[]>([]);
  const [loading, setLoading] = useState(false);
  const [formOpen, setFormOpen] = useState(false);
  // The target being corrected, or null when the form is creating a new one.
  const [editing, setEditing] = useState<api.SyncTarget | null>(null);
  const [form, setForm] = useState<TargetForm>(EMPTY_FORM);
  const [saving, setSaving] = useState(false);
  // Target ids currently busy with a sync/preview/apply/toggle/delete op.
  // A SET, not a scalar: with per-target sync tasks (7ipq2.3) two targets can
  // legitimately be in flight at once, and a scalar marker let starting B
  // overwrite A's state — B finishing then re-enabled A's row mid-request, so
  // the next click hit the backend's per-target lock with an avoidable
  // ALREADY_RUNNING (PR #752 review).
  const [busyIds, setBusyIds] = useState<Set<number>>(new Set());

  // Functional updates throughout — two concurrent handlers must not clobber
  // each other's entry by writing a value derived from a stale render.
  const markBusy = useCallback((id: number) => {
    setBusyIds((prev) => {
      const next = new Set(prev);
      next.add(id);
      return next;
    });
  }, []);

  const clearBusy = useCallback((id: number) => {
    setBusyIds((prev) => {
      const next = new Set(prev);
      next.delete(id);
      return next;
    });
  }, []);
  // Targets that have a successful preview pending, so Apply is offered.
  const [previewedIds, setPreviewedIds] = useState<Set<number>>(new Set());
  // What each moved target's last successful preview said about its new
  // destination (bead lpx5d), shown in the Apply confirmation.
  const [pendingDestinations, setPendingDestinations] = useState<Map<number, PendingDestination>>(
    new Map(),
  );
  // The target awaiting a delete confirmation, and the one awaiting a typed
  // apply confirmation (the operator types the target's name).
  const [deletingTarget, setDeletingTarget] = useState<api.SyncTarget | null>(null);
  const [applyingTarget, setApplyingTarget] = useState<api.SyncTarget | null>(null);
  const { titleId: deleteTitleId, containerRef: deleteContainerRef } = useOwnedDialog(Boolean(deletingTarget));
  const deleteMessageId = useId();
  // What this instance cannot harvest and therefore has to be typed. Normally
  // nothing at all: the create form asks for a Schedules Direct password ONLY
  // when a `schedules_direct` EPG source exists here for it to be written onto.
  // Defaults to "nothing needed" so a failed probe hides the field rather than
  // showing a box the operator has no value for.
  const [credentialNeeds, setCredentialNeeds] =
    useState<api.SyncSourceCredentialNeeds | null>(null);
  const needsSdPassword = credentialNeeds?.needs_schedules_direct_password === true;

  const loadTargets = useCallback(async () => {
    setLoading(true);
    try {
      const list = await api.listSyncTargets();
      setTargets(list);
    } catch (err) {
      notifications.error(
        err instanceof Error ? err.message : 'Failed to load sync targets',
        'Cross-Instance Sync',
      );
    } finally {
      setLoading(false);
    }
  }, [notifications]);

  useEffect(() => {
    loadTargets();
  }, [loadTargets]);

  // Advisory, and deliberately silent on failure: not knowing whether a
  // Schedules Direct source exists must never block target creation, and the
  // consequence of being wrong is one EPG source keeping the password it
  // already has on the replica.
  useEffect(() => {
    let cancelled = false;
    // An ASYNC body with try/catch, not a `.catch()` on the promise, and the
    // difference is load-bearing: a throw that happens BEFORE a promise exists
    // (the call itself failing) escapes a `.catch()` chain entirely and takes
    // the render down. `loadTargets` above is shaped the same way for the same
    // reason.
    (async () => {
      try {
        const needs = await api.getSyncSourceCredentialNeeds();
        if (!cancelled) setCredentialNeeds(needs);
      } catch {
        if (!cancelled) setCredentialNeeds(null);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const closeForm = useCallback(() => {
    setForm(EMPTY_FORM);
    setEditing(null);
    setFormOpen(false);
  }, []);

  /**
   * Open the form on an existing target so its settings can be CORRECTED
   * (bead …-a3lby) instead of the target being deleted and rebuilt.
   *
   * Name, base URL and the insecure opt-out are prefilled from what is stored.
   * The credential inputs deliberately are NOT: what the read shape carries is
   * the last-4 MASK (`***user`), and putting that in the box invites the
   * operator to "keep" a value that is not the secret.
   */
  const handleEdit = useCallback((target: api.SyncTarget) => {
    setEditing(target);
    setForm({
      ...EMPTY_FORM,
      name: target.name,
      baseUrl: target.base_url,
      authMode: authModeOf(target),
      insecure: target.insecure,
    });
    setFormOpen(true);
  }, []);

  /**
   * Commit the form — a create when `editing` is null, a correction otherwise.
   *
   * TWO RULES CARRY THE BEAD, and both are about what the update does NOT say.
   *
   * 1. The payload names ONLY the fields this form edits. `PUT
   *    /api/sync-targets/{id}` is a partial update, so omitting `enabled`,
   *    `sync_logos` and `fuzzy_stream_matching` is what leaves the operator's
   *    kill-switch state and logo choice exactly where they set them. Naming
   *    any of them here would reintroduce, through the correction path, the
   *    silent reset that delete-and-recreate caused.
   *
   * 2. Credentials are ALL-OR-NOTHING. The backend REPLACES the stored dict
   *    rather than merging into it, and ECM cannot read the stored secret back
   *    to fill a gap, so a half-entry would blank the half left empty. Blank
   *    boxes therefore omit `credentials` entirely (the stored secret is
   *    untouched); a partial entry — or a change of auth MODE, which changes
   *    the dict's shape and so cannot carry the old secret over — is refused
   *    with the reason, not silently completed.
   */
  const handleSave = useCallback(async () => {
    if (!form.name.trim() || !form.baseUrl.trim() || saving) return;
    if (editing && busyIds.has(editing.id)) return;

    const credentials = formCredentials(form);
    const credentialsComplete = Object.values(credentials).every((v) => v !== '');
    const credentialsTouched = Object.values(credentials).some((v) => v !== '');

    const refusal = baseUrlRefusal(form.baseUrl.trim(), editing?.base_url ?? null);
    if (refusal) {
      notifications.error(refusal, 'Cross-Instance Sync');
      return;
    }

    if (editing) {
      const modeChanged = authModeOf(editing) !== form.authMode;
      if ((credentialsTouched || modeChanged) && !credentialsComplete) {
        notifications.error(
          form.authMode === 'api_key'
            ? 'Enter the API key in full. ECM cannot read the stored one back, so ' +
              'a partial entry would replace it rather than add to it.'
            : 'Enter the username AND password in full. ECM cannot read the stored ' +
              'ones back, so a partial entry would replace them rather than add to them.',
          'Cross-Instance Sync',
        );
        return;
      }
      const required = secretsForMovedBaseUrl(editing, form);
      const missing = [
        required.credentials &&
          `Enter the ${credentialWords(form.authMode)} again`,
        required.sdPassword &&
          'Enter the Schedules Direct password again, or remove the stored one',
      ].filter((message): message is string => Boolean(message));
      if (missing.length > 0) {
        notifications.error(
          `${missing.join('. ')}. The base URL changed, and ECM only sends the stored ` +
            'secrets to the stored address.',
          'Cross-Instance Sync',
        );
        return;
      }
    }

    setSaving(true);
    try {
      if (editing) {
        const payload: api.SyncTargetUpdateRequest = {
          name: form.name.trim(),
          base_url: form.baseUrl.trim(),
          insecure: form.insecure,
        };
        if (credentialsComplete) payload.credentials = credentials;
        // Omitted when blank, exactly like `credentials`: an empty box means
        // "leave the stored Schedules Direct password alone", never "clear it".
        // Removing it is its own control, which sends "" (bead ojpre).
        if (form.removeSdPassword) {
          payload.schedules_direct_password = '';
        } else if (form.schedulesDirectPassword !== '') {
          payload.schedules_direct_password = form.schedulesDirectPassword;
        }
        // Revoke before the request: even a failed response may follow a saved
        // edit. Covered by the preview/edit/save regressions in SyncTargetsCard.test.tsx.
        setPreviewedIds((prev) => {
          const next = new Set(prev);
          next.delete(editing.id);
          return next;
        });
        const saved = await api.updateSyncTarget(editing.id, payload);
        const updated = credentialsComplete
          ? `Updated sync target '${form.name.trim()}' — credentials replaced`
          : `Updated sync target '${form.name.trim()}'`;
        notifications.success(
          saved?.destination_unconfirmed && !editing.destination_unconfirmed
            ? `${updated}. It now points at ${hostOf(saved.base_url)}, and nothing is sent ` +
                'there until you run a preview and confirm Apply.'
            : updated,
          'Cross-Instance Sync',
        );
      } else {
        await api.createSyncTarget({
          name: form.name.trim(),
          base_url: form.baseUrl.trim(),
          credentials,
          insecure: form.insecure,
          ...(form.schedulesDirectPassword !== ''
            ? { schedules_direct_password: form.schedulesDirectPassword }
            : {}),
        });
        notifications.success(`Added sync target '${form.name.trim()}'`, 'Cross-Instance Sync');
      }
      closeForm();
      await loadTargets();
    } catch (err) {
      notifications.error(
        err instanceof Error
          ? err.message
          : editing
            ? 'Failed to update sync target'
            : 'Failed to add sync target',
        'Cross-Instance Sync',
      );
    } finally {
      setSaving(false);
    }
  }, [form, saving, editing, busyIds, notifications, loadTargets, closeForm]);

  const handleToggleEnabled = useCallback(
    async (target: api.SyncTarget) => {
      markBusy(target.id);
      try {
        await api.updateSyncTarget(target.id, { enabled: !target.enabled });
        notifications.success(
          `${target.name} ${target.enabled ? 'disabled' : 'enabled'}`,
          'Cross-Instance Sync',
        );
        await loadTargets();
      } catch (err) {
        notifications.error(
          err instanceof Error ? err.message : 'Failed to update sync target',
          'Cross-Instance Sync',
        );
      } finally {
        clearBusy(target.id);
      }
    },
    [notifications, loadTargets, markBusy, clearBusy],
  );

  /**
   * Per-target logo-replication opt-in (bead …-8gnik).
   *
   * `sync_logos` had no UI: enabling logo replication meant a raw
   * `PUT /api/sync-targets/{id}` or the MCP tool, and the operator guide said
   * so. This is that control.
   *
   * The DEFAULT is now ON (bead 2yq19). It was OFF because the logos importer
   * carries a streaming-upload cost ADR-013 S9 judged wrong to run every
   * interval — a COST decision, which the faithful-copy principle does not
   * overrule; what it does overrule is answering that cost with a replica that
   * has no artwork. The cost is answered by `logo_sync_interval_hours` (default
   * 24h) instead. The create path still never SETS the field: it omits it and
   * takes the backend default, so this toggle remains the only explicit
   * operator choice in either direction.
   *
   * Unlike preview/apply this is not gated on `enabled`: it is configuration,
   * and an operator should be able to set it on a target whose kill switch is
   * currently off, ready for when they turn it back on.
   */
  const handleToggleLogos = useCallback(
    async (target: api.SyncTarget) => {
      markBusy(target.id);
      try {
        await api.updateSyncTarget(target.id, { sync_logos: !target.sync_logos });
        notifications.success(
          target.sync_logos
            ? `Logo replication off for ${target.name}`
            : `Logo replication on for ${target.name} — logos replicate on the next apply`,
          'Cross-Instance Sync',
        );
        await loadTargets();
      } catch (err) {
        notifications.error(
          err instanceof Error ? err.message : 'Failed to update logo replication',
          'Cross-Instance Sync',
        );
      } finally {
        clearBusy(target.id);
      }
    },
    [notifications, loadTargets, markBusy, clearBusy],
  );

  const handleDelete = useCallback(
    async (target: api.SyncTarget) => {
      setDeletingTarget(null);
      markBusy(target.id);
      try {
        await api.deleteSyncTarget(target.id);
        notifications.success(`Deleted sync target '${target.name}'`, 'Cross-Instance Sync');
        setPreviewedIds((prev) => {
          const next = new Set(prev);
          next.delete(target.id);
          return next;
        });
        await loadTargets();
      } catch (err) {
        notifications.error(
          err instanceof Error ? err.message : 'Failed to delete sync target',
          'Cross-Instance Sync',
        );
      } finally {
        clearBusy(target.id);
      }
    },
    [notifications, loadTargets, markBusy, clearBusy],
  );

  const handlePreview = useCallback(
    async (target: api.SyncTarget) => {
      setPreviewedIds((prev) => {
        const next = new Set(prev);
        next.delete(target.id);
        return next;
      });
      markBusy(target.id);
      try {
        // Per-target task id (7ipq2.3 / ADR-013 S6): each target owns
        // `dbas_sync_<id>`, so two targets can sync concurrently while the
        // engine still refuses a second run against the SAME target.
        // sync_target_id stays in the payload as a self-documenting
        // cross-check — the backend hard-fails on a mismatch.
        const result = await api.runTask(`dbas_sync_${target.id}`, undefined, {
          sync_target_id: target.id,
          confirm_apply: false,
        });
        if (result.success) {
          setPreviewedIds((prev) => new Set(prev).add(target.id));
          const pending = pendingDestinationOf(result.details);
          setPendingDestinations((prev) => {
            const next = new Map(prev);
            if (pending) next.set(target.id, pending);
            else next.delete(target.id);
            return next;
          });
          notifications.success(
            result.message || `Preview complete for ${target.name} — review, then Apply.`,
            'Sync Preview (dry run)',
          );
        } else {
          // `message` before `error`: `message` is the backend's operator-facing
          // sentence ("could not read the destination it describes — …"), while
          // `error` is a machine code (SYNC_DESTINATION_UNREADABLE). Showing the
          // code first told an operator that something failed without telling
          // them what, which is half of what a false-green instrument costs.
          notifications.error(
            result.message || result.error || 'Preview failed',
            'Sync Preview (dry run)',
          );
        }
      } catch (err) {
        notifications.error(
          err instanceof Error ? err.message : 'Preview failed',
          'Sync Preview (dry run)',
        );
      } finally {
        clearBusy(target.id);
      }
    },
    [notifications, markBusy, clearBusy],
  );

  const handleApply = useCallback(
    async (target: api.SyncTarget) => {
      setApplyingTarget(null);
      markBusy(target.id);
      try {
        // A moved target refuses every apply that does not confirm its new
        // destination (bead lpx5d). The version is the one the preview
        // described, so a move saved since then is refused, not confirmed.
        const pending = pendingDestinations.get(target.id);
        const result = await api.runTask(`dbas_sync_${target.id}`, undefined, {
          sync_target_id: target.id,
          confirm_apply: true,
          ...(target.destination_unconfirmed
            ? {
                confirm_destination_version:
                  pending?.credentialVersion ?? target.credential_version,
              }
            : {}),
        });
        if (result.success) {
          notifications.success(
            result.message || `Sync applied to ${target.name}`,
            'Cross-Instance Sync',
          );
          setPreviewedIds((prev) => {
            const next = new Set(prev);
            next.delete(target.id);
            return next;
          });
          await loadTargets();
        } else {
          notifications.error(
            // Sentence before code — see the preview branch above.
            result.message || result.error || 'Apply failed',
            'Cross-Instance Sync',
          );
        }
      } catch (err) {
        notifications.error(
          err instanceof Error ? err.message : 'Apply failed',
          'Cross-Instance Sync',
        );
      } finally {
        clearBusy(target.id);
      }
    },
    [notifications, loadTargets, markBusy, clearBusy, pendingDestinations],
  );

  const updateForm = <K extends keyof TargetForm>(key: K, value: TargetForm[K]) =>
    setForm((prev) => ({ ...prev, [key]: value }));
  const required = secretsForMovedBaseUrl(editing, form);
  const sdPasswordStored = editing?.has_schedules_direct_password === true;
  const baseUrlProblem = baseUrlRefusal(form.baseUrl.trim(), editing?.base_url ?? null);
  const credentialsRequiredHint = required.credentials && (
    <p className="field-error" role="alert" data-testid="stc-credentials-required-hint">
      The base URL changed, so enter the {credentialWords(form.authMode)} again. ECM only sends
      the stored credentials to the stored address.
    </p>
  );

  return (
    <div className="backup-card sync-targets-card">
      <div className="backup-card-header">
        <span className="material-icons">sync_alt</span>
        <h3>Cross-Instance Sync</h3>
      </div>
      <p className="backup-card-description">
        Push this instance&apos;s configuration to one or more remote Dispatcharr instances. Use this
        to keep a replica in step with your primary install.
      </p>

      <div className="stc-warning stc-warning-oneway">
        <span className="material-icons">warning</span>
        <span>
          <strong>One-way sync.</strong> B is a <strong>managed replica</strong> — edits on B are
          overwritten by A on the next apply. Do not edit B directly and expect it to stick.
        </span>
      </div>

      <div className="stc-warning stc-warning-creds" data-testid="stc-credentials-banner">
        <span className="material-icons">key</span>
        <span>
          <strong>Provider credentials are sent on every sync.</strong> B receives this
          instance&apos;s real provider username, password and stream addresses, so it
          authenticates and serves without you re-typing anything, and a password change here
          reaches B on its next scheduled sync. Turning certificate checking off for a target
          sends them in clear, every cycle.
        </span>
      </div>

      {loading ? (
        <div className="backup-loading">
          <span className="material-icons spinning">sync</span>
          Loading sync targets...
        </div>
      ) : targets.length === 0 ? (
        <div className="stc-empty">No sync targets configured yet.</div>
      ) : (
        <div className="stc-target-list">
          {targets.map((target) => {
            const kind = outcomeKind(target.last_outcome);
            const busy = busyIds.has(target.id) || (saving && editing?.id === target.id);
            const previewed = previewedIds.has(target.id);
            return (
              <div
                key={target.id}
                className={`stc-target-row${target.enabled ? '' : ' is-disabled'}`}
                data-testid={`sync-target-row-${target.id}`}
              >
                <div className="stc-target-main">
                  <div className="stc-target-name">{target.name}</div>
                  <div className="stc-target-url">{target.base_url}</div>
                  <div className="stc-target-status">
                    <span
                      className={`stc-badge stc-badge-${kind}`}
                      data-testid={`sync-target-status-${target.id}`}
                    >
                      {outcomeLabel(kind, target.last_outcome)}
                    </span>
                    {target.insecure && (
                      <span
                        className="stc-badge stc-badge-insecure"
                        data-testid={`sync-target-insecure-${target.id}`}
                        title="Certificate checking is turned off for this target, and every sync sends your provider credentials to it in clear. Only do this on a trusted instance with a self-signed certificate."
                      >
                        <span className="material-icons" aria-hidden="true">
                          gpp_maybe
                        </span>
                        Certificate check off
                      </span>
                    )}
                    {target.has_schedules_direct_password && (
                      <span
                        className="stc-badge stc-badge-sd"
                        data-testid={`sync-target-sd-password-${target.id}`}
                        title="A Schedules Direct password is stored for this target and is re-sent on every sync. Every other provider credential is read from this instance and needs no input."
                      >
                        <span className="material-icons" aria-hidden="true">
                          vpn_key
                        </span>
                        Schedules Direct password stored
                      </span>
                    )}
                    <span className="stc-last-synced">
                      Last synced: {formatTimestamp(target.last_full_sync_at)}
                    </span>
                  </div>
                  {target.destination_unconfirmed && (
                    <p className="stc-move-pending" data-testid={`sync-target-move-pending-${target.id}`}>
                      <span className="material-icons" aria-hidden="true">
                        pending
                      </span>
                      <span>
                        This target now points at <strong>{hostOf(target.base_url)}</strong>.
                        Nothing is sent there, provider credentials included, until you run a
                        preview and confirm Apply.
                      </span>
                    </p>
                  )}
                </div>

                <div className="stc-target-actions">
                  <button
                    type="button"
                    className={`stc-toggle${target.enabled ? ' is-on' : ''}`}
                    aria-pressed={target.enabled}
                    title={target.enabled ? 'Disable (kill switch)' : 'Enable'}
                    disabled={busy}
                    data-testid={`sync-target-toggle-${target.id}`}
                    onClick={() => handleToggleEnabled(target)}
                  >
                    <span className="material-icons" aria-hidden="true">
                      {target.enabled ? 'toggle_on' : 'toggle_off'}
                    </span>
                    {target.enabled ? 'Enabled' : 'Disabled'}
                  </button>

                  <button
                    type="button"
                    className={`stc-toggle stc-logos-toggle${target.sync_logos ? ' is-on' : ''}`}
                    aria-pressed={target.sync_logos}
                    title={
                      target.sync_logos
                        ? 'Logo replication is on — A\u2019s logos are copied to B on each apply. Click to turn off.'
                        : 'Logo replication is off — B keeps its own logos and channels there have no artwork. Click to turn on.'
                    }
                    disabled={busy}
                    data-testid={`sync-target-logos-${target.id}`}
                    onClick={() => handleToggleLogos(target)}
                  >
                    <span className="material-icons" aria-hidden="true">
                      {target.sync_logos ? 'image' : 'hide_image'}
                    </span>
                    {target.sync_logos ? 'Logos on' : 'Logos off'}
                  </button>

                  <button
                    type="button"
                    className="btn-secondary stc-action-btn"
                    disabled={busy || !target.enabled}
                    title="Dry-run preview (no changes applied)"
                    data-testid={`sync-target-preview-${target.id}`}
                    onClick={() => handlePreview(target)}
                  >
                    <span className="material-icons" aria-hidden="true">{busy ? 'hourglass_empty' : 'visibility'}</span>
                    Sync now (preview)
                  </button>

                  {previewed && (
                    <button
                      type="button"
                      className="btn-primary stc-action-btn stc-apply-btn"
                      disabled={busy || !target.enabled}
                      title="Apply — overwrites B with A (source-wins)"
                      data-testid={`sync-target-apply-${target.id}`}
                      onClick={() => setApplyingTarget(target)}
                    >
                      <span className="material-icons" aria-hidden="true">publish</span>
                      Apply
                    </button>
                  )}

                  <button
                    type="button"
                    className="btn-secondary stc-action-btn"
                    disabled={busy}
                    title="Edit — correct the name, base URL, credentials or certificate setting"
                    data-testid={`sync-target-edit-${target.id}`}
                    onClick={() => handleEdit(target)}
                    aria-label="Edit sync target"
                  >
                    <span className="material-icons" aria-hidden="true">edit</span>
                  </button>

                  <button
                    type="button"
                    className="btn-secondary stc-action-btn stc-delete-btn"
                    disabled={busy}
                    title="Delete sync target"
                    data-testid={`sync-target-delete-${target.id}`}
                    onClick={() => setDeletingTarget(target)}
                    aria-label="Delete sync target"
                  >
                    <span className="material-icons" aria-hidden="true">delete</span>
                  </button>
                </div>
              </div>
            );
          })}
        </div>
      )}

      {formOpen ? (
        <div className="stc-add-form">
          <div className="stc-form-title">
            {editing ? `Edit '${editing.name}'` : 'New sync target'}
          </div>

          <div className="stc-field">
            <label htmlFor="stc-name">Name</label>
            <input
              id="stc-name"
              type="text"
              value={form.name}
              disabled={saving}
              onChange={(e) => updateForm('name', e.target.value)}
              placeholder="e.g. Living Room B"
            />
          </div>

          <div className="stc-field">
            <label htmlFor="stc-base-url">Base URL</label>
            <input
              id="stc-base-url"
              type="text"
              value={form.baseUrl}
              disabled={saving}
              onChange={(e) => updateForm('baseUrl', e.target.value)}
              placeholder="https://dispatcharr-b.example.com"
            />
            {baseUrlProblem && (
              <p className="field-error" role="alert" data-testid="stc-base-url-query-hint">
                {baseUrlProblem}
              </p>
            )}
          </div>

          {editing && (
            <p className="form-hint" data-testid="stc-credentials-hint">
              Leave the credential boxes blank to keep the stored credentials. To
              change them, enter them <strong>in full</strong> — ECM cannot read the
              stored secret back, so a partial entry replaces what is there rather
              than adding to it.
            </p>
          )}

          <div className="stc-field">
            <label htmlFor="stc-auth-mode">Authentication</label>
            <select
              id="stc-auth-mode"
              value={form.authMode}
              disabled={saving}
              onChange={(e) => updateForm('authMode', e.target.value as TargetForm['authMode'])}
            >
              <option value="password">Username &amp; password</option>
              <option value="api_key">API key</option>
            </select>
          </div>

          {form.authMode === 'password' ? (
            <>
              <div className="stc-field">
                <label htmlFor="stc-username">Username</label>
                <input
                  id="stc-username"
                  type="text"
                  autoComplete="off"
                  value={form.username}
                  disabled={saving}
                  onChange={(e) => updateForm('username', e.target.value)}
                />
              </div>
              <div className="stc-field">
                <label htmlFor="stc-password">Password</label>
                <input
                  id="stc-password"
                  type="password"
                  autoComplete="new-password"
                  value={form.password}
                  disabled={saving}
                  onChange={(e) => updateForm('password', e.target.value)}
                />
                {credentialsRequiredHint}
              </div>
            </>
          ) : (
            <div className="stc-field">
              <label htmlFor="stc-api-key">API key</label>
              <input
                id="stc-api-key"
                type="password"
                autoComplete="new-password"
                value={form.apiKey}
                disabled={saving}
                onChange={(e) => updateForm('apiKey', e.target.value)}
              />
              {credentialsRequiredHint}
            </div>
          )}

          {(needsSdPassword || sdPasswordStored) && (
            <div className="stc-field" data-testid="stc-sd-password-field">
              <label htmlFor="stc-sd-password">Schedules Direct password</label>
              <input
                id="stc-sd-password"
                type="password"
                autoComplete="new-password"
                value={form.schedulesDirectPassword}
                disabled={saving || form.removeSdPassword}
                onChange={(e) => updateForm('schedulesDirectPassword', e.target.value)}
              />
              <p className="form-hint" data-testid="stc-sd-password-hint">
                The only credential you have to type. Dispatcharr never returns a Schedules
                Direct password, so there is nothing on this instance to read — every other
                provider credential is copied to B automatically. Enter it once and it is
                re-sent on every sync.
                {sdPasswordStored && !required.sdPasswordStored && !form.removeSdPassword &&
                  ' Leave blank to keep the stored one.'}
              </p>
              {sdPasswordStored && (
                <label className="stc-checkbox">
                  <input
                    type="checkbox"
                    checked={form.removeSdPassword}
                    disabled={saving}
                    data-testid="stc-sd-password-remove"
                    onChange={(e) => {
                      const remove = e.target.checked;
                      setForm((prev) => ({
                        ...prev,
                        removeSdPassword: remove,
                        schedulesDirectPassword: remove ? '' : prev.schedulesDirectPassword,
                      }));
                    }}
                  />
                  <span>Remove the stored Schedules Direct password</span>
                </label>
              )}
              {required.sdPassword && (
                <p className="field-error" role="alert" data-testid="stc-sd-password-required-hint">
                  The base URL changed, so enter the Schedules Direct password again, or remove
                  the stored one. ECM only sends the stored password to the stored address.
                </p>
              )}
            </div>
          )}

          <label className="stc-checkbox">
            <input
              type="checkbox"
              checked={form.insecure}
              disabled={saving}
              onChange={(e) => updateForm('insecure', e.target.checked)}
            />
            <span>
              <strong>Allow insecure TLS.</strong> Skip certificate verification when connecting to
              B. Every sync sends your provider credentials to B, so with this on they cross in
              clear on every cycle. Only use it for a trusted instance with a self-signed
              certificate.
            </span>
          </label>

          <div className="stc-add-actions">
            <button
              type="button"
              className="btn-primary"
              disabled={
                saving || !form.name.trim() || !form.baseUrl.trim() ||
                (editing !== null && busyIds.has(editing.id))
              }
              onClick={handleSave}
            >
              <span className="material-icons" aria-hidden="true">
                {saving ? 'hourglass_empty' : editing ? 'save' : 'add'}
              </span>
              {editing ? 'Save changes' : 'Create target'}
            </button>
            <button type="button" className="btn-secondary" disabled={saving} onClick={closeForm}>
              Cancel
            </button>
          </div>
        </div>
      ) : (
        <button
          type="button"
          className="btn-secondary stc-add-toggle"
          onClick={() => {
            setEditing(null);
            setForm(EMPTY_FORM);
            setFormOpen(true);
          }}
        >
          <span className="material-icons" aria-hidden="true">add</span>
          Add sync target
        </button>
      )}

      {deletingTarget && (
        <ModalOverlay
          onClose={() => setDeletingTarget(null)}
          role="dialog"
          aria-modal="true"
          aria-labelledby={deleteTitleId}
          aria-describedby={deleteMessageId}
        >
          <div className="modal-container modal-sm sync-target-delete-confirm" ref={deleteContainerRef}>
            <div className="modal-header"><h3 id={deleteTitleId}>Delete Sync Target</h3></div>
            <div className="modal-body">
              <p id={deleteMessageId}>
                Delete sync target <strong>{deletingTarget.name}</strong>? ECM stops syncing to it
                and removes its saved address and credentials. This does not undo configuration
                already pushed to {deletingTarget.name}: that stays on the remote instance.
              </p>
            </div>
            <div className="modal-footer">
              <button className="modal-btn modal-btn-secondary" onClick={() => setDeletingTarget(null)}>
                Cancel
              </button>
              <button className="modal-btn modal-btn-danger" onClick={() => handleDelete(deletingTarget)}>
                Delete sync target
              </button>
            </div>
          </div>
        </ModalOverlay>
      )}

      {applyingTarget && (
        <TypeToConfirmDialog
          title="Apply Sync"
          message={
            <>
              This overwrites the configuration on <strong>{applyingTarget.name}</strong> with this
              instance&apos;s (source wins). Edits made directly on {applyingTarget.name} are lost.
              Your provider credentials are sent to it so it can serve streams: they leave this
              instance when you confirm.
              {applyingTarget.destination_unconfirmed && (
                <MovedDestinationNotice
                  target={applyingTarget}
                  pending={pendingDestinations.get(applyingTarget.id) ?? null}
                />
              )}
            </>
          }
          confirmText={applyingTarget.name}
          confirmLabel="Apply sync"
          onCancel={() => setApplyingTarget(null)}
          onConfirm={() => handleApply(applyingTarget)}
        />
      )}
    </div>
  );
}

/**
 * The part of the Apply confirmation a moved target adds (bead lpx5d): where
 * the provider credentials go, and whose, by host and provider name.
 */
function MovedDestinationNotice({
  target,
  pending,
}: {
  target: api.SyncTarget;
  pending: PendingDestination | null;
}) {
  const host = pending?.host ?? hostOf(target.base_url);
  let sent: string;
  if (!pending) sent = 'the provider credentials listed in the preview';
  else if (pending.providers.length === 0) sent = 'no provider credentials';
  else sent = `the provider credentials for ${pending.providers.join(', ')}`;
  const schedules = pending?.schedules ?? [];
  const shown = schedules.map((name) => `'${name}'`).join(', ');
  let rebound = '';
  if (schedules.length === 1) rebound = ` The scheduled sync ${shown} applies to ${host} again.`;
  else if (schedules.length > 1) rebound = ` The scheduled syncs ${shown} apply to ${host} again.`;
  return (
    <>
      {' '}
      <strong>{target.name}</strong> now points at <strong>{host}</strong>, and nothing has been
      sent there yet. Confirming sends {sent} to {host}.{rebound}
    </>
  );
}
