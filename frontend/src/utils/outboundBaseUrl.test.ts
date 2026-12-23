/**
 * `outboundBaseUrlVectors.json` is read by this file AND by
 * `backend/tests/unit/test_outbound_base_url_vectors.py`, so the Settings page
 * and the save normalize a base URL the same way (bead ivxuv).
 */
import { describe, it, expect } from 'vitest';
import { baseUrlChanged, normalizeOutboundBaseUrl, savedBaseUrl } from './outboundBaseUrl';
import table from './outboundBaseUrlVectors.json';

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
