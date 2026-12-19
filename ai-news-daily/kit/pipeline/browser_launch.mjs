import fs from 'node:fs';
import { chromium } from 'playwright';

/** Launch Playwright Chromium, preferring system Chrome when installed to avoid symlinked headless-shell signature errors on macOS. */
export async function launchChromium(options = {}) {
  const launchOpts = { ...options };
  if (!launchOpts.channel && fs.existsSync('/Applications/Google Chrome.app')) {
    launchOpts.channel = 'chrome';
  }
  return chromium.launch(launchOpts);
}
