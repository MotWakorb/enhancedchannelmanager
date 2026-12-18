/// <reference types="node" />
import fs from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import { extractDeclarations, stripComments } from './cssTokenResolution';

/**
 * Bead enhancedchannelmanager-3bxzn. The visually-hidden utility set
 * `height: 1px !important` but left `min-height` alone, and `min-height` wins
 * over `height`. App.css gives every non-header child of `.main` an 18rem floor
 * (`.main > :not(.route-page-header)`), and the created-channel-profiles
 * announcer is one of those children, so it rendered as a 288px box on every
 * route instead of 1x1. The utility now zeroes both size floors, and these
 * tests keep it that way.
 */
const SRC = path.resolve(__dirname, '..');
const norm = (s: string) => s.replace(/\s+/g, ' ').trim();

function cssFiles(dir: string): string[] {
  return fs.readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) return entry.name === 'node_modules' ? [] : cssFiles(full);
    return entry.name.endsWith('.css') ? [full] : [];
  });
}

const UTILITY_SELECTOR = '.visually-hidden, .sr-only';
const utilityDecls = () =>
  extractDeclarations(stripComments(fs.readFileSync(path.join(SRC, 'shared/common.css'), 'utf8'))).filter(
    (d) => norm(d.selector) === UTILITY_SELECTOR,
  );

describe('visually-hidden utility beats size floors', () => {
  it('zeroes min-width and min-height with !important, so a layout floor cannot grow the 1x1 box', () => {
    const byProperty = new Map(utilityDecls().map((d) => [d.property, norm(d.value)]));
    expect(byProperty.get('min-height')).toBe('0 !important');
    expect(byProperty.get('min-width')).toBe('0 !important');
    expect(byProperty.get('height')).toBe('1px !important');
    expect(byProperty.get('width')).toBe('1px !important');
  });

  it('is not outranked: no other stylesheet declares an !important size floor except the reviewed one', () => {
    // An `!important` min-width/min-height elsewhere could beat the utility on
    // specificity or order. The one that exists sizes a visible input, never a
    // hidden element. A new one must be checked against the utility here.
    const reviewed = new Set(['components/StreamsPane.css|.group-name-row .group-start-input|min-width']);
    const found = cssFiles(SRC).flatMap((file) => {
      const rel = path.relative(SRC, file).split(path.sep).join('/');
      return extractDeclarations(stripComments(fs.readFileSync(file, 'utf8')))
        .filter((d) => /^min-(width|height)$/.test(d.property) && /!important/.test(d.value))
        .filter((d) => !(rel === 'shared/common.css' && norm(d.selector) === UTILITY_SELECTOR))
        .map((d) => `${rel}|${norm(d.selector)}|${d.property}`);
    });
    expect(found.filter((key) => !reviewed.has(key))).toEqual([]);
    expect(found.length).toBeGreaterThan(0);
  });
});
