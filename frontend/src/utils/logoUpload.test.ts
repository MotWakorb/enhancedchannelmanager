/**
 * uploadLogoConfirmingReplace (bead enhancedchannelmanager-c69c5): a 409 from
 * Dispatcharr 0.30+ asks the operator before replacing a same-named file.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { uploadLogo, LogoFileExistsError } from '../services/api';
import {
  uploadLogoConfirmingReplace,
  LogoUploadCancelledError,
  LOGO_REPLACE_PROMPT_SUFFIX,
} from './logoUpload';

const FILE = new File([new Uint8Array([0x89, 0x50, 0x4e, 0x47])], 'espn.png', {
  type: 'image/png',
});
const LOGO = { id: 44, name: 'espn', url: '/data/logos/espn.png' };
const DETAIL = "A logo file named 'espn.png' already exists in Dispatcharr with a different image.";

function jsonResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

describe('uploadLogo 409 handling', () => {
  const fetchMock = vi.fn();
  beforeEach(() => {
    fetchMock.mockReset();
    vi.stubGlobal('fetch', fetchMock);
  });
  afterEach(() => vi.unstubAllGlobals());

  it('sends no overwrite field by default', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse(200, LOGO));
    await uploadLogo(FILE);
    const body = fetchMock.mock.calls[0][1].body as FormData;
    expect(body.get('overwrite')).toBeNull();
  });

  it('throws LogoFileExistsError carrying the server detail on 409', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse(409, { detail: DETAIL }));
    await expect(uploadLogo(FILE)).rejects.toBeInstanceOf(LogoFileExistsError);
    fetchMock.mockResolvedValueOnce(jsonResponse(409, { detail: DETAIL }));
    await expect(uploadLogo(FILE)).rejects.toThrow(DETAIL);
  });

  it('confirming the replace resends with overwrite=true', async () => {
    fetchMock
      .mockResolvedValueOnce(jsonResponse(409, { detail: DETAIL }))
      .mockResolvedValueOnce(jsonResponse(200, LOGO));
    const confirmReplace = vi.fn(() => true);

    const result = await uploadLogoConfirmingReplace(FILE, confirmReplace);

    expect(result).toEqual(LOGO);
    expect(confirmReplace).toHaveBeenCalledWith(DETAIL + LOGO_REPLACE_PROMPT_SUFFIX);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    const retry = fetchMock.mock.calls[1][1].body as FormData;
    expect(retry.get('overwrite')).toBe('true');
  });

  it('declining keeps the existing file and does not resend', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse(409, { detail: DETAIL }));
    const confirmReplace = vi.fn(() => false);

    await expect(uploadLogoConfirmingReplace(FILE, confirmReplace)).rejects.toBeInstanceOf(
      LogoUploadCancelledError,
    );
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('a successful first upload never prompts', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse(200, LOGO));
    const confirmReplace = vi.fn(() => true);
    await uploadLogoConfirmingReplace(FILE, confirmReplace);
    expect(confirmReplace).not.toHaveBeenCalled();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it('other errors pass through without a prompt', async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse(500, { detail: 'Internal server error' }));
    const confirmReplace = vi.fn(() => true);
    await expect(uploadLogoConfirmingReplace(FILE, confirmReplace)).rejects.toThrow(/500/);
    expect(confirmReplace).not.toHaveBeenCalled();
  });
});
