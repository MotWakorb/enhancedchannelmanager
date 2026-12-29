/**
 * Logo file upload that asks before replacing a same-named file
 * (bead enhancedchannelmanager-c69c5).
 *
 * Dispatcharr 0.30+ refuses an upload whose file name it already holds. ECM's
 * backend reuses the held logo when the image is identical, and otherwise
 * answers 409. Replacing the file changes the image for every channel using
 * that logo, so the operator confirms first; declining leaves it untouched.
 */
import { uploadLogo } from '../services/api';
import type { Logo } from '../types';

export const LOGO_REPLACE_PROMPT_SUFFIX =
  ' Replace it? Every channel using that logo will show the new image.';

export class LogoUploadCancelledError extends Error {
  constructor() {
    super('Upload cancelled: the existing logo file was kept.');
    this.name = 'LogoUploadCancelledError';
  }
}

function isLogoFileExistsError(err: unknown): err is Error {
  return err instanceof Error && err.name === 'LogoFileExistsError';
}

export async function uploadLogoConfirmingReplace(
  file: File,
  confirmReplace: (message: string) => boolean = (message) => window.confirm(message),
): Promise<Logo> {
  try {
    return await uploadLogo(file);
  } catch (err) {
    if (!isLogoFileExistsError(err)) throw err;
    if (!confirmReplace(err.message + LOGO_REPLACE_PROMPT_SUFFIX)) {
      throw new LogoUploadCancelledError();
    }
    return uploadLogo(file, { overwrite: true });
  }
}
