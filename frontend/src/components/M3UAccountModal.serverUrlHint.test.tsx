/**
 * The M3U URL field explains a URL whose credentials are hidden (bead 5ke10).
 *
 * Since bead 5ke10 the account read shows an admin the server URL with its
 * credential parts replaced by ***REDACTED***, and says so in
 * `server_url_redacted`. The form keeps working by sending that URL back:
 * the backend reads exactly the shown URL as "keep the stored one". The
 * form says so, and warns when the mask is still there after an edit, which
 * the backend refuses.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { M3UAccountModal } from './M3UAccountModal';
import type { M3UAccount } from '../types';

vi.mock('../services/api', () => ({
  createM3UAccount: vi.fn(),
  updateM3UAccount: vi.fn(),
  refreshM3UAccount: vi.fn(),
  uploadM3UFile: vi.fn(),
}));

const SHOWN_URL =
  'http://playlist.example/get.php?username=***REDACTED***&password=***REDACTED***&type=m3u_plus';

function stdAccount(serverUrl: string, redacted: boolean): M3UAccount {
  return {
    id: 3,
    name: 'Playlist',
    server_url: serverUrl,
    server_url_redacted: redacted,
    file_path: null,
    server_group: null,
    max_streams: 0,
    is_active: true,
    created_at: '2026-12-24T08:00:00Z',
    updated_at: null,
    user_agent: null,
    profiles: [],
    locked: false,
    channel_groups: [],
    refresh_interval: 24,
    custom_properties: null,
    account_type: 'STD',
    username: '',
    password_configured: false,
    stale_stream_days: 7,
    priority: 0,
    status: 'success',
    last_message: null,
    enable_vod: false,
    auto_enable_new_groups_live: false,
    auto_enable_new_groups_vod: false,
    auto_enable_new_groups_series: false,
  };
}

const BASE_PROPS = {
  isOpen: true,
  onClose: vi.fn(),
  onSaved: vi.fn(),
  serverGroups: [],
};

const KEEP_HINT = /credentials in this URL are hidden/i;
const MASK_LEFT_HINT = /still holds \*\*\*REDACTED\*\*\*/i;

function urlField(): HTMLInputElement {
  return screen.getByLabelText('M3U URL') as HTMLInputElement;
}

describe('M3UAccountModal — a URL with hidden credentials (bead 5ke10)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('says the credentials are hidden and kept when the URL is left as shown', () => {
    render(<M3UAccountModal {...BASE_PROPS} account={stdAccount(SHOWN_URL, true)} />);

    expect(urlField().value).toBe(SHOWN_URL);
    expect(screen.getByText(KEEP_HINT)).toBeInTheDocument();
    expect(screen.queryByText(MASK_LEFT_HINT)).not.toBeInTheDocument();
  });

  it('saves another change by sending the shown URL back, which keeps the stored one', async () => {
    const api = await import('../services/api');
    vi.mocked(api.updateM3UAccount).mockResolvedValue({} as never);
    render(<M3UAccountModal {...BASE_PROPS} account={stdAccount(SHOWN_URL, true)} />);

    fireEvent.change(screen.getByLabelText('Account Name'), { target: { value: 'Renamed' } });
    fireEvent.click(screen.getByRole('button', { name: /Save|Update/i }));

    await vi.waitFor(() => expect(api.updateM3UAccount).toHaveBeenCalledTimes(1));
    expect(vi.mocked(api.updateM3UAccount).mock.calls[0][1]).toMatchObject({
      name: 'Renamed', server_url: SHOWN_URL,
    });
  });

  it('warns when the mask is still there after another part was edited', () => {
    render(<M3UAccountModal {...BASE_PROPS} account={stdAccount(SHOWN_URL, true)} />);

    fireEvent.change(urlField(), {
      target: { value: SHOWN_URL.replace('playlist.example', 'other.example') },
    });

    expect(screen.getByRole('alert')).toHaveTextContent(MASK_LEFT_HINT);
    expect(screen.queryByText(KEEP_HINT)).not.toBeInTheDocument();
  });

  it('warns when an Xtream Codes path pair is still masked after the host was edited', () => {
    const shownPath = 'http://xc.example:8080/live/***REDACTED***/***REDACTED***/1234.ts';
    render(<M3UAccountModal {...BASE_PROPS} account={stdAccount(shownPath, true)} />);
    expect(screen.getByText(KEEP_HINT)).toBeInTheDocument();

    fireEvent.change(urlField(), {
      target: { value: shownPath.replace('xc.example', 'moved.example') },
    });

    expect(screen.getByRole('alert')).toHaveTextContent(MASK_LEFT_HINT);
  });

  it('says nothing once a whole new URL is typed', () => {
    render(<M3UAccountModal {...BASE_PROPS} account={stdAccount(SHOWN_URL, true)} />);

    fireEvent.change(urlField(), { target: { value: 'http://other.example/list.m3u' } });

    expect(screen.queryByText(KEEP_HINT)).not.toBeInTheDocument();
    expect(screen.queryByText(MASK_LEFT_HINT)).not.toBeInTheDocument();
  });

  it('says nothing for a URL with no hidden credentials', () => {
    render(
      <M3UAccountModal {...BASE_PROPS} account={stdAccount('http://plain.example/list.m3u', false)} />,
    );

    expect(screen.queryByText(KEEP_HINT)).not.toBeInTheDocument();
    expect(screen.queryByText(MASK_LEFT_HINT)).not.toBeInTheDocument();
  });
});
