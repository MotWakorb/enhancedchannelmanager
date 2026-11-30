/// <reference types="node" />
import fs from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import { analyze, collect, stripComments, type Finding } from './cssTokenResolution';
import { FALLBACK_MASKED_BASELINE } from './cssTokenFallbackBaseline';

const SRC = path.resolve(__dirname, '..');

function productionFiles(dir: string): string[] {
  return fs.readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const item = path.join(dir, entry.name);
    if (entry.isDirectory()) return entry.name === 'test' || entry.name === 'cssAudits' ? [] : productionFiles(item);
    return /\.(?:css|tsx?)$/.test(entry.name) && !/\.(?:test|spec)\./.test(entry.name) ? [item] : [];
  });
}

const findings: Finding[] = analyze(
  collect(
    productionFiles(SRC).map((f) => ({
      file: path.relative(SRC, f).split(path.sep).join('/'),
      text: fs.readFileSync(f, 'utf8'),
    })),
  ),
);

const describeFinding = (f: Finding) =>
  `${f.ref.file}:${f.ref.line} ${f.token} unresolved in [${f.themes.join(', ')}] (${f.kind})`;

describe('CSS custom property resolution, per theme', () => {
  it('has no var() reference without a fallback that is undefined in a theme where it applies', () => {
    expect(findings.filter((f) => f.kind === 'undefined').map(describeFinding)).toEqual([]);
  });

  it('has no new fallback-masked reference (ratchet: counts per file and token)', () => {
    const actual: Record<string, number> = {};
    for (const f of findings.filter((x) => x.kind === 'fallback-masked')) {
      const key = `${f.ref.file}|${f.token}`;
      actual[key] = (actual[key] ?? 0) + 1;
    }
    const grown = Object.keys(actual).filter((k) => actual[k] > (FALLBACK_MASKED_BASELINE[k] ?? 0));
    expect(
      grown.map((k) => `${k}: ${actual[k]} > baseline ${FALLBACK_MASKED_BASELINE[k] ?? 0}. Define the token in :root and every theme, or use a defined one.`),
    ).toEqual([]);
  });

  it('has an empty fallback-masked baseline (xx1cn: every site resolved, none grandfathered)', () => {
    // Zero is the contract. A new fallback-only reference must be fixed at the
    // site (use a token defined in :root and every theme), never baselined.
    expect(Object.keys(FALLBACK_MASKED_BASELINE)).toEqual([]);
    expect(findings.filter((f) => f.kind === 'fallback-masked').map(describeFinding)).toEqual([]);
  });

  it('keeps the tinted notices on --text-secondary, not --text-muted (AA on a warning/error tint in dark)', () => {
    // `--text-tertiary` was undefined, so these rendered their `--text-secondary`
    // fallback. --text-muted on those tints is 3.66-4.13:1 in dark, under AA.
    for (const file of ['CredentialReentryNotice', 'LogoMissBanner', 'StreamReattachNotice']) {
      const css = stripComments(fs.readFileSync(path.join(SRC, `components/${file}.css`), 'utf8'));
      expect(css, file).not.toMatch(/var\(--text-muted\)/);
      expect(css, file).toMatch(/color:\s*var\(--text-secondary\)/);
    }
  });

  it('defines the semantic border family and the primary-hover token in every theme block', () => {
    // Leading newline so the first rule of the file (`:root {` on line 1) matches.
    const css = `\n${fs.readFileSync(path.join(SRC, 'index.css'), 'utf8')}`;
    const block = (opener: string): string => {
      const start = css.indexOf(`\n${opener} {`);
      expect(start, `${opener} block exists`).toBeGreaterThan(-1);
      return css.slice(start, css.indexOf('\n}', start));
    };
    const required = [
      '--success-border',
      '--warning-border',
      '--danger-border',
      '--info-border',
      '--button-primary-hover-bg',
    ];
    const missing: string[] = [];
    for (const [name, opener] of [
      ['dark', ':root'],
      ['light', '[data-theme="light"]'],
      ['high-contrast', '[data-theme="high-contrast"]'],
    ] as const) {
      const text = block(opener);
      for (const token of required) {
        if (!new RegExp(`${token}\\s*:`).test(text)) missing.push(`${name}: ${token}`);
      }
    }
    expect(missing).toEqual([]);
  });

  it('has no stale baseline entry (a fixed site must be deleted from the baseline)', () => {
    const actual: Record<string, number> = {};
    for (const f of findings.filter((x) => x.kind === 'fallback-masked')) {
      const key = `${f.ref.file}|${f.token}`;
      actual[key] = (actual[key] ?? 0) + 1;
    }
    const stale = Object.keys(FALLBACK_MASKED_BASELINE).filter((k) => (actual[k] ?? 0) < FALLBACK_MASKED_BASELINE[k]);
    expect(stale.map((k) => `${k}: baseline ${FALLBACK_MASKED_BASELINE[k]}, now ${actual[k] ?? 0}. Lower or delete the entry.`)).toEqual([]);
  });
});
