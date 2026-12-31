import { useState, useRef, useEffect, useId, useMemo, memo } from 'react';
import type { Channel, Logo, DuplicateNumberAcknowledgement } from '../types';
import * as api from '../services/api';
import { ModalOverlay } from './ModalOverlay';
import { useOwnedDialog } from '../hooks/useOwnedDialog';
import { parseChannelNumberInput } from '../utils/channelNumber';
import { channelsHoldingNumber } from '../utils/channelNumberPlan';
import { logger } from '../utils/logger';
import { channelIsRadio, channelRadioDisabledReason } from '../utils/radioFlag';
import './ModalBase.css';

export interface ChannelMetadataChanges {
  channel_number?: number;
  name?: string;
  logo_id?: number | null;
  tvg_id?: string | null;
  tvc_guide_stationid?: string | null;
  epg_data_id?: number | null;
  stream_profile_id?: number | null;
  /** Bead svpj0: the channel's radio flag. ECM writes it to the override of a
   *  channel Dispatcharr auto-created. */
  is_radio?: boolean;
}

/** Bookkeeping travelling back with a save that is not part of the payload. */
export interface ChannelMetadataSaveOptions {
  /**
   * The collision the operator was warned about and chose to accept (bead
   * enhancedchannelmanager-vdxbx). The caller puts it on the staged operation,
   * so the final-state preflight does not refuse at Apply the very duplicate
   * that was just approved here. It names the OCCUPANTS as well as the number,
   * so it cannot outlive the collision it consented to.
   */
  acknowledgedDuplicate?: DuplicateNumberAcknowledgement;
}

export interface EditChannelModalProps {
  channel: Channel;
  /**
   * The EFFECTIVE lineup this channel number is checked against (bead
   * enhancedchannelmanager-vdxbx, acceptance criterion 4). In Edit Mode the
   * caller passes the working copy, so numbers staged earlier in this session
   * and channels created in it are included, and channels deleted in it are
   * not. Omitted means "nothing to check against" and the modal warns about
   * nothing — an absent lineup is not an empty one, and inventing a conflict
   * from missing data would be worse than missing one.
   */
  channelsForNumberCheck?: { id: number; name: string; channel_number: number | null }[];
  logos: Logo[];
  epgData: { id: number; tvg_id: string; name: string; icon_url: string | null; epg_source: number }[];
  epgSources: { id: number; name: string; source_type?: string; priority?: number }[];
  streamProfiles: { id: number; name: string; is_active: boolean }[];
  onClose: () => void;
  onSave: (changes: ChannelMetadataChanges, options?: ChannelMetadataSaveOptions) => Promise<void>;
  onLogoCreate: (url: string) => Promise<Logo>;
  onLogoUpload: (file: File) => Promise<Logo>;
  epgDataLoading?: boolean;
}

export const EditChannelModal = memo(function EditChannelModal({
  channel,
  channelsForNumberCheck,
  logos,
  epgData,
  epgSources,
  streamProfiles,
  onClose,
  onSave,
  onLogoCreate,
  onLogoUpload,
  epgDataLoading,
}: EditChannelModalProps) {
  const { titleId, containerRef } = useOwnedDialog();
  const channelNumberErrorId = `${useId()}-channel-number-error`;
  // Create a map for quick EPG source name lookup
  const epgSourceMap = new Map(epgSources.map((s) => [s.id, s.name]));
  // Source priority lookup (higher = more preferred), used to order search
  // results so the operator's preferred sources surface first.
  const epgSourcePriority = useMemo(
    () => new Map(epgSources.map((s) => [s.id, s.priority ?? 0])),
    [epgSources],
  );
  // Sort EPG search results by source priority DESC. Array.sort is stable, so
  // entries from the same source keep their existing relevance order. This MUST
  // run before the result list is sliced for display, or higher-priority
  // entries beyond the cap would be truncated out of view.
  const bySourcePriority = (
    a: { epg_source: number },
    b: { epg_source: number },
  ) => (epgSourcePriority.get(b.epg_source) ?? 0) - (epgSourcePriority.get(a.epg_source) ?? 0);

  // Channel basic info state
  // An unassigned channel has a null number. `String(null)` put the literal
  // text "null" in the box, which then read as an invalid entry once the
  // canonical contract started checking it (bead enhancedchannelmanager-ic884.1).
  const [channelNumber, setChannelNumber] = useState<string>(
    channel.channel_number === null || channel.channel_number === undefined
      ? ''
      : String(channel.channel_number),
  );
  const [channelName, setChannelName] = useState<string>(channel.name);

  // Logo state
  const [selectedLogoId, setSelectedLogoId] = useState<number | null>(channel.logo_id);
  const [logoSearch, setLogoSearch] = useState('');
  const [newLogoUrl, setNewLogoUrl] = useState('');
  const [addingLogo, setAddingLogo] = useState(false);
  const [uploadingLogo, setUploadingLogo] = useState(false);
  const [addingEpgLogo, setAddingEpgLogo] = useState(false);
  const [addingStreamLogo, setAddingStreamLogo] = useState(false);
  const [streamLogoUrl, setStreamLogoUrl] = useState<string | null>(null);
  const [pendingLogo, setPendingLogo] = useState<Logo | null>(null);
  const [immediateLogoUrl, setImmediateLogoUrl] = useState<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const epgDropdownRef = useRef<HTMLDivElement>(null);

  // Metadata state
  const [tvgId, setTvgId] = useState<string>(channel.tvg_id || '');
  const [tvcGuideStationId, setTvcGuideStationId] = useState<string>(channel.tvc_guide_stationid || '');
  const [selectedEpgDataId, setSelectedEpgDataId] = useState<number | null>(channel.epg_data_id);
  const [selectedStreamProfileId, setSelectedStreamProfileId] = useState<number | null>(channel.stream_profile_id);
  // Bead svpj0: the radio flag as Dispatcharr resolves it.
  const initialIsRadio = channelIsRadio(channel);
  const radioDisabledReason = channelRadioDisabledReason(channel);
  const [isRadio, setIsRadio] = useState<boolean>(initialIsRadio);
  const radioHintId = `${useId()}-radio-hint`;

  // EPG search state
  const [epgSearch, setEpgSearch] = useState('');
  const [epgDropdownOpen, setEpgDropdownOpen] = useState(false);

  // EPG source filter state - IDs of sources to search (empty = all non-dummy sources)
  const [selectedEpgSourceIds, setSelectedEpgSourceIds] = useState<Set<number>>(new Set());
  const [epgSourceFilterOpen, setEpgSourceFilterOpen] = useState(false);
  const epgSourceFilterRef = useRef<HTMLDivElement>(null);

  // TVG-ID from EPG picker state
  const [tvgIdPickerOpen, setTvgIdPickerOpen] = useState(false);
  const [tvgIdSearch, setTvgIdSearch] = useState('');

  // TVG-ID suffix filter for EPG search (e.g. ".us" to match "CMTMusic(CMTMUS).us")
  const [tvgIdSuffixFilter, setTvgIdSuffixFilter] = useState('');

  // Stream Profile dropdown state
  const [streamProfileDropdownOpen, setStreamProfileDropdownOpen] = useState(false);
  const streamProfileDropdownRef = useRef<HTMLDivElement>(null);

  // Filter EPG sources to exclude dummy types
  const nonDummyEpgSources = epgSources.filter(s => s.source_type !== 'dummy');

  const [saving, setSaving] = useState(false);
  const [showDiscardConfirm, setShowDiscardConfirm] = useState(false);
  /**
   * The duplicate question is open (bead enhancedchannelmanager-vdxbx).
   *
   * Not a "has acknowledged" flag. An acknowledgement is about ONE number, and
   * a sticky flag would carry a decision about 2 forward onto a later 3 the
   * operator was never asked about. So the answer is consumed immediately by
   * the save it authorises and nothing is remembered.
   */
  const [showDuplicateConfirm, setShowDuplicateConfirm] = useState(false);

  // LCN fetch state
  const [fetchingLcn, setFetchingLcn] = useState(false);
  const [lcnError, setLcnError] = useState<string | null>(null);

  // Filter logos by search term
  const filteredLogos = logos.filter((logo) =>
    logo.name.toLowerCase().includes(logoSearch.toLowerCase())
  );

  // Debug instrumentation (bd-nh50y): the channel-edit-modal logo picker
  // had zero observability between the API response and the rendered grid.
  // Operators reported logos "not loading" but backend logs showed 200 OK
  // and the loop completed. These DEBUG lines fire on every render — that
  // is intentional, the modal is operator-action low-frequency, and the
  // render-time count is the smoking gun if `logos` prop is empty when the
  // user expects a populated grid.
  logger.debug(
    `[LogoPicker] Rendering grid: ${filteredLogos.length} filtered ` +
      `(of ${logos.length} total) logos, search="${logoSearch}"`,
  );

  // Get currently selected logo (use pendingLogo if not yet in logos array)
  const currentLogo = selectedLogoId
    ? (logos.find((l) => l.id === selectedLogoId) || (pendingLogo?.id === selectedLogoId ? pendingLogo : null))
    : null;

  // Get currently selected EPG data
  const currentEpgData = selectedEpgDataId ? epgData.find((e) => e.id === selectedEpgDataId) : null;

  // Channel numbers are held to the canonical contract (non-negative, at most
  // one decimal place) before they can be staged, so an out-of-contract entry
  // is refused here with the same sentence the API would return rather than
  // being rounded onto a neighbouring tenth. Bead enhancedchannelmanager-ic884.1.
  // Empty text still means "leave the number alone", not "clear it": clearing
  // is done from the inline number editor in the channel list.
  const channelNumberParse = parseChannelNumberInput(channelNumber);
  const channelNumberError = channelNumberParse.ok ? null : channelNumberParse.message;
  const parsedChannelNumber = channelNumberParse.ok ? channelNumberParse.value : null;
  const hasChanges =
    (parsedChannelNumber !== null && parsedChannelNumber !== channel.channel_number) ||
    channelName !== channel.name ||
    selectedLogoId !== channel.logo_id ||
    tvgId !== (channel.tvg_id || '') ||
    tvcGuideStationId !== (channel.tvc_guide_stationid || '') ||
    selectedEpgDataId !== channel.epg_data_id ||
    selectedStreamProfileId !== channel.stream_profile_id ||
    isRadio !== initialIsRadio;

  /**
   * Channels the proposed number would join (bead
   * enhancedchannelmanager-vdxbx). Empty when the number is unchanged, because
   * the channel is excluded from its own check — retaining a number can never
   * be a new conflict.
   *
   * Only computed for a number that already passed the contract, so a
   * malformed entry is refused as malformed and never dressed up as a
   * duplicate.
   */
  const numberIsChanging =
    parsedChannelNumber !== null && parsedChannelNumber !== channel.channel_number;
  const duplicateConflicts = useMemo(
    () =>
      numberIsChanging
        ? channelsHoldingNumber(channelsForNumberCheck ?? [], parsedChannelNumber, [channel.id])
        : [],
    [numberIsChanging, channelsForNumberCheck, parsedChannelNumber, channel.id],
  );

  // Handle close with unsaved changes check
  const handleClose = () => {
    if (showDiscardConfirm) {
      setShowDiscardConfirm(false);
      return;
    }
    if (hasChanges) {
      setShowDiscardConfirm(true);
    } else {
      onClose();
    }
  };

  /**
   * Save, having decided about any duplicate.
   *
   * `acknowledgedDuplicate` is passed on as a second argument only when there
   * is one, so an ordinary save's call shape is exactly what it has always
   * been and no caller has to learn a new signature to keep behaving the way
   * it did.
   */
  const commitSave = async (acknowledgedDuplicate?: DuplicateNumberAcknowledgement) => {
    setSaving(true);
    try {
      const changes: ChannelMetadataChanges = {};

      if (parsedChannelNumber !== null && parsedChannelNumber !== channel.channel_number) {
        changes.channel_number = parsedChannelNumber;
      }
      if (channelName !== channel.name) {
        changes.name = channelName;
      }
      if (selectedLogoId !== channel.logo_id) {
        changes.logo_id = selectedLogoId;
      }
      if (tvgId !== (channel.tvg_id || '')) {
        changes.tvg_id = tvgId || null;
      }
      if (tvcGuideStationId !== (channel.tvc_guide_stationid || '')) {
        changes.tvc_guide_stationid = tvcGuideStationId || null;
      }
      if (selectedEpgDataId !== channel.epg_data_id) {
        changes.epg_data_id = selectedEpgDataId;
      }
      if (selectedStreamProfileId !== channel.stream_profile_id) {
        changes.stream_profile_id = selectedStreamProfileId;
      }
      if (isRadio !== initialIsRadio) {
        changes.is_radio = isRadio;
      }

      if (acknowledgedDuplicate === undefined) {
        await onSave(changes);
      } else {
        await onSave(changes, { acknowledgedDuplicate });
      }
    } finally {
      setSaving(false);
    }
  };

  const handleSave = async () => {
    // Nothing out of contract reaches the API from here, even if the disabled
    // Save button is bypassed. Checked FIRST, so a value that is not a channel
    // number can never reach the duplicate question.
    if (channelNumberError) return;
    // A WARNING, not a block: `ic884.1` declined to enforce uniqueness because
    // Dispatcharr permits duplicates. What stops here is the ACCIDENTAL one.
    if (duplicateConflicts.length > 0) {
      setShowDuplicateConfirm(true);
      return;
    }
    await commitSave();
  };

  const handleAddLogoFromUrl = async () => {
    if (!newLogoUrl.trim()) return;

    setAddingLogo(true);
    try {
      const newLogo = await onLogoCreate(newLogoUrl.trim());
      setPendingLogo(newLogo);
      setSelectedLogoId(newLogo.id);
      setNewLogoUrl('');
    } catch (err) {
      logger.error('Failed to add logo:', err);
    } finally {
      setAddingLogo(false);
    }
  };

  const handleFileUpload = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;

    if (!file.type.startsWith('image/')) {
      logger.warn('Invalid file type. Please select an image file.');
      return;
    }

    setUploadingLogo(true);
    try {
      await onLogoUpload(file);
    } catch (err) {
      logger.error('Failed to upload logo:', err);
    } finally {
      setUploadingLogo(false);
      if (fileInputRef.current) {
        fileInputRef.current.value = '';
      }
    }
  };

  const handleUseEpgLogo = async () => {
    if (!currentEpgData?.icon_url) return;

    setImmediateLogoUrl(currentEpgData.icon_url);
    setAddingEpgLogo(true);
    try {
      const newLogo = await onLogoCreate(currentEpgData.icon_url);
      if (newLogo && newLogo.id) {
        setPendingLogo(newLogo);
        setSelectedLogoId(newLogo.id);
      }
    } catch (err) {
      logger.error('Failed to create logo from EPG:', err);
      setImmediateLogoUrl(null);
    } finally {
      setAddingEpgLogo(false);
    }
  };

  const handleUseStreamLogo = async () => {
    if (!streamLogoUrl) return;
    setImmediateLogoUrl(streamLogoUrl);
    setAddingStreamLogo(true);
    try {
      const newLogo = await onLogoCreate(streamLogoUrl);
      if (newLogo && newLogo.id) {
        setPendingLogo(newLogo);
        setSelectedLogoId(newLogo.id);
      }
    } catch (err) {
      logger.error('Failed to create logo from stream:', err);
      setImmediateLogoUrl(null);
    } finally {
      setAddingStreamLogo(false);
    }
  };

  // Mount diagnostic (bd-nh50y) — fires once on first render with the
  // initial `logos` prop count. Empty deps array is deliberate: we want one
  // "did the modal open with N logos?" line per modal open, not per render.
  useEffect(() => {
    logger.debug(
      `[LogoPicker] Mounted — received ${logos.length} logos in props ` +
        `(channel.id=${channel.id})`,
    );
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Logos-prop-change diagnostic (bd-nh50y) — fires when the parent reloads
  // the logo list (e.g. after onLogoCreate / onLogoUpload, or App.tsx's
  // loadLogos completing after the modal opened). Dependency is `logos.length`
  // intentionally: array-reference equality would fire on every parent render
  // and flood the log; the count is what we actually care about for the
  // "did the picker ever get its data?" trace.
  useEffect(() => {
    logger.debug(`[LogoPicker] logos prop updated — now ${logos.length} logos`);
  }, [logos.length]);

  useEffect(() => {
    if (channel.streams.length === 0) return;
    api.getChannelStreams(channel.id).then(streams => {
      const url = streams.find(s => s.logo_url)?.logo_url || null;
      if (url) {
        logger.debug(`[EditChannelModal] Found stream logo for channel ${channel.id}: ${url}`);
      }
      setStreamLogoUrl(url);
    }).catch((err) => {
      logger.error(`[EditChannelModal] Failed to fetch streams for channel ${channel.id}:`, err);
    });
  }, [channel.id, channel.streams.length]);

  useEffect(() => {
    if (pendingLogo && logos.find((l) => l.id === pendingLogo.id)) {
      setPendingLogo(null);
    }
  }, [logos, pendingLogo]);

  useEffect(() => {
    if (immediateLogoUrl && (!selectedLogoId || (currentLogo && currentLogo.url !== immediateLogoUrl))) {
      setImmediateLogoUrl(null);
    }
  }, [selectedLogoId, currentLogo, immediateLogoUrl]);

  const handleEpgSearch = (value: string) => {
    setEpgSearch(value);
  };

  const handleTvgIdSearch = (value: string) => {
    setTvgIdSearch(value);
  };

  // Get non-dummy EPG source IDs for filtering
  const nonDummyEpgSourceIds = new Set(nonDummyEpgSources.map(s => s.id));

  const suffixFilterLower = tvgIdSuffixFilter.toLowerCase();

  const filteredEpgData = epgData.filter((epg) => {
    // First filter by EPG source
    // If specific sources selected, only show from those; otherwise show all non-dummy sources
    if (selectedEpgSourceIds.size > 0) {
      if (!selectedEpgSourceIds.has(epg.epg_source)) return false;
    } else {
      // When no filter selected, exclude dummy EPG sources
      if (!nonDummyEpgSourceIds.has(epg.epg_source)) return false;
    }
    // Filter by TVG-ID suffix
    if (suffixFilterLower && !epg.tvg_id.toLowerCase().endsWith(suffixFilterLower)) return false;
    // Then filter by search term
    const searchTerm = (epgDropdownOpen ? epgSearch : tvgIdSearch).toLowerCase();
    if (!searchTerm) return true;
    return (
      epg.name.toLowerCase().includes(searchTerm) ||
      epg.tvg_id.toLowerCase().includes(searchTerm)
    );
  }).sort(bySourcePriority);

  const filteredTvgIdEpgData = epgData.filter((epg) => {
    // First filter by EPG source (same logic)
    if (selectedEpgSourceIds.size > 0) {
      if (!selectedEpgSourceIds.has(epg.epg_source)) return false;
    } else {
      if (!nonDummyEpgSourceIds.has(epg.epg_source)) return false;
    }
    // Filter by TVG-ID suffix
    if (suffixFilterLower && !epg.tvg_id.toLowerCase().endsWith(suffixFilterLower)) return false;
    // Then filter by search term
    const searchTerm = tvgIdSearch.toLowerCase();
    if (!searchTerm) return true;
    return (
      epg.name.toLowerCase().includes(searchTerm) ||
      epg.tvg_id.toLowerCase().includes(searchTerm)
    );
  }).sort(bySourcePriority);

  // "No EPG data found" is a claim about the SEARCH; an empty cache is a claim
  // about the APP. Rendering the first when the second is true is what made
  // drill run 2026-08-08-run17 read a stale client cache as missing guide data
  // and go looking in Dispatcharr (bead enhancedchannelmanager-3vtim): the
  // picker said no rows matched "KERA" while Dispatcharr held 14,663 rows
  // including it, and not one /api/epg/* request left the browser.
  const guideDataUnavailable = !epgDataLoading && epgData.length === 0;
  const guideNotLoadedCopy = 'Guide data has not loaded yet — add an EPG source, or wait for its download to finish.';

  const handleSelectTvgIdFromEpg = (epg: { tvg_id: string }) => {
    setTvgId(epg.tvg_id);
    setTvgIdPickerOpen(false);
    setTvgIdSearch('');
  };

  const handleFetchLcn = async () => {
    // Use the current tvgId or the one from selected EPG data
    const lookupTvgId = tvgId || currentEpgData?.tvg_id;
    if (!lookupTvgId) {
      setLcnError('Set a TVG-ID first');
      return;
    }

    setFetchingLcn(true);
    setLcnError(null);
    try {
      const result = await api.getEPGLcnByTvgId(lookupTvgId);
      if (result.lcn) {
        setTvcGuideStationId(result.lcn);
      }
    } catch (err) {
      if (err instanceof Error && err.message.includes('404')) {
        setLcnError('No LCN found for this TVG-ID');
      } else {
        setLcnError('Failed to fetch LCN');
      }
    } finally {
      setFetchingLcn(false);
    }
  };

  useEffect(() => {
    const handleClickOutside = (event: MouseEvent) => {
      if (epgDropdownRef.current && !epgDropdownRef.current.contains(event.target as Node)) {
        setEpgDropdownOpen(false);
      }
    };

    if (epgDropdownOpen) {
      document.addEventListener('mousedown', handleClickOutside);
      return () => document.removeEventListener('mousedown', handleClickOutside);
    }
  }, [epgDropdownOpen]);

  // Close EPG source filter dropdown on outside click
  useEffect(() => {
    const handleClickOutside = (event: MouseEvent) => {
      if (epgSourceFilterRef.current && !epgSourceFilterRef.current.contains(event.target as Node)) {
        setEpgSourceFilterOpen(false);
      }
    };

    if (epgSourceFilterOpen) {
      document.addEventListener('mousedown', handleClickOutside);
      return () => document.removeEventListener('mousedown', handleClickOutside);
    }
  }, [epgSourceFilterOpen]);

  // Close stream profile dropdown on outside click
  useEffect(() => {
    const handleClickOutside = (event: MouseEvent) => {
      if (streamProfileDropdownRef.current && !streamProfileDropdownRef.current.contains(event.target as Node)) {
        setStreamProfileDropdownOpen(false);
      }
    };

    if (streamProfileDropdownOpen) {
      document.addEventListener('mousedown', handleClickOutside);
      return () => document.removeEventListener('mousedown', handleClickOutside);
    }
  }, [streamProfileDropdownOpen]);

  // Toggle EPG source selection
  const handleToggleEpgSource = (sourceId: number) => {
    setSelectedEpgSourceIds(prev => {
      const next = new Set(prev);
      if (next.has(sourceId)) {
        next.delete(sourceId);
      } else {
        next.add(sourceId);
      }
      return next;
    });
  };

  // Get display text for EPG source filter
  const epgSourceFilterLabel = selectedEpgSourceIds.size === 0
    ? 'All Sources'
    : selectedEpgSourceIds.size === 1
      ? nonDummyEpgSources.find(s => selectedEpgSourceIds.has(s.id))?.name || '1 source'
      : `${selectedEpgSourceIds.size} sources`;

  return (
    <ModalOverlay onClose={handleClose} role="dialog" aria-modal="true" aria-labelledby={titleId}>
      <div className="modal-container edit-channel-modal" ref={containerRef}>
        <div className="modal-header">
          <h2 id={titleId}>Edit Channel</h2>
          <button className="modal-close-btn" onClick={handleClose} title="Close" aria-label="Close">
            <span className="material-icons" aria-hidden="true">close</span>
          </button>
        </div>
        <div className="modal-body">
        {/* Channel Number and Name Section */}
        <div className="edit-channel-header-fields">
          <div className="edit-channel-number-field">
            <label>Channel #</label>
            <input
              type="text"
              className="edit-channel-number-input"
              value={channelNumber}
              onChange={(e) => setChannelNumber(e.target.value)}
              placeholder="123"
              aria-invalid={channelNumberError ? true : undefined}
              aria-describedby={channelNumberError ? channelNumberErrorId : undefined}
            />
            {channelNumberError && (
              <span className="field-error" id={channelNumberErrorId} role="alert">
                {channelNumberError}
              </span>
            )}
          </div>
          <div className="edit-channel-name-field">
            <label>Channel Name</label>
            <input
              type="text"
              className="edit-channel-name-input"
              value={channelName}
              onChange={(e) => setChannelName(e.target.value)}
              placeholder="Enter channel name..."
            />
          </div>
        </div>

        {/* TVG-ID Section */}
        <div className="edit-channel-section">
          <label>TVG-ID</label>
          <div className="edit-channel-input-row">
            <input
              type="text"
              className="edit-channel-text-input"
              placeholder="Enter TVG-ID for EPG matching..."
              value={tvgId}
              onChange={(e) => setTvgId(e.target.value)}
            />
            <button
              className="edit-channel-get-epg-btn"
              onClick={() => {
                if (currentEpgData?.tvg_id) {
                  setTvgId(currentEpgData.tvg_id);
                } else {
                  setTvgIdPickerOpen(!tvgIdPickerOpen);
                }
              }}
              title={currentEpgData ? "Copy TVG-ID from selected EPG data" : "Search EPG data for TVG-ID"}
            >
              <span className="material-icons">{currentEpgData ? 'content_copy' : 'search'}</span>
              {currentEpgData ? 'Copy from EPG' : 'Get from EPG'}
            </button>
          </div>
          {tvgIdPickerOpen && (
            <div className="tvg-id-picker">
              <div className="search-input-wrapper">
                <input
                  type="text"
                  className="edit-channel-text-input"
                  placeholder="Search EPG data..."
                  value={tvgIdSearch}
                  onChange={(e) => handleTvgIdSearch(e.target.value)}
                  autoFocus
                />
                {tvgIdSearch && (
                  <button
                    type="button"
                    className="search-clear-btn"
                    onClick={() => handleTvgIdSearch('')}
                    title="Clear search"
                    aria-label="Clear search"
                  >
                    <span className="material-icons" aria-hidden="true">close</span>
                  </button>
                )}
              </div>
              <div className="tvg-id-picker-dropdown">
                {epgDataLoading ? (
                  <div className="epg-dropdown-loading">Loading...</div>
                ) : guideDataUnavailable ? (
                  <div className="epg-dropdown-empty" data-testid="tvg-id-picker-no-guide-data">
                    {guideNotLoadedCopy}
                  </div>
                ) : filteredTvgIdEpgData.length === 0 ? (
                  <div className="epg-dropdown-empty">
                    {tvgIdSearch ? 'No EPG data found' : 'Type to search EPG data'}
                  </div>
                ) : (
                  filteredTvgIdEpgData.slice(0, 100).map((epg) => (
                    <div
                      key={epg.id}
                      className="epg-dropdown-item"
                      onClick={() => handleSelectTvgIdFromEpg(epg)}
                    >
                      {epg.icon_url && (
                        <img
                          src={epg.icon_url}
                          alt=""
                          className="epg-dropdown-icon"
                          onError={(e) => {
                            (e.target as HTMLImageElement).style.display = 'none';
                          }}
                        />
                      )}
                      <div className="epg-dropdown-info">
                        <span className="epg-dropdown-name">{epg.name}</span>
                        <span className="epg-dropdown-tvgid">{epg.tvg_id}</span>
                        {epgSourceMap.get(epg.epg_source) && (
                          <span className="epg-dropdown-source">{epgSourceMap.get(epg.epg_source)}</span>
                        )}
                      </div>
                    </div>
                  ))
                )}
              </div>
            </div>
          )}
          <span className="edit-channel-hint">Used for matching EPG program data</span>
        </div>

        {/* Gracenote Station ID Section */}
        <div className="edit-channel-section">
          <label>Gracenote Station ID</label>
          <div className="edit-channel-input-row">
            <input
              type="text"
              className="edit-channel-text-input"
              placeholder="Enter Gracenote/TVC station ID..."
              value={tvcGuideStationId}
              onChange={(e) => {
                setTvcGuideStationId(e.target.value);
                setLcnError(null);
              }}
            />
            <button
              className="edit-channel-get-epg-btn"
              onClick={handleFetchLcn}
              disabled={fetchingLcn || (!tvgId && !currentEpgData?.tvg_id)}
              title={tvgId || currentEpgData?.tvg_id ? "Fetch LCN from EPG XML" : "Set a TVG-ID first"}
            >
              <span className="material-icons">{fetchingLcn ? 'hourglass_empty' : 'download'}</span>
              {fetchingLcn ? 'Fetching...' : 'Get from EPG'}
            </button>
          </div>
          {lcnError && <span className="edit-channel-error">{lcnError}</span>}
          <span className="edit-channel-hint">Numeric ID for Gracenote/TVC guide data (from EPG &lt;lcn&gt; tag)</span>
        </div>

        {/* EPG Data Section */}
        <div className="edit-channel-section">
          <label>EPG Data</label>
          {currentEpgData && (
            <div className="current-epg-preview">
              {currentEpgData.icon_url && (
                <img
                  src={currentEpgData.icon_url}
                  alt=""
                  onError={(e) => {
                    (e.target as HTMLImageElement).style.display = 'none';
                  }}
                />
              )}
              <div className="current-epg-info">
                <span className="current-epg-name">{currentEpgData.name}</span>
                <span className="current-epg-tvgid">{currentEpgData.tvg_id}</span>
              </div>
              <button
                className="current-epg-remove-btn"
                onClick={() => setSelectedEpgDataId(null)}
              >
                Remove
              </button>
            </div>
          )}
          {/* EPG Source Filter */}
          {nonDummyEpgSources.length > 1 && (
            <div className="epg-source-filter" ref={epgSourceFilterRef}>
              <button
                type="button"
                className="epg-source-filter-btn"
                onClick={() => setEpgSourceFilterOpen(!epgSourceFilterOpen)}
              >
                <span className="material-icons">filter_list</span>
                <span>{epgSourceFilterLabel}</span>
                <span className="material-icons">{epgSourceFilterOpen ? 'expand_less' : 'expand_more'}</span>
              </button>
              {epgSourceFilterOpen && (
                <div className="epg-source-filter-dropdown">
                  <div className="epg-source-filter-actions">
                    <button
                      type="button"
                      onClick={() => setSelectedEpgSourceIds(new Set(nonDummyEpgSources.map(s => s.id)))}
                    >
                      Select All
                    </button>
                    <button
                      type="button"
                      onClick={() => setSelectedEpgSourceIds(new Set())}
                    >
                      Clear
                    </button>
                  </div>
                  <div className="epg-source-filter-options">
                    {nonDummyEpgSources.map(source => (
                      <label key={source.id} className="epg-source-filter-option">
                        <input
                          type="checkbox"
                          checked={selectedEpgSourceIds.has(source.id)}
                          onChange={() => handleToggleEpgSource(source.id)}
                        />
                        <span>{source.name}</span>
                      </label>
                    ))}
                  </div>
                </div>
              )}
            </div>
          )}
          <div className="epg-search-container" ref={epgDropdownRef}>
            <div className="epg-search-row">
              <div className="search-input-wrapper" style={{ flex: 1 }}>
                <input
                  type="text"
                  className="edit-channel-text-input"
                  placeholder="Search EPG data..."
                  value={epgSearch}
                  onChange={(e) => handleEpgSearch(e.target.value)}
                  onFocus={() => setEpgDropdownOpen(true)}
                />
              {epgSearch && (
                <button
                  type="button"
                  className="search-clear-btn"
                  onClick={() => handleEpgSearch('')}
                  title="Clear search"
                  aria-label="Clear search"
                >
                  <span className="material-icons" aria-hidden="true">close</span>
                </button>
              )}
              </div>
              <div className="search-input-wrapper epg-suffix-filter">
                <input
                  type="text"
                  className="edit-channel-text-input"
                  placeholder="Suffix e.g. .us"
                  value={tvgIdSuffixFilter}
                  onChange={(e) => setTvgIdSuffixFilter(e.target.value)}
                  title="Filter by TVG-ID suffix (e.g. .us)"
                />
                {tvgIdSuffixFilter && (
                  <button
                    type="button"
                    className="search-clear-btn"
                    onClick={() => setTvgIdSuffixFilter('')}
                    title="Clear suffix filter"
                    aria-label="Clear search"
                  >
                    <span className="material-icons" aria-hidden="true">close</span>
                  </button>
                )}
              </div>
            </div>
            {epgDropdownOpen && (
              <div className="epg-dropdown">
                {epgDataLoading ? (
                  <div className="epg-dropdown-loading">Loading...</div>
                ) : guideDataUnavailable ? (
                  <div className="epg-dropdown-empty" data-testid="epg-picker-no-guide-data">
                    {guideNotLoadedCopy}
                  </div>
                ) : filteredEpgData.length === 0 ? (
                  <div className="epg-dropdown-empty">
                    {epgSearch ? 'No EPG data found' : 'Type to search or scroll to browse'}
                  </div>
                ) : (
                  filteredEpgData.slice(0, 100).map((epg) => (
                    <div
                      key={epg.id}
                      className={`epg-dropdown-item ${selectedEpgDataId === epg.id ? 'selected' : ''}`}
                      onClick={() => {
                        setSelectedEpgDataId(epg.id);
                        if (epg.tvg_id) {
                          setTvgId(epg.tvg_id);
                        }
                        setEpgDropdownOpen(false);
                        setEpgSearch('');
                      }}
                    >
                      {epg.icon_url && (
                        <img
                          src={epg.icon_url}
                          alt=""
                          className="epg-dropdown-icon"
                          onError={(e) => {
                            (e.target as HTMLImageElement).style.display = 'none';
                          }}
                        />
                      )}
                      <div className="epg-dropdown-info">
                        <span className="epg-dropdown-name">{epg.name}</span>
                        <span className="epg-dropdown-tvgid">{epg.tvg_id}</span>
                        {epgSourceMap.get(epg.epg_source) && (
                          <span className="epg-dropdown-source">{epgSourceMap.get(epg.epg_source)}</span>
                        )}
                      </div>
                    </div>
                  ))
                )}
              </div>
            )}
          </div>
        </div>

        {/* Stream Profile Section */}
        <div className="edit-channel-section">
          <label>Stream Profile</label>
          <div className="searchable-select-dropdown" ref={streamProfileDropdownRef}>
            <button
              type="button"
              className="dropdown-trigger"
              onClick={() => setStreamProfileDropdownOpen(!streamProfileDropdownOpen)}
            >
              <span className="dropdown-value">
                {selectedStreamProfileId
                  ? streamProfiles.find(p => p.id === selectedStreamProfileId)?.name || 'Unknown'
                  : 'Default (no profile)'}
              </span>
              <span className="material-icons">expand_more</span>
            </button>
            {streamProfileDropdownOpen && (
              <div className="dropdown-menu">
                <div className="dropdown-options">
                  <div
                    className={`dropdown-option-item${selectedStreamProfileId === null ? ' selected' : ''}`}
                    onClick={() => { setSelectedStreamProfileId(null); setStreamProfileDropdownOpen(false); }}
                  >
                    Default (no profile)
                  </div>
                  {streamProfiles
                    .filter((p) => p.is_active)
                    .map((profile) => (
                      <div
                        key={profile.id}
                        className={`dropdown-option-item${selectedStreamProfileId === profile.id ? ' selected' : ''}`}
                        onClick={() => { setSelectedStreamProfileId(profile.id); setStreamProfileDropdownOpen(false); }}
                      >
                        {profile.name}
                      </div>
                    ))}
                </div>
              </div>
            )}
          </div>
          <span className="edit-channel-hint">Determines how streams are processed/transcoded</span>
        </div>

        {/* Radio flag — bead enhancedchannelmanager-svpj0 */}
        <div className="edit-channel-section">
          <label className="modal-checkbox-label">
            <input
              type="checkbox"
              checked={isRadio}
              disabled={radioDisabledReason !== null}
              aria-describedby={radioHintId}
              onChange={(e) => setIsRadio(e.target.checked)}
            />
            Radio channel (audio only)
          </label>
          <span className="edit-channel-hint" id={radioHintId}>
            {radioDisabledReason
              ?? (channel.auto_created
                ? 'Dispatcharr writes radio="true" for it in its M3U output. Saved on the channel override, so an M3U refresh keeps it.'
                : 'Dispatcharr writes radio="true" for it in its M3U output.')}
          </span>
        </div>

        {/* Logo Section */}
        <div className="edit-channel-section">
          <div className="logo-section-header">
            <label>Channel Logo</label>
            <div className="logo-section-actions">
              <button
                onClick={handleUseEpgLogo}
                disabled={!currentEpgData?.icon_url || addingEpgLogo}
                className="logo-epg-btn"
                title={currentEpgData?.icon_url ? 'Use the logo from the assigned EPG data' : 'Assign EPG data first'}
              >
                <span className="material-icons">live_tv</span>
                {addingEpgLogo ? 'Adding...' : 'Use EPG Logo'}
              </button>
              <button
                onClick={handleUseStreamLogo}
                disabled={!streamLogoUrl || addingStreamLogo}
                className="logo-epg-btn"
                title={streamLogoUrl ? 'Use the logo from the channel\'s M3U streams' : 'No stream logo available'}
              >
                <span className="material-icons">playlist_play</span>
                {addingStreamLogo ? 'Adding...' : 'Use Stream Logo'}
              </button>
            </div>
          </div>

          {/* Current logo preview */}
          {currentLogo && (
            <div className="current-logo-preview">
              <img
                src={immediateLogoUrl || currentLogo.cache_url || currentLogo.url}
                alt={currentLogo.name}
                onError={(e) => {
                  // bd-nh50y: log the failure BEFORE the fallback swap so
                  // we see which URL in the cascade actually 404'd.
                  const target = e.target as HTMLImageElement;
                  const failedSrc = target.src;
                  logger.error(
                    `[LogoPicker] Current-logo image load failed: ` +
                      `id=${currentLogo.id} name="${currentLogo.name}" ` +
                      `failedSrc="${failedSrc}" ` +
                      `immediateLogoUrl="${immediateLogoUrl ?? 'null'}" ` +
                      `cache_url="${currentLogo.cache_url ?? 'null'}" ` +
                      `url="${currentLogo.url}"`,
                  );
                  if (immediateLogoUrl && target.src === immediateLogoUrl) {
                    target.src = currentLogo.cache_url || currentLogo.url;
                  } else if (currentLogo.cache_url && target.src === currentLogo.cache_url) {
                    target.src = currentLogo.url;
                  }
                }}
              />
              <span>{currentLogo.name}</span>
              <button
                className="current-logo-remove-btn"
                onClick={() => {
                  setSelectedLogoId(null);
                  setImmediateLogoUrl(null);
                }}
              >
                Remove
              </button>
            </div>
          )}

          {/* Logo search */}
          <div className="search-input-wrapper">
            <input
              type="text"
              className="logo-search-input"
              placeholder="Search logos..."
              value={logoSearch}
              onChange={(e) => setLogoSearch(e.target.value)}
            />
            {logoSearch && (
              <button
                type="button"
                className="search-clear-btn"
                onClick={() => setLogoSearch('')}
                title="Clear search"
                aria-label="Clear search"
              >
                <span className="material-icons" aria-hidden="true">close</span>
              </button>
            )}
          </div>

          {/* Logo grid */}
          <div className="logo-selection-grid">
            <div
              className={`logo-option ${selectedLogoId === null ? 'selected' : ''}`}
              onClick={() => setSelectedLogoId(null)}
            >
              <div className="logo-option-none">No Logo</div>
            </div>
            {filteredLogos.map((logo) => (
              <div
                key={logo.id}
                className={`logo-option ${selectedLogoId === logo.id ? 'selected' : ''}`}
                onClick={() => setSelectedLogoId(logo.id)}
                title={logo.name}
              >
                <img
                  src={logo.cache_url || logo.url}
                  alt={logo.name}
                  onError={(e) => {
                    // bd-nh50y: log the failure BEFORE the fallback so we
                    // see the original URL that 404'd. Two-stage fallback:
                    // cache_url fails -> swap to logo.url. If logo.url also
                    // fails the second onError fires but src already equals
                    // logo.url so no further swap; the log captures it.
                    const target = e.target as HTMLImageElement;
                    const failedSrc = target.src;
                    logger.error(
                      `[LogoPicker] Image load failed: id=${logo.id} ` +
                        `name="${logo.name}" failedSrc="${failedSrc}" ` +
                        `cache_url="${logo.cache_url ?? 'null'}" ` +
                        `url="${logo.url}"`,
                    );
                    if (target.src !== logo.url) {
                      target.src = logo.url;
                    }
                  }}
                />
              </div>
            ))}
          </div>

          {/* Add logo from URL or file */}
          <div className="logo-add-row">
            <input
              type="text"
              placeholder="Add logo from URL..."
              value={newLogoUrl}
              onChange={(e) => setNewLogoUrl(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') {
                  handleAddLogoFromUrl();
                }
              }}
            />
            <button
              onClick={handleAddLogoFromUrl}
              disabled={!newLogoUrl.trim() || addingLogo}
              className="logo-add-btn"
            >
              {addingLogo ? 'Adding...' : 'Add'}
            </button>
            <input
              ref={fileInputRef}
              type="file"
              accept="image/*"
              onChange={handleFileUpload}
              style={{ display: 'none' }}
              id="logo-file-input"
            />
            <button
              onClick={() => fileInputRef.current?.click()}
              disabled={uploadingLogo}
              className="logo-upload-btn"
            >
              <span className="material-icons">upload_file</span>
              {uploadingLogo ? 'Uploading...' : 'Upload'}
            </button>
          </div>
        </div>

        </div>

        <div className="modal-footer">
          <button
            className="modal-btn modal-btn-primary"
            onClick={handleSave}
            disabled={saving || !hasChanges || !!channelNumberError}
          >
            {saving ? 'Saving...' : 'Save Changes'}
          </button>
        </div>

        {/* Duplicate channel-number confirmation (bd-vdxbx). A warning, never a
            block: Dispatcharr permits duplicate channel numbers and real
            lineups have them, so the operator can proceed — deliberately. */}
        {showDuplicateConfirm && (
          <div className="discard-confirm-overlay">
            <div
              className="discard-confirm-dialog"
              data-testid="edit-channel-duplicate-confirm"
              onClick={(e) => e.stopPropagation()}
            >
              <div className="discard-confirm-title">Channel Number Already Used</div>
              <div className="discard-confirm-message">
                Channel number {parsedChannelNumber} is already used by{' '}
                {duplicateConflicts.map((c) => c.name).join(', ')}. Dispatcharr allows duplicate
                channel numbers, so this is not an error — but it is rarely what you meant.
              </div>
              <div className="discard-confirm-actions">
                <button
                  className="discard-confirm-cancel"
                  onClick={() => setShowDuplicateConfirm(false)}
                >
                  Go Back
                </button>
                <button
                  className="discard-confirm-discard"
                  onClick={async () => {
                    setShowDuplicateConfirm(false);
                    // The occupants recorded are the ones this dialog NAMED,
                    // so the acknowledgement describes the collision the
                    // operator actually read rather than the number alone.
                    await commitSave(
                      parsedChannelNumber === null
                        ? undefined
                        : {
                            number: parsedChannelNumber,
                            occupantChannelIds: duplicateConflicts.map((c) => c.id),
                          },
                    );
                  }}
                >
                  Use It Anyway
                </button>
              </div>
            </div>
          </div>
        )}

        {/* Discard Changes Confirmation Dialog */}
        {showDiscardConfirm && (
          <div className="discard-confirm-overlay">
            <div className="discard-confirm-dialog" onClick={(e) => e.stopPropagation()}>
              <div className="discard-confirm-title">Unsaved Changes</div>
              <div className="discard-confirm-message">
                You have unsaved changes. Are you sure you want to close without saving?
              </div>
              <div className="discard-confirm-actions">
                <button
                  className="discard-confirm-cancel"
                  onClick={() => setShowDiscardConfirm(false)}
                >
                  Keep Editing
                </button>
                <button
                  className="discard-confirm-discard"
                  onClick={onClose}
                >
                  Discard Changes
                </button>
              </div>
            </div>
          </div>
        )}
      </div>
    </ModalOverlay>
  );
});

export default EditChannelModal;
