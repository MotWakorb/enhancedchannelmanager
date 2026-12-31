/**
 * ChannelStreamControls — "next stream" and "switch to stream" on an active
 * channel (bead hg8sd). One click switches with no confirm; the result the
 * server read back (confirmed / failed / unconfirmed) is shown inline; Next and
 * Switch are disabled, with the reason, for a non-admin, an unmatched channel
 * and a channel with one stream.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, waitFor, fireEvent } from '@testing-library/react';
import { ChannelStreamControls } from './ChannelStreamControls';
import * as api from '../../services/api';
import { HttpError } from '../../services/httpClient';
import type { Stream } from '../../types';

vi.mock('../../services/api');

const confirmSpy = vi.spyOn(window, 'confirm');

function renderControls(overrides: Partial<Parameters<typeof ChannelStreamControls>[0]> = {}) {
  const onSwitched = vi.fn();
  render(
    <ChannelStreamControls
      channelId={7}
      assignedStreamIds={[11, 12]}
      activeStreamId={11}
      canSwitch
      onSwitched={onSwitched}
      {...overrides}
    />,
  );
  return { onSwitched };
}

const nextButton = () => screen.getByRole('button', { name: 'Switch to the next stream' });
const switchButton = () => screen.getByRole('button', { name: 'Switch to a chosen stream' });

beforeEach(() => {
  vi.clearAllMocks();
});

describe('ChannelStreamControls', () => {
  it('switches to the next stream in one click, without a confirm, and shows the result', async () => {
    vi.mocked(api.switchToNextStream).mockResolvedValue({
      status: 'confirmed', channel_id: 7, stream_id: 12, previous_stream_id: 11,
      active_stream_id: 12, message: 'Switched to stream 12.',
    });
    const { onSwitched } = renderControls();
    fireEvent.click(nextButton());
    expect(await screen.findByTestId('stream-switch-result')).toHaveTextContent('Switched to stream 12.');
    expect(screen.getByTestId('stream-switch-result')).toHaveClass('confirmed');
    expect(api.switchToNextStream).toHaveBeenCalledTimes(1);
    expect(api.switchToNextStream).toHaveBeenCalledWith(7);
    expect(confirmSpy).not.toHaveBeenCalled();
    expect(onSwitched).toHaveBeenCalledTimes(1);
  });

  it('shows an unconfirmed switch from the 504 detail and does not retry', async () => {
    vi.mocked(api.switchToNextStream).mockRejectedValue(new HttpError('x', 504, {
      status: 'unconfirmed', channel_id: 7, stream_id: 12, previous_stream_id: 11,
      active_stream_id: 11, message: 'Dispatcharr did not confirm the switch to stream 12; the channel is playing stream 11.',
    }));
    renderControls();
    fireEvent.click(nextButton());
    const result = await screen.findByTestId('stream-switch-result');
    expect(result).toHaveTextContent('did not confirm');
    expect(result).toHaveClass('unconfirmed');
    expect(api.switchToNextStream).toHaveBeenCalledTimes(1);
  });

  it('shows a failed switch from the 502 detail', async () => {
    vi.mocked(api.switchToNextStream).mockRejectedValue(new HttpError('x', 502, {
      status: 'failed', message: 'Dispatcharr could not switch the channel to stream 12; the channel is playing stream 11.',
    }));
    renderControls();
    fireEvent.click(nextButton());
    const result = await screen.findByTestId('stream-switch-result');
    expect(result).toHaveClass('failed');
    expect(result).toHaveTextContent('could not switch');
  });

  it('shows a refusal message as failed', async () => {
    vi.mocked(api.switchToNextStream).mockRejectedValue(
      new HttpError('The channel is not playing, so there is no stream to switch.', 409, 'The channel is not playing, so there is no stream to switch.'),
    );
    renderControls();
    fireEvent.click(nextButton());
    const result = await screen.findByTestId('stream-switch-result');
    expect(result).toHaveClass('failed');
    expect(result).toHaveTextContent('not playing');
  });

  it('offers only the channel’s assigned streams and switches to the one clicked', async () => {
    vi.mocked(api.getChannelStreams).mockResolvedValue([
      { id: 11, name: 'Synthetic A' },
      { id: 12, name: 'Synthetic B' },
    ] as Stream[]);
    vi.mocked(api.switchToStream).mockResolvedValue({
      status: 'confirmed', channel_id: 7, stream_id: 12, previous_stream_id: 11,
      active_stream_id: 12, message: 'Switched to stream 12.',
    });
    renderControls();
    fireEvent.click(switchButton());
    const playing = await screen.findByRole('menuitem', { name: 'Synthetic A (playing)' });
    expect(playing).toBeDisabled();
    fireEvent.click(screen.getByRole('menuitem', { name: 'Synthetic B' }));
    await waitFor(() => expect(api.switchToStream).toHaveBeenCalledWith(7, 12));
    expect(api.switchToStream).toHaveBeenCalledTimes(1);
    expect(confirmSpy).not.toHaveBeenCalled();
    expect(await screen.findByTestId('stream-switch-result')).toHaveTextContent('Switched to stream 12.');
  });

  it('disables both with the reason when the channel has one stream', () => {
    renderControls({ assignedStreamIds: [11] });
    expect(nextButton()).toBeDisabled();
    expect(switchButton()).toBeDisabled();
    expect(nextButton()).toHaveAttribute('title', 'This channel has only one stream.');
  });

  it('disables both with the reason for a non-administrator', () => {
    renderControls({ canSwitch: false });
    expect(nextButton()).toBeDisabled();
    expect(nextButton()).toHaveAttribute('title', "Only an administrator can switch a playing channel's stream.");
  });

  it('disables both when the playing channel was not matched to a channel', () => {
    renderControls({ channelId: null });
    expect(nextButton()).toBeDisabled();
    expect(switchButton()).toBeDisabled();
  });
});
