import { act, fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import type { ComponentProps } from 'react';
import { CreatedChannelProfilesNotice } from './CreatedChannelProfilesNotice';

it('names unresolved profile intent and offers a membership-only retry', () => {
  const retry = vi.fn();
  render(<CreatedChannelProfilesNotice pending={[{ channelId: 50000, channelName: 'Kids Cartoons', profileIds: [6] }]}
    busy={false} unknown storageUnavailable={false} profiles={[{ id: 6, name: 'Kids', channels: [] }]} onRetry={retry} onDismiss={vi.fn()} />);
  // A fixed, non-live region (review S3 on bead 0m06f.3.4.4): the announcer
  // below speaks the outcomes, so the section itself must not re-announce.
  expect(screen.getByRole('region', { name: 'Profile assignments' })).toHaveTextContent('Profile assignments unresolved');
  expect(screen.getByText(/The channels are already created/)).toBeInTheDocument();
  expect(screen.getByText('Kids Cartoons: Kids')).toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Retry profile assignments' }));
  expect(retry).toHaveBeenCalledOnce();
});

it('disables retry while busy and reports unavailable tab storage', () => {
  render(<CreatedChannelProfilesNotice pending={[{ channelId: 50000, profileIds: [] }]}
    busy unknown={false} storageUnavailable profiles={[]} onRetry={vi.fn()} onDismiss={vi.fn()} />);
  expect(screen.getByRole('button', { name: 'Retry profile assignments' })).toBeDisabled();
  expect(screen.getByText(/Keep this page open/)).toBeInTheDocument();
  expect(screen.getByText('a channel with no name: No profiles')).toBeInTheDocument();
});

it('requires explicit confirmation before discarding saved intent', () => {
  const dismiss = vi.fn();
  const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false);
  render(<CreatedChannelProfilesNotice pending={[{ channelId: 50000, profileIds: [] }]}
    busy={false} unknown storageUnavailable={false} profiles={[]} onRetry={vi.fn()} onDismiss={dismiss} />);
  fireEvent.click(screen.getByRole('button', { name: 'Discard saved profile intent' }));
  expect(dismiss).not.toHaveBeenCalled();
  confirm.mockReturnValue(true);
  fireEvent.click(screen.getByRole('button', { name: 'Discard saved profile intent' }));
  expect(dismiss).toHaveBeenCalledOnce();
  confirm.mockRestore();
});

it('does not offer immediate profile writes underneath a new Edit Mode session', () => {
  render(<CreatedChannelProfilesNotice pending={[{ channelId: 50000, profileIds: [6] }]}
    busy={false} unknown storageUnavailable={false} profiles={[]} onRetry={vi.fn()} onDismiss={vi.fn()} retryUnavailable />);
  expect(screen.getByRole('button', { name: 'Retry profile assignments' })).toBeDisabled();
  expect(screen.getByText(/Finish the current Edit Mode session/)).toBeInTheDocument();
});

// Bead enhancedchannelmanager-0m06f.3.4.4: when the notice goes away after a
// retry or a discard, the keyboard user must not be dropped on <body>, and the
// outcome must be announced by a live region that outlives the notice.
describe('focus handoff and completion announcement', () => {
  type Props = ComponentProps<typeof CreatedChannelProfilesNotice>;
  const ONE = [{ channelId: 50000, profileIds: [6] }];
  const base: Props = {
    pending: ONE, busy: false, unknown: false, storageUnavailable: false,
    profiles: [{ id: 6, name: 'Kids', channels: [] }], onRetry: vi.fn(), onDismiss: vi.fn(),
  };

  function setup() {
    const view = render(<main id="main-content" tabIndex={-1}><CreatedChannelProfilesNotice {...base} /></main>);
    const update = (props: Partial<Props>) => view.rerender(
      <main id="main-content" tabIndex={-1}><CreatedChannelProfilesNotice {...base} {...props} /></main>,
    );
    const liveRegion = () => document.querySelector('.created-channel-profiles-announcer') as HTMLElement;
    return { update, liveRegion };
  }

  it('moves focus to the main content and announces success when a retry resolves everything', () => {
    const { update, liveRegion } = setup();
    const retry = screen.getByRole('button', { name: 'Retry profile assignments' });
    retry.focus();
    fireEvent.click(retry);
    update({ busy: true });
    act(() => update({ busy: false, pending: [] }));

    expect(screen.queryByRole('button', { name: 'Retry profile assignments' })).not.toBeInTheDocument();
    expect(document.activeElement).toBe(document.getElementById('main-content'));
    expect(liveRegion()).toHaveAttribute('role', 'status');
    expect(liveRegion()).toHaveTextContent('Profile assignments resolved for 1 created channel.');
  });

  it('moves focus to the main content and announces a confirmed discard', () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true);
    const { update, liveRegion } = setup();
    const discard = screen.getByRole('button', { name: 'Discard saved profile intent' });
    discard.focus();
    fireEvent.click(discard);
    act(() => update({ pending: [] }));

    expect(document.activeElement).toBe(document.getElementById('main-content'));
    expect(liveRegion()).toHaveTextContent('Saved profile intent discarded. Profile visibility was not changed.');
    confirm.mockRestore();
  });

  it('announces what is still unresolved and keeps focus on Retry when a retry only partly resolves', () => {
    const { update, liveRegion } = setup();
    const two = [...ONE, { channelId: 50001, profileIds: [6] }];
    update({ pending: two });
    const retry = screen.getByRole('button', { name: 'Retry profile assignments' });
    retry.focus();
    fireEvent.click(retry);
    update({ pending: two, busy: true });
    // A disabled button can lose focus to <body> while the retry runs.
    retry.blur();
    act(() => update({ pending: [two[1]], busy: false }));

    expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Retry profile assignments' }));
    expect(liveRegion()).toHaveTextContent('Profile assignments still unresolved for 1 created channel.');
  });

  // Review S3: a live region only speaks when its text changes, so the same
  // outcome twice in a row must pass through '' to be announced again.
  it('announces a repeat outcome: two retries that leave the same work unresolved both announce', () => {
    const { update, liveRegion } = setup();
    const two = [...ONE, { channelId: 50001, profileIds: [6] }];
    update({ pending: two });
    const message = 'Profile assignments still unresolved for 2 created channels.';

    update({ pending: two, busy: true });
    act(() => update({ pending: two, busy: false }));
    expect(liveRegion()).toHaveTextContent(message);

    update({ pending: two, busy: true });
    expect(liveRegion().textContent).toBe('');
    act(() => update({ pending: two, busy: false }));
    expect(liveRegion()).toHaveTextContent(message);
  });

  it('keeps the section role fixed while a retry runs, so its content is not re-announced', () => {
    const { update } = setup();
    const section = document.querySelector('.created-channel-profiles-notice') as HTMLElement;
    const role = section.getAttribute('role');

    update({ busy: true });
    expect(section.getAttribute('role')).toBe(role);
    update({ busy: false });
    expect(section.getAttribute('role')).toBe(role);
    expect(role).toBe('region');
    expect(section).not.toHaveAttribute('aria-live');
  });

  it('announces the notice when it first appears', () => {
    const { update, liveRegion } = setup();
    update({ pending: [] });
    act(() => update({ pending: ONE }));
    expect(liveRegion()).toHaveTextContent('1 created channel has unresolved profile assignments.');
  });

  it('does not take focus when the notice clears without the user having been in it', () => {
    const outside = document.createElement('button');
    document.body.appendChild(outside);
    const { update, liveRegion } = setup();
    outside.focus();
    act(() => update({ pending: [] }));

    expect(document.activeElement).toBe(outside);
    expect(liveRegion()).toHaveTextContent('Profile assignments resolved for 1 created channel.');
    outside.remove();
  });
});

it('names missing profiles in words instead of showing profile id numbers', () => {
  render(<CreatedChannelProfilesNotice
    pending={[{ channelId: 50000, profileIds: [99], missingProfiles: [99] }]}
    busy={false} unknown={false} storageUnavailable={false} profiles={[]}
    onRetry={vi.fn()} onDismiss={vi.fn()} />);
  const item = screen.getByText(/^a channel with no name:/);
  expect(item).toHaveTextContent('a profile whose name ECM could not read — missing a profile whose name ECM could not read');
  expect(item).not.toHaveTextContent('Profile #');
});

it('counts several unreadable profiles once instead of repeating the phrase', () => {
  render(<CreatedChannelProfilesNotice
    pending={[{ channelId: 50000, profileIds: [6, 98, 99], missingProfiles: [98, 99] }]}
    busy={false} unknown={false} storageUnavailable={false}
    profiles={[{ id: 6, name: 'Kids', channels: [] }]}
    onRetry={vi.fn()} onDismiss={vi.fn()} />);
  expect(screen.getByText(/^a channel with no name:/)).toHaveTextContent(
    'a channel with no name: Kids, 2 profiles whose names ECM could not read — missing 2 profiles whose names ECM could not read',
  );
});

it('never shows the channel id number, and treats a blank name as no name', () => {
  const { container } = render(<CreatedChannelProfilesNotice
    pending={[
      { channelId: 50000, channelName: '   ', profileIds: [] },
      { channelId: 50001, channelName: 'Sports HD', profileIds: [] },
    ]}
    busy={false} unknown={false} storageUnavailable={false} profiles={[]}
    onRetry={vi.fn()} onDismiss={vi.fn()} />);
  expect(screen.getByText('a channel with no name: No profiles')).toBeInTheDocument();
  expect(screen.getByText('Sports HD: No profiles')).toBeInTheDocument();
  expect(container).not.toHaveTextContent('#5000');
});
