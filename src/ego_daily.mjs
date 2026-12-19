import fs from 'node:fs';

// Each stage reuses the same task tab. Only the outer runner finishes the space.
export async function launchChromium() {
  const page = globalThis.dailyEgoPage;
  if (!page) throw Error('需要通过 ego_daily.py 连接共享 Ego Lite');
  async function newPage({viewport, deviceScaleFactor = 1}) {
    const resize = size => page.cdp('Emulation.setDeviceMetricsOverride',
      {...size, deviceScaleFactor, mobile:false});
    await resize(viewport);
    return {
      setViewportSize: resize,
      evaluate: (fn,arg) => arg === undefined ? page.evaluate(fn) : page.evaluate(fn,arg),
      waitForFunction: fn => page.waitForFunction(fn,undefined,{timeout:30000}),
      waitForTimeout: ms => new Promise(resolve => setTimeout(resolve,ms)),
      async goto(url, opts) {
        await page.goto(url,{timeout:opts.timeout || 30000,waitUntil:'domcontentloaded'});
        const status = await page.evaluate(() => performance.getEntriesByType('navigation')[0]?.responseStatus || 0);
        return {status: () => status};
      },
      async addStyleTag({content}) {
        await page.evaluate(css => {
          const el = document.createElement('style');
          el.textContent = css;
          document.head.append(el);
        },content);
      },
      async screenshot({path,type,quality,clip}) {
        const options = {format:type, captureBeyondViewport:true};
        if (quality != null) options.quality = quality;
        if (clip) options.clip = {...clip,scale:1};
        const {data} = await page.cdp('Page.captureScreenshot',options);
        const bytes = Buffer.from(data,'base64');
        if (!bytes.length) throw Error('Ego Lite 截图为空');
        if (path) fs.writeFileSync(path,bytes);
        return bytes;
      }
    };
  }
  const close = () => page.cdp('Emulation.clearDeviceMetricsOverride',{});
  return {newPage,close,newContext: async opts => ({newPage:()=>newPage(opts),close})};
}
