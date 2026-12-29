/**
 * TagEngineSection Component
 *
 * Tag vocabulary management UI for the Settings tab.
 * Allows viewing, creating, editing tag groups and their tags.
 * Tags are used by the normalization engine for pattern matching.
 */
import { useState, useEffect, useCallback, useRef } from 'react';
import * as api from '../../services/api';
import type { TagGroup, Tag } from '../../types';
import { useNotifications } from '../../contexts/NotificationContext';
import { ModalOverlay } from '../ModalOverlay';
import { useOwnedDialog } from '../../hooks/useOwnedDialog';
import { logger } from '../../utils/logger';
import { configWriteErrorMessage } from '../../utils/adminAccessError';
import './TagEngineSection.css';
import '../ModalBase.css';

interface TagGroupCardProps {
  group: TagGroup;
  isExpanded: boolean;
  onToggleExpand: () => void;
  onRefresh: () => void;
}

function TagGroupCard({ group, isExpanded, onToggleExpand, onRefresh }: TagGroupCardProps) {
  const [tags, setTags] = useState<Tag[]>([]);
  const [loading, setLoading] = useState(false);
  const [newTagInput, setNewTagInput] = useState('');
  const [bulkInput, setBulkInput] = useState('');
  const [showBulkInput, setShowBulkInput] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [editingDescription, setEditingDescription] = useState(false);
  const [description, setDescription] = useState(group.description || '');

  // Test panel (enhancedchannelmanager-hq3de.f) — mirrors
  // NormalizationEngineSection's collapsible test panel UX.
  const [testPanelExpanded, setTestPanelExpanded] = useState(false);
  const [testInput, setTestInput] = useState('');
  const [testResult, setTestResult] = useState<api.TestTagsResult | null>(null);
  const [testing, setTesting] = useState(false);

  const loadTags = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const data = await api.getTagGroup(group.id);
      setTags(data.tags || []);
    } catch (err) {
      setError('Failed to load tags');
      logger.error('Tag operation failed:', err);
    } finally {
      setLoading(false);
    }
  }, [group.id]);

  // Load tags when expanded
  useEffect(() => {
    if (isExpanded && tags.length === 0) {
      loadTags();
    }
  }, [isExpanded, tags.length, loadTags]);

  const handleAddTag = async () => {
    const tagValue = newTagInput.trim();
    if (!tagValue) return;

    try {
      const result = await api.addTagsToGroup(group.id, { tags: [tagValue] });
      if (result.created.length > 0) {
        await loadTags();
        onRefresh();
      } else if (result.skipped.length > 0) {
        setError(`Tag "${tagValue}" already exists`);
      }
      setNewTagInput('');
    } catch (err) {
      setError(configWriteErrorMessage(err, 'Failed to add tag'));
      logger.error('Tag operation failed:', err);
    }
  };

  const handleBulkAdd = async () => {
    const tagValues = bulkInput
      .split(/[,\n]/)
      .map(t => t.trim())
      .filter(t => t.length > 0);

    if (tagValues.length === 0) return;

    try {
      const result = await api.addTagsToGroup(group.id, { tags: tagValues });
      await loadTags();
      onRefresh();
      setBulkInput('');
      setShowBulkInput(false);
      if (result.skipped.length > 0) {
        setError(`${result.created.length} added, ${result.skipped.length} skipped (duplicates)`);
      }
    } catch (err) {
      setError(configWriteErrorMessage(err, 'Failed to add tags'));
      logger.error('Tag operation failed:', err);
    }
  };

  const handleDeleteTag = async (tagId: number) => {
    try {
      await api.deleteTag(group.id, tagId);
      setTags(tags.filter(t => t.id !== tagId));
      onRefresh();
    } catch (err: unknown) {
      const errorMessage = err instanceof Error ? err.message : 'Failed to delete tag';
      if (errorMessage.includes('built-in')) {
        setError('Cannot delete built-in tag');
      } else {
        setError(configWriteErrorMessage(err, 'Failed to delete tag'));
      }
      logger.error('Tag operation failed:', err);
    }
  };

  const handleToggleTag = async (tag: Tag) => {
    try {
      const updated = await api.updateTag(group.id, tag.id, { enabled: !tag.enabled });
      setTags(tags.map(t => t.id === tag.id ? updated : t));
    } catch (err) {
      setError(configWriteErrorMessage(err, 'Failed to update tag'));
      logger.error('Tag operation failed:', err);
    }
  };

  const handleUpdateDescription = async () => {
    try {
      await api.updateTagGroup(group.id, { description });
      setEditingDescription(false);
      onRefresh();
    } catch (err) {
      setError(configWriteErrorMessage(err, 'Failed to update description'));
      logger.error('Tag operation failed:', err);
    }
  };

  const handleTestTags = async () => {
    if (!testInput.trim()) return;
    setTesting(true);
    try {
      const result = await api.testTags(group.id, testInput);
      setTestResult(result);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to test tags');
      logger.error('Tag test failed:', err);
    } finally {
      setTesting(false);
    }
  };

  const enabledCount = tags.filter(t => t.enabled).length;

  return (
    <div className={`tag-group-card ${isExpanded ? 'expanded' : ''}`}>
      <div
        className="tag-group-header"
        onClick={onToggleExpand}
        role="button"
        tabIndex={0}
        aria-expanded={isExpanded}
        onKeyDown={(e) => {
          if (e.target !== e.currentTarget) return;
          if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            onToggleExpand();
          }
        }}
      >
        <div className="tag-group-info">
          <span className="material-icons expand-icon">
            {isExpanded ? 'expand_less' : 'expand_more'}
          </span>
          <div className="tag-group-title">
            <h4>{group.name}</h4>
            {group.is_builtin && <span className="builtin-badge">Built-in</span>}
          </div>
        </div>
        <div className="tag-group-meta">
          <span className="tag-count" title="Total tags">
            <span className="material-icons">label</span>
            {group.tag_count ?? tags.length}
          </span>
        </div>
      </div>

      {isExpanded && (
        <div className="tag-group-content">
          {error && (
            <div className="tag-error">
              <span className="material-icons">error</span>
              {error}
              <button className="dismiss-error" onClick={() => setError(null)} aria-label="Dismiss error" title="Dismiss error">
                <span className="material-icons" aria-hidden="true">close</span>
              </button>
            </div>
          )}

          {/* Description */}
          <div className="tag-group-description">
            {editingDescription ? (
              <div className="description-edit">
                <input
                  type="text"
                  value={description}
                  onChange={(e) => setDescription(e.target.value)}
                  placeholder="Enter description..."
                  autoFocus
                />
                <button className="btn-icon" onClick={handleUpdateDescription} aria-label="Save description" title="Save description">
                  <span className="material-icons" aria-hidden="true">check</span>
                </button>
                <button className="btn-icon" onClick={() => setEditingDescription(false)} aria-label="Cancel editing description" title="Cancel editing description">
                  <span className="material-icons" aria-hidden="true">close</span>
                </button>
              </div>
            ) : (
              <div className="description-view" onClick={() => !group.is_builtin && setEditingDescription(true)}>
                <span className="description-text">
                  {group.description || 'No description'}
                </span>
                {!group.is_builtin && (
                  <span className="material-icons edit-icon">edit</span>
                )}
              </div>
            )}
          </div>

          {/* Tags list */}
          {loading ? (
            <div className="tags-loading">Loading tags...</div>
          ) : (
            <div className="tags-container">
              <div className="tags-header">
                <span>{enabledCount} of {tags.length} tags enabled</span>
              </div>
              <div className="tags-list">
                {tags.map(tag => (
                  <div
                    key={tag.id}
                    className={`tag-chip ${tag.enabled ? 'enabled' : 'disabled'} ${tag.is_builtin ? 'builtin' : ''}`}
                  >
                    <span
                      className="tag-value"
                      onClick={() => handleToggleTag(tag)}
                      title={`Click to ${tag.enabled ? 'disable' : 'enable'}`}
                    >
                      {tag.value}
                    </span>
                    {tag.case_sensitive && (
                      <span className="case-sensitive-badge" title="Case sensitive">Aa</span>
                    )}
                    {!tag.is_builtin && (
                      <button
                        className="tag-delete"
                        onClick={() => handleDeleteTag(tag.id)}
                        title="Delete tag"
                        aria-label="Delete tag"
                      >
                        <span className="material-icons" aria-hidden="true">close</span>
                      </button>
                    )}
                  </div>
                ))}
              </div>
            </div>
          )}

          {/* Add tag input */}
          <div className="add-tag-section">
            <div className="add-tag-row">
              <input
                type="text"
                value={newTagInput}
                onChange={(e) => setNewTagInput(e.target.value)}
                placeholder="Add new tag..."
                onKeyDown={(e) => e.key === 'Enter' && handleAddTag()}
              />
              <button className="btn-secondary" onClick={handleAddTag} disabled={!newTagInput.trim()}>
                <span className="material-icons">add</span>
                Add
              </button>
              <button
                className="btn-secondary"
                onClick={() => setShowBulkInput(!showBulkInput)}
                title="Bulk add tags"
                aria-label="Bulk add tags"
              >
                <span className="material-icons" aria-hidden="true">playlist_add</span>
              </button>
            </div>

            {showBulkInput && (
              <div className="bulk-add-section">
                <textarea
                  value={bulkInput}
                  onChange={(e) => setBulkInput(e.target.value)}
                  placeholder="Paste comma or newline separated tags..."
                  rows={3}
                />
                <div className="bulk-add-actions">
                  <button className="btn-secondary" onClick={handleBulkAdd} disabled={!bulkInput.trim()}>
                    <span className="material-icons">upload</span>
                    Import Tags
                  </button>
                  <button className="btn-secondary" onClick={() => { setBulkInput(''); setShowBulkInput(false); }}>
                    Cancel
                  </button>
                </div>
              </div>
            )}
          </div>

          {/* Test panel (bead hq3de.f) — mirrors NormalizationEngineSection's test UX */}
          <div className={`tag-test-panel collapsible ${testPanelExpanded ? 'expanded' : ''}`}>
            <div
              className="tag-test-header clickable"
              onClick={() => setTestPanelExpanded(!testPanelExpanded)}
              role="button"
              tabIndex={0}
              aria-expanded={testPanelExpanded}
              onKeyDown={(e) => {
                if (e.target !== e.currentTarget) return;
                if (e.key === 'Enter' || e.key === ' ') {
                  e.preventDefault();
                  setTestPanelExpanded(!testPanelExpanded);
                }
              }}
            >
              <span className={`material-icons tag-test-expand ${testPanelExpanded ? 'expanded' : ''}`}>
                chevron_right
              </span>
              <span className="material-icons">science</span>
              <h5>Test Tags</h5>
            </div>

            {testPanelExpanded && (
              <div className="tag-test-body">
                <div className="tag-test-input-row">
                  <input
                    type="text"
                    value={testInput}
                    onChange={(e) => setTestInput(e.target.value)}
                    onKeyDown={(e) => e.key === 'Enter' && handleTestTags()}
                    placeholder="Enter text to test against this group's enabled tags..."
                  />
                  <button
                    className="btn-secondary"
                    onClick={handleTestTags}
                    disabled={!testInput.trim() || testing}
                  >
                    <span className="material-icons">{testing ? 'sync' : 'play_arrow'}</span>
                    {testing ? 'Testing...' : 'Test'}
                  </button>
                </div>

                {testResult && (
                  <div className="tag-test-result">
                    {testResult.match_count === 0 ? (
                      <span className="tag-test-no-matches">No tags in this group matched.</span>
                    ) : (
                      <>
                        <span className="tag-test-match-count">
                          {testResult.match_count} tag{testResult.match_count === 1 ? '' : 's'} matched:
                        </span>
                        <div className="tag-test-matches">
                          {testResult.matches.map((m) => (
                            <span key={m.tag_id} className="tag-chip enabled">
                              {m.value}
                              {m.case_sensitive && <span className="case-sensitive-badge" title="Case sensitive">Aa</span>}
                            </span>
                          ))}
                        </div>
                      </>
                    )}
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

export function TagEngineSection() {
  const notifications = useNotifications();
  const [groups, setGroups] = useState<TagGroup[]>([]);
  const [loading, setLoading] = useState(true);
  const [expandedGroupId, setExpandedGroupId] = useState<number | null>(null);
  const [showCreateModal, setShowCreateModal] = useState(false);
  const [creating, setCreating] = useState(false);
  const [newGroupName, setNewGroupName] = useState('');
  const [newGroupDescription, setNewGroupDescription] = useState('');
  const [searchQuery, setSearchQuery] = useState('');

  // Import/Export state
  const [showImportModal, setShowImportModal] = useState(false);
  const [importYaml, setImportYaml] = useState('');
  const [importOverwrite, setImportOverwrite] = useState(false);
  const [importing, setImporting] = useState(false);
  const { titleId: importTitleId, containerRef: importContainerRef } = useOwnedDialog(showImportModal);
  const createNameInputRef = useRef<HTMLInputElement>(null);
  const { titleId: createTitleId, containerRef: createContainerRef } = useOwnedDialog(showCreateModal, createNameInputRef);
  const importFileRef = useRef<HTMLInputElement>(null);

  const loadGroups = useCallback(async () => {
    try {
      const data = await api.getTagGroups();
      setGroups(data.groups);
    } catch (err) {
      notifications.error('Failed to load tag groups', 'Tags');
      logger.error('Tag operation failed:', err);
    } finally {
      setLoading(false);
    }
  }, [notifications]);

  useEffect(() => {
    loadGroups();
  }, [loadGroups]);

  const handleCreateGroup = async () => {
    if (!newGroupName.trim()) return;

    setCreating(true);
    try {
      await api.createTagGroup({
        name: newGroupName.trim(),
        description: newGroupDescription.trim() || undefined,
      });
      await loadGroups();
      setShowCreateModal(false);
      setNewGroupName('');
      setNewGroupDescription('');
    } catch (err) {
      notifications.error(configWriteErrorMessage(err, 'Failed to create tag group'), 'Tags');
      logger.error('Tag operation failed:', err);
    } finally {
      setCreating(false);
    }
  };
  const closeCreate = () => { if (!creating) setShowCreateModal(false); };
  const closeImport = () => { if (!importing) setShowImportModal(false); };

  const handleDeleteGroup = async (groupId: number) => {
    const group = groups.find(g => g.id === groupId);
    if (!group || group.is_builtin) return;

    if (!confirm(`Delete tag group "${group.name}" and all its tags?`)) return;

    try {
      await api.deleteTagGroup(groupId);
      await loadGroups();
    } catch (err) {
      notifications.error(configWriteErrorMessage(err, 'Failed to delete tag group'), 'Tags');
      logger.error('Tag operation failed:', err);
    }
  };

  // Export tags as YAML
  const handleExportTags = useCallback(async () => {
    try {
      const yaml = await api.exportTagsYaml();
      const blob = new Blob([yaml], { type: 'application/x-yaml' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = 'tags.yaml';
      a.click();
      URL.revokeObjectURL(url);
      notifications.success('Tags exported successfully', 'Tags');
    } catch (err) {
      notifications.error(err instanceof Error ? err.message : 'Failed to export tags', 'Tags');
    }
  }, [notifications]);

  // Import tags from YAML
  const handleImportTags = useCallback(async () => {
    if (!importYaml.trim()) return;
    setImporting(true);
    try {
      const result = await api.importTagsYaml(importYaml, importOverwrite);
      notifications.success(
        `Imported ${result.created_groups} groups, ${result.created_tags} tags` +
        (result.merged_groups > 0 ? ` (merged into ${result.merged_groups} existing groups)` : ''),
        'Tags'
      );
      setShowImportModal(false);
      setImportYaml('');
      setImportOverwrite(false);
      await loadGroups();
    } catch (err) {
      notifications.error(err instanceof Error ? err.message : 'Failed to import tags', 'Tags');
    } finally {
      setImporting(false);
    }
  }, [importYaml, importOverwrite, loadGroups, notifications]);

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

  const filteredGroups = searchQuery
    ? groups.filter(g => g.name.toLowerCase().includes(searchQuery.toLowerCase()))
    : groups;

  return (
    <div className="tag-engine-section">

      <div className="tag-engine-toolbar">
        <div className="search-box">
          <span className="material-icons">search</span>
          <input
            type="text"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            placeholder="Search groups..."
          />
          {searchQuery && (
            <button className="clear-search" onClick={() => setSearchQuery('')} aria-label="Clear search" title="Clear search">
              <span className="material-icons" aria-hidden="true">close</span>
            </button>
          )}
        </div>
        <div className="tag-engine-toolbar-actions">
          <button
            className="btn-secondary"
            onClick={handleExportTags}
            title="Export tags as YAML"
          >
            <span className="material-icons">download</span>
            Export
          </button>
          <button
            className="btn-secondary"
            onClick={() => setShowImportModal(true)}
            title="Import tags from YAML"
          >
            <span className="material-icons">upload</span>
            Import
          </button>
          <button className="btn-primary" onClick={() => setShowCreateModal(true)}>
            <span className="material-icons">add</span>
            New Group
          </button>
        </div>
      </div>

      {loading ? (
        <div className="loading-state">
          <span className="material-icons spinning">sync</span>
          Loading tag groups...
        </div>
      ) : filteredGroups.length === 0 ? (
        <div className="empty-state">
          {searchQuery ? (
            <>No groups match "{searchQuery}"</>
          ) : (
            <>No tag groups found. Create one to get started.</>
          )}
        </div>
      ) : (
        <div className="tag-groups-list">
          {filteredGroups.map(group => (
            <div key={group.id} className="tag-group-wrapper">
              <TagGroupCard
                group={group}
                isExpanded={expandedGroupId === group.id}
                onToggleExpand={() => setExpandedGroupId(
                  expandedGroupId === group.id ? null : group.id
                )}
                onRefresh={loadGroups}
              />
              {!group.is_builtin && (
                <button
                  className="delete-group-btn"
                  onClick={() => handleDeleteGroup(group.id)}
                  title="Delete group"
                  aria-label="Delete group"
                >
                  <span className="material-icons" aria-hidden="true">delete</span>
                </button>
              )}
            </div>
          ))}
        </div>
      )}

      {/* Import Tags Modal */}
      {showImportModal && (
        <ModalOverlay onClose={closeImport} role="dialog" aria-modal="true" aria-labelledby={importTitleId}>
          <div className="modal-container modal-lg" ref={importContainerRef}>
            <div className="modal-header">
              <h2 id={importTitleId}>Import Tags</h2>
              <button className="modal-close-btn" onClick={closeImport} disabled={importing} aria-label="Close" title="Close">
                <span className="material-icons" aria-hidden="true">close</span>
              </button>
            </div>
            <div className="modal-body">
              <div className="modal-form-group">
                <label>YAML Content</label>
                <span className="form-hint">Paste YAML content below or load from a file. Tags will be merged into existing groups with the same name.</span>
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
              <button className="modal-btn modal-btn-secondary" onClick={closeImport} disabled={importing}>
                Cancel
              </button>
              <button
                className="modal-btn modal-btn-primary"
                onClick={handleImportTags}
                disabled={!importYaml.trim() || importing}
              >
                {importing ? 'Importing...' : 'Import'}
              </button>
            </div>
          </div>
        </ModalOverlay>
      )}

      {/* Create Group Modal.
          `tag-engine-group-modal` scopes this modal's private chassis in
          TagEngineSection.css. Without it those rules are bare and, because
          Settings is a lazy chunk appended after the eager bundle, they
          overrode ModalBase for every modal in the app once Settings had been
          visited (bead enhancedchannelmanager-6z299.2). */}
      {showCreateModal && (
        <ModalOverlay onClose={closeCreate} className="modal-overlay tag-engine-group-modal" role="dialog" aria-modal="true" aria-labelledby={createTitleId}>
          <div className="modal-content" ref={createContainerRef}>
            <div className="modal-header">
              <h3 id={createTitleId}>Create Tag Group</h3>
              <button className="modal-close-btn" onClick={closeCreate} disabled={creating} aria-label="Close" title="Close">
                <span className="material-icons" aria-hidden="true">close</span>
              </button>
            </div>
            <div className="modal-body">
              <div className="form-group">
                <label>Name</label>
                <input
                  ref={createNameInputRef}
                  type="text"
                  value={newGroupName}
                  onChange={(e) => setNewGroupName(e.target.value)}
                  placeholder="e.g., Custom Tags"
                />
              </div>
              <div className="form-group">
                <label>Description (optional)</label>
                <input
                  type="text"
                  value={newGroupDescription}
                  onChange={(e) => setNewGroupDescription(e.target.value)}
                  placeholder="e.g., Custom vocabulary for matching"
                />
              </div>
            </div>
            <div className="modal-footer">
              <button className="btn-secondary" onClick={closeCreate} disabled={creating}>
                Cancel
              </button>
              <button
                className="btn-primary"
                onClick={handleCreateGroup}
                disabled={creating || !newGroupName.trim()}
              >
                {creating ? 'Creating...' : 'Create Group'}
              </button>
            </div>
          </div>
        </ModalOverlay>
      )}
    </div>
  );
}
