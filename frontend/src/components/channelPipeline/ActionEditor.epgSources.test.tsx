/**
 * The EPG source picker in the Channel Pipeline action editor says "No EPG
 * sources configured" only when there are none (GH #1222, bead
 * `enhancedchannelmanager-cbhb7`).
 *
 * Assign EPG, and Assign Logo "From EPG source", load the source list from
 * `GET /api/epg/sources`. The editor used to start from an empty list and fold
 * a failed request into the same empty list, so it told the operator to add
 * sources in the EPG Manager tab while the request was still in flight, and for
 * good after any failed request (a Dispatcharr timeout, a 5xx, a session
 * refresh that lost a race), with no way to ask again short of picking another
 * action type. The operator had sources; the editor just had not heard back.
 *
 * What each test pins:
 * - "No EPG sources configured" appears only after the list ARRIVED empty.
 * - While the list loads, the editor says it is loading.
 * - A failed request says it failed, with the server's reason, and offers
 *   Retry; choosing "From EPG source" again also asks again.
 * - A source Dispatcharr has not downloaded yet is listed (it will work once it
 *   has guide data) and the hint says why it has none, instead of "no sources".
 */
import { describe, it, expect, beforeAll, afterAll, afterEach, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse, delay } from 'msw';
import { useState } from 'react';
import { server, resetMockDataStore } from '../../test/mocks/server';
import { ActionEditor } from './ActionEditor';
import type { Action } from '../../types/channelPipeline';

beforeAll(() => server.listen({ onUnhandledRequest: 'error' }));
afterEach(() => {
  server.resetHandlers();
  resetMockDataStore();
});
afterAll(() => server.close());

const NO_SOURCES = /no epg sources configured/i;

/** An EPG source as Dispatcharr 0.35.1 lists it (synthetic values). */
function source(overrides: Record<string, unknown> = {}) {
  return {
    id: 1,
    name: 'Synthetic XMLTV',
    source_type: 'xmltv',
    url: 'http://provider.invalid/guide.xml',
    api_key: null,
    username: null,
    is_active: true,
    file_path: null,
    refresh_interval: 24,
    priority: 0,
    status: 'success',
    last_message: null,
    created_at: '2027-01-01T00:00:00Z',
    updated_at: '2027-01-01T00:00:00Z',
    custom_properties: null,
    epg_data_count: 2,
    has_channels: false,
    ...overrides,
  };
}

/** Render the editor the way RuleBuilder does: the parent owns the action. */
function Harness({ initial }: { initial: Action }) {
  const [action, setAction] = useState<Action>(initial);
  return <ActionEditor action={action} onChange={setAction} onRemove={vi.fn()} />;
}

async function openSourcePicker(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole('button', { name: /select epg source/i }));
}

describe('ActionEditor EPG source picker (GH #1222)', () => {
  it('lists the sources and does not claim there are none', async () => {
    server.use(http.get('/api/epg/sources', () => HttpResponse.json([source()])));
    const user = userEvent.setup();
    render(<Harness initial={{ type: 'assign_logo', value: 'from_epg' }} />);

    await openSourcePicker(user);
    expect(await screen.findByRole('option', { name: 'Synthetic XMLTV' })).toBeInTheDocument();
    expect(screen.queryByText(NO_SOURCES)).not.toBeInTheDocument();
  });

  it('says "no sources" only once the list has arrived empty', async () => {
    server.use(http.get('/api/epg/sources', () => HttpResponse.json([])));
    render(<Harness initial={{ type: 'assign_logo', value: 'from_epg' }} />);

    expect(await screen.findByText(NO_SOURCES)).toBeInTheDocument();
  });

  it('says it is loading, not "no sources", while the request is in flight', async () => {
    let release: () => void = () => {};
    const gate = new Promise<void>(resolve => { release = resolve; });
    server.use(http.get('/api/epg/sources', async () => {
      await gate;
      return HttpResponse.json([source()]);
    }));
    render(<Harness initial={{ type: 'assign_epg' }} />);

    expect(await screen.findByText(/loading epg sources/i)).toBeInTheDocument();
    expect(screen.queryByText(NO_SOURCES)).not.toBeInTheDocument();

    release();
    await waitFor(() => expect(screen.queryByText(/loading epg sources/i)).not.toBeInTheDocument());
    expect(screen.queryByText(NO_SOURCES)).not.toBeInTheDocument();
  });

  it.each([
    ['assign_logo from EPG', { type: 'assign_logo', value: 'from_epg' } as Action],
    ['assign_epg', { type: 'assign_epg' } as Action],
  ])('%s: a failed request says it failed and Retry lists the sources', async (_label, initial) => {
    let calls = 0;
    server.use(http.get('/api/epg/sources', () => {
      calls += 1;
      if (calls === 1) {
        return HttpResponse.json(
          { detail: 'Could not reach Dispatcharr to list EPG sources.' },
          { status: 502 },
        );
      }
      return HttpResponse.json([source()]);
    }));
    const user = userEvent.setup();
    render(<Harness initial={initial} />);

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent(/couldn.t load epg sources/i);
    expect(alert).toHaveTextContent('Could not reach Dispatcharr to list EPG sources.');
    expect(screen.queryByText(NO_SOURCES)).not.toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /retry loading epg sources/i }));
    await waitFor(() => expect(screen.queryByRole('alert')).not.toBeInTheDocument());
    expect(calls).toBe(2);
    await openSourcePicker(user);
    expect(await screen.findByRole('option', { name: 'Synthetic XMLTV' })).toBeInTheDocument();
    expect(screen.queryByText(NO_SOURCES)).not.toBeInTheDocument();
  });

  it('asks again when "From EPG source" is chosen after a failed request', async () => {
    let calls = 0;
    server.use(http.get('/api/epg/sources', () => {
      calls += 1;
      return calls === 1
        ? HttpResponse.json({ detail: 'Internal server error' }, { status: 500 })
        : HttpResponse.json([source()]);
    }));
    const user = userEvent.setup();
    render(<Harness initial={{ type: 'assign_logo', value: 'from_epg' }} />);

    expect(await screen.findByRole('alert')).toHaveTextContent(/couldn.t load epg sources/i);
    await user.click(screen.getByLabelText(/from stream/i));
    await user.click(screen.getByLabelText(/from epg source/i));

    await waitFor(() => expect(calls).toBe(2));
    await waitFor(() => expect(screen.queryByRole('alert')).not.toBeInTheDocument());
    expect(screen.queryByText(NO_SOURCES)).not.toBeInTheDocument();
  });

  it('a network failure is not reported as "no sources"', async () => {
    server.use(http.get('/api/epg/sources', () => HttpResponse.error()));
    render(<Harness initial={{ type: 'assign_epg' }} />);

    expect(await screen.findByRole('alert')).toHaveTextContent(/couldn.t load epg sources/i);
    expect(screen.queryByText(NO_SOURCES)).not.toBeInTheDocument();
  });

  it.each([
    ['fetching', /downloading/i],
    ['parsing', /downloading/i],
    ['idle', /not downloaded yet/i],
    ['error', /last download failed/i],
    ['inactive', /disabled/i],
  ])('a source with no guide data yet (status %s) is listed and the hint says why', async (status, reason) => {
    const state = status === 'inactive' ? { status: 'idle', is_active: false } : { status };
    server.use(http.get('/api/epg/sources', () =>
      HttpResponse.json([source({ ...state, epg_data_count: 0 })])));
    const user = userEvent.setup();
    render(<Harness initial={{ type: 'assign_logo', value: 'from_epg' }} />);

    const hint = await screen.findByText(/has no guide data yet/i);
    expect(hint).toHaveTextContent('Synthetic XMLTV');
    expect(hint).toHaveTextContent(reason);
    expect(screen.queryByText(NO_SOURCES)).not.toBeInTheDocument();

    await openSourcePicker(user);
    expect(await screen.findByRole('option', { name: /synthetic xmltv/i })).toBeInTheDocument();
  });

  it('does not flag a dummy source, which has no downloaded guide by design', async () => {
    server.use(http.get('/api/epg/sources', () =>
      HttpResponse.json([source({ id: 2, name: 'Synthetic Dummy', source_type: 'dummy', status: 'idle', epg_data_count: 0 })])));
    render(<Harness initial={{ type: 'assign_epg' }} />);

    await waitFor(() => expect(screen.queryByText(/loading epg sources/i)).not.toBeInTheDocument());
    await delay(0);
    expect(screen.queryByText(/has no guide data yet/i)).not.toBeInTheDocument();
    expect(screen.queryByText(NO_SOURCES)).not.toBeInTheDocument();
  });
});
