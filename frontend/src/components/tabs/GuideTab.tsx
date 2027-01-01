import { useState, useEffect, useMemo, useRef, useCallback } from 'react';
import type { Channel, Logo, EPGProgram, EPGData, EPGSource, StreamProfile, ChannelProfile, ChannelGroup } from '../../types';
import * as api from '../../services/api';
import { useNotifications } from '../../contexts/NotificationContext';
import { EditChannelModal, type ChannelMetadataChanges } from '../EditChannelModal';
import { PrintGuideModal } from '../PrintGuideModal';
import { CustomSelect } from '../CustomSelect';
import { getDateLocale } from '../../utils/formatting';
import { getProgramStart, getProgramEnd, buildProgramsByTvgId } from '../../utils/epgProgram';
import { getDayWindow, GUIDE_HOURS_TO_SHOW } from '../../utils/guideWindow';
import './GuideTab.css';

// Constants for grid layout
const SLOT_WIDTH_PX = 200; // Width of each 30-minute slot
const SLOT_MINUTES = 30;
const HOURS_TO_SHOW = GUIDE_HOURS_TO_SHOW; // Total hours to display in grid
const ROW_HEIGHT = 60; // Height of each channel row in pixels
const OVERSCAN_COUNT = 5; // Number of extra rows to render above/below viewport

// Helper to get local date string in YYYY-MM-DD format
const getLocalDateString = (date: Date): string => {
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, '0');
  const day = String(date.getDate()).padStart(2, '0');
  return `${year}-${month}-${day}`;
};

type ProgramsStatus =
  | { state: 'loading'; date: string }
  | { state: 'ready'; date: string }
  | { state: 'error'; date: string; message: string };

interface GuideTabProps {
  // Optional: pass existing data from parent to avoid re-fetching
  channels?: Channel[];
  logos?: Logo[];
  // EPG data for edit modal
  epgData?: EPGData[];
  epgSources?: EPGSource[];
  streamProfiles?: StreamProfile[];
  epgDataLoading?: boolean;
  // Callbacks for edit modal
  onChannelUpdate?: (channel: Channel, changes: ChannelMetadataChanges) => Promise<void>;
  onLogoCreate?: (url: string) => Promise<Logo>;
  onLogoUpload?: (file: File) => Promise<Logo>;
  onLogosChange?: () => Promise<void>;
}

export function GuideTab({
  channels: propChannels,
  logos: propLogos,
  epgData = [],
  epgSources = [],
  streamProfiles = [],
  epgDataLoading = false,
  onChannelUpdate,
  onLogoCreate,
  onLogoUpload,
  onLogosChange,
}: GuideTabProps) {
  // Data state
  const [channels, setChannels] = useState<Channel[]>(propChannels ?? []);
  const [logos, setLogos] = useState<Logo[]>(propLogos ?? []);
  const [programs, setPrograms] = useState<EPGProgram[]>([]);
  const [channelProfiles, setChannelProfiles] = useState<ChannelProfile[]>([]);
  const [channelGroups, setChannelGroups] = useState<ChannelGroup[]>([]);
  const [selectedProfileId, setSelectedProfileId] = useState<number | null>(null);

  // Edit channel modal state
  const [channelToEdit, setChannelToEdit] = useState<Channel | null>(null);
  const [showEditModal, setShowEditModal] = useState(false);

  // Print modal state
  const [showPrintModal, setShowPrintModal] = useState(false);

  // Loading state: `loading` covers the guide's own metadata (profiles,
  // groups, window support); `programsStatus` covers the selected day's programmes.
  const [loading, setLoading] = useState(true);
  const [windowSupport, setWindowSupport] = useState<api.EPGGridWindowSupport | null>(null);
  const [windowSupportKnown, setWindowSupportKnown] = useState(false);
  const [programsStatus, setProgramsStatus] = useState<ProgramsStatus>({ state: 'loading', date: '' });
  // Only the newest request may write programmes: a slow answer for a date the
  // user has already moved away from is dropped (and aborted), never shown.
  const programsRequestSeq = useRef(0);
  const programsAbort = useRef<AbortController | null>(null);
  const notifications = useNotifications();

  // Held in a ref so the mount-only data-load effect doesn't list it as a
  // dependency (which would re-run the effect on every notification change).
  const notificationsRef = useRef(notifications);
  notificationsRef.current = notifications;

  // Whether the parent supplied channels/logos as props. Captured once so the
  // mount effect's self-fetch fallback is stable and doesn't depend on the
  // (progressively-loaded) prop values. Note: App always passes these arrays
  // (often empty at first), so in practice channels/logos come from props via
  // the sync effects below, not from a self-fetch.
  const hasChannelProp = useRef(propChannels !== undefined);
  const hasLogoProp = useRef(propLogos !== undefined);

  // Time selection state
  const [selectedDate, setSelectedDate] = useState(() => getLocalDateString(new Date()));
  const [startHour, setStartHour] = useState(() => {
    const now = new Date();
    return now.getHours();
  });

  // Current time state for now-playing highlights (updates every minute)
  const [currentTime, setCurrentTime] = useState(() => new Date());

  // Group filter state
  const [selectedGroup, setSelectedGroup] = useState<string>('');
  const [groupFilterMode, setGroupFilterMode] = useState<'filter' | 'jump'>('filter');

  // Virtualization state
  const [scrollTop, setScrollTop] = useState(0);
  const [viewportHeight, setViewportHeight] = useState(600);

  // Refs for synchronized scrolling
  const gridContentRef = useRef<HTMLDivElement>(null);
  const timelineHeaderRef = useRef<HTMLDivElement>(null);

  // Build logo map for quick lookup
  const logoMap = useMemo(() => {
    const map = new Map<number, Logo>();
    logos.forEach(logo => map.set(logo.id, logo));
    return map;
  }, [logos]);

  // Build EPG data map for looking up tvg_id by epg_data_id
  // This allows us to match programs even when channel.tvg_id differs from the EPG's tvg_id
  const epgDataById = useMemo(() => {
    const map = new Map<number, EPGData>();
    epgData.forEach(epg => map.set(epg.id, epg));
    return map;
  }, [epgData]);

  // Build programs map by tvg_id for quick lookup
  const programsByTvgId = useMemo(() => buildProgramsByTvgId(programs), [programs]);


  // Get selected profile for filtering
  const selectedProfile = useMemo(() => {
    if (selectedProfileId === null) return null;
    return channelProfiles.find(p => p.id === selectedProfileId) ?? null;
  }, [selectedProfileId, channelProfiles]);

  // Get sorted list of groups that have channels, sorted by first channel number in each group
  const sortedGroups = useMemo(() => {
    // Build a map of group ID to lowest channel number in that group
    const groupFirstChannel = new Map<number, number>();
    channels.forEach(ch => {
      if (ch.channel_number !== null && ch.channel_group_id !== null) {
        const existing = groupFirstChannel.get(ch.channel_group_id);
        if (existing === undefined || ch.channel_number < existing) {
          groupFirstChannel.set(ch.channel_group_id, ch.channel_number);
        }
      }
    });
    // Get the group objects and sort by first channel number
    return channelGroups
      .filter(g => groupFirstChannel.has(g.id))
      .sort((a, b) => {
        const aFirst = groupFirstChannel.get(a.id) ?? Infinity;
        const bFirst = groupFirstChannel.get(b.id) ?? Infinity;
        return aFirst - bFirst;
      });
  }, [channels, channelGroups]);

  // Sort channels by channel number, optionally filtered by profile and group
  const sortedChannels = useMemo(() => {
    // A channel hidden in Dispatcharr (bead 7kawe) is left out, as it is from
    // Dispatcharr's own TV Guide and every downstream client.
    let filtered = [...channels].filter(
      ch => ch.channel_number !== null && ch.hidden_from_output !== true
    );

    // If a profile is selected, only show channels in that profile
    if (selectedProfile) {
      const profileChannelIds = new Set(selectedProfile.channels);
      filtered = filtered.filter(ch => profileChannelIds.has(ch.id));
    }

    // If a group is selected and we're in filter mode, filter by group
    if (selectedGroup && groupFilterMode === 'filter') {
      const groupId = parseInt(selectedGroup, 10);
      filtered = filtered.filter(ch => ch.channel_group_id === groupId);
    }

    return filtered.sort((a, b) => (a.channel_number ?? 0) - (b.channel_number ?? 0));
  }, [channels, selectedProfile, selectedGroup, groupFilterMode]);


  // Calculate time range for the grid
  const timeRange = useMemo(() => {
    const date = new Date(selectedDate + 'T00:00:00');
    const start = new Date(date);
    start.setHours(startHour, 0, 0, 0);
    const end = new Date(start);
    end.setHours(end.getHours() + HOURS_TO_SHOW);
    return { start, end };
  }, [selectedDate, startHour]);

  // Generate time slots for the header
  const timeSlots = useMemo(() => {
    const slots: Date[] = [];
    const current = new Date(timeRange.start);
    while (current < timeRange.end) {
      slots.push(new Date(current));
      current.setMinutes(current.getMinutes() + SLOT_MINUTES);
    }
    return slots;
  }, [timeRange]);

  // Virtualization: calculate which rows to render
  const virtualizedRows = useMemo(() => {
    const totalRows = sortedChannels.length;
    const startIndex = Math.max(0, Math.floor(scrollTop / ROW_HEIGHT) - OVERSCAN_COUNT);
    const visibleCount = Math.ceil(viewportHeight / ROW_HEIGHT) + 2 * OVERSCAN_COUNT;
    const endIndex = Math.min(totalRows, startIndex + visibleCount);

    return {
      startIndex,
      endIndex,
      totalHeight: totalRows * ROW_HEIGHT,
      offsetY: startIndex * ROW_HEIGHT,
      visibleChannels: sortedChannels.slice(startIndex, endIndex),
    };
  }, [sortedChannels, scrollTop, viewportHeight]);

  // Mirror channels/logos from the parent whenever it supplies or updates them.
  // App owns channel/logo loading and streams them in progressively (paginated),
  // so we sync into local state here — cheaply, with no network — rather than
  // refetching. Local copies let edits made in this tab update rows in place.
  useEffect(() => {
    if (propChannels) setChannels(propChannels);
  }, [propChannels]);

  useEffect(() => {
    if (propLogos) setLogos(propLogos);
  }, [propLogos]);

  // Load guide-specific metadata (profiles, groups, window support) once on
  // mount. These are never passed as props. We deliberately do NOT depend on
  // propChannels/propLogos here: doing so re-ran this whole effect every time
  // App's progressive loads updated those props, resetting `loading` to true
  // on each pass. Landing directly on the Guide tab (before App's channel/logo
  // loads settle) left it stuck on "Loading guide data..." forever.
  // Channels/logos come from the sync effects above; we self-fetch them only
  // when the parent didn't supply them at all. Programmes load per selected
  // day in the effect below.
  useEffect(() => {
    let cancelled = false;
    const loadData = async () => {
      setLoading(true);
      try {
        const [profilesData, groupsData, supportData] = await Promise.all([
          api.getChannelProfiles(),
          api.getChannelGroups(),
          api.getEPGGridWindowSupport().catch(() => null),
        ]);
        if (cancelled) return;
        setChannelProfiles(profilesData ?? []);
        setChannelGroups(groupsData ?? []);
        setWindowSupport(supportData ?? null);

        // Fallback for standalone use (no parent-provided data).
        if (!hasChannelProp.current) {
          const channelsData = await api.getChannels({ pageSize: 5000 });
          if (!cancelled) setChannels(channelsData.results);
        }
        if (!hasLogoProp.current) {
          const logosData = await api.getLogos({ pageSize: 10000 });
          if (!cancelled) setLogos(logosData.results);
        }
      } catch (err) {
        if (!cancelled) {
          notificationsRef.current.error(err instanceof Error ? err.message : 'Failed to load guide data', 'Guide');
        }
      } finally {
        if (!cancelled) {
          setWindowSupportKnown(true);
          setLoading(false);
        }
      }
    };

    loadData();
    return () => { cancelled = true; };
  }, []);

  const windowSupported = windowSupport?.supported === true;
  const todayValue = getLocalDateString(new Date());
  // An older Dispatcharr serves only now-1h..now+24h, so only today is real.
  const effectiveDate = windowSupported ? selectedDate : todayValue;

  // Load the programmes for the selected day. Without window support the
  // request is Dispatcharr's default window, unchanged.
  const loadPrograms = useCallback(async (date: string, supported: boolean) => {
    const seq = ++programsRequestSeq.current;
    programsAbort.current?.abort();
    const controller = new AbortController();
    programsAbort.current = controller;
    setProgramsStatus({ state: 'loading', date });
    try {
      const programsData = supported
        ? await api.getEPGGrid(getDayWindow(date), { signal: controller.signal })
        : await api.getEPGGrid();
      if (seq !== programsRequestSeq.current) return;
      setPrograms(programsData ?? []);
      setProgramsStatus({ state: 'ready', date });
    } catch (err) {
      if (seq !== programsRequestSeq.current) return;
      const message = err instanceof Error ? err.message : 'Failed to load programme data';
      setPrograms([]);
      setProgramsStatus({ state: 'error', date, message });
    }
  }, []);

  useEffect(() => {
    if (!windowSupportKnown) return;
    void loadPrograms(effectiveDate, windowSupported);
  }, [windowSupportKnown, windowSupported, effectiveDate, loadPrograms]);

  useEffect(() => () => programsAbort.current?.abort(), []);

  // Refresh the selected day's programmes
  const handleRefresh = useCallback(() => {
    void loadPrograms(effectiveDate, windowSupported);
  }, [loadPrograms, effectiveDate, windowSupported]);

  // Synchronized scrolling between header and content, plus virtualization scroll tracking
  const handleContentScroll = useCallback((e: React.UIEvent<HTMLDivElement>) => {
    if (timelineHeaderRef.current) {
      timelineHeaderRef.current.scrollLeft = e.currentTarget.scrollLeft;
    }
    // Update scroll position for virtualization
    setScrollTop(e.currentTarget.scrollTop);
  }, []);

  // Handle group selection change
  const handleGroupChange = useCallback((group: string) => {
    setSelectedGroup(group);

    // If in jump mode and a group is selected, scroll to first channel in that group
    if (groupFilterMode === 'jump' && group && gridContentRef.current) {
      const groupId = parseInt(group, 10);
      const sortedWithGroup = [...channels]
        .filter(ch => ch.channel_number !== null)
        .sort((a, b) => (a.channel_number ?? 0) - (b.channel_number ?? 0));

      // Apply profile filter if active
      let filtered = sortedWithGroup;
      if (selectedProfile) {
        const profileChannelIds = new Set(selectedProfile.channels);
        filtered = filtered.filter(ch => profileChannelIds.has(ch.id));
      }

      const firstChannelIndex = filtered.findIndex(ch => ch.channel_group_id === groupId);
      if (firstChannelIndex >= 0) {
        gridContentRef.current.scrollTop = firstChannelIndex * ROW_HEIGHT;
      }
    }
  }, [groupFilterMode, channels, selectedProfile]);

  // Update current time every 5 minutes for now-playing highlights (pauses when tab hidden)
  useEffect(() => {
    const interval = setInterval(() => {
      // Only update if tab is visible to avoid CPU waste
      if (document.visibilityState === 'visible') {
        setCurrentTime(new Date());
      }
    }, 300000); // Update every 5 minutes (was 1 minute)
    return () => clearInterval(interval);
  }, []);

  // Auto-scroll to current time on load
  useEffect(() => {
    if (!loading && gridContentRef.current) {
      const isToday = selectedDate === getLocalDateString(currentTime);

      if (isToday) {
        // Calculate scroll position to center current time
        const minutesSinceStart = (currentTime.getHours() - startHour) * 60 + currentTime.getMinutes();
        const scrollPosition = (minutesSinceStart / SLOT_MINUTES) * SLOT_WIDTH_PX;
        const centerOffset = gridContentRef.current.clientWidth / 2;
        gridContentRef.current.scrollLeft = Math.max(0, scrollPosition - centerOffset);
      }
    }
  }, [loading, selectedDate, startHour, currentTime]);

  // Update viewport height for virtualization when container resizes
  useEffect(() => {
    const updateViewportHeight = () => {
      if (gridContentRef.current) {
        setViewportHeight(gridContentRef.current.clientHeight);
      }
    };

    updateViewportHeight();

    const resizeObserver = new ResizeObserver(updateViewportHeight);
    if (gridContentRef.current) {
      resizeObserver.observe(gridContentRef.current);
    }

    return () => resizeObserver.disconnect();
  }, [loading]);

  // Get programs for a channel within the visible time range
  // Uses epg_data_id -> tvg_id indirection to match programs, similar to Dispatcharr's approach.
  // This allows the guide to display correctly even if channel.tvg_id differs from the EPG's tvg_id.
  // Also supports dummy EPG sources which use channel_uuid for matching.
  const getChannelPrograms = useCallback((channel: Channel): EPGProgram[] => {
    // First, try to get the tvg_id via the epg_data_id (preferred method)
    // This matches how Dispatcharr displays its guide
    let lookupTvgId: string | null = null;

    if (channel.epg_data_id !== null) {
      const epgDataEntry = epgDataById.get(channel.epg_data_id);
      if (epgDataEntry) {
        lookupTvgId = epgDataEntry.tvg_id;
      }
    }

    // Fall back to channel.tvg_id if no epg_data_id mapping found
    if (!lookupTvgId) {
      lookupTvgId = channel.tvg_id;
    }

    // Try to find programs by tvg_id first
    let channelPrograms: EPGProgram[] = [];
    if (lookupTvgId) {
      channelPrograms = programsByTvgId.get(lookupTvgId) || [];
    }

    // If no programs found by tvg_id, try matching by channel UUID
    // Dummy EPG sources set program.tvg_id = channel.uuid, so we look up UUID in programsByTvgId
    if (channelPrograms.length === 0 && channel.uuid) {
      channelPrograms = programsByTvgId.get(channel.uuid) || [];
    }

    if (channelPrograms.length === 0) return [];

    // Filter to programs that overlap with our time range
    return channelPrograms.filter(program => {
      const progStart = getProgramStart(program);
      const progEnd = getProgramEnd(program);
      return progStart < timeRange.end && progEnd > timeRange.start;
    });
  }, [programsByTvgId, epgDataById, timeRange]);

  // Calculate position and width for a program block
  const getProgramStyle = useCallback((program: EPGProgram): React.CSSProperties => {
    const progStart = getProgramStart(program);
    const progEnd = getProgramEnd(program);

    // Clamp to visible time range
    const visibleStart = Math.max(progStart.getTime(), timeRange.start.getTime());
    const visibleEnd = Math.min(progEnd.getTime(), timeRange.end.getTime());

    // Calculate offset from timeline start in minutes
    const offsetMinutes = (visibleStart - timeRange.start.getTime()) / (1000 * 60);
    const durationMinutes = (visibleEnd - visibleStart) / (1000 * 60);

    const left = (offsetMinutes / SLOT_MINUTES) * SLOT_WIDTH_PX;
    const width = Math.max(0, (durationMinutes / SLOT_MINUTES) * SLOT_WIDTH_PX - 4); // -4 for margin

    return { left: `${left}px`, width: `${width}px`, paddingInline: width < 20 ? 0 : undefined };
  }, [timeRange]);

  // Check if a program is currently airing
  const isNowPlaying = useCallback((program: EPGProgram): boolean => {
    const progStart = getProgramStart(program);
    const progEnd = getProgramEnd(program);
    return currentTime >= progStart && currentTime < progEnd;
  }, [currentTime]);

  // Format time for display
  const formatTime = (date: Date): string => {
    return date.toLocaleTimeString(getDateLocale(), { hour: '2-digit', minute: '2-digit' });
  };

  // Get available date options (today + previous 2 days + next 5 days)
  const dateOptions = useMemo(() => {
    const options: { value: string; label: string }[] = [];
    const today = new Date();

    for (let i = -2; i <= 5; i++) {
      const date = new Date(today);
      date.setDate(date.getDate() + i);
      const value = getLocalDateString(date);
      const label = i === 0 ? 'Today' : i === -1 ? 'Yesterday' : i === 1 ? 'Tomorrow' : date.toLocaleDateString(getDateLocale(), { weekday: 'short', month: 'short', day: 'numeric' });
      options.push({ value, label });
    }

    return options;
  }, []);

  const dateLabel = (value: string): string =>
    dateOptions.find(opt => opt.value === value)?.label ?? value;

  // Get hour options (12-hour format)
  const hourOptions = useMemo(() => {
    return Array.from({ length: 24 }, (_, i) => {
      const hour12 = i === 0 ? 12 : i > 12 ? i - 12 : i;
      const ampm = i < 12 ? 'AM' : 'PM';
      return {
        value: i,
        label: `${hour12}:00 ${ampm}`,
      };
    });
  }, []);

  // Check if edit modal can be shown
  const canEdit = onChannelUpdate && onLogoCreate && onLogoUpload;

  // Render channel row
  const renderChannelRow = (channel: Channel) => {
    const channelPrograms = getChannelPrograms(channel);
    const hasEpg = channelPrograms.length > 0;
    const logo = channel.logo_id ? logoMap.get(channel.logo_id) : null;

    const handleChannelClick = () => {
      if (canEdit) {
        setChannelToEdit(channel);
        setShowEditModal(true);
      }
    };

    return (
      <div key={channel.id} className="guide-row">
        <div
          className={`channel-info ${canEdit ? 'clickable' : ''}`}
          onClick={handleChannelClick}
          title={canEdit ? `Click to edit ${channel.name}` : undefined}
        >
          <span className="channel-number">{channel.channel_number}</span>
          {logo && (
            <img
              src={logo.cache_url || logo.url}
              alt=""
              className="channel-logo"
              onError={(e) => { e.currentTarget.style.display = 'none'; }}
            />
          )}
          <span className="channel-name" title={channel.name}>{channel.name}</span>
        </div>
        <div className="program-timeline">
          {hasEpg ? (
            channelPrograms.map(program => (
              <div
                key={program.id}
                className={`program-block ${isNowPlaying(program) ? 'now-playing' : ''}`}
                style={getProgramStyle(program)}
                title={`${program.title}${program.sub_title ? ` - ${program.sub_title}` : ''}\n${formatTime(getProgramStart(program))} - ${formatTime(getProgramEnd(program))}`}
              >
                <div className="program-title">{program.title}</div>
                {program.sub_title && (
                  <div className="program-subtitle">{program.sub_title}</div>
                )}
              </div>
            ))
          ) : (
            <div className="no-epg-block">
              <span className="empty-inline">No program data</span>
            </div>
          )}
        </div>
      </div>
    );
  };


  // Calculate total timeline width
  const timelineWidth = timeSlots.length * SLOT_WIDTH_PX;

  // Calculate current time indicator position
  const nowIndicatorPosition = useMemo(() => {
    const isToday = selectedDate === getLocalDateString(currentTime);

    if (!isToday) return null;

    // Check if current time is within the visible range
    if (currentTime < timeRange.start || currentTime >= timeRange.end) return null;

    // Calculate position in pixels from the start of the timeline
    const minutesSinceStart = (currentTime.getTime() - timeRange.start.getTime()) / (1000 * 60);
    const position = (minutesSinceStart / SLOT_MINUTES) * SLOT_WIDTH_PX;

    return position;
  }, [selectedDate, timeRange, currentTime]);

  if (loading && channels.length === 0) {
    return (
      <div className="guide-tab">
        <div className="tab-loading">
          <span className="material-icons spinning">sync</span>
          <p>Loading guide data...</p>
        </div>
      </div>
    );
  }

  return (
    <div className="guide-tab">
      {/* Controls */}
      <div className="guide-controls">
        <div className="control-group">
          <label>Date:</label>
          <CustomSelect
            value={effectiveDate}
            onChange={(val) => setSelectedDate(val)}
            ariaLabel="Guide date"
            ariaDescribedBy={windowSupportKnown && !windowSupported ? 'guide-date-unavailable' : undefined}
            disabled={!windowSupportKnown || !windowSupported}
            focusableWhenDisabled
            options={dateOptions.map(opt => ({
              value: opt.value,
              label: opt.label,
            }))}
          />
        </div>

        <div className="control-group">
          <label>Start:</label>
          <CustomSelect
            value={String(startHour)}
            onChange={(val) => setStartHour(Number(val))}
            options={hourOptions.map(opt => ({
              value: String(opt.value),
              label: opt.label,
            }))}
          />
        </div>

        {channelProfiles.length > 0 && (
          <div className="control-group">
            <label>Profile:</label>
            <CustomSelect
              value={selectedProfileId?.toString() ?? ''}
              onChange={(val) => setSelectedProfileId(val ? Number(val) : null)}
              options={[
                { value: '', label: 'All Channels' },
                ...channelProfiles.map(profile => ({
                  value: profile.id.toString(),
                  label: profile.name,
                })),
              ]}
            />
          </div>
        )}

        {sortedGroups.length > 0 && (
          <div className="control-group group-filter">
            <label>Group:</label>
            <CustomSelect
              value={selectedGroup}
              onChange={(val) => handleGroupChange(val)}
              options={[
                { value: '', label: groupFilterMode === 'filter' ? 'All Groups' : 'Jump to group...' },
                ...sortedGroups.map(group => ({
                  value: group.id.toString(),
                  label: group.name,
                })),
              ]}
            />
            <div className="group-mode-toggle">
              <button
                className={`mode-btn ${groupFilterMode === 'filter' ? 'active' : ''}`}
                onClick={() => {
                  setGroupFilterMode('filter');
                  if (selectedGroup) setSelectedGroup(''); // Reset when switching modes
                }}
                title="Filter: Show only channels in selected group"
                aria-label="Switch to filter mode"
                aria-pressed={groupFilterMode === 'filter'}
              >
                <span className="material-icons" aria-hidden="true">filter_list</span>
              </button>
              <button
                className={`mode-btn ${groupFilterMode === 'jump' ? 'active' : ''}`}
                onClick={() => {
                  setGroupFilterMode('jump');
                  if (selectedGroup) setSelectedGroup(''); // Reset when switching modes
                }}
                title="Jump: Scroll to first channel in selected group"
                aria-label="Switch to jump mode"
                aria-pressed={groupFilterMode === 'jump'}
              >
                <span className="material-icons" aria-hidden="true">arrow_downward</span>
              </button>
            </div>
          </div>
        )}

        <button
          className="refresh-btn"
          onClick={handleRefresh}
          disabled={loading || programsStatus.state === 'loading'}
          title="Refresh program data"
        >
          <span className={`material-icons ${loading || programsStatus.state === 'loading' ? 'spinning-cw' : ''}`}>refresh</span>
          Refresh
        </button>

        <button
          className="print-btn"
          onClick={() => setShowPrintModal(true)}
          title="Print channel guide"
        >
          <span className="material-icons">print</span>
          Print Guide
        </button>

      </div>

      {windowSupportKnown && !windowSupported && (
        <p id="guide-date-unavailable" className="guide-window-notice" role="note">
          {windowSupport?.reason
            ?? 'ECM could not check whether Dispatcharr accepts a guide time window, so the guide shows the last hour and the next 24 hours.'}
        </p>
      )}

      {/* Programme status for the selected day: loading, failed, or no data.
          Each is distinct so an empty day never reads as "still loading". */}
      {windowSupportKnown && programsStatus.state === 'loading' && (
        <p className="guide-programs-status" role="status" data-state="loading">
          <span className="material-icons spinning" aria-hidden="true">sync</span>
          Loading programmes for {dateLabel(programsStatus.date)}...
        </p>
      )}
      {programsStatus.state === 'error' && (
        <p className="guide-programs-status guide-programs-error" role="alert" data-state="error">
          <span className="material-icons" aria-hidden="true">error</span>
          Could not load programmes for {dateLabel(programsStatus.date)}: {programsStatus.message}
        </p>
      )}
      {programsStatus.state === 'ready' && programs.length === 0 && (
        <p className="guide-programs-status" role="status" data-state="empty">
          <span className="material-icons" aria-hidden="true">event_busy</span>
          No programme data for {dateLabel(programsStatus.date)}. Dispatcharr has no guide data for this {windowSupported ? 'day' : 'window'}.
        </p>
      )}

      {/* Guide Grid */}
      <div className="guide-container">
        {sortedChannels.length === 0 ? (
          <div className="empty-state guide-empty-state" role="status">
            <span className="material-icons" aria-hidden="true">live_tv</span>
            {/* h3, not h2: shared/common.css § 7 styles `.empty-state h3`,
                and this was the only empty state in the app using an h2 —
                so it fell through to the UA default 24px/bold, larger than
                the 15px section heading every other empty state renders.
                Bead enhancedchannelmanager-6z299.3. */}
            <h3>No channels to display</h3>
            <p>Add or enable channels in Channel Manager, then refresh the guide.</p>
          </div>
        ) : (
          <>
            {/* Timeline Header */}
            <div className="timeline-header-wrapper">
              <div className="timeline-header-spacer" />
              <div className="timeline-header" ref={timelineHeaderRef}>
                <div className="timeline-slots" style={{ width: `${timelineWidth}px` }}>
                  {timeSlots.map((slot, idx) => (
                    <div key={idx} className="time-slot-header micro-label">
                      {formatTime(slot)}
                    </div>
                  ))}
                </div>
              </div>
            </div>

            {/* Grid Content */}
            <div
              className="guide-content"
              ref={gridContentRef}
              onScroll={handleContentScroll}
            >
              <div
                className="guide-channels-wrapper"
                style={{ height: `${virtualizedRows.totalHeight}px` }}
              >
                <div
                  className="guide-channels"
                  style={{ transform: `translateY(${virtualizedRows.offsetY}px)` }}
                >
                  {virtualizedRows.visibleChannels.map(renderChannelRow)}
                </div>
                {nowIndicatorPosition !== null && (
                  <div
                    className="now-indicator"
                    style={{ left: `calc(var(--guide-channel-width) + ${nowIndicatorPosition}px)` }}
                  />
                )}
              </div>
            </div>
          </>
        )}
      </div>

      {/* Channel count footer */}
      <div className="guide-footer">
        <span className="channel-count">
          {sortedChannels.length} channels | {programs.length} programs loaded
        </span>
      </div>

      {/* Edit Channel Modal */}
      {showEditModal && channelToEdit && onChannelUpdate && onLogoCreate && onLogoUpload && (
        <EditChannelModal
          channel={channelToEdit}
          logos={logos}
          epgData={epgData.map(e => ({
            id: e.id,
            tvg_id: e.tvg_id,
            name: e.name,
            icon_url: e.icon_url,
            epg_source: e.epg_source,
          }))}
          epgSources={epgSources.map(s => ({ id: s.id, name: s.name, source_type: s.source_type }))}
          streamProfiles={streamProfiles.map(p => ({ id: p.id, name: p.name, is_active: p.is_active }))}
          epgDataLoading={epgDataLoading}
          onClose={() => {
            setShowEditModal(false);
            setChannelToEdit(null);
          }}
          onSave={async (changes) => {
            await onChannelUpdate(channelToEdit, changes);
            // Update local channel state with the changes
            setChannels(prev => prev.map(ch =>
              ch.id === channelToEdit.id
                ? { ...ch, ...changes }
                : ch
            ));
            setShowEditModal(false);
            setChannelToEdit(null);
          }}
          onLogoCreate={async (url) => {
            const logo = await onLogoCreate(url);
            if (onLogosChange) {
              await onLogosChange();
            }
            return logo;
          }}
          onLogoUpload={async (file) => {
            const logo = await onLogoUpload(file);
            if (onLogosChange) {
              await onLogosChange();
            }
            return logo;
          }}
        />
      )}

      {/* Print Guide Modal */}
      <PrintGuideModal
        isOpen={showPrintModal}
        onClose={() => setShowPrintModal(false)}
        channelGroups={channelGroups}
        channels={channels}
        title="TV Channel Guide"
      />
    </div>
  );
}

export default GuideTab;
