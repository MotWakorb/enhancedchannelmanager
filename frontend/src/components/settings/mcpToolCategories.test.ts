/**
 * Drift guard for the MCP Settings "what Claude can do" grid
 * (bead enhancedchannelmanager-s5qh1).
 *
 * The grid in `mcpToolCategories.ts` claims to be the single source of truth
 * for what the MCP server exposes. This test reads the server source
 * (`@mcp.tool()` registrations under mcp-server/, tests excluded) and fails if
 * a registered tool is missing from the grid or the grid names a tool the
 * server does not register.
 *
 * It lives in the frontend suite because "Frontend Tests" is a required CI
 * check, while the "MCP Server Tests" job is not required: a guard there could
 * fail without blocking a merge.
 */
import fs from 'node:fs';
import path from 'node:path';
import { describe, expect, it } from 'vitest';
import { MCP_TOOL_CATEGORIES, MCP_TOOL_TOTAL } from './mcpToolCategories';

// frontend/src/components/settings -> repo root
const REPO_ROOT = path.resolve(__dirname, '..', '..', '..', '..');
const MCP_SERVER_DIR = path.join(REPO_ROOT, 'mcp-server');

function listPythonSources(dir: string): string[] {
  const out: string[] = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    if (entry.name === 'tests' || entry.name === '__pycache__' || entry.name.startsWith('.')) continue;
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) out.push(...listPythonSources(full));
    else if (entry.name.endsWith('.py')) out.push(full);
  }
  return out;
}

/** Names of every function decorated with `@mcp.tool(...)` in the server source. */
function registeredToolNames(): string[] {
  // Decorator line, optional further decorators/blank lines, then the def.
  const re = /^[ \t]*@mcp\.tool\([^\n]*\)[ \t]*\n(?:[ \t]*@[^\n]*\n)*[ \t]*(?:async\s+)?def\s+(\w+)/gm;
  const names: string[] = [];
  for (const file of listPythonSources(MCP_SERVER_DIR)) {
    const src = fs.readFileSync(file, 'utf8');
    for (const m of src.matchAll(re)) names.push(m[1]);
  }
  return names;
}

describe('MCP tool grid inventory', () => {
  const registered = registeredToolNames();
  const gridNames = MCP_TOOL_CATEGORIES.flatMap(c => c.tools.map(t => t.name));

  it('finds the server tool registrations (guards against a broken scan)', () => {
    // The server registers ~200 tools; a scan that finds a handful means the
    // regex or path broke, and the comparisons below would be vacuous.
    expect(registered.length).toBeGreaterThan(150);
    expect(new Set(registered).size).toBe(registered.length);
  });

  it('lists every registered MCP tool in the grid', () => {
    const grid = new Set(gridNames);
    const missing = registered.filter(n => !grid.has(n)).sort();
    expect(missing, `registered but missing from mcpToolCategories.ts: ${missing.join(', ')}`).toEqual([]);
  });

  it('names no tool the server does not register', () => {
    const reg = new Set(registered);
    const unknown = gridNames.filter(n => !reg.has(n)).sort();
    expect(unknown, `in mcpToolCategories.ts but not registered: ${unknown.join(', ')}`).toEqual([]);
  });

  it('lists each tool once and gives each a description', () => {
    const dupes = gridNames.filter((n, i) => gridNames.indexOf(n) !== i);
    expect(dupes).toEqual([]);
    for (const c of MCP_TOOL_CATEGORIES) {
      for (const t of c.tools) expect(t.desc.trim(), `${t.name} desc`).not.toBe('');
    }
  });

  it('reports a total equal to the registered tool count', () => {
    expect(MCP_TOOL_TOTAL).toBe(registered.length);
  });
});

// Bead lqfds.5: delete_saved_backup deletes a saved .zip as well as a .yaml,
// so the grid must not describe it as YAML-only.
describe('MCP tool grid backup wording', () => {
  it('does not call delete_saved_backup YAML-only', () => {
    const tool = MCP_TOOL_CATEGORIES.flatMap(c => c.tools).find(t => t.name === 'delete_saved_backup');
    expect(tool?.desc).not.toMatch(/YAML backup file/);
    expect(tool?.desc).toMatch(/\.zip/);
  });

  // Bead naqpa: ECM refuses both routes to the MCP key, so the grid says so.
  it.each(['create_m3u_account', 'delete_m3u_account'])('says %s is not usable over MCP', (name) => {
    const tool = MCP_TOOL_CATEGORIES.flatMap(c => c.tools).find(t => t.name === name);
    expect(tool?.desc).toMatch(/not usable over MCP \((add|delete) it in M3U Manager\)/);
  });

  // Bead so7fl: ECM refuses the three sync-target writes to the MCP key.
  it.each(['create_sync_target', 'update_sync_target', 'delete_sync_target'])('says %s is not usable over MCP', (name) => {
    const tool = MCP_TOOL_CATEGORIES.flatMap(c => c.tools).find(t => t.name === name);
    expect(tool?.desc).toMatch(/not usable over MCP \((add|edit|delete) it in Backup & Restore > Cross-Instance Sync\)/);
  });

  // Bead vphun: ECM refuses the three cloud-target writes to the MCP key.
  it.each(['create_cloud_target', 'update_cloud_target', 'delete_cloud_target'])('says %s is not usable over MCP', (name) => {
    const tool = MCP_TOOL_CATEGORIES.flatMap(c => c.tools).find(t => t.name === name);
    expect(tool?.desc).toMatch(/not usable over MCP \((add|edit|delete) it in Backup & Restore > Cloud Storage Targets\)/);
  });
});
