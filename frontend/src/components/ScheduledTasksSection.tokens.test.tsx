/**
 * ScheduledTasksSection - colour and icon-size token migration
 * (bead enhancedchannelmanager-jwtl2).
 *
 * The card's running / enabled / failed colours used to be hardcoded hex
 * (#3498db, #2ecc71, #e74c3c) in inline styles, and its icons carried inline
 * pixel sizes. Those now come from theme tokens through ordinary classes, so
 * light, dark and high-contrast each get a contrast-measured value.
 *
 * jsdom does not resolve var() against the real stylesheet, so this pins the
 * contract at the two places it lives: the rendered classes/inline styles and
 * the stylesheet text.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, waitFor } from '@testing-library/react';
import type { TaskStatus } from '../services/api';
import fs from 'node:fs';
import path from 'node:path';

vi.mock('../services/api', async () => {
  const actual = await vi.importActual<typeof import('../services/api')>('../services/api');
  return { ...actual, getSettings: vi.fn(), getTasks: vi.fn() };
});

const notify = {
  success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn(),
  notify: vi.fn(), dismiss: vi.fn(), dismissAll: vi.fn(),
};
vi.mock('../contexts/NotificationContext', () => ({ useNotifications: () => notify }));
vi.mock('./TaskHistoryPanel', () => ({ TaskHistoryPanel: () => null }));

import * as api from '../services/api';
import { ScheduledTasksSection } from './ScheduledTasksSection';

function makeTask(task_id: string, over: Partial<TaskStatus> = {}): TaskStatus {
  return {
    task_id,
    task_name: `Task ${task_id}`,
    task_description: 'desc',
    status: 'idle',
    enabled: true,
    effective_enabled: true,
    progress: {
      total: 0, current: 0, status: 'idle', current_item: null,
      success_count: 0, failed_count: 0, skipped_count: 0,
    } as unknown as TaskStatus['progress'],
    schedule: { schedule_type: 'manual' } as unknown as TaskStatus['schedule'],
    schedules: [],
    last_run: null,
    next_run: null,
    config: {},
    ...over,
  } as TaskStatus;
}

const TASKS = [
  makeTask('running_task', { status: 'running' }),
  makeTask('completed_task', { status: 'completed' }),
  makeTask('failed_task', { status: 'failed' }),
  makeTask('idle_task', { status: 'idle' }),
  makeTask('disabled_task', { enabled: false, effective_enabled: false }),
];

const cssSource = fs.readFileSync(path.resolve(process.cwd(), 'src/components/ScheduledTasksSection.css'), 'utf8');

describe('ScheduledTasksSection token migration', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.getTasks).mockResolvedValue({ tasks: TASKS });
  });

  it('renders no hardcoded hex colour and no inline icon size', async () => {
    const { container } = render(<ScheduledTasksSection />);
    await waitFor(() => expect(container.querySelector('.task-status-icon')).not.toBeNull());

    const offenders: string[] = [];
    container.querySelectorAll<HTMLElement>('[style]').forEach((el) => {
      const style = el.getAttribute('style') ?? '';
      if (/#[0-9a-fA-F]{3,8}\b/.test(style)) offenders.push(`hex: ${style}`);
      if (el.classList.contains('material-icons') && /font-size/i.test(style)) {
        offenders.push(`icon size: ${style}`);
      }
    });
    expect(offenders).toEqual([]);
  });

  it('gives each status icon a state class instead of an inline colour', async () => {
    const { container } = render(<ScheduledTasksSection />);
    await waitFor(() => expect(container.querySelector('.task-status-icon')).not.toBeNull());
    const icons = Array.from(container.querySelectorAll('.task-status-icon'));
    const glyph = (name: string) => icons.find((i) => i.textContent === name);
    expect(glyph('sync')).toHaveClass('task-status-icon--running');
    expect(glyph('pause_circle')).toHaveClass('task-status-icon--muted');
    expect(glyph('check_circle')).toHaveClass('task-status-icon--ok');
    expect(icons.every((i) => !(i as HTMLElement).style.color)).toBe(true);
  });

  it('classes the Status text by state', async () => {
    const { container } = render(<ScheduledTasksSection />);
    await waitFor(() => expect(container.querySelector('.task-status-icon')).not.toBeNull());
    const texts = Array.from(container.querySelectorAll('.task-status-text'));
    const byLabel = (label: string) => texts.find((t) => t.textContent === label);
    expect(byLabel('Running')).toHaveClass('task-status-text--running');
    expect(byLabel('Failed')).toHaveClass('task-status-text--failed');
    expect(byLabel('Completed')).toHaveClass('task-status-text--ok');
    expect(byLabel('Idle')).toHaveClass('task-status-text--ok');
  });

  it('sizes action icons with a class', async () => {
    const { container } = render(<ScheduledTasksSection />);
    await waitFor(() => expect(container.querySelector('.task-status-icon')).not.toBeNull());
    const edit = Array.from(container.querySelectorAll('.material-icons')).find((i) => i.textContent === 'edit');
    expect(edit).toHaveClass('task-action-icon');
  });

  it('the stylesheet uses theme tokens only', () => {
    const body = cssSource.replace(/\/\*[\s\S]*?\*\//g, '');
    expect(body).not.toMatch(/#[0-9a-fA-F]{3,8}\b/);
    expect(body).toMatch(/\.task-status-icon--running[^}]*var\(--info-text\)/);
    expect(body).toMatch(/\.task-status-icon--ok[^}]*var\(--success\)/);
    expect(body).toMatch(/\.task-status-text--failed[^}]*var\(--danger-text\)/);
    // --warning is a fill token; warning-coloured text/glyphs take --warning-text.
    expect(body).toMatch(/\.task-status-icon--warning[^}]*var\(--warning-text\)/);
    expect(body).not.toMatch(/var\(--warning\)/);
    expect(body).toMatch(/\.task-action-icon[^}]*var\(--icon-action\)/);
  });
});
