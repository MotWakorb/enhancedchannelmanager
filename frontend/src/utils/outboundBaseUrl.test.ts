/**
 * `outboundBaseUrlVectors.json` is read by this file AND by
 * `backend/tests/unit/test_outbound_base_url_vectors.py`, so the Settings page
 * and the save normalize a base URL the same way (bead ivxuv).
 */
import { describe, it, expect } from 'vitest';
import {
  baseUrlChanged,
  normalizeOutboundBaseUrl,
  savedBaseUrl,
  syncTargetBaseUrlChanged,
  syncTargetBaseUrlKey,
} from './outboundBaseUrl';
import table from './outboundBaseUrlVectors.json';
import syncTable from './syncTargetBaseUrlVectors.json';

describe('normalizeOutboundBaseUrl matches the backend', () => {
  it('has vectors to check', () => {
    expect(table.vectors.length).toBeGreaterThan(20);
  });

  it.each(table.vectors.map((v) => [JSON.stringify(v.input), v.input, v.normalized] as const))(
    '%s',
    (_label, input, normalized) => {
      expect(normalizeOutboundBaseUrl(input)).toBe(normalized);
    },
  );
});

describe('baseUrlChanged', () => {
  const saved = 'http://emby.stored.test:8096';

  it('is false for the saved value and for spellings the save reduces to it', () => {
    expect(baseUrlChanged(saved, saved)).toBe(false);
    expect(baseUrlChanged(`${saved}/`, saved)).toBe(false);
    expect(baseUrlChanged(`${saved}/web/index.html#top`, saved)).toBe(false);
    expect(baseUrlChanged(`HTTP://emby.stored.test:8096`, saved)).toBe(false);
  });

  it('is true for a new host, and for lookalikes that send it elsewhere', () => {
    expect(baseUrlChanged('http://emby.other.test:8096', saved)).toBe(true);
    expect(baseUrlChanged(`${saved}@evil.test`, saved)).toBe(true);
    expect(baseUrlChanged('http://evil.test#@emby.stored.test:8096', saved)).toBe(true);
    expect(baseUrlChanged('http://EMBY.stored.test:8096', saved)).toBe(true);
  });

  it('compares the raw text when the URL is malformed', () => {
    expect(baseUrlChanged('emby.stored.test:8096', saved)).toBe(true);
  });
});

describe('savedBaseUrl', () => {
  it('is what the save stores', () => {
    const saved = 'http://emby.stored.test:8096';
    expect(savedBaseUrl(saved, saved)).toBe(saved);
    expect(savedBaseUrl('http://emby.other.test:8096/web', saved)).toBe('http://emby.other.test:8096');
    expect(savedBaseUrl('', saved)).toBe('');
  });
});

// Bead ev1y8: a sync target's path is part of its destination.
describe('syncTargetBaseUrlKey matches the backend', () => {
  it('has vectors to check', () => {
    expect(syncTable.vectors.length).toBeGreaterThan(20);
  });

  it.each(syncTable.vectors.map((v) => [JSON.stringify(v.input), v.input, v.key] as const))(
    '%s',
    (_label, input, key) => {
      expect(syncTargetBaseUrlKey(input)).toBe(key);
    },
  );
});

describe('syncTargetBaseUrlChanged', () => {
  const saved = 'https://b.example.com/dispatcharr';

  it('is false for a trailing slash or the case of the scheme or host', () => {
    expect(syncTargetBaseUrlChanged(saved, saved)).toBe(false);
    expect(syncTargetBaseUrlChanged(`${saved}/`, saved)).toBe(false);
    expect(syncTargetBaseUrlChanged('HTTPS://B.Example.com/dispatcharr', saved)).toBe(false);
    expect(syncTargetBaseUrlChanged('', saved)).toBe(false);
  });

  it('is true for a path change, and for another userinfo, host or port', () => {
    expect(syncTargetBaseUrlChanged('https://b.example.com', saved)).toBe(true);
    expect(syncTargetBaseUrlChanged('https://b.example.com/other', saved)).toBe(true);
    expect(syncTargetBaseUrlChanged('https://b.example.com/Dispatcharr', saved)).toBe(true);
    expect(syncTargetBaseUrlChanged('https://admin@b.example.com/dispatcharr', saved)).toBe(true);
    expect(syncTargetBaseUrlChanged('https://c.example.com/dispatcharr', saved)).toBe(true);
    expect(syncTargetBaseUrlChanged('https://b.example.com:8443/dispatcharr', saved)).toBe(true);
  });

  it('is true when the typed URL does not parse', () => {
    expect(syncTargetBaseUrlChanged('b.example.com/dispatcharr', saved)).toBe(true);
  });
});
