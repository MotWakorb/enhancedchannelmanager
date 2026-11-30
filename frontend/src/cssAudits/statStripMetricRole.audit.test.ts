/// <reference types="node" />
import fs from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import { extractDeclarations, stripComments } from './cssTokenResolution';

/**
 * Bead enhancedchannelmanager-gezpf. The two headline-metric strips in the app
 * (Channel Pipeline's frozen-band tiles and Normalization Engine's stats row)
 * must both take the P1 metric role (20px / 600 / 1.2), not a private literal.
 * Pipeline's `:where(.channel-pipeline-stats) .stat-value` said 24px.
 */
const SRC = path.resolve(__dirname, '..');

const read = (rel: string) => fs.readFileSync(path.join(SRC, rel), 'utf8');

const declsFor = (rel: string, selector: string) =>
  extractDeclarations(stripComments(read(rel)))
    .filter((d) => d.selector.replace(/\s+/g, ' ').trim() === selector)
    .reduce<Record<string, string>>((acc, d) => ({ ...acc, [d.property]: d.value.trim() }), {});

const STRIPS: ReadonlyArray<readonly [string, string]> = [
  ['components/channelPipeline/ChannelPipelineTab.css', ':where(.channel-pipeline-stats) .stat-value'],
  ['components/settings/NormalizationEngineSection.css', '.norm-engine-stat-value'],
];

function cssFiles(dir: string): string[] {
  return fs.readdirSync(dir, { withFileTypes: true }).flatMap((e) => {
    const item = path.join(dir, e.name);
    if (e.isDirectory()) return e.name === 'cssAudits' || e.name === 'test' ? [] : cssFiles(item);
    return e.name.endsWith('.css') ? [item] : [];
  });
}

describe('headline metric strips use the metric role', () => {
  it('defines the metric role as 20px', () => {
    const index = read('index.css');
    expect(index).toMatch(/--type-metric-size:\s*var\(--text-3xl\)/);
    expect(index).toMatch(/--text-3xl:\s*1\.25rem/);
  });

  it.each(STRIPS)('%s %s takes size, weight and line-height from the role', (file, selector) => {
    const decls = declsFor(file, selector);
    expect({
      'font-size': decls['font-size'],
      'font-weight': decls['font-weight'],
      'line-height': decls['line-height'],
    }).toEqual({
      'font-size': 'var(--type-metric-size)',
      'font-weight': 'var(--type-metric-weight)',
      'line-height': 'var(--type-metric-line-height)',
    });
  });

  it('has no unscoped `.stat-value` rule that sets a font size (a bare name leaks across routes)', () => {
    const offenders: string[] = [];
    for (const file of cssFiles(SRC)) {
      for (const d of extractDeclarations(stripComments(fs.readFileSync(file, 'utf8')))) {
        if (d.property !== 'font-size') continue;
        const bare = d.selector
          .split(',')
          .map((s) => s.replace(/\s+/g, ' ').trim())
          .filter((s) => /(^|\s)\.stat-value(?![\w-])/.test(s) && !/\s/.test(s));
        if (bare.length > 0) offenders.push(`${path.relative(SRC, file)}: ${bare.join(', ')}`);
      }
    }
    expect(offenders).toEqual([]);
  });
});
