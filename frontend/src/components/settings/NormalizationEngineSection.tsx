/**
 * NormalizationEngineSection Component
 *
 * Advanced normalization rules management UI for the Settings tab.
 * Allows viewing, creating, editing, and testing normalization rules.
 */
import { Fragment, useState, useEffect, useCallback, useMemo, useRef } from 'react';
import {
  DndContext,
  closestCenter,
  KeyboardSensor,
  PointerSensor,
  useSensor,
  useSensors,
  type DragEndEvent,
} from '@dnd-kit/core';
import {
  arrayMove,
  SortableContext,
  sortableKeyboardCoordinates,
  useSortable,
  verticalListSortingStrategy,
} from '@dnd-kit/sortable';
import { CSS } from '@dnd-kit/utilities';
import * as api from '../../services/api';
import { useNotifications } from '../../contexts/NotificationContext';
import type {
  NormalizationRuleGroup,
  NormalizationRule,
  NormalizationConditionType,
  NormalizationActionType,
  NormalizationConditionLogic,
  NormalizationCondition,
  NormalizationResult,
  TestRuleResult,
  TagGroup,
  TagMatchPosition,
  ApplyToChannelsDiffRow,
  ApplyToChannelsAction,
  ApplyToChannelsActionOverride,
} from '../../types';
import { ModalOverlay } from '../ModalOverlay';
import { useOwnedDialog } from '../../hooks/useOwnedDialog';
import './NormalizationEngineSection.css';
import '../ModalBase.css';
import { CustomSelect, type SelectOption } from '../CustomSelect';

// Condition type options for dropdowns
const CONDITION_TYPES: { value: NormalizationConditionType; label: string; description: string }[] = [
  { value: 'starts_with', label: 'Starts With', description: 'Match text at the beginning' },
  { value: 'ends_with', label: 'Ends With', description: 'Match text at the end' },
  { value: 'contains', label: 'Contains', description: 'Match text anywhere' },
  { value: 'regex', label: 'Regex', description: 'Match using regular expression' },
  { value: 'tag_group', label: 'Tag Group', description: 'Match against a tag vocabulary' },
  { value: 'always', label: 'Always', description: 'Always match (use with caution)' },
];

// Compound conditions carry only {type, value, negate, case_sensitive}: there
// is no tag group id or position, so the engine never evaluates Tag Group in a
// compound entry, and the server refuses it on save (zduak).
const COMPOUND_CONDITION_TYPES = CONDITION_TYPES.filter((ct) => ct.value !== 'tag_group');

/** Options for one compound row. A stored type the picker no longer offers
 *  stays visible (disabled) so the operator sees it and can change it. */
function compoundConditionOptions(currentType: string): SelectOption[] {
  const options: SelectOption[] = COMPOUND_CONDITION_TYPES.map((ct) => ({
    value: ct.value,
    label: ct.label,
  }));
  if (!COMPOUND_CONDITION_TYPES.some((ct) => ct.value === currentType)) {
    const known = CONDITION_TYPES.find((ct) => ct.value === currentType);
    options.push({
      value: currentType,
      label: `${known ? known.label : currentType} (not evaluated in compound mode)`,
      disabled: true,
    });
  }
  return options;
}

// Tag match position options
const TAG_MATCH_POSITIONS: { value: TagMatchPosition; label: string; description: string }[] = [
  { value: 'prefix', label: 'Prefix', description: 'Tag appears at the start' },
  { value: 'suffix', label: 'Suffix', description: 'Tag appears at the end' },
  { value: 'contains', label: 'Anywhere', description: 'Tag appears anywhere in text' },
];

// Action type options for dropdowns
const ACTION_TYPES: { value: NormalizationActionType; label: string; description: string }[] = [
  { value: 'strip_prefix', label: 'Strip Prefix', description: 'Remove matched text from start' },
  { value: 'strip_suffix', label: 'Strip Suffix', description: 'Remove matched text from end' },
  { value: 'remove', label: 'Remove', description: 'Remove matched text' },
  { value: 'replace', label: 'Replace', description: 'Replace matched text with value' },
  { value: 'regex_replace', label: 'Regex Replace', description: 'Replace using regex substitution' },
  { value: 'normalize_prefix', label: 'Normalize Prefix', description: 'Standardize prefix format' },
  { value: 'capitalize', label: 'Capitalize', description: 'Change text capitalization' },
];

// Sample stream names for testing
const SAMPLE_STREAMS = [
  'US: ESPN HD',
  'UK | BBC One FHD',
  'NFL: FOX Sports 1 EAST',
  'CA: TSN 4K',
  'ESPN+ Live',
  'NBA TV HD',
];

interface RuleEditorState {
  isOpen: boolean;
  editingRule: NormalizationRule | null;
  groupId: number | null;
  name: string;
  description: string;
  // Simple condition mode (legacy)
  conditionType: NormalizationConditionType;
  conditionValue: string;
  caseSensitive: boolean;
  // Compound conditions mode
  useCompoundConditions: boolean;
  conditions: NormalizationCondition[];
  conditionLogic: NormalizationConditionLogic;
  // Tag group condition settings
  tagGroupId: number | null;
  tagMatchPosition: TagMatchPosition;
  // bd-0emgo.2: require a strong delimiter (not a bare space) for the tag match.
  requireDelimiter: boolean;
  // Action settings
  actionType: NormalizationActionType;
  actionValue: string;
  stopProcessing: boolean;
  // Else branch settings
  hasElseBranch: boolean;
  elseActionType: NormalizationActionType;
  elseActionValue: string;
}

interface GroupEditorState {
  isOpen: boolean;
  editingGroup: NormalizationRuleGroup | null;
  name: string;
  description: string;
}

// Sortable rule item for drag-and-drop reordering
function SortableRuleItem({
  rule,
  isSelected,
  canDrag,
  onSelect,
  onToggleEnabled,
  onEdit,
  onDelete,
  matchStat,
}: {
  rule: NormalizationRule;
  isSelected: boolean;
  canDrag: boolean;
  onSelect: () => void;
  onToggleEnabled: () => void;
  onEdit: () => void;
  onDelete: () => void;
  matchStat?: api.NormalizationRuleStat | null;
}) {
  const {
    attributes,
    listeners,
    setNodeRef,
    transform,
    transition,
    isDragging,
  } = useSortable({ id: rule.id, disabled: !canDrag });

  const style: React.CSSProperties = {
    transform: CSS.Transform.toString(transform),
    transition,
    opacity: isDragging ? 0.5 : 1,
    zIndex: isDragging ? 1000 : undefined,
  };

  return (
    <div
      ref={setNodeRef}
      style={style}
      className={`norm-engine-rule ${!rule.enabled ? 'disabled' : ''} ${isSelected ? 'selected' : ''} ${isDragging ? 'dragging' : ''}`}
      onClick={onSelect}
    >
      {canDrag && (
        <span
          className="norm-engine-rule-drag-handle"
          {...attributes}
          {...listeners}
        >
          <span className="material-icons">drag_indicator</span>
        </span>
      )}
      <div className="norm-engine-rule-info">
        <span className="norm-engine-rule-name">{rule.name}</span>
        <span className="norm-engine-rule-pattern">
          {rule.condition_type === 'tag_group' ? (
            <>tag_group: {rule.tag_group_name || 'Unknown'} ({rule.tag_match_position})</>
          ) : (
            <>{rule.condition_type}: "{rule.condition_value}"</>
          )}
        </span>
        {matchStat && (
          <span
            className="norm-engine-rule-match-badge"
            title={`Matched ${matchStat.match_count} of ${matchStat.match_count > 0 ? 'the tested' : 'tested'} streams (${matchStat.match_percentage}%)`}
          >
            {matchStat.match_count} match{matchStat.match_count === 1 ? '' : 'es'}
          </span>
        )}
      </div>
      <div className="norm-engine-rule-actions" onClick={(e) => e.stopPropagation()}>
        <label className="norm-engine-toggle small">
          <input
            type="checkbox"
            checked={rule.enabled}
            onChange={onToggleEnabled}
          />
          <span className="norm-engine-toggle-slider"></span>
        </label>
        {!rule.is_builtin && (
          <>
            <button
              className="norm-engine-btn-icon small"
              onClick={onEdit}
              title="Edit rule"
              type="button"
              aria-label="Edit rule"
            >
              <span className="material-icons" aria-hidden="true">edit</span>
            </button>
            <button
              className="norm-engine-btn-icon small danger"
              onClick={onDelete}
              title="Delete rule"
              type="button"
              aria-label="Delete rule"
            >
              <span className="material-icons" aria-hidden="true">delete</span>
            </button>
          </>
        )}
      </div>
    </div>
  );
}

// Sortable group item for drag-and-drop reordering of groups
function SortableGroupItem({
  group,
  children,
}: {
  group: NormalizationRuleGroup;
  children: React.ReactNode;
}) {
  const {
    attributes,
    listeners,
    setNodeRef,
    transform,
    transition,
    isDragging,
  } = useSortable({ id: group.id });

  const style: React.CSSProperties = {
    transform: CSS.Transform.toString(transform),
    transition,
    opacity: isDragging ? 0.5 : 1,
    zIndex: isDragging ? 1000 : undefined,
  };

  return (
    <div
      ref={setNodeRef}
      style={style}
      className={`norm-engine-group ${!group.enabled ? 'disabled' : ''} ${isDragging ? 'dragging' : ''}`}
    >
      <div className="norm-engine-group-drag-handle" {...attributes} {...listeners}>
        <span className="material-icons">drag_indicator</span>
      </div>
      <div className="norm-engine-group-content">
        {children}
      </div>
    </div>
  );
}

export function NormalizationEngineSection() {
  const notifications = useNotifications();
  // Data state
  const [groups, setGroups] = useState<NormalizationRuleGroup[]>([]);
  const [tagGroups, setTagGroups] = useState<TagGroup[]>([]);
  const [loading, setLoading] = useState(true);

  // UI state
  const [expandedGroups, setExpandedGroups] = useState<Set<number>>(new Set());
  // Reorder mode gates the DndContext mounts (outer group reorder + per-group
  // rule reorder). @dnd-kit's useRect() attaches a MutationObserver to
  // document.body for every mounted DndContext; we only mount when the user is
  // actively reordering groups/rules. Without this, the Channel Normalization
  // sub-page leaks ~2.4 MB/s of MutationRecords on Edge with a busy
  // notification stream (gh #207).
  const [isReorderMode, setIsReorderMode] = useState(false);
  const [selectedRule, setSelectedRule] = useState<NormalizationRule | null>(null);

  // Test panel state
  const [testInput, setTestInput] = useState('');
  const [testResults, setTestResults] = useState<NormalizationResult[]>([]);
  const [testing, setTesting] = useState(false);
  const [testPanelExpanded, setTestPanelExpanded] = useState(false);

  // Rule editor state
  const [ruleEditor, setRuleEditor] = useState<RuleEditorState>({
    isOpen: false,
    editingRule: null,
    groupId: null,
    name: '',
    description: '',
    conditionType: 'starts_with',
    conditionValue: '',
    caseSensitive: false,
    useCompoundConditions: false,
    conditions: [],
    conditionLogic: 'AND',
    tagGroupId: null,
    tagMatchPosition: 'prefix',
    requireDelimiter: false,
    actionType: 'strip_prefix',
    actionValue: '',
    stopProcessing: false,
    hasElseBranch: false,
    elseActionType: 'remove',
    elseActionValue: '',
  });
  const [savingRule, setSavingRule] = useState(false);

  // Group editor state
  const [groupEditor, setGroupEditor] = useState<GroupEditorState>({
    isOpen: false,
    editingGroup: null,
    name: '',
    description: '',
  });
  const [savingGroup, setSavingGroup] = useState(false);

  // Live preview state
  const [previewResult, setPreviewResult] = useState<TestRuleResult | null>(null);

  // Rule-match stats (enhancedchannelmanager-hq3de.e) — on-demand only
  // (GET /rule-stats tests every enabled rule against a sample of live
  // stream names, so it's not cheap enough to run on every render).
  const [ruleStats, setRuleStats] = useState<Map<number, api.NormalizationRuleStat> | null>(null);
  const [loadingRuleStats, setLoadingRuleStats] = useState(false);

  // Import/Export state
  const [showImportModal, setShowImportModal] = useState(false);
  const [importYaml, setImportYaml] = useState('');
  const [importOverwrite, setImportOverwrite] = useState(false);
  const [importing, setImporting] = useState(false);
  const importFileRef = useRef<HTMLInputElement>(null);

  // Apply-to-channels state (GH-104, bd-eio04.12)
  const [showApplyModal, setShowApplyModal] = useState(false);
  const [applyLoading, setApplyLoading] = useState(false);
  const [applyExecuting, setApplyExecuting] = useState(false);
  const [applyDiffs, setApplyDiffs] = useState<ApplyToChannelsDiffRow[]>([]);
  const [applyActions, setApplyActions] = useState<Record<number, ApplyToChannelsAction>>({});
  // bd-eio04.12: rows whose rule-trace drawer is currently expanded
  const [applyExpandedRows, setApplyExpandedRows] = useState<Set<number>>(new Set());
  // bd-eio04.12: per conflict group (keyed by lowercased proposed_name),
  // which channel_id the user picked as the winner. The winner defaults
  // to unset so Execute stays disabled until the user chooses explicitly.
  const [conflictGroupWinners, setConflictGroupWinners] = useState<Record<string, number>>({});
  // bd-eio04.12: confirm-modal + post-execute summary
  const [showApplyConfirm, setShowApplyConfirm] = useState(false);
  const [applyResultSummary, setApplyResultSummary] =
    useState<{
      renamed: number;
      merged: number;
      skipped: number;
      errors: number;
      ruleSetHash?: string;
    } | null>(null);
  const { titleId: ruleTitleId, containerRef: ruleContainerRef } = useOwnedDialog(ruleEditor.isOpen);
  const { titleId: importTitleId, containerRef: importContainerRef } = useOwnedDialog(showImportModal);
  const { titleId: applyTitleId, containerRef: applyContainerRef } = useOwnedDialog(showApplyModal);
  const { titleId: groupTitleId, containerRef: groupContainerRef } = useOwnedDialog(groupEditor.isOpen);

  // Drag-and-drop sensors for rule reordering
  const sensors = useSensors(
    useSensor(PointerSensor, {
      activationConstraint: {
        distance: 8,
      },
    }),
    useSensor(KeyboardSensor, {
      coordinateGetter: sortableKeyboardCoordinates,
    })
  );

  // Load groups, rules, and tag groups
  const loadData = useCallback(async () => {
    try {
      setLoading(true);
      const [rulesResponse, tagsResponse] = await Promise.all([
        api.getNormalizationRules(),
        api.getTagGroups(),
      ]);
      setGroups(rulesResponse.groups);
      setTagGroups(tagsResponse.groups);
    } catch (err) {
      notifications.error(err instanceof Error ? err.message : 'Failed to load rules', 'Normalization');
    } finally {
      setLoading(false);
    }
  }, [notifications]);

  useEffect(() => {
    loadData();
  }, [loadData]);

  // Toggle group expansion
  const toggleGroup = useCallback((groupId: number) => {
    setExpandedGroups((prev) => {
      const next = new Set(prev);
      if (next.has(groupId)) {
        next.delete(groupId);
      } else {
        next.add(groupId);
      }
      return next;
    });
  }, []);

  // Handle rule drag end for reordering
  const handleRuleDragEnd = useCallback(async (event: DragEndEvent, group: NormalizationRuleGroup) => {
    const { active, over } = event;

    if (!over || active.id === over.id || !group.rules) {
      return;
    }

    const oldIndex = group.rules.findIndex((r) => r.id === active.id);
    const newIndex = group.rules.findIndex((r) => r.id === over.id);

    if (oldIndex === -1 || newIndex === -1) {
      return;
    }

    // Optimistically update local state
    const newRules = arrayMove(group.rules, oldIndex, newIndex);
    setGroups((prev) =>
      prev.map((g) =>
        g.id === group.id ? { ...g, rules: newRules } : g
      )
    );

    // Persist to backend
    try {
      const ruleIds = newRules.map((r) => r.id);
      await api.reorderNormalizationRules(group.id, ruleIds);
    } catch (err) {
      // Revert on error
      notifications.error(err instanceof Error ? err.message : 'Failed to reorder rules', 'Normalization');
      await loadData();
    }
  }, [loadData, notifications]);

  // Handle group drag end for reordering
  const handleGroupDragEnd = useCallback(async (event: DragEndEvent) => {
    const { active, over } = event;

    if (!over || active.id === over.id) {
      return;
    }

    const oldIndex = groups.findIndex((g) => g.id === active.id);
    const newIndex = groups.findIndex((g) => g.id === over.id);

    if (oldIndex === -1 || newIndex === -1) {
      return;
    }

    // Optimistically update local state
    const newGroups = arrayMove(groups, oldIndex, newIndex);
    setGroups(newGroups);

    // Persist to backend
    try {
      const groupIds = newGroups.map((g) => g.id);
      await api.reorderNormalizationGroups(groupIds);
    } catch (err) {
      // Revert on error
      notifications.error(err instanceof Error ? err.message : 'Failed to reorder groups', 'Normalization');
      await loadData();
    }
  }, [groups, loadData, notifications]);

  // Toggle group enabled state
  const toggleGroupEnabled = useCallback(async (group: NormalizationRuleGroup) => {
    const newEnabled = !group.enabled;
    // Optimistic update
    setGroups((prev) =>
      prev.map((g) => (g.id === group.id ? { ...g, enabled: newEnabled } : g))
    );
    try {
      await api.updateNormalizationGroup(group.id, { enabled: newEnabled });
    } catch (err) {
      // Revert on error
      setGroups((prev) =>
        prev.map((g) => (g.id === group.id ? { ...g, enabled: !newEnabled } : g))
      );
      notifications.error(err instanceof Error ? err.message : 'Failed to update group', 'Normalization');
    }
  }, [notifications]);

  // Toggle rule enabled state
  const toggleRuleEnabled = useCallback(async (rule: NormalizationRule) => {
    const newEnabled = !rule.enabled;
    // Optimistic update
    setGroups((prev) =>
      prev.map((g) => ({
        ...g,
        rules: g.rules?.map((r) =>
          r.id === rule.id ? { ...r, enabled: newEnabled } : r
        ),
      }))
    );
    try {
      await api.updateNormalizationRule(rule.id, { enabled: newEnabled });
    } catch (err) {
      // Revert on error
      setGroups((prev) =>
        prev.map((g) => ({
          ...g,
          rules: g.rules?.map((r) =>
            r.id === rule.id ? { ...r, enabled: !newEnabled } : r
          ),
        }))
      );
      notifications.error(err instanceof Error ? err.message : 'Failed to update rule', 'Normalization');
    }
  }, [notifications]);

  // Delete rule
  const deleteRule = useCallback(async (rule: NormalizationRule) => {
    if (!confirm(`Delete rule "${rule.name}"?`)) return;
    try {
      await api.deleteNormalizationRule(rule.id);
      await loadData();
      if (selectedRule?.id === rule.id) {
        setSelectedRule(null);
      }
    } catch (err) {
      notifications.error(err instanceof Error ? err.message : 'Failed to delete rule', 'Normalization');
    }
  }, [loadData, selectedRule, notifications]);

  // Delete group
  const deleteGroup = useCallback(async (group: NormalizationRuleGroup) => {
    if (!confirm(`Delete group "${group.name}" and all its rules?`)) return;
    try {
      await api.deleteNormalizationGroup(group.id);
      await loadData();
    } catch (err) {
      notifications.error(err instanceof Error ? err.message : 'Failed to delete group', 'Normalization');
    }
  }, [loadData, notifications]);

  // Open rule editor for new rule
  const openNewRuleEditor = useCallback((groupId: number) => {
    setRuleEditor({
      isOpen: true,
      editingRule: null,
      groupId,
      name: '',
      description: '',
      conditionType: 'starts_with',
      conditionValue: '',
      caseSensitive: false,
      useCompoundConditions: false,
      conditions: [],
      conditionLogic: 'AND',
      tagGroupId: null,
      tagMatchPosition: 'prefix',
      requireDelimiter: false,
      actionType: 'strip_prefix',
      actionValue: '',
      stopProcessing: false,
      hasElseBranch: false,
      elseActionType: 'remove',
      elseActionValue: '',
    });
    setPreviewResult(null);
  }, []);

  // Open rule editor for editing
  const openEditRuleEditor = useCallback((rule: NormalizationRule) => {
    const hasCompoundConditions = !!(rule.conditions && rule.conditions.length > 0);
    setRuleEditor({
      isOpen: true,
      editingRule: rule,
      groupId: rule.group_id,
      name: rule.name,
      description: rule.description || '',
      conditionType: rule.condition_type,
      conditionValue: rule.condition_value || '',
      caseSensitive: rule.case_sensitive ?? false,
      useCompoundConditions: hasCompoundConditions,
      conditions: rule.conditions || [],
      conditionLogic: rule.condition_logic || 'AND',
      tagGroupId: rule.tag_group_id || null,
      tagMatchPosition: rule.tag_match_position || 'prefix',
      requireDelimiter: rule.require_delimiter ?? false,
      actionType: rule.action_type,
      actionValue: rule.action_value || '',
      stopProcessing: rule.stop_processing,
      hasElseBranch: !!(rule.else_action_type),
      elseActionType: rule.else_action_type || 'remove',
      elseActionValue: rule.else_action_value || '',
    });
    setPreviewResult(null);
  }, []);

  // Close rule editor
  const closeRuleEditor = useCallback(() => {
    if (savingRule) return;
    setRuleEditor((prev) => ({ ...prev, isOpen: false }));
    setPreviewResult(null);
  }, [savingRule]);

  // Save rule
  const saveRule = useCallback(async () => {
    setSavingRule(true);
    try {
      // Build the request with compound conditions if enabled
      const conditionsData = ruleEditor.useCompoundConditions && ruleEditor.conditions.length > 0
        ? ruleEditor.conditions
        : undefined;
      const conditionLogicData = ruleEditor.useCompoundConditions
        ? ruleEditor.conditionLogic
        : undefined;

      // Tag group fields (only when condition type is tag_group)
      const tagGroupId = ruleEditor.conditionType === 'tag_group' ? ruleEditor.tagGroupId : null;
      const tagMatchPosition = ruleEditor.conditionType === 'tag_group' ? ruleEditor.tagMatchPosition : null;
      // require_delimiter only applies to tag_group prefix/suffix matches; send
      // false for any non-tag_group rule so it never carries a stale flag.
      const requireDelimiter = ruleEditor.conditionType === 'tag_group' ? ruleEditor.requireDelimiter : false;

      // Else branch fields (only when enabled)
      const elseActionType = ruleEditor.hasElseBranch ? ruleEditor.elseActionType : null;
      const elseActionValue = ruleEditor.hasElseBranch ? (ruleEditor.elseActionValue || null) : null;

      if (ruleEditor.editingRule) {
        // Update existing rule
        await api.updateNormalizationRule(ruleEditor.editingRule.id, {
          name: ruleEditor.name,
          description: ruleEditor.description || undefined,
          condition_type: ruleEditor.conditionType,
          condition_value: ruleEditor.conditionValue || undefined,
          case_sensitive: ruleEditor.caseSensitive,
          conditions: ruleEditor.useCompoundConditions ? conditionsData : null,  // null to clear compound conditions
          condition_logic: conditionLogicData,
          tag_group_id: tagGroupId,
          tag_match_position: tagMatchPosition,
          require_delimiter: requireDelimiter,
          action_type: ruleEditor.actionType,
          action_value: ruleEditor.actionValue || undefined,
          stop_processing: ruleEditor.stopProcessing,
          else_action_type: elseActionType,
          else_action_value: elseActionValue,
        });
      } else if (ruleEditor.groupId) {
        // Create new rule
        await api.createNormalizationRule({
          group_id: ruleEditor.groupId,
          name: ruleEditor.name,
          description: ruleEditor.description || undefined,
          condition_type: ruleEditor.conditionType,
          condition_value: ruleEditor.conditionValue || undefined,
          case_sensitive: ruleEditor.caseSensitive,
          conditions: conditionsData,
          condition_logic: conditionLogicData,
          tag_group_id: tagGroupId ?? undefined,
          tag_match_position: tagMatchPosition ?? undefined,
          require_delimiter: requireDelimiter,
          action_type: ruleEditor.actionType,
          action_value: ruleEditor.actionValue || undefined,
          stop_processing: ruleEditor.stopProcessing,
          else_action_type: elseActionType ?? undefined,
          else_action_value: elseActionValue ?? undefined,
        });
      }
      closeRuleEditor();
      await loadData();
    } catch (err) {
      notifications.error(err instanceof Error ? err.message : 'Failed to save rule', 'Normalization');
    } finally {
      setSavingRule(false);
    }
  }, [ruleEditor, closeRuleEditor, loadData, notifications]);

  // Open group editor for new group
  const openNewGroupEditor = useCallback(() => {
    setGroupEditor({
      isOpen: true,
      editingGroup: null,
      name: '',
      description: '',
    });
  }, []);

  // Open group editor for editing
  const openEditGroupEditor = useCallback((group: NormalizationRuleGroup) => {
    setGroupEditor({
      isOpen: true,
      editingGroup: group,
      name: group.name,
      description: group.description || '',
    });
  }, []);

  // Close group editor
  const closeGroupEditor = useCallback(() => {
    if (savingGroup) return;
    setGroupEditor((prev) => ({ ...prev, isOpen: false }));
  }, [savingGroup]);

  // Save group
  const saveGroup = useCallback(async () => {
    setSavingGroup(true);
    try {
      if (groupEditor.editingGroup) {
        await api.updateNormalizationGroup(groupEditor.editingGroup.id, {
          name: groupEditor.name,
          description: groupEditor.description || undefined,
        });
      } else {
        const maxPriority = groups.length > 0 ? Math.max(...groups.map((g) => g.priority)) + 1 : 0;
        await api.createNormalizationGroup({
          name: groupEditor.name,
          description: groupEditor.description || undefined,
          priority: maxPriority,
        });
      }
      closeGroupEditor();
      await loadData();
    } catch (err) {
      notifications.error(err instanceof Error ? err.message : 'Failed to save group', 'Normalization');
    } finally {
      setSavingGroup(false);
    }
  }, [groupEditor, groups, closeGroupEditor, loadData, notifications]);

  // Test normalization
  const runTest = useCallback(async () => {
    const texts = testInput.trim()
      ? testInput.split('\n').filter((t) => t.trim())
      : SAMPLE_STREAMS;

    try {
      setTesting(true);
      const response = await api.testNormalizationBatch(texts);
      setTestResults(response.results);
    } catch (err) {
      notifications.error(err instanceof Error ? err.message : 'Failed to test normalization', 'Normalization');
    } finally {
      setTesting(false);
    }
  }, [testInput, notifications]);

  // Live preview for rule editor
  const updatePreview = useCallback(async () => {
    // Check if we have enough info to preview
    if (ruleEditor.useCompoundConditions) {
      if (ruleEditor.conditions.length === 0) {
        setPreviewResult(null);
        return;
      }
    } else if (ruleEditor.conditionType === 'tag_group') {
      // Tag group condition needs a tag group selected
      if (!ruleEditor.tagGroupId) {
        setPreviewResult(null);
        return;
      }
    } else if (ruleEditor.conditionType !== 'always') {
      // Other simple conditions need a value
      if (!ruleEditor.conditionValue) {
        setPreviewResult(null);
        return;
      }
    }

    const sampleText = testInput.trim().split('\n')[0] || SAMPLE_STREAMS[0];

    try {
      const result = await api.testNormalizationRule({
        text: sampleText,
        condition_type: ruleEditor.conditionType,
        condition_value: ruleEditor.conditionValue,
        case_sensitive: ruleEditor.caseSensitive,
        stop_processing: ruleEditor.stopProcessing,
        conditions: ruleEditor.useCompoundConditions ? ruleEditor.conditions : undefined,
        condition_logic: ruleEditor.useCompoundConditions ? ruleEditor.conditionLogic : undefined,
        tag_group_id: ruleEditor.conditionType === 'tag_group' ? ruleEditor.tagGroupId ?? undefined : undefined,
        tag_match_position: ruleEditor.conditionType === 'tag_group' ? ruleEditor.tagMatchPosition : undefined,
        require_delimiter: ruleEditor.conditionType === 'tag_group' ? ruleEditor.requireDelimiter : undefined,
        action_type: ruleEditor.actionType,
        action_value: ruleEditor.actionValue || undefined,
        else_action_type: ruleEditor.hasElseBranch ? ruleEditor.elseActionType : undefined,
        else_action_value: ruleEditor.hasElseBranch ? (ruleEditor.elseActionValue || undefined) : undefined,
      });
      setPreviewResult(result);
    } catch {
      setPreviewResult(null);
    }
  }, [ruleEditor, testInput]);

  // Update preview when rule editor changes
  useEffect(() => {
    if (ruleEditor.isOpen) {
      const timer = setTimeout(updatePreview, 300);
      return () => clearTimeout(timer);
    }
  }, [ruleEditor.isOpen, ruleEditor.conditionType, ruleEditor.conditionValue, ruleEditor.caseSensitive, ruleEditor.useCompoundConditions, ruleEditor.conditions, ruleEditor.conditionLogic, ruleEditor.tagGroupId, ruleEditor.tagMatchPosition, ruleEditor.requireDelimiter, ruleEditor.actionType, ruleEditor.actionValue, ruleEditor.hasElseBranch, ruleEditor.elseActionType, ruleEditor.elseActionValue, updatePreview]);

  // Export rules as YAML
  const handleExportRules = useCallback(async () => {
    try {
      const yaml = await api.exportNormalizationRulesYaml();
      const blob = new Blob([yaml], { type: 'application/x-yaml' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = 'normalization-rules.yaml';
      a.click();
      URL.revokeObjectURL(url);
      notifications.success('Rules exported successfully', 'Normalization');
    } catch (err) {
      notifications.error(err instanceof Error ? err.message : 'Failed to export rules', 'Normalization');
    }
  }, [notifications]);

  // Import rules from YAML
  const handleImportRules = useCallback(async () => {
    if (!importYaml.trim()) return;
    setImporting(true);
    try {
      const result = await api.importNormalizationRulesYaml(importYaml, importOverwrite);
      notifications.success(
        `Imported ${result.created_groups} groups, ${result.created_rules} rules` +
        (result.skipped_groups > 0 ? ` (${result.skipped_groups} groups skipped — already exist)` : ''),
        'Normalization'
      );
      setShowImportModal(false);
      setImportYaml('');
      setImportOverwrite(false);
      await loadData();
    } catch (err) {
      notifications.error(err instanceof Error ? err.message : 'Failed to import rules', 'Normalization');
    } finally {
      setImporting(false);
    }
  }, [importYaml, importOverwrite, loadData, notifications]);

  // Handle file selection for import
  const handleImportFile = useCallback((e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    const reader = new FileReader();
    reader.onload = (ev) => {
      setImportYaml(ev.target?.result as string);
    };
    reader.readAsText(file);
    e.target.value = '';
  }, []);

  // Rule-match stats (enhancedchannelmanager-hq3de.e). Toggle: load on first
  // click, clear (hide badges) on a second click rather than re-fetching —
  // an operator re-checking numbers clicks it again explicitly.
  const handleToggleRuleStats = useCallback(async () => {
    if (ruleStats) {
      setRuleStats(null);
      return;
    }
    setLoadingRuleStats(true);
    try {
      const result = await api.getNormalizationRuleStats();
      setRuleStats(new Map(result.rule_stats.map((s) => [s.rule_id, s])));
    } catch (err) {
      notifications.error(err instanceof Error ? err.message : 'Failed to load rule stats', 'Normalization');
    } finally {
      setLoadingRuleStats(false);
    }
  }, [ruleStats, notifications]);

  // ------------------------------------------------------------------
  // Apply-to-channels handlers (GH-104)
  // ------------------------------------------------------------------

  // Open the modal and load the preview diff
  const openApplyModal = useCallback(async () => {
    setShowApplyModal(true);
    setApplyLoading(true);
    setApplyDiffs([]);
    setApplyActions({});
    try {
      const result = await api.previewApplyNormalizationToChannels();
      setApplyDiffs(result.diffs);
      // Seed per-row actions with the server's suggestion, but default
      // collisions to 'skip' so nothing destructive happens by accident.
      const seeded: Record<number, ApplyToChannelsAction> = {};
      result.diffs.forEach((row) => {
        seeded[row.channel_id] = row.collision ? 'skip' : 'rename';
      });
      setApplyActions(seeded);
    } catch (err) {
      notifications.error(
        err instanceof Error ? err.message : 'Failed to load preview',
        'Normalization'
      );
      setShowApplyModal(false);
    } finally {
      setApplyLoading(false);
    }
  }, [notifications]);

  // Update the action for a single row
  const setApplyAction = useCallback(
    (channelId: number, action: ApplyToChannelsAction) => {
      setApplyActions((prev) => ({ ...prev, [channelId]: action }));
    },
    []
  );

  // Bulk-set all non-colliding rows to 'rename'
  const handleAcceptAllNonColliding = useCallback(() => {
    setApplyActions((prev) => {
      const next = { ...prev };
      applyDiffs.forEach((row) => {
        if (!row.collision) {
          next[row.channel_id] = 'rename';
        }
      });
      return next;
    });
  }, [applyDiffs]);

  // Toggle the rule-trace drawer for a row (bd-eio04.12).
  const toggleApplyRowExpanded = useCallback((channelId: number) => {
    setApplyExpandedRows((prev) => {
      const next = new Set(prev);
      if (next.has(channelId)) {
        next.delete(channelId);
      } else {
        next.add(channelId);
      }
      return next;
    });
  }, []);

  // Group rows that would rename to the same target name. Two flavors:
  //   (i)  "collision" rows target a pre-existing channel outside this
  //        preview set — each is its own 1-row group with an "existing
  //        channel" winner pre-selected (merge into existing).
  //   (ii) "source collision" groups are two or more rows in this preview
  //        set whose proposed_name lands on the same target — the user
  //        must pick exactly one winner before Execute enables.
  // bd-eio04.12.
  const conflictGroups = useMemo(() => {
    const byTarget = new Map<string, ApplyToChannelsDiffRow[]>();
    applyDiffs.forEach((row) => {
      const key = (row.proposed_name || '').toLowerCase();
      if (!key) return;
      const bucket = byTarget.get(key) || [];
      bucket.push(row);
      byTarget.set(key, bucket);
    });
    const groups: Array<{
      key: string;
      rows: ApplyToChannelsDiffRow[];
      kind: 'source' | 'existing' | 'none';
    }> = [];
    byTarget.forEach((rows, key) => {
      if (rows.length > 1) {
        groups.push({ key, rows, kind: 'source' });
      } else if (rows[0].collision) {
        groups.push({ key, rows, kind: 'existing' });
      } else {
        groups.push({ key, rows, kind: 'none' });
      }
    });
    return groups;
  }, [applyDiffs]);

  // Map channel_id -> conflict group index (1-based for display badges).
  const conflictGroupIndexByChannelId = useMemo(() => {
    const map = new Map<number, number>();
    let badge = 0;
    conflictGroups.forEach((grp) => {
      if (grp.kind === 'source' || grp.kind === 'existing') {
        badge += 1;
        grp.rows.forEach((row) => map.set(row.channel_id, badge));
      }
    });
    return map;
  }, [conflictGroups]);

  // Source-collision groups that still need a winner before Execute enables.
  const unresolvedSourceGroupKeys = useMemo(() => {
    return conflictGroups
      .filter((g) => g.kind === 'source' && conflictGroupWinners[g.key] == null)
      .map((g) => g.key);
  }, [conflictGroups, conflictGroupWinners]);

  const canExecute = useMemo(() => {
    if (applyDiffs.length === 0) return false;
    if (unresolvedSourceGroupKeys.length > 0) return false;
    return true;
  }, [applyDiffs, unresolvedSourceGroupKeys]);

  // Pick the winner inside a source-collision group. Non-winners flip to
  // 'skip' automatically so the user can't double-rename onto the same
  // target.
  const pickConflictWinner = useCallback(
    (groupKey: string, winnerChannelId: number) => {
      setConflictGroupWinners((prev) => ({ ...prev, [groupKey]: winnerChannelId }));
      setApplyActions((prev) => {
        const next = { ...prev };
        conflictGroups
          .find((g) => g.key === groupKey)
          ?.rows.forEach((row) => {
            if (row.channel_id === winnerChannelId) {
              next[row.channel_id] = row.collision ? 'merge' : 'rename';
            } else {
              next[row.channel_id] = 'skip';
            }
          });
        return next;
      });
    },
    [conflictGroups]
  );

  // Execute the selected actions — now gated by a confirmation modal.
  const handleExecuteApply = useCallback(async () => {
    const overrides: ApplyToChannelsActionOverride[] = applyDiffs.map((row) => {
      const action = applyActions[row.channel_id] || 'skip';
      const entry: ApplyToChannelsActionOverride = {
        channel_id: row.channel_id,
        action,
      };
      if (action === 'merge' && row.collision_target_id != null) {
        entry.merge_target_id = row.collision_target_id;
      }
      return entry;
    });

    setApplyExecuting(true);
    try {
      const result = await api.executeApplyNormalizationToChannels(overrides);
      const summary =
        `Renamed ${result.renamed.length}, ` +
        `merged ${result.merged.length}, ` +
        `skipped ${result.skipped.length}` +
        (result.errors.length > 0 ? `, errors ${result.errors.length}` : '');
      if (result.errors.length > 0) {
        notifications.warning(summary, 'Normalization');
      } else {
        notifications.success(summary, 'Normalization');
      }
      // Surface the post-execute summary inline so the user sees counts +
      // journal-log link without dismissing the modal (bd-eio04.12).
      setApplyResultSummary({
        renamed: result.renamed.length,
        merged: result.merged.length,
        skipped: result.skipped.length,
        errors: result.errors.length,
        ruleSetHash: result.rule_set_hash,
      });
      setShowApplyConfirm(false);
      setApplyDiffs([]);
      setApplyActions({});
      setApplyExpandedRows(new Set());
      setConflictGroupWinners({});
    } catch (err) {
      notifications.error(
        err instanceof Error ? err.message : 'Failed to apply normalization',
        'Normalization'
      );
    } finally {
      setApplyExecuting(false);
    }
  }, [applyActions, applyDiffs, notifications]);

  const closeApplyModal = useCallback(() => {
    if (applyExecuting) return;
    setShowApplyModal(false);
    setApplyDiffs([]);
    setApplyActions({});
    setApplyExpandedRows(new Set());
    setConflictGroupWinners({});
    setApplyResultSummary(null);
    setShowApplyConfirm(false);
  }, [applyExecuting]);

  // Stats
  const stats = useMemo(() => {
    let totalRules = 0;
    let enabledRules = 0;
    let builtinRules = 0;

    groups.forEach((group) => {
      group.rules?.forEach((rule) => {
        totalRules++;
        if (rule.enabled) enabledRules++;
        if (rule.is_builtin) builtinRules++;
      });
    });

    return {
      totalGroups: groups.length,
      enabledGroups: groups.filter((g) => g.enabled).length,
      totalRules,
      enabledRules,
      builtinRules,
      customRules: totalRules - builtinRules,
    };
  }, [groups]);

  if (loading) {
    return (
      <div className="norm-engine-section">
        <div className="loading-state">
          <span className="material-icons spinning">sync</span>
          Loading normalization rules...
        </div>
      </div>
    );
  }

  return (
    <div className="norm-engine-section">
      {/* Header */}
      <div className="norm-engine-header">
        <div className="norm-engine-title-wrapper">
          <span className="material-icons norm-engine-icon">auto_fix_high</span>
          <h3 className="norm-engine-title">Normalization Rules Engine</h3>
        </div>
        <div className="norm-engine-header-actions">
          <button
            className="norm-engine-btn"
            onClick={handleExportRules}
            type="button"
            title="Export rules as YAML"
          >
            <span className="material-icons">download</span>
            Export
          </button>
          <button
            className="norm-engine-btn"
            onClick={() => setShowImportModal(true)}
            type="button"
            title="Import rules from YAML"
          >
            <span className="material-icons">upload</span>
            Import
          </button>
          <button
            className="norm-engine-btn"
            onClick={openApplyModal}
            type="button"
            title="Apply enabled rules to existing channels (preview first)"
            data-testid="apply-to-channels-btn"
          >
            <span className="material-icons">published_with_changes</span>
            Apply to existing channels
          </button>
          <button
            className="norm-engine-btn"
            onClick={handleToggleRuleStats}
            type="button"
            disabled={loadingRuleStats}
            title={ruleStats ? 'Hide rule match counts' : 'Show how many streams each rule matches'}
            data-testid="rule-stats-btn"
          >
            <span className={`material-icons ${loadingRuleStats ? 'spinning' : ''}`}>
              {loadingRuleStats ? 'sync' : 'insights'}
            </span>
            {loadingRuleStats ? 'Loading stats...' : ruleStats ? 'Hide Rule Stats' : 'Rule Stats'}
          </button>
          <button
            className="norm-engine-btn"
            onClick={() => setIsReorderMode((v) => !v)}
            type="button"
            title={isReorderMode ? 'Exit reorder mode' : 'Reorder groups and rules'}
          >
            <span className="material-icons">
              {isReorderMode ? 'check' : 'reorder'}
            </span>
            {isReorderMode ? 'Done' : 'Reorder'}
          </button>
          <button
            className="norm-engine-btn norm-engine-btn-primary"
            onClick={openNewGroupEditor}
            type="button"
          >
            <span className="material-icons">add</span>
            New Group
          </button>
        </div>
      </div>

      <p className="norm-engine-subtitle">
        Configure rules to automatically normalize stream names when creating channels.
        Rules are processed in priority order within each group.
      </p>

      {/* Stats */}
      <div className="norm-engine-stats">
        <div className="norm-engine-stat">
          <span className="norm-engine-stat-value">{stats.enabledGroups}/{stats.totalGroups}</span>
          <span className="norm-engine-stat-label">Groups Active</span>
        </div>
        <div className="norm-engine-stat">
          <span className="norm-engine-stat-value">{stats.enabledRules}/{stats.totalRules}</span>
          <span className="norm-engine-stat-label">Rules Active</span>
        </div>
        <div className="norm-engine-stat">
          <span className="norm-engine-stat-value">{stats.builtinRules}</span>
          <span className="norm-engine-stat-label">Built-in</span>
        </div>
        <div className="norm-engine-stat">
          <span className="norm-engine-stat-value">{stats.customRules}</span>
          <span className="norm-engine-stat-label">Custom</span>
        </div>
      </div>

      {/* Collapsible Test Panel */}
      <div className={`norm-engine-test-panel collapsible ${testPanelExpanded ? 'expanded' : ''}`}>
        <div
          className="norm-engine-test-header clickable"
          onClick={() => setTestPanelExpanded(!testPanelExpanded)}
        >
          <span className={`material-icons norm-engine-expand ${testPanelExpanded ? 'expanded' : ''}`}>
            chevron_right
          </span>
          <span className="material-icons">science</span>
          <h4>Test Rules</h4>
        </div>

        {testPanelExpanded && (
          <div className="norm-engine-test-body">
            <div className="norm-engine-test-input">
              <textarea
                placeholder="Enter stream names to test (one per line)&#10;or leave empty to use samples..."
                value={testInput}
                onChange={(e) => setTestInput(e.target.value)}
                rows={4}
              />
              <button
                className="norm-engine-btn norm-engine-btn-primary"
                onClick={runTest}
                disabled={testing}
                type="button"
              >
                {testing ? (
                  <>
                    <span className="material-icons spinning">sync</span>
                    Testing...
                  </>
                ) : (
                  <>
                    <span className="material-icons">play_arrow</span>
                    Run Test
                  </>
                )}
              </button>
            </div>

            {testResults.length > 0 && (
              <div className="norm-engine-test-results">
                <h5>Results</h5>
                {testResults.map((result, index) => (
                  <div key={index} className="norm-engine-test-result">
                    <div className="norm-engine-test-original">
                      <span className="label">Original:</span>
                      <span className="value">{result.original}</span>
                    </div>
                    <div className="norm-engine-test-arrow">
                      <span className="material-icons">arrow_downward</span>
                    </div>
                    <div className="norm-engine-test-normalized">
                      <span className="label">Normalized:</span>
                      <span className="value">{result.normalized}</span>
                    </div>
                    {result.transformations && result.transformations.length > 0 && (
                      <div className="norm-engine-test-transforms">
                        {result.transformations.map((t, i) => (
                          <div key={i} className="norm-engine-test-transform">
                            <span className="material-icons">chevron_right</span>
                            Rule {t.rule_id}: "{t.before}" → "{t.after}"
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
      </div>

      {/* Groups and Rules */}
      <div className="norm-engine-groups">
        {isReorderMode ? (
          <DndContext
            sensors={sensors}
            collisionDetection={closestCenter}
            onDragEnd={handleGroupDragEnd}
          >
            <SortableContext
              items={groups.map((g) => g.id)}
              strategy={verticalListSortingStrategy}
            >
              {groups.map((group) => (
                <SortableGroupItem key={group.id} group={group}>
                  <div
                  className="norm-engine-group-header"
                  onClick={() => toggleGroup(group.id)}
                  role="button"
                  tabIndex={0}
                  aria-expanded={expandedGroups.has(group.id)}
                  onKeyDown={(e) => {
                    if (e.target !== e.currentTarget) return;
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.preventDefault();
                      toggleGroup(group.id);
                    }
                  }}
                >
                <span className={`material-icons norm-engine-expand ${expandedGroups.has(group.id) ? 'expanded' : ''}`}>
                  chevron_right
                </span>
                <div className="norm-engine-group-info">
                  <span className="norm-engine-group-name">{group.name}</span>
                  {group.is_builtin && (
                    <span className="norm-engine-badge builtin">Built-in</span>
                  )}
                  <span className="norm-engine-group-count">
                    {group.rules?.length || 0} rule{(group.rules?.length ?? 0) === 1 ? '' : 's'}
                  </span>
                </div>
                <div className="norm-engine-group-actions" onClick={(e) => e.stopPropagation()}>
                  <label className="norm-engine-toggle">
                    <input
                      type="checkbox"
                      checked={group.enabled}
                      onChange={() => toggleGroupEnabled(group)}
                    />
                    <span className="norm-engine-toggle-slider"></span>
                  </label>
                  {!group.is_builtin && (
                    <>
                      <button
                        className="norm-engine-btn-icon"
                        onClick={() => openEditGroupEditor(group)}
                        title="Edit group"
                        type="button"
                        aria-label="Edit group"
                      >
                        <span className="material-icons" aria-hidden="true">edit</span>
                      </button>
                      <button
                        className="norm-engine-btn-icon danger"
                        onClick={() => deleteGroup(group)}
                        title="Delete group"
                        type="button"
                        aria-label="Delete group"
                      >
                        <span className="material-icons" aria-hidden="true">delete</span>
                      </button>
                    </>
                  )}
                </div>
              </div>

              {expandedGroups.has(group.id) && (
                <div className="norm-engine-rules">
                  {group.description && (
                    <p className="norm-engine-group-description">{group.description}</p>
                  )}

                  <DndContext
                    sensors={sensors}
                    collisionDetection={closestCenter}
                    onDragEnd={(event) => handleRuleDragEnd(event, group)}
                  >
                    <SortableContext
                      items={group.rules?.map((r) => r.id) || []}
                      strategy={verticalListSortingStrategy}
                    >
                      {group.rules?.map((rule) => (
                        <SortableRuleItem
                          key={rule.id}
                          rule={rule}
                          isSelected={selectedRule?.id === rule.id}
                          canDrag={!group.is_builtin}
                          onSelect={() => setSelectedRule(rule)}
                          onToggleEnabled={() => toggleRuleEnabled(rule)}
                          onEdit={() => openEditRuleEditor(rule)}
                          onDelete={() => deleteRule(rule)}
                          matchStat={ruleStats?.get(rule.id)}
                        />
                      ))}
                    </SortableContext>
                  </DndContext>

                  <button
                    className="norm-engine-add-rule"
                    onClick={() => openNewRuleEditor(group.id)}
                    type="button"
                  >
                    <span className="material-icons">add</span>
                    Add Rule
                  </button>
                </div>
              )}
                </SortableGroupItem>
              ))}
            </SortableContext>
          </DndContext>
        ) : (
          groups.map((group) => (
            <div
              key={group.id}
              className={`norm-engine-group ${!group.enabled ? 'disabled' : ''}`}
            >
              <div className="norm-engine-group-content">
                <div
                  className="norm-engine-group-header"
                  onClick={() => toggleGroup(group.id)}
                  role="button"
                  tabIndex={0}
                  aria-expanded={expandedGroups.has(group.id)}
                  onKeyDown={(e) => {
                    if (e.target !== e.currentTarget) return;
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.preventDefault();
                      toggleGroup(group.id);
                    }
                  }}
                >
                  <span className={`material-icons norm-engine-expand ${expandedGroups.has(group.id) ? 'expanded' : ''}`}>
                    chevron_right
                  </span>
                  <div className="norm-engine-group-info">
                    <span className="norm-engine-group-name">{group.name}</span>
                    {group.is_builtin && (
                      <span className="norm-engine-badge builtin">Built-in</span>
                    )}
                    <span className="norm-engine-group-count">
                      {group.rules?.length || 0} rule{(group.rules?.length ?? 0) === 1 ? '' : 's'}
                    </span>
                  </div>
                  <div className="norm-engine-group-actions" onClick={(e) => e.stopPropagation()}>
                    <label className="norm-engine-toggle">
                      <input
                        type="checkbox"
                        checked={group.enabled}
                        onChange={() => toggleGroupEnabled(group)}
                      />
                      <span className="norm-engine-toggle-slider"></span>
                    </label>
                    {!group.is_builtin && (
                      <>
                        <button
                          className="norm-engine-btn-icon"
                          onClick={() => openEditGroupEditor(group)}
                          title="Edit group"
                          type="button"
                          aria-label="Edit group"
                        >
                          <span className="material-icons" aria-hidden="true">edit</span>
                        </button>
                        <button
                          className="norm-engine-btn-icon danger"
                          onClick={() => deleteGroup(group)}
                          title="Delete group"
                          type="button"
                          aria-label="Delete group"
                        >
                          <span className="material-icons" aria-hidden="true">delete</span>
                        </button>
                      </>
                    )}
                  </div>
                </div>

                {expandedGroups.has(group.id) && (
                  <div className="norm-engine-rules">
                    {group.description && (
                      <p className="norm-engine-group-description">{group.description}</p>
                    )}

                    {group.rules?.map((rule) => (
                      <div
                        key={rule.id}
                        className={`norm-engine-rule ${!rule.enabled ? 'disabled' : ''} ${selectedRule?.id === rule.id ? 'selected' : ''}`}
                        onClick={() => setSelectedRule(rule)}
                      >
                        <div className="norm-engine-rule-info">
                          <span className="norm-engine-rule-name">{rule.name}</span>
                          <span className="norm-engine-rule-pattern">
                            {rule.condition_type === 'tag_group' ? (
                              <>tag_group: {rule.tag_group_name || 'Unknown'} ({rule.tag_match_position})</>
                            ) : (
                              <>{rule.condition_type}: "{rule.condition_value}"</>
                            )}
                          </span>
                          {ruleStats?.get(rule.id) && (
                            <span
                              className="norm-engine-rule-match-badge"
                              title={`Matched ${ruleStats.get(rule.id)!.match_count} of tested streams (${ruleStats.get(rule.id)!.match_percentage}%)`}
                            >
                              {ruleStats.get(rule.id)!.match_count} match{ruleStats.get(rule.id)!.match_count === 1 ? '' : 'es'}
                            </span>
                          )}
                        </div>
                        <div className="norm-engine-rule-actions" onClick={(e) => e.stopPropagation()}>
                          <label className="norm-engine-toggle small">
                            <input
                              type="checkbox"
                              checked={rule.enabled}
                              onChange={() => toggleRuleEnabled(rule)}
                            />
                            <span className="norm-engine-toggle-slider"></span>
                          </label>
                          {!rule.is_builtin && (
                            <>
                              <button
                                className="norm-engine-btn-icon small"
                                onClick={() => openEditRuleEditor(rule)}
                                title="Edit rule"
                                type="button"
                                aria-label="Edit rule"
                              >
                                <span className="material-icons" aria-hidden="true">edit</span>
                              </button>
                              <button
                                className="norm-engine-btn-icon small danger"
                                onClick={() => deleteRule(rule)}
                                title="Delete rule"
                                type="button"
                                aria-label="Delete rule"
                              >
                                <span className="material-icons" aria-hidden="true">delete</span>
                              </button>
                            </>
                          )}
                        </div>
                      </div>
                    ))}

                    <button
                      className="norm-engine-add-rule"
                      onClick={() => openNewRuleEditor(group.id)}
                      type="button"
                    >
                      <span className="material-icons">add</span>
                      Add Rule
                    </button>
                  </div>
                )}
              </div>
            </div>
          ))
        )}

          {groups.length === 0 && (
            <div className="empty-state">
              <span className="material-icons">rule</span>
              <p>No normalization rules configured.</p>
              <button
                className="norm-engine-btn norm-engine-btn-primary"
                onClick={openNewGroupEditor}
                type="button"
              >
                Create First Group
              </button>
            </div>
          )}
        </div>

      {/* Rule Editor Modal */}
      {ruleEditor.isOpen && (
        <ModalOverlay onClose={closeRuleEditor} role="dialog" aria-modal="true" aria-labelledby={ruleTitleId}>
          <div className="modal-container modal-md" ref={ruleContainerRef}>
            <div className="modal-header">
              <h2 className="modal-title" id={ruleTitleId}>{ruleEditor.editingRule ? 'Edit Rule' : 'New Rule'}</h2>
              <button
                className="modal-close-btn"
                onClick={closeRuleEditor}
                type="button"
                disabled={savingRule}
                aria-label="Close"
                title="Close"
              >
                <span className="material-icons" aria-hidden="true">close</span>
              </button>
            </div>

            <div className="modal-body">
              <div className="modal-form-group">
                <label>Name</label>
                <input
                  type="text"
                  value={ruleEditor.name}
                  onChange={(e) => setRuleEditor((prev) => ({ ...prev, name: e.target.value }))}
                  placeholder="e.g., Strip HD suffix"
                />
              </div>

              <div className="modal-form-group">
                <label>Description (optional)</label>
                <input
                  type="text"
                  value={ruleEditor.description}
                  onChange={(e) => setRuleEditor((prev) => ({ ...prev, description: e.target.value }))}
                  placeholder="What this rule does..."
                />
              </div>

              {/* Condition Mode Toggle */}
              <div className="norm-engine-condition-mode">
                <label className="norm-engine-mode-label">Condition Mode:</label>
                <div className="norm-engine-mode-toggle">
                  <button
                    type="button"
                    className={`norm-engine-mode-btn ${!ruleEditor.useCompoundConditions ? 'active' : ''}`}
                    onClick={() => setRuleEditor((prev) => ({ ...prev, useCompoundConditions: false }))}
                  >
                    Simple
                  </button>
                  <button
                    type="button"
                    className={`norm-engine-mode-btn ${ruleEditor.useCompoundConditions ? 'active' : ''}`}
                    onClick={() => setRuleEditor((prev) => ({
                      ...prev,
                      useCompoundConditions: true,
                      // Initialize with one condition if empty. A simple Tag
                      // Group condition has no compound equivalent, so it
                      // starts as an empty Contains instead.
                      conditions: prev.conditions.length === 0
                        ? [prev.conditionType === 'tag_group'
                          ? { type: 'contains', value: '', negate: false, case_sensitive: false }
                          : { type: prev.conditionType, value: prev.conditionValue, negate: false, case_sensitive: prev.caseSensitive }]
                        : prev.conditions,
                    }))}
                  >
                    Compound (AND/OR/NOT)
                  </button>
                </div>
              </div>

              {/* Simple Condition Mode */}
              {!ruleEditor.useCompoundConditions && (
                <>
                  <div className="modal-form-row">
                    <div className="modal-form-group">
                      <label htmlFor="norm-rule-condition-type">Condition Type</label>
                      <select
                        id="norm-rule-condition-type"
                        value={ruleEditor.conditionType}
                        onChange={(e) => setRuleEditor((prev) => ({
                          ...prev,
                          conditionType: e.target.value as NormalizationConditionType,
                        }))}
                      >
                        {CONDITION_TYPES.map((ct) => (
                          <option key={ct.value} value={ct.value}>
                            {ct.label}
                          </option>
                        ))}
                      </select>
                    </div>

                    {/* Pattern input for non-tag_group conditions */}
                    {ruleEditor.conditionType !== 'tag_group' && (
                      <div className="modal-form-group">
                        <label>Pattern</label>
                        <input
                          type="text"
                          value={ruleEditor.conditionValue}
                          onChange={(e) => setRuleEditor((prev) => ({ ...prev, conditionValue: e.target.value }))}
                          placeholder="e.g., HD"
                          disabled={ruleEditor.conditionType === 'always'}
                        />
                      </div>
                    )}
                  </div>

                  {/* Tag Group selector (when condition type is tag_group) */}
                  {ruleEditor.conditionType === 'tag_group' && (
                    <div className="modal-form-row">
                      <div className="modal-form-group">
                        <label>Tag Group</label>
                        <select
                          value={ruleEditor.tagGroupId ?? ''}
                          onChange={(e) => setRuleEditor((prev) => ({
                            ...prev,
                            tagGroupId: e.target.value ? Number(e.target.value) : null,
                          }))}
                        >
                          <option value="">Select a tag group...</option>
                          {tagGroups.map((tg) => (
                            <option key={tg.id} value={tg.id}>
                              {tg.name} ({tg.tag_count ?? 0} tags)
                            </option>
                          ))}
                        </select>
                      </div>

                      <div className="modal-form-group">
                        <label>Match Position</label>
                        <select
                          value={ruleEditor.tagMatchPosition}
                          onChange={(e) => setRuleEditor((prev) => ({
                            ...prev,
                            tagMatchPosition: e.target.value as TagMatchPosition,
                          }))}
                        >
                          {TAG_MATCH_POSITIONS.map((pos) => (
                            <option key={pos.value} value={pos.value}>
                              {pos.label}
                            </option>
                          ))}
                        </select>
                      </div>
                    </div>
                  )}

                  {/* Strong-delimiter requirement (bd-0emgo.2). Only meaningful
                      for prefix/suffix matches — a 'contains' match already
                      requires separators on both sides. */}
                  {ruleEditor.conditionType === 'tag_group'
                    && ruleEditor.tagMatchPosition !== 'contains' && (
                    <label className="modal-checkbox-label">
                      <input
                        type="checkbox"
                        checked={ruleEditor.requireDelimiter}
                        onChange={(e) => setRuleEditor((prev) => ({
                          ...prev,
                          requireDelimiter: e.target.checked,
                        }))}
                      />
                      Only strip when followed by a delimiter (not a space)
                    </label>
                  )}
                </>
              )}

              {/* Compound Conditions Mode */}
              {ruleEditor.useCompoundConditions && (
                <div className="norm-engine-compound-conditions">
                  <div className="norm-engine-compound-header">
                    <label>Combine conditions with:</label>
                    <CustomSelect
                      value={ruleEditor.conditionLogic}
                      onChange={(value) => setRuleEditor((prev) => ({
                        ...prev,
                        conditionLogic: value as NormalizationConditionLogic,
                      }))}
                      options={[
                        { value: 'AND', label: 'AND (all must match)' },
                        { value: 'OR', label: 'OR (any must match)' },
                      ]}
                      className="norm-engine-logic-select"
                    />
                  </div>

                  <div className="norm-engine-conditions-list">
                    {ruleEditor.conditions.map((condition, index) => (
                      <div key={index} className="norm-engine-condition-row">
                        <div className="norm-engine-condition-fields">
                          <CustomSelect
                            value={condition.type}
                            onChange={(value) => {
                              const newConditions = [...ruleEditor.conditions];
                              newConditions[index] = { ...condition, type: value as NormalizationConditionType };
                              setRuleEditor((prev) => ({ ...prev, conditions: newConditions }));
                            }}
                            options={compoundConditionOptions(condition.type)}
                            ariaLabel={`Condition ${index + 1} type`}
                            className="norm-engine-condition-type-select"
                          />
                          <input
                            type="text"
                            value={condition.value}
                            onChange={(e) => {
                              const newConditions = [...ruleEditor.conditions];
                              newConditions[index] = { ...condition, value: e.target.value };
                              setRuleEditor((prev) => ({ ...prev, conditions: newConditions }));
                            }}
                            placeholder="Pattern"
                            disabled={condition.type === 'always'}
                          />
                        </div>
                        <div className="norm-engine-condition-options">
                          <label className="norm-engine-condition-checkbox" title="Negate (NOT)">
                            <input
                              type="checkbox"
                              checked={condition.negate || false}
                              onChange={(e) => {
                                const newConditions = [...ruleEditor.conditions];
                                newConditions[index] = { ...condition, negate: e.target.checked };
                                setRuleEditor((prev) => ({ ...prev, conditions: newConditions }));
                              }}
                            />
                            NOT
                          </label>
                          <label className="norm-engine-condition-checkbox" title="Case Sensitive">
                            <input
                              type="checkbox"
                              checked={condition.case_sensitive || false}
                              onChange={(e) => {
                                const newConditions = [...ruleEditor.conditions];
                                newConditions[index] = { ...condition, case_sensitive: e.target.checked };
                                setRuleEditor((prev) => ({ ...prev, conditions: newConditions }));
                              }}
                            />
                            Aa
                          </label>
                          <button
                            type="button"
                            className="norm-engine-btn-icon small danger"
                            onClick={() => {
                              const newConditions = ruleEditor.conditions.filter((_, i) => i !== index);
                              setRuleEditor((prev) => ({ ...prev, conditions: newConditions }));
                            }}
                            disabled={ruleEditor.conditions.length <= 1}
                            title="Remove condition"
                            aria-label="Remove condition"
                          >
                            <span className="material-icons" aria-hidden="true">remove_circle</span>
                          </button>
                        </div>
                      </div>
                    ))}
                  </div>

                  <button
                    type="button"
                    className="norm-engine-add-condition"
                    onClick={() => {
                      setRuleEditor((prev) => ({
                        ...prev,
                        conditions: [...prev.conditions, { type: 'contains', value: '', negate: false, case_sensitive: false }],
                      }));
                    }}
                  >
                    <span className="material-icons">add</span>
                    Add Condition
                  </button>
                </div>
              )}

              <div className="modal-form-row">
                <div className="modal-form-group">
                  <label>Action Type</label>
                  <select
                    value={ruleEditor.actionType}
                    onChange={(e) => setRuleEditor((prev) => ({
                      ...prev,
                      actionType: e.target.value as NormalizationActionType,
                    }))}
                  >
                    {ACTION_TYPES.map((at) => (
                      <option key={at.value} value={at.value}>
                        {at.label}
                      </option>
                    ))}
                  </select>
                </div>

                <div className="modal-form-group">
                  <label>Replacement Value</label>
                  {ruleEditor.actionType === 'capitalize' ? (
                    <select
                      value={ruleEditor.actionValue || 'title'}
                      onChange={(e) => setRuleEditor((prev) => ({ ...prev, actionValue: e.target.value }))}
                    >
                      <option value="title">Title Case</option>
                      <option value="upper">UPPERCASE</option>
                      <option value="lower">lowercase</option>
                      <option value="sentence">Sentence case</option>
                    </select>
                  ) : (
                    <input
                      type="text"
                      value={ruleEditor.actionValue}
                      onChange={(e) => setRuleEditor((prev) => ({ ...prev, actionValue: e.target.value }))}
                      placeholder="Leave empty to remove"
                      disabled={!['replace', 'regex_replace', 'normalize_prefix'].includes(ruleEditor.actionType)}
                    />
                  )}
                </div>
              </div>

              <div className="norm-engine-form-checkboxes">
                {/* Case Sensitive only shown in simple mode (non-tag_group) - compound mode has per-condition settings */}
                {!ruleEditor.useCompoundConditions && ruleEditor.conditionType !== 'tag_group' && (
                  <label className="modal-checkbox-label">
                    <input
                      type="checkbox"
                      checked={ruleEditor.caseSensitive}
                      onChange={(e) => setRuleEditor((prev) => ({ ...prev, caseSensitive: e.target.checked }))}
                    />
                    Case Sensitive
                  </label>
                )}
                <label className="modal-checkbox-label">
                  <input
                    type="checkbox"
                    checked={ruleEditor.stopProcessing}
                    onChange={(e) => setRuleEditor((prev) => ({ ...prev, stopProcessing: e.target.checked }))}
                  />
                  Stop Processing After Match
                </label>
              </div>

              {/* Else Branch Configuration */}
              <div className="norm-engine-else-branch">
                <label className="modal-checkbox-label">
                  <input
                    type="checkbox"
                    checked={ruleEditor.hasElseBranch}
                    onChange={(e) => setRuleEditor((prev) => ({ ...prev, hasElseBranch: e.target.checked }))}
                  />
                  Execute alternate action if condition doesn't match (Else)
                </label>

                {ruleEditor.hasElseBranch && (
                  <div className="norm-engine-else-actions">
                    <div className="modal-form-row">
                      <div className="modal-form-group">
                        <label>Else Action Type</label>
                        <select
                          value={ruleEditor.elseActionType}
                          onChange={(e) => setRuleEditor((prev) => ({
                            ...prev,
                            elseActionType: e.target.value as NormalizationActionType,
                          }))}
                        >
                          {ACTION_TYPES.map((at) => (
                            <option key={at.value} value={at.value}>
                              {at.label}
                            </option>
                          ))}
                        </select>
                      </div>

                      <div className="modal-form-group">
                        <label>Else Replacement Value</label>
                        {ruleEditor.elseActionType === 'capitalize' ? (
                          <select
                            value={ruleEditor.elseActionValue || 'title'}
                            onChange={(e) => setRuleEditor((prev) => ({ ...prev, elseActionValue: e.target.value }))}
                          >
                            <option value="title">Title Case</option>
                            <option value="upper">UPPERCASE</option>
                            <option value="lower">lowercase</option>
                            <option value="sentence">Sentence case</option>
                          </select>
                        ) : (
                          <input
                            type="text"
                            value={ruleEditor.elseActionValue}
                            onChange={(e) => setRuleEditor((prev) => ({ ...prev, elseActionValue: e.target.value }))}
                            placeholder="Leave empty to remove"
                            disabled={!['replace', 'regex_replace', 'normalize_prefix'].includes(ruleEditor.elseActionType)}
                          />
                        )}
                      </div>
                    </div>
                  </div>
                )}
              </div>

              {/* Live Preview */}
              {previewResult && (
                <div className="norm-engine-preview">
                  <h5>Live Preview</h5>
                  <div className={`norm-engine-preview-result ${previewResult.matched ? 'matched' : previewResult.else_applied ? 'else-applied' : 'no-match'}`}>
                    {previewResult.matched ? (
                      <>
                        <span className="material-icons">check_circle</span>
                        <span className="before">{previewResult.before}</span>
                        <span className="arrow">→</span>
                        <span className="after">{previewResult.after}</span>
                        {previewResult.matched_tag && (
                          <span className="matched-tag" title="Matched tag">
                            <span className="material-icons">label</span>
                            {previewResult.matched_tag}
                          </span>
                        )}
                      </>
                    ) : previewResult.else_applied ? (
                      <>
                        <span className="material-icons">swap_horiz</span>
                        <span className="before">{previewResult.before}</span>
                        <span className="arrow">→</span>
                        <span className="after">{previewResult.after}</span>
                        <span className="else-badge">Else</span>
                      </>
                    ) : (
                      <>
                        <span className="material-icons">cancel</span>
                        <span>No match</span>
                      </>
                    )}
                  </div>
                </div>
              )}
            </div>

            <div className="modal-footer">
              <button
                className="modal-btn modal-btn-secondary"
                onClick={closeRuleEditor}
                type="button"
                disabled={savingRule}
              >
                Cancel
              </button>
              <button
                className="modal-btn modal-btn-primary"
                onClick={saveRule}
                disabled={savingRule || !ruleEditor.name.trim()}
                type="button"
              >
                {savingRule ? 'Saving...' : ruleEditor.editingRule ? 'Save Changes' : 'Create Rule'}
              </button>
            </div>
          </div>
        </ModalOverlay>
      )}

      {/* Import Rules Modal */}
      {showImportModal && (
        <ModalOverlay onClose={() => { if (!importing) setShowImportModal(false); }} role="dialog" aria-modal="true" aria-labelledby={importTitleId}>
          <div className="modal-container modal-lg" ref={importContainerRef}>
            <div className="modal-header">
              <h2 id={importTitleId}>Import Normalization Rules</h2>
              <button
                className="modal-close-btn"
                onClick={() => { if (!importing) setShowImportModal(false); }}
                disabled={importing}
                type="button"
                aria-label="Close"
                title="Close"
              >
                <span className="material-icons" aria-hidden="true">close</span>
              </button>
            </div>
            <div className="modal-body">
              <div className="modal-form-group">
                <label>YAML Content</label>
                <span className="form-hint">Paste YAML content below or load from a file. Groups with duplicate names will be skipped.</span>
                <input
                  ref={importFileRef}
                  type="file"
                  accept=".yaml,.yml"
                  onChange={handleImportFile}
                  style={{ display: 'none' }}
                />
                <button
                  className="modal-btn modal-btn-secondary"
                  onClick={() => importFileRef.current?.click()}
                  type="button"
                  style={{ marginBottom: '0.5rem' }}
                >
                  <span className="material-icons">attach_file</span>
                  Choose File
                </button>
                <textarea
                  value={importYaml}
                  onChange={(e) => setImportYaml(e.target.value)}
                  placeholder="Paste YAML content here..."
                  rows={12}
                  style={{ fontFamily: 'monospace', fontSize: 'var(--type-body-size)' }}
                />
              </div>
              <label className="modal-checkbox-label">
                <input
                  type="checkbox"
                  checked={importOverwrite}
                  onChange={(e) => setImportOverwrite(e.target.checked)}
                />
                Replace existing custom groups (delete all non-built-in groups first)
              </label>
            </div>
            <div className="modal-footer">
              <button
                className="modal-btn modal-btn-secondary"
                onClick={() => { if (!importing) setShowImportModal(false); }}
                disabled={importing}
                type="button"
              >
                Cancel
              </button>
              <button
                className="modal-btn modal-btn-primary"
                onClick={handleImportRules}
                disabled={!importYaml.trim() || importing}
                type="button"
              >
                {importing ? 'Importing...' : 'Import'}
              </button>
            </div>
          </div>
        </ModalOverlay>
      )}

      {/* Apply-to-channels Modal (GH-104, bd-eio04.12) */}
      {showApplyModal && (
        <ModalOverlay onClose={closeApplyModal} role="dialog" aria-modal="true" aria-labelledby={applyTitleId}>
          <div
            className="modal-container modal-lg norm-engine-apply-modal"
            data-testid="apply-to-channels-modal"
            ref={applyContainerRef}
          >
            <div className="modal-header">
              <h2 className="modal-title" id={applyTitleId}>Apply Normalization to Existing Channels</h2>
              <button
                className="modal-close-btn"
                onClick={closeApplyModal}
                type="button"
                disabled={applyExecuting}
                aria-label="Close"
                title="Close"
              >
                <span className="material-icons" aria-hidden="true">close</span>
              </button>
            </div>

            <div className="modal-body">
              <p className="modal-help-text">
                Preview the effect of the enabled normalization rules on every existing
                channel. Pick an action per row — rename, merge into an existing channel,
                or skip — then execute. All changes are written to the journal.
              </p>

              {applyLoading && (
                <div
                  className="norm-engine-apply-loading"
                  data-testid="apply-to-channels-loading"
                >
                  Loading preview...
                </div>
              )}

              {!applyLoading && applyResultSummary && (
                <div
                  className="norm-engine-apply-summary"
                  data-testid="apply-to-channels-summary"
                  role="status"
                  aria-live="polite"
                >
                  <div className="norm-engine-apply-summary-heading">
                    <span className="material-icons">check_circle</span>
                    Apply complete
                  </div>
                  <div className="norm-engine-apply-summary-counts">
                    <span>{applyResultSummary.renamed} renamed</span>
                    <span>{applyResultSummary.merged} merged</span>
                    <span>{applyResultSummary.skipped} skipped</span>
                    <span
                      className={
                        applyResultSummary.errors > 0
                          ? 'norm-engine-apply-summary-errors'
                          : ''
                      }
                    >
                      {applyResultSummary.errors} failed
                    </span>
                  </div>
                  {applyResultSummary.ruleSetHash && (
                    <div className="norm-engine-apply-summary-hash">
                      Rule-set hash: <code>{applyResultSummary.ruleSetHash}</code>
                    </div>
                  )}
                  <p className="norm-engine-apply-summary-link">
                    Review each change in the{' '}
                    <a href="#journal" data-testid="apply-to-channels-summary-journal-link">
                      Activity Log (Journal tab)
                    </a>
                    .
                  </p>
                </div>
              )}

              {!applyLoading && !applyResultSummary && applyDiffs.length === 0 && (
                <div
                  className="norm-engine-apply-empty"
                  data-testid="apply-to-channels-empty"
                >
                  No channels would change. Either normalization rules are disabled
                  or every channel name is already normalized.
                </div>
              )}

              {!applyLoading && !applyResultSummary && applyDiffs.length > 0 && (
                <>
                  <div className="norm-engine-apply-toolbar">
                    <button
                      className="norm-engine-btn"
                      type="button"
                      onClick={handleAcceptAllNonColliding}
                      data-testid="apply-to-channels-bulk-accept"
                    >
                      Accept all non-colliding
                    </button>
                    <span className="norm-engine-apply-count">
                      {applyDiffs.length} channel{applyDiffs.length === 1 ? '' : 's'} with changes
                    </span>
                    {unresolvedSourceGroupKeys.length > 0 && (
                      <span
                        className="norm-engine-apply-conflict-hint"
                        data-testid="apply-to-channels-conflict-hint"
                      >
                        <span className="material-icons">warning</span>
                        {unresolvedSourceGroupKeys.length} conflict group
                        {unresolvedSourceGroupKeys.length === 1 ? '' : 's'} need
                        {unresolvedSourceGroupKeys.length === 1 ? 's' : ''} a winner
                      </span>
                    )}
                  </div>

                  <div
                    className="norm-engine-apply-table-wrap"
                    data-testid="apply-to-channels-diffs"
                  >
                    <table className="norm-engine-apply-table">
                      <thead>
                        <tr>
                          <th aria-label="Expand rule trace" />
                          <th>Current name</th>
                          <th>Proposed name</th>
                          <th>Conflict</th>
                          <th>Rules fired</th>
                          <th>Action</th>
                        </tr>
                      </thead>
                      <tbody>
                        {applyDiffs.map((row) => {
                          const expanded = applyExpandedRows.has(row.channel_id);
                          const groupKey = (row.proposed_name || '').toLowerCase();
                          const sourceGroup = conflictGroups.find(
                            (g) => g.key === groupKey && g.kind === 'source'
                          );
                          const badge = conflictGroupIndexByChannelId.get(row.channel_id);
                          const isWinner =
                            sourceGroup &&
                            conflictGroupWinners[groupKey] === row.channel_id;
                          const isInSourceGroup = !!sourceGroup;
                          const needsWinnerPick =
                            isInSourceGroup &&
                            conflictGroupWinners[groupKey] == null;
                          const rowClasses = [
                            row.collision ? 'apply-row-collision' : '',
                            isInSourceGroup ? 'apply-row-source-conflict' : '',
                            isWinner ? 'apply-row-winner' : '',
                          ]
                            .filter(Boolean)
                            .join(' ');
                          const traceRowId = `apply-trace-${row.channel_id}`;
                          return (
                            <Fragment key={row.channel_id}>
                              <tr
                                className={rowClasses}
                                data-testid={`apply-row-${row.channel_id}`}
                              >
                                <td>
                                  <button
                                    type="button"
                                    className="norm-engine-apply-trace-toggle"
                                    onClick={() => toggleApplyRowExpanded(row.channel_id)}
                                    aria-expanded={expanded}
                                    aria-controls={traceRowId}
                                    aria-label={
                                      expanded
                                        ? 'Collapse rule trace'
                                        : 'Expand rule trace'
                                    }
                                    data-testid={`apply-trace-toggle-${row.channel_id}`}
                                  >
                                    <span className="material-icons">
                                      {expanded ? 'expand_more' : 'chevron_right'}
                                    </span>
                                  </button>
                                </td>
                                <td>{row.current_name}</td>
                                <td>{row.proposed_name}</td>
                                <td>
                                  {badge && (
                                    <span
                                      className="norm-engine-apply-conflict-badge"
                                      data-testid={`apply-conflict-badge-${row.channel_id}`}
                                    >
                                      Conflict Group {badge}
                                    </span>
                                  )}
                                  {row.collision ? (
                                    <span
                                      className="norm-engine-apply-collision"
                                      title={`Matches existing channel '${
                                        row.collision_target_name ?? ''
                                      }'`}
                                    >
                                      <span className="material-icons">warning</span>
                                      {row.collision_target_name ?? 'collision'}
                                    </span>
                                  ) : !badge ? (
                                    <span className="norm-engine-apply-ok">—</span>
                                  ) : null}
                                  {isInSourceGroup && (
                                    <label className="norm-engine-apply-winner-radio">
                                      <input
                                        type="radio"
                                        name={`conflict-winner-${groupKey}`}
                                        checked={!!isWinner}
                                        onChange={() =>
                                          pickConflictWinner(groupKey, row.channel_id)
                                        }
                                        data-testid={`apply-winner-radio-${row.channel_id}`}
                                      />
                                      <span>Winner</span>
                                    </label>
                                  )}
                                </td>
                                <td>
                                  <span
                                    className="norm-engine-apply-rule-count"
                                    data-testid={`apply-rule-count-${row.channel_id}`}
                                  >
                                    {(row.transformations?.length ?? 0)}{' '}
                                    rule
                                    {(row.transformations?.length ?? 0) === 1 ? '' : 's'}
                                  </span>
                                </td>
                                <td>
                                  <select
                                    value={applyActions[row.channel_id] ?? 'skip'}
                                    disabled={needsWinnerPick && !isWinner}
                                    onChange={(e) =>
                                      setApplyAction(
                                        row.channel_id,
                                        e.target.value as ApplyToChannelsAction
                                      )
                                    }
                                    data-testid={`apply-action-${row.channel_id}`}
                                  >
                                    <option value="skip">Skip</option>
                                    <option
                                      value="rename"
                                      disabled={
                                        row.collision ||
                                        (needsWinnerPick && !isWinner)
                                      }
                                    >
                                      Rename
                                    </option>
                                    <option
                                      value="merge"
                                      disabled={
                                        !row.collision &&
                                        !(isInSourceGroup && isWinner)
                                      }
                                    >
                                      {row.collision
                                        ? 'Merge into existing'
                                        : 'Merge'}
                                    </option>
                                  </select>
                                </td>
                              </tr>
                              {expanded && (
                                <tr
                                  id={traceRowId}
                                  className="norm-engine-apply-trace-row"
                                  data-testid={`apply-trace-drawer-${row.channel_id}`}
                                >
                                  <td colSpan={6}>
                                    <div className="norm-engine-apply-trace">
                                      <div className="norm-engine-apply-trace-heading">
                                        Rules fired for &quot;{row.current_name}&quot;
                                      </div>
                                      {(row.transformations?.length ?? 0) === 0 ? (
                                        <div className="norm-engine-apply-trace-empty">
                                          No rule trace recorded. The diff may be
                                          due to Unicode normalization only.
                                        </div>
                                      ) : (
                                        <ol className="norm-engine-apply-trace-list">
                                          {row.transformations?.map((t, i) => (
                                            <li
                                              key={`${row.channel_id}-${i}`}
                                              className="norm-engine-apply-trace-item"
                                            >
                                              <span className="material-icons">
                                                chevron_right
                                              </span>
                                              <span className="trace-rule-id">
                                                Rule {t.rule_id}
                                              </span>
                                              :{' '}
                                              <code className="trace-before">
                                                {t.before}
                                              </code>{' '}
                                              →{' '}
                                              <code className="trace-after">
                                                {t.after}
                                              </code>
                                            </li>
                                          ))}
                                        </ol>
                                      )}
                                    </div>
                                  </td>
                                </tr>
                              )}
                            </Fragment>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                </>
              )}
            </div>

            <div className="modal-footer">
              <button
                className="modal-btn modal-btn-secondary"
                onClick={closeApplyModal}
                type="button"
                disabled={applyExecuting}
              >
                {applyResultSummary ? 'Close' : 'Cancel'}
              </button>
              {!applyResultSummary && (
                <button
                  className="modal-btn modal-btn-primary"
                  onClick={() => setShowApplyConfirm(true)}
                  disabled={applyExecuting || applyLoading || !canExecute}
                  type="button"
                  data-testid="apply-to-channels-execute"
                >
                  {applyExecuting ? 'Applying...' : 'Execute'}
                </button>
              )}
            </div>
          </div>
        </ModalOverlay>
      )}

      {/* Apply-to-channels confirm modal (bd-eio04.12).
          Wraps the destructive Execute action with an explicit count +
          "cannot be undone" copy. Escape closes unless the execute is
          actually in flight (loading lock). */}
      {showApplyConfirm && (
        <ModalOverlay
          onClose={() => (applyExecuting ? null : setShowApplyConfirm(false))}
        >
          <div
            className="modal-container modal-sm norm-engine-apply-confirm"
            data-testid="apply-to-channels-confirm"
            role="alertdialog"
            aria-modal="true"
            aria-labelledby="apply-confirm-title"
          >
            <div className="modal-header">
              <h2 className="modal-title" id="apply-confirm-title">
                Confirm bulk rename
              </h2>
              <button
                className="modal-close-btn"
                onClick={() => setShowApplyConfirm(false)}
                type="button"
                disabled={applyExecuting}
                aria-label="Close"
                title="Close"
              >
                <span className="material-icons" aria-hidden="true">close</span>
              </button>
            </div>
            <div className="modal-body">
              {(() => {
                const counts = {
                  rename: 0,
                  merge: 0,
                  skip: 0,
                };
                applyDiffs.forEach((row) => {
                  const action = applyActions[row.channel_id] || 'skip';
                  counts[action] += 1;
                });
                const mutating = counts.rename + counts.merge;
                return (
                  <>
                    <p>
                      About to rename <strong>{counts.rename}</strong> channel
                      {counts.rename === 1 ? '' : 's'} and merge{' '}
                      <strong>{counts.merge}</strong> channel
                      {counts.merge === 1 ? '' : 's'} into existing targets.{' '}
                      <strong>{counts.skip}</strong> will be skipped.
                    </p>
                    <p className="norm-engine-apply-confirm-warning">
                      This cannot be undone from this screen. See the
                      Activity Log (Journal tab) to review each change.
                    </p>
                    <p
                      className="norm-engine-apply-confirm-count"
                      data-testid="apply-to-channels-confirm-count"
                    >
                      {mutating} channel{mutating === 1 ? '' : 's'} will be
                      modified.
                    </p>
                  </>
                );
              })()}
            </div>
            <div className="modal-footer">
              <button
                className="modal-btn modal-btn-secondary"
                type="button"
                onClick={() => setShowApplyConfirm(false)}
                disabled={applyExecuting}
                data-testid="apply-to-channels-confirm-cancel"
              >
                Cancel
              </button>
              <button
                className="modal-btn modal-btn-primary"
                type="button"
                onClick={handleExecuteApply}
                disabled={applyExecuting}
                data-testid="apply-to-channels-confirm-execute"
              >
                {applyExecuting ? 'Applying...' : 'Yes, apply'}
              </button>
            </div>
          </div>
        </ModalOverlay>
      )}

      {/* Group Editor Modal */}
      {groupEditor.isOpen && (
        <ModalOverlay onClose={closeGroupEditor} role="dialog" aria-modal="true" aria-labelledby={groupTitleId}>
          <div className="modal-container modal-sm" ref={groupContainerRef}>
            <div className="modal-header">
              <h2 className="modal-title" id={groupTitleId}>{groupEditor.editingGroup ? 'Edit Group' : 'New Rule Group'}</h2>
              <button
                className="modal-close-btn"
                onClick={closeGroupEditor}
                type="button"
                disabled={savingGroup}
                aria-label="Close"
                title="Close"
              >
                <span className="material-icons" aria-hidden="true">close</span>
              </button>
            </div>

            <div className="modal-body">
              <div className="modal-form-group">
                <label>Name</label>
                <input
                  type="text"
                  value={groupEditor.name}
                  onChange={(e) => setGroupEditor((prev) => ({ ...prev, name: e.target.value }))}
                  placeholder="e.g., My Custom Rules"
                />
              </div>

              <div className="modal-form-group">
                <label>Description (optional)</label>
                <textarea
                  value={groupEditor.description}
                  onChange={(e) => setGroupEditor((prev) => ({ ...prev, description: e.target.value }))}
                  placeholder="What rules in this group do..."
                  rows={3}
                />
              </div>
            </div>

            <div className="modal-footer">
              <button
                className="modal-btn modal-btn-secondary"
                onClick={closeGroupEditor}
                type="button"
                disabled={savingGroup}
              >
                Cancel
              </button>
              <button
                className="modal-btn modal-btn-primary"
                onClick={saveGroup}
                disabled={savingGroup || !groupEditor.name.trim()}
                type="button"
              >
                {savingGroup ? 'Saving...' : groupEditor.editingGroup ? 'Save Changes' : 'Create Group'}
              </button>
            </div>
          </div>
        </ModalOverlay>
      )}
    </div>
  );
}

export default NormalizationEngineSection;
