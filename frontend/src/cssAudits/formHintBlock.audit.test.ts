/// <reference types="node" />
import fs from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import { extractDeclarations, stripComments } from './cssTokenResolution';

/**
 * Bead enhancedchannelmanager-i9kqa. `.form-hint` is documented as "small
 * helper text below inputs" (docs/css_guidelines.md), but the shared rule set
 * no `display`, so on its usual `<small>` / `<span>` it stayed inline and
 * flowed beside a narrow control: the Database Cleanup and backup retention
 * hints in the task editor sat next to their 100px number inputs. The shared
 * rule is now block-level, so a hint always starts on its own line.
 *
 * Inline-looking users checked when this changed: the ones inside flex rows
 * (MergeChannelsModal's `.modal-checkbox-row`, EventSyncPreviewPanel's
 * `.event-sync-preview-actions`) are flex items, which `display` on the item
 * does not move; the rest follow a block or full-width control.
 */
const SRC = path.resolve(__dirname, '..');

function cssFiles(dir: string): string[] {
  return fs.readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) return entry.name === 'node_modules' ? [] : cssFiles(full);
    return entry.name.endsWith('.css') ? [full] : [];
  });
}

const decls = (file: string) => extractDeclarations(stripComments(fs.readFileSync(file, 'utf8')));
const norm = (s: string) => s.replace(/\s+/g, ' ').trim();

describe('.form-hint sits below its control', () => {
  it('is block-level in the shared rule', () => {
    const display = decls(path.join(SRC, 'shared/common.css')).filter(
      (d) => norm(d.selector) === '.form-hint' && d.property === 'display',
    );
    expect(display.map((d) => d.value.trim())).toEqual(['block']);
  });

  it('is not put back inline by any component rule', () => {
    const inline = cssFiles(SRC).flatMap((file) =>
      decls(file)
        .filter(
          (d) =>
            d.property === 'display' &&
            /^inline/.test(d.value.trim()) &&
            norm(d.selector).split(',').some((s) => /\.form-hint(?![\w-])/.test(s)),
        )
        .map((d) => `${path.relative(SRC, file)}: ${norm(d.selector)} { display: ${d.value.trim()} }`),
    );
    expect(inline).toEqual([]);
  });
});
