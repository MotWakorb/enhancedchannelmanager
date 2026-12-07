/**
 * Bead enhancedchannelmanager-hjtln.7 (policy decision of 2026-11-29).
 *
 * DELETE /api/cloud-targets/{id}, /api/sync-targets/{id} and
 * /api/event-sync-exclusions/{id} answer 200 with
 * `{"journalRowsUnwritten": n}` instead of a body-free 204. The client
 * functions return that body, so a caller can tell a journalled delete from
 * one whose Journal row was lost.
 */
import { describe, it, expect, beforeAll, afterAll, afterEach } from 'vitest';
import { http, HttpResponse } from 'msw';
import { server } from '../test/mocks/server';
import { deleteSyncTarget, deleteEventSyncExclusion } from './api';
import { deleteCloudTarget } from './cloudTargetsApi';

beforeAll(() => server.listen({ onUnhandledRequest: 'bypass' }));
afterEach(() => server.resetHandlers());
afterAll(() => server.close());

const CASES = [
  { name: 'deleteCloudTarget', path: '/api/cloud-targets/:id', call: () => deleteCloudTarget(5) },
  { name: 'deleteSyncTarget', path: '/api/sync-targets/:id', call: () => deleteSyncTarget(5) },
  {
    name: 'deleteEventSyncExclusion',
    path: '/api/event-sync-exclusions/:id',
    call: () => deleteEventSyncExclusion(5),
  },
];

describe.each(CASES)('$name', ({ path, call }) => {
  it.each([0, 1])('returns the 200 body with journalRowsUnwritten=%i', async (n) => {
    let deletedId: string | undefined;
    server.use(
      http.delete(path, ({ params }) => {
        deletedId = String(params.id);
        return HttpResponse.json({ journalRowsUnwritten: n });
      }),
    );

    await expect(call()).resolves.toEqual({ journalRowsUnwritten: n });
    expect(deletedId).toBe('5');
  });
});
