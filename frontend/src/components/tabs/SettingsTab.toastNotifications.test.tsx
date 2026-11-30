/**
 * Appearance's toast-behaviour section is named "Toast Notifications"
 * (bead enhancedchannelmanager-70u0r.5). "Notifications" collided with the
 * Settings destination of the same name (email / Discord / Telegram channels),
 * and the copy under it pointed at "Settings -> Alert Methods", which is not a
 * destination. Alert Methods live on the "Notification Settings" page.
 *
 * The anchor id is PINNED to its pre-rename value: the rail otherwise slugs
 * the id from the label, so renaming the label would silently kill every
 * `?section=settings-appearance-section-notifications` link already shared.
 */
import { render, screen, within } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { SettingsTab } from './SettingsTab';
import * as api from '../../services/api';

vi.mock('../../hooks/useAuth', () => ({ useAuth: () => ({ user: { is_admin: true } }) }));
vi.mock('../../contexts/NotificationContext', () => ({ useNotifications: () => ({
  success: vi.fn(), error: vi.fn(), notify: vi.fn(), dismiss: vi.fn(),
}) }));
vi.mock('../../services/api', async (importOriginal) => ({
  ...await importOriginal<typeof api>(),
  getSettings: vi.fn(async () => ({
    url: 'http://dispatcharr.example', username: 'admin',
    stream_user_agent: 'dispatcharr', stream_sort_priority: [], stream_sort_enabled: {},
    show_stream_urls: true, hide_auto_sync_groups: false, hide_ungrouped_streams: false,
    auto_rename_channel_number: false, include_channel_number_in_name: false,
    remove_country_prefix: false, include_country_in_name: false,
    channel_number_separator: ' - ', country_separator: ' | ', timezone_preference: 'UTC',
  })),
  getProbeHistory: vi.fn(async () => []),
  getProbeProgress: vi.fn(async () => ({ in_progress: false })),
  getM3UAccounts: vi.fn(async () => []),
  getChannelProfiles: vi.fn(async () => []),
  listAlertMethods: vi.fn(async () => []),
}));

it('names the section Toast Notifications, keeps its anchor id, and points at a real destination', async () => {
  render(<SettingsTab onSaved={vi.fn()} initialSettingsPage="appearance" />);
  const heading = await screen.findByRole('heading', { name: 'Toast Notifications' });
  expect(screen.queryByRole('heading', { name: 'Notifications' })).not.toBeInTheDocument();

  const section = heading.closest('.settings-section') as HTMLElement;
  // The anchor a shared link already names must still resolve to this section.
  expect(document.getElementById('settings-appearance-section-notifications')).toBe(section);

  // The rail lists the new label.
  const nav = await screen.findByRole('navigation', { name: 'On this page' });
  expect(within(nav).getByRole('button', { name: 'Toast Notifications' })).toBeInTheDocument();

  // Cross-reference copy names the real destination.
  expect(section.textContent).toContain('Settings → Notification Settings');
  expect(section.textContent).not.toContain('Settings → Alert Methods');
});
