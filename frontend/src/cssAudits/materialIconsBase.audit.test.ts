/// <reference types="node" />
import fs from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import { extractDeclarations, stripComments } from './cssTokenResolution';

/**
 * Bead enhancedchannelmanager-3vjk2. index.css's `.material-icons { font-size:
 * 24px }` sat at (0,1,0), so every single-class override on an icon co-class
 * (`<span class="material-icons foo">` + `.foo { font-size }`) tied with it and
 * lost on source order: a declaration that looks right and renders as a no-op.
 * The base is now `:where(.material-icons)` (0,0,0), so an ordinary class rule
 * wins. See docs/css_guidelines.md ("Icon sizes").
 */
const SRC = path.resolve(__dirname, '..');
const decls = (rel: string) => extractDeclarations(stripComments(fs.readFileSync(path.join(SRC, rel), 'utf8')));
const norm = (s: string) => s.replace(/\s+/g, ' ').trim();

describe('.material-icons base specificity', () => {
  it('declares the 24px default at specificity zero, so a single-class override wins', () => {
    const sizes = decls('index.css').filter(
      (d) => d.property === 'font-size' && norm(d.selector).split(',').some((s) => /material-icons/.test(s) && !/\s/.test(norm(s).replace(/:where\([^)]*\)/g, ''))),
    );
    expect(sizes.map((d) => [norm(d.selector), d.value.trim()])).toEqual([[':where(.material-icons)', '24px']]);
  });

  it('moves only font-size to specificity zero, leaving glyph rendering declarations at (0,1,0)', () => {
    const zero = decls('index.css').filter((d) => norm(d.selector) === ':where(.material-icons)');
    expect(zero.map((d) => d.property)).toEqual(['font-size']);
    const plain = decls('index.css').filter((d) => norm(d.selector) === '.material-icons').map((d) => d.property);
    for (const p of ['font-family', 'line-height', 'display', 'width', 'overflow']) expect(plain).toContain(p);
    expect(plain).not.toContain('font-size');
  });

  it('folds the redundant `.norm-engine-btn-icon.small .material-icons` size rule into the base rule', () => {
    const rules = decls('components/settings/NormalizationEngineSection.css')
      .filter((d) => d.property === 'font-size')
      .map((d) => norm(d.selector));
    expect(rules).toContain('.norm-engine-btn-icon .material-icons');
    expect(rules).not.toContain('.norm-engine-btn-icon.small .material-icons');
  });

  it('sizes scheduled-task action glyphs above the shared button-icon rules, whatever the load order', () => {
    // `.task-action-icon.material-icons` (0,2,0) tied with common.css's
    // `.btn-secondary .material-icons` (0,2,0) and won or lost on chunk order.
    const rule = decls('components/ScheduledTasksSection.css').find(
      (d) => d.property === 'font-size' && /task-action-icon/.test(d.selector),
    );
    expect(rule && norm(rule.selector)).toBe('button .task-action-icon.material-icons');
    expect(rule?.value.trim()).toBe('var(--icon-action)');
  });
});
