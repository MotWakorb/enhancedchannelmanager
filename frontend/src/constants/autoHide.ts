/**
 * Auto-hide for channels whose streams all fail probes (bead
 * enhancedchannelmanager-vw2e3): the window event that tells every
 * auto-hidden badge to re-read the channels ECM hid. Its own module so a
 * test that mocks `services/api` does not need to know about it.
 */
export const AUTO_HIDE_CHANGED_EVENT = 'ecm:auto-hide-changed';
