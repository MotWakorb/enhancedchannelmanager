/// <reference types="node" />
import fs from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import { extractDeclarations, stripComments } from './cssTokenResolution';

/**
 * Bead enhancedchannelmanager-l3und.1. Two surfaces carried a literal colour
 * that no theme can retone, and the contrast-aa walk measured both below AA:
 *
 *   - `.auth-method-option.is-active` filled #646cff behind white text (4.09:1).
 *   - Stats `.error-state` ("Bad Gateway") set #f87171 on a light surface (2.77:1).
 *
 * Both now take a role token, so light and high-contrast themes can retone them.
 */
const SRC = path.resolve(__dirname, '..');

const declsFor = (rel: string, selector: string) =>
  extractDeclarations(stripComments(fs.readFileSync(path.join(SRC, rel), 'utf8')))
    .filter((d) => d.selector.replace(/\s+/g, ' ').trim() === selector)
    .reduce<Record<string, string>>((acc, d) => ({ ...acc, [d.property]: d.value.trim() }), {});

describe('contrast: no hard-coded colour on the auth-method selector or the Stats error text', () => {
  it('.auth-method-option.is-active takes the primary button fill and text tokens', () => {
    const d = declsFor('components/SettingsModal.css', '.auth-method-option.is-active');
    expect(d.background).toMatch(/^var\(--button-primary-bg\b/);
    expect(d.color).toMatch(/^var\(--button-primary-text\b/);
  });

  it('.enhanced-stats-panel .error-state takes --danger-text, not a literal', () => {
    const d = declsFor('components/tabs/EnhancedStatsPanel.css', '.enhanced-stats-panel .error-state');
    expect(d.color).toMatch(/^var\(--danger-text\b/);
  });

  it('keeps the other .error-state rules in the file off the #f87171 literal', () => {
    const css = stripComments(
      fs.readFileSync(path.join(SRC, 'components/tabs/EnhancedStatsPanel.css'), 'utf8'),
    );
    expect(css).not.toMatch(/#f87171/i);
  });
});
