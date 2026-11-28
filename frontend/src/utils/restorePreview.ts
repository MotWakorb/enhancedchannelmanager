/**
 * When a DBAS restore result may be followed by "Apply these changes" (bead lfv4g).
 *
 * A pure module for the same reason as `taskExecutionStatus`: both restore
 * modals use it and mock the whole API client in their tests.
 */
import type { RestoreReport } from '../services/api';

/**
 * True only for a dry run that actually produced a plan for the destination.
 *
 * Both modals read the report from the task-history row whatever the row's
 * status, and used to offer Apply after any dry run. Two dry-run reports are
 * not plans. One that pre-flight refused never ran an importer, so its empty
 * categories look like "nothing to change" when nothing was checked. One that
 * could not read the destination has counts that describe the archive, not the
 * destination. The backend fails both (`success: false`); this keeps the modal
 * from offering to apply them anyway.
 */
export function canApplyRestorePreview(report: RestoreReport): boolean {
  return report.is_dry_run && !report.preflight_refused && !report.destination_unreadable;
}

/** The refusal reasons pre-flight recorded in `notes`, without their prefix. */
export function preflightRefusalReasons(report: RestoreReport): string[] {
  const prefix = 'pre-flight refused: ';
  return report.notes
    .filter((note) => note.startsWith(prefix))
    .map((note) => note.slice(prefix.length));
}
