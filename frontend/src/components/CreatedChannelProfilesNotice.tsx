import { useEffect, useRef, useState } from 'react';
import type { FocusEvent } from 'react';
import type { ChannelProfile } from '../types';
import type { CreatedChannelProfileIntent } from '../services/createdChannelProfiles';
import './CreatedChannelProfilesNotice.css';

interface CreatedChannelProfilesNoticeProps {
  pending: Array<CreatedChannelProfileIntent & { binding?: string; missingProfiles?: number[]; scopeUnavailable?: boolean }>;
  busy: boolean;
  unknown: boolean;
  storageUnavailable: boolean;
  profiles: ChannelProfile[];
  onRetry: () => void;
  onDismiss: () => void;
  retryUnavailable?: boolean;
}

// Operator-facing text names things; a profile ECM cannot name is described in
// words, never by its id number (bead enhancedchannelmanager-qths6).
const unreadableProfiles = (count: number) =>
  count === 1 ? 'a profile whose name ECM could not read' : `${count} profiles whose names ECM could not read`;
/** Known profile names first, then one count phrase for the ones ECM cannot name. */
const profileList = (ids: number[], profiles: { id: number; name: string }[]) => {
  const names = ids.flatMap(id => profiles.find(profile => profile.id === id)?.name || []);
  const unreadable = ids.length - names.length;
  return (unreadable > 0 ? [...names, unreadableProfiles(unreadable)] : names).join(', ');
};
const channels = (count: number) => `${count} created channel${count === 1 ? '' : 's'}`;

/** What the notice last saw, so a transition can be announced (bead 0m06f.3.4.4). */
interface Tracked {
  count: number;
  busy: boolean;
  announcement: string;
  /** Where focus should go after this transition, if the user was in the notice. */
  focusTarget: 'main' | 'retry' | null;
  /** Bumped per transition so the focus effect runs once per outcome. */
  seq: number;
}

export function CreatedChannelProfilesNotice({
  pending, busy, unknown, storageUnavailable, profiles, onRetry, onDismiss, retryUnavailable = false,
}: CreatedChannelProfilesNoticeProps) {
  const [lastAction, setLastAction] = useState<'retry' | 'discard' | null>(null);
  const [tracked, setTracked] = useState<Tracked>({
    count: pending.length, busy, announcement: '', focusTarget: null, seq: 0,
  });
  // Whether keyboard focus was inside the notice when it last changed. Only
  // then is focus moved: a notice that clears in the background must not
  // pull the user away from where they are.
  const focusWithin = useRef(false);
  const retryButton = useRef<HTMLButtonElement>(null);

  // Derive the announcement from the transition during render (React's
  // "adjust state when props change" pattern) rather than in an effect.
  if (tracked.count !== pending.length || tracked.busy !== busy) {
    let announcement = tracked.announcement;
    let focusTarget: Tracked['focusTarget'] = null;
    if (pending.length === 0 && tracked.count > 0) {
      announcement = lastAction === 'discard'
        ? 'Saved profile intent discarded. Profile visibility was not changed.'
        : `Profile assignments resolved for ${channels(tracked.count)}.`;
      focusTarget = 'main';
    } else if (tracked.busy && !busy && pending.length > 0) {
      announcement = `Profile assignments still unresolved for ${channels(pending.length)}.`;
      focusTarget = 'retry';
    } else if (tracked.count === 0 && pending.length > 0) {
      // The section is a plain region, so the notice appearing is announced
      // here rather than by an alert role on the section.
      // Worded differently from the visible heading so the two are not
      // duplicate text in the page.
      announcement = `${channels(pending.length)} ${pending.length === 1 ? 'has' : 'have'} unresolved profile assignments.`;
    } else if (!tracked.busy && busy) {
      // A live region speaks only when its text changes. Clearing it as a
      // retry starts lets an identical outcome be announced again (review S3).
      announcement = '';
    }
    setTracked({ count: pending.length, busy, announcement, focusTarget, seq: tracked.seq + 1 });
  }

  useEffect(() => {
    if (!tracked.focusTarget || !focusWithin.current) return;
    // Act only when focus has actually been lost (the focused control was
    // removed or disabled); a user who moved on keeps their place.
    const lost = !document.activeElement || document.activeElement === document.body;
    if (!lost) return;
    if (tracked.focusTarget === 'retry' && retryButton.current && !retryButton.current.disabled) {
      retryButton.current.focus();
      return;
    }
    if (tracked.focusTarget === 'main') {
      focusWithin.current = false;
      // The page's main landmark, the skip link's target: the notice sat at
      // its top, so this is where the user already was.
      document.getElementById('main-content')?.focus();
    }
  }, [tracked.seq, tracked.focusTarget]);

  const onBlur = (event: FocusEvent<HTMLElement>) => {
    // A null relatedTarget is focus going nowhere (the control was removed or
    // disabled), which is exactly the case the handoff exists for.
    const next = event.relatedTarget as Node | null;
    if (next && !event.currentTarget.contains(next)) focusWithin.current = false;
  };

  // The live region renders whether or not the notice does, so the outcome
  // can be announced after the notice itself is gone.
  const announcer = <div className="created-channel-profiles-announcer sr-only" role="status">{tracked.announcement}</div>;
  if (pending.length === 0) return announcer;
  return <>
    {announcer}
    {/* A fixed, labelled region rather than a role that flips between
        status and alert: the flip re-announced the whole notice on top of
        the announcer's outcome (review S3 on bead 0m06f.3.4.4). */}
    <section
      className="created-channel-profiles-notice"
      role="region"
      aria-label="Profile assignments"
      onFocus={() => { focusWithin.current = true; }}
      onBlur={onBlur}
    >
      <div>
        <strong>{busy ? 'Checking profile assignments' : 'Profile assignments unresolved'} — {pending.length} created channel{pending.length === 1 ? '' : 's'}</strong>
        <p>The channels are already created. Retrying checks and updates profile visibility only; it does not create channels again.</p>
        {unknown && pending.some(intent => !intent.scopeUnavailable) &&
          <p>Profile visibility could not be verified. The requested assignments are retained.</p>}
        {pending.some(intent => intent.scopeUnavailable) && <p>
          Retry with the original ECM sign-in and Dispatcharr connection, or set visibility manually.
        </p>}
        {pending.some(intent => intent.missingProfiles?.length) && <p>
          Some requested profiles are missing. Restore the original profile IDs or set visibility manually for the affected channels below.
        </p>}
        {storageUnavailable && <p>Retry details could not be saved in this tab. Keep this page open until the assignments are resolved.</p>}
        {retryUnavailable && <p>Finish the current Edit Mode session before retrying profile assignments.</p>}
        <details>
          <summary>Review requested profile assignments</summary>
          <ul>{pending.map(intent => <li key={`${intent.binding ?? ''}:${intent.channelId}`}>
            {intent.channelName?.trim() || 'a channel with no name'}: {intent.profileIds.length === 0 ? 'No profiles' :
              profileList(intent.profileIds, profiles)}
            {!!intent.missingProfiles?.length && ` — missing ${unreadableProfiles(intent.missingProfiles.length)}`}
          </li>)}</ul>
        </details>
      </div>
      <button ref={retryButton} className="btn-secondary" disabled={busy || retryUnavailable} onClick={() => {
        setLastAction('retry');
        onRetry();
      }}>Retry profile assignments</button>
      <button className="btn-secondary" disabled={busy} onClick={() => {
        if (window.confirm('Forget these requested profile assignments? This does not change profile visibility or delete channels.')) {
          setLastAction('discard');
          onDismiss();
        }
      }}>Discard saved profile intent</button>
    </section>
  </>;
}
