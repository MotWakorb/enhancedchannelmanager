/**
 * Radio flag in the UI (bead enhancedchannelmanager-svpj0).
 *
 * The list shows an icon WITH a text label; the channel editor offers a
 * checkbox that is disabled with the reason on a Dispatcharr without the
 * field; a stream's flag changes only on a custom stream, and a provider
 * stream's control is disabled with the reason; the pipeline rule editor
 * offers a Set Radio Flag action.
 */
import { useState } from 'react';
import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { DndContext } from '@dnd-kit/core';
import { SortableContext } from '@dnd-kit/sortable';
import { RadioBadge } from './RadioBadge';
import { StreamListItem } from './StreamListItem';
import { EditChannelModal } from './EditChannelModal';
import { ActionEditor } from './channelPipeline/ActionEditor';
import {
  channelIsRadio,
  streamRadioDisabledReason,
  PROVIDER_STREAM_RADIO_REASON,
  RADIO_UNSUPPORTED_REASON,
} from '../utils/radioFlag';
import type { Channel, Stream } from '../types';
import type { Action } from '../types/channelPipeline';

const CHANNEL: Channel = {
  id: 1,
  name: 'Synthetic Jazz FM',
  channel_number: 501,
  channel_group_id: null,
  tvg_id: null,
  tvc_guide_stationid: null,
  epg_data_id: null,
  streams: [],
  stream_profile_id: null,
  uuid: 'uuid-1',
  logo_id: null,
  auto_created: false,
  auto_created_by: null,
  auto_created_by_name: null,
};

function modalProps(channel: Channel) {
  return {
    channel,
    logos: [],
    epgData: [],
    epgSources: [],
    streamProfiles: [],
    onClose: vi.fn(),
    onSave: vi.fn().mockResolvedValue(undefined),
    onLogoCreate: vi.fn(),
    onLogoUpload: vi.fn(),
  };
}

const STREAM: Stream = {
  id: 10,
  name: 'Synthetic Jazz FM',
  url: 'http://provider.invalid/live/10.ts',
  m3u_account: 1,
  logo_url: null,
  tvg_id: null,
  channel_group: null,
  channel_group_name: null,
  is_custom: false,
  is_radio: false,
};

function renderStream(stream: Stream, extra: Partial<React.ComponentProps<typeof StreamListItem>> = {}) {
  return render(
    <DndContext>
      <SortableContext items={[stream.id]}>
        <StreamListItem stream={stream} providerName={null} isEditMode={false} onRemove={vi.fn()} {...extra} />
      </SortableContext>
    </DndContext>,
  );
}

describe('channelIsRadio', () => {
  it('reads the effective value first, then the override, then the own flag', () => {
    expect(channelIsRadio({ is_radio: false, effective_is_radio: true })).toBe(true);
    expect(channelIsRadio({ is_radio: false, override: { is_radio: true } })).toBe(true);
    expect(channelIsRadio({ is_radio: true, override: { is_radio: false } })).toBe(false);
    expect(channelIsRadio({ is_radio: true })).toBe(true);
    expect(channelIsRadio({})).toBe(false);
  });
});

describe('RadioBadge', () => {
  it('shows an icon and the text label "Radio"', () => {
    const { container } = render(<RadioBadge isRadio />);
    const badge = container.querySelector('.radio-badge');
    expect(badge).toBeInTheDocument();
    expect(container.querySelector('.radio-badge__icon')?.textContent).toBe('radio');
    expect(container.querySelector('.radio-badge__text')?.textContent).toBe('Radio');
    expect(screen.getByRole('img', { name: /radio/i })).toBeInTheDocument();
  });

  it('renders nothing when the flag is false or absent', () => {
    const { container, rerender } = render(<RadioBadge isRadio={false} />);
    expect(container.querySelector('.radio-badge')).toBeNull();
    rerender(<RadioBadge />);
    expect(container.querySelector('.radio-badge')).toBeNull();
  });
});

describe('StreamListItem radio', () => {
  it('shows the Radio badge on a radio stream', () => {
    const { container } = renderStream({ ...STREAM, is_radio: true });
    expect(container.querySelector('.radio-badge__text')?.textContent).toBe('Radio');
  });

  it('disables the toggle on a provider stream and shows why', () => {
    const onToggleRadio = vi.fn();
    const reason = streamRadioDisabledReason(STREAM, { isAdmin: true, isEditMode: false });
    expect(reason).toBe(PROVIDER_STREAM_RADIO_REASON);
    renderStream(STREAM, { onToggleRadio, radioDisabledReason: reason });
    const button = screen.getByRole('button', { name: 'Mark stream as radio' });
    expect(button).toBeDisabled();
    expect(button).toHaveAttribute('title', PROVIDER_STREAM_RADIO_REASON);
    fireEvent.click(button);
    expect(onToggleRadio).not.toHaveBeenCalled();
  });

  it('toggles a custom stream', () => {
    const onToggleRadio = vi.fn();
    const custom = { ...STREAM, is_custom: true };
    const reason = streamRadioDisabledReason(custom, { isAdmin: true, isEditMode: false });
    expect(reason).toBeNull();
    renderStream(custom, { onToggleRadio, radioDisabledReason: reason });
    fireEvent.click(screen.getByRole('button', { name: 'Mark stream as radio' }));
    expect(onToggleRadio).toHaveBeenCalledWith(custom);
  });

  it('gives a reason for a non-admin, Edit Mode, and an older Dispatcharr', () => {
    const custom = { ...STREAM, is_custom: true };
    expect(streamRadioDisabledReason(custom, { isAdmin: false, isEditMode: false })).toMatch(/administrator/);
    expect(streamRadioDisabledReason(custom, { isAdmin: true, isEditMode: true })).toMatch(/Edit Mode/);
    const old = { ...custom, is_radio: undefined };
    expect(streamRadioDisabledReason(old, { isAdmin: true, isEditMode: false })).toBe(RADIO_UNSUPPORTED_REASON);
  });
});

describe('EditChannelModal radio checkbox', () => {
  it('sends is_radio when the operator ticks it', async () => {
    const props = modalProps({ ...CHANNEL, is_radio: false, effective_is_radio: false });
    render(<EditChannelModal {...props} />);
    const box = screen.getByRole('checkbox', { name: /Radio channel/ });
    expect(box).not.toBeChecked();
    fireEvent.click(box);
    fireEvent.click(screen.getByRole('button', { name: /^Save/ }));
    await waitFor(() => expect(props.onSave).toHaveBeenCalled());
    expect(props.onSave.mock.calls[0][0]).toEqual({ is_radio: true });
  });

  it('starts ticked from the effective value of an auto-created channel', () => {
    const props = modalProps({
      ...CHANNEL,
      auto_created: true,
      is_radio: false,
      override: { is_radio: true },
      effective_is_radio: true,
    });
    render(<EditChannelModal {...props} />);
    expect(screen.getByRole('checkbox', { name: /Radio channel/ })).toBeChecked();
    expect(screen.getByText(/channel override/)).toBeInTheDocument();
  });

  it('does not send is_radio for an unrelated edit', async () => {
    const props = modalProps({ ...CHANNEL, is_radio: true, effective_is_radio: true });
    render(<EditChannelModal {...props} />);
    fireEvent.change(screen.getByDisplayValue('Synthetic Jazz FM'), { target: { value: 'Synthetic Jazz' } });
    fireEvent.click(screen.getByRole('button', { name: /^Save/ }));
    await waitFor(() => expect(props.onSave).toHaveBeenCalled());
    expect(props.onSave.mock.calls[0][0]).not.toHaveProperty('is_radio');
  });

  it('is disabled with the reason on a Dispatcharr without the radio field', () => {
    render(<EditChannelModal {...modalProps(CHANNEL)} />);
    expect(screen.getByRole('checkbox', { name: /Radio channel/ })).toBeDisabled();
    expect(screen.getByText(RADIO_UNSUPPORTED_REASON)).toBeInTheDocument();
  });
});

describe('ActionEditor set_radio', () => {
  function Harness({ initial, calls }: { initial: Action; calls: Action[] }) {
    const [action, setAction] = useState<Action>(initial);
    return (
      <ActionEditor
        action={action}
        onChange={(next) => {
          calls.push(next);
          setAction(next);
        }}
        onRemove={() => {}}
      />
    );
  }

  it('offers Mark as radio / Mark as not radio and stores a boolean', async () => {
    const user = userEvent.setup();
    const calls: Action[] = [];
    render(<Harness initial={{ type: 'set_radio', is_radio: true }} calls={calls} />);
    expect(screen.getByText(/Rollback does not undo/)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /Radio flag/ }));
    await user.click(screen.getByRole('option', { name: 'Mark as not radio' }));
    expect(calls[calls.length - 1]).toEqual({ type: 'set_radio', is_radio: false });
  });
});
