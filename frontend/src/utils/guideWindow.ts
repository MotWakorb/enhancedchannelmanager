// Hours the Guide grid shows at once (GuideTab's HOURS_TO_SHOW).
export const GUIDE_HOURS_TO_SHOW = 6;

// Hours fetched per selected day: the whole day plus the hours the grid can
// show past midnight when it starts at 11 PM (bead enhancedchannelmanager-g5leo).
const HOURS_FETCHED_PER_DAY = 24 + GUIDE_HOURS_TO_SHOW;

/** The window fetched for a selected local day (`YYYY-MM-DD`): local midnight
 *  to 06:00 the next day, in local wall-clock hours. */
export const getDayWindow = (dateValue: string): { start: Date; end: Date } => {
  const start = new Date(dateValue + 'T00:00:00');
  const end = new Date(start);
  end.setHours(end.getHours() + HOURS_FETCHED_PER_DAY);
  return { start, end };
};
