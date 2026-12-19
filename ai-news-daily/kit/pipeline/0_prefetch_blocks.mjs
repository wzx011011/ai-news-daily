#!/usr/bin/env node
/**
 * Step 0-pre: 全自动抓取原文深链接 + 长图 + [B1..B16] 编号区块坐标 (0_prefetch_blocks.mjs)
 *
 * 在调用任何大模型前完成：
 *   1. 打开每条新闻的原文链接 (支持代理/直连, 自动屏蔽广告与 Cookie 弹窗)
 *   2. 捕获 1280 × up to 2200px 文章长图 (遇反爬/付费墙自动切 og:image 剪报卡, 否则降级代码卡)
 *   3. 扫描可见正文标题/段落/引文/配图并编号为 [B1]..[B16], 记录精确百分比框 (x, y, w, h)
 */

import fs from 'node:fs';
import path from 'node:path';
import { execFileSync } from 'node:child_process';
import { launchChromium } from './browser_launch.mjs';

const BLOCK_PATTERNS = [
  /access denied/i,
  /just a moment/i,
  /verify you are human/i,
  /attention required!.*cloudflare/i,
  /enable javascript and cookies/i,
  /page not found|404 not found/i,
  /403 forbidden/i,
  /subscribe to continue reading/i,
  /already a subscriber/i,
];

function parseArgs(argv) {
  const opts = {
    input: '',
    output: 'build/prefetched_topics.json',
    assetsDir: 'build/assets',
    timeoutMs: 18000,
    videoMaxSec: 12,
    maxHeight: 2200,
    proxy: '',
    skip: false,
  };
  for (let i = 2; i < argv.length; i++) {
    const k = argv[i];
    const v = argv[i + 1];
    if (k === '--raw-topics' || k === '--input') opts.input = v;
    else if (k === '--output') opts.output = v;
    else if (k === '--assets-dir') opts.assetsDir = v;
    else if (k === '--timeout-ms') opts.timeoutMs = Number(v);
    else if (k === '--video-max-sec') opts.videoMaxSec = Number(v);
    else if (k === '--max-height') opts.maxHeight = Number(v);
    else if (k === '--proxy') opts.proxy = v;
    else if (k === '--skip') opts.skip = true;
  }
  return opts;
}

function hasCommand(cmd) {
  try {
    execFileSync('which', [cmd], { stdio: 'ignore' });
    return true;
  } catch {
    return false;
  }
}

function tryFetchVideoClip(videoUrl, outMp4, maxSec, proxyUrl) {
  try {
    const tmpRaw = outMp4.replace(/\.mp4$/, '_raw.mp4');
    if (/\.mp4(\?|$)/i.test(videoUrl)) {
      execFileSync('ffmpeg', [
        '-y', '-t', String(maxSec), '-i', videoUrl,
        '-an', '-vf', 'scale=1280:-2:flags=lanczos',
        '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-crf', '20',
        outMp4,
      ], { stdio: 'ignore', timeout: 45000 });
      return fs.existsSync(outMp4) && fs.statSync(outMp4).size > 30000;
    }
    if (!hasCommand('yt-dlp')) return false;
    const ytArgs = [
      '-f', 'bv*[height<=1080][ext=mp4]/b[height<=1080][ext=mp4]/b',
      '--download-sections', `*0-${maxSec}`,
      '--no-playlist',
      '-o', tmpRaw,
      videoUrl,
    ];
    if (proxyUrl) ytArgs.unshift('--proxy', proxyUrl);
    execFileSync('yt-dlp', ytArgs, { stdio: 'ignore', timeout: 60000 });
    if (!fs.existsSync(tmpRaw)) return false;
    execFileSync('ffmpeg', [
      '-y', '-i', tmpRaw, '-t', String(maxSec),
      '-an', '-vf', 'scale=1280:-2:flags=lanczos',
      '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-crf', '20',
      outMp4,
    ], { stdio: 'ignore', timeout: 30000 });
    try { fs.unlinkSync(tmpRaw); } catch {}
    return fs.existsSync(outMp4) && fs.statSync(outMp4).size > 30000;
  } catch {
    return false;
  }
}

async function downloadImageFile(url, destPath, timeoutMs) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const resp = await fetch(url, {
      signal: controller.signal,
      headers: {
        'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/128.0.0.0 Safari/537.36',
      },
    });
    if (!resp.ok) return false;
    const ct = resp.headers.get('content-type') || '';
    if (!ct.includes('image')) return false;
    const buf = Buffer.from(await resp.arrayBuffer());
    if (buf.length < 12000) return false;
    fs.writeFileSync(destPath, buf);
    return true;
  } catch {
    return false;
  } finally {
    clearTimeout(timer);
  }
}

async function prefetchTopicPage(browser, url, outPng, outOgImg, timeoutMs, maxHeight) {
  const context = await browser.newContext({
    viewport: { width: 1280, height: 920 },
    deviceScaleFactor: 1.5,
    userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36',
    locale: 'en-US',
  });
  const page = await context.newPage();

  await page.route('**/*', (route) => {
    const u = route.request().url();
    if (/doubleclick|googlesyndication|googletagmanager|adsystem|taboola|outbrain/i.test(u)) {
      return route.abort();
    }
    return route.continue();
  });

  try {
    let resp = null;
    for (let attempt = 1; attempt <= 2; attempt++) {
      try {
        resp = await page.goto(url, { waitUntil: 'domcontentloaded', timeout: timeoutMs });
        break;
      } catch (e) {
        if (attempt === 2 || !/timeout/i.test(e.message || '')) throw e;
        await page.waitForTimeout(800);
      }
    }
    await page.waitForTimeout(2000);
    const status = resp ? resp.status() : 0;

    await page.addStyleTag({
      content: `
        [class*="cookie" i], [id*="cookie" i], [class*="consent" i], [id*="consent" i],
        [class*="paywall" i], [class*="newsletter" i], [role="dialog"], .modal, .popup,
        [class*="ad-banner" i], [class*="sticky" i], header[class*="fixed" i], nav[class*="fixed" i] {
          display: none !important;
          visibility: hidden !important;
        }
      `,
    });
    await page.waitForTimeout(300);

    await page.evaluate(async () => {
      window.scrollTo(0, 500);
      await new Promise(r => setTimeout(r, 250));
      window.scrollTo(0, 0);
    });
    await page.waitForTimeout(300);

    const evalRes = await page.evaluate((maxH) => {
      const getMeta = (sel) => document.querySelector(sel)?.getAttribute('content') || '';
      const title = document.title || '';
      const rawBody = document.body?.innerText || '';
      const ogImage = getMeta('meta[property="og:image"]') || getMeta('meta[name="twitter:image"]');
      const ogSite = getMeta('meta[property="og:site_name"]') || location.hostname;
      const ogDesc = getMeta('meta[property="og:description"]') || getMeta('meta[name="description"]');

      const docW = 1280;
      const fullH = Math.max(920, Math.min(maxH, document.documentElement.scrollHeight || 920));
      const rootEl = document.querySelector('article, main, [role="main"]') || document.body;

      const candidates = rootEl.querySelectorAll('h1, h2, h3, h4, p, li, blockquote, figcaption, img');
      const blocks = [];
      const seenText = new Set();

      for (const el of candidates) {
        if (blocks.length >= 16) break;
        const style = window.getComputedStyle(el);
        if (style.display === 'none' || style.visibility === 'hidden' || Number(style.opacity) === 0) continue;
        if (el.closest('nav, footer, aside, [role="navigation"], [role="dialog"]')) continue;

        const rect = el.getBoundingClientRect();
        const absTop = rect.top + window.scrollY;
        const absLeft = rect.left + window.scrollX;

        if (rect.width < 120 || rect.height < 16 || rect.height > 380) continue;
        if (absTop < 8 || absTop + rect.height > fullH - 16) continue;
        if (absLeft < 0 || absLeft >= docW - 40) continue;

        const tag = el.tagName.toLowerCase();
        let kind = 'paragraph';
        let text = '';

        if (tag === 'img') {
          if (rect.width < 220 || rect.height < 110) continue;
          kind = 'image';
          const alt = (el.getAttribute('alt') || '').replace(/\s+/g, ' ').trim();
          const figcap = (el.closest('figure')?.querySelector('figcaption')?.innerText || '').replace(/\s+/g, ' ').trim();
          text = [alt, figcap].filter(Boolean).join(' · ') || '[页面插图]';
        } else {
          text = (el.innerText || '').replace(/\s+/g, ' ').trim();
          const minLen = tag.startsWith('h') ? 6 : 18;
          if (text.length < minLen) continue;
          if (/^(cookie|sign in|log in|subscribe|share|read more|skip to)/i.test(text)) continue;
          kind = tag.startsWith('h') ? 'heading' : (tag === 'blockquote' ? 'quote' : 'paragraph');
        }

        const sig = text.slice(0, 64).toLowerCase();
        if (seenText.has(sig)) continue;
        seenText.add(sig);

        const x = Number(Math.max(1.0, ((absLeft / docW) * 100) - 0.8).toFixed(2));
        const y = Number(Math.max(0.5, ((absTop / fullH) * 100) - 0.5).toFixed(2));
        const w = Number(Math.min(98.0 - x, ((rect.width / docW) * 100) + 1.6).toFixed(2));
        const h = Number(Math.min(35.0, Math.min(99.0 - y, ((rect.height / fullH) * 100) + 1.0)).toFixed(2));

        if (w < 8 || h < 1.2) continue;

        blocks.push({
          id: `B${blocks.length + 1}`,
          kind,
          tag,
          text: text.slice(0, 480),
          x, y, w, h,
        });
      }

      return {
        title,
        bodyText: rawBody.slice(0, 2500),
        ogImage,
        ogSite,
        ogDesc,
        captureW: docW,
        captureH: fullH,
        blocks,
      };
    }, maxHeight);

    const isBlocked = status >= 400 || BLOCK_PATTERNS.some((re) => re.test(evalRes.title + ' ' + evalRes.bodyText));
    if (isBlocked) {
      if (evalRes.ogImage && /^https?:\/\//i.test(evalRes.ogImage)) {
        const okOg = await downloadImageFile(evalRes.ogImage, outOgImg, timeoutMs);
        if (okOg) {
          return {
            status: 'ok',
            mode: 'editorial-clip',
            assetPath: outOgImg,
            domain: new URL(url).hostname.replace(/^www\./, ''),
            pageTitle: evalRes.title,
            site: evalRes.ogSite,
            ogDesc: evalRes.ogDesc,
            blocks: [],
          };
        }
      }
      return { status: 'blocked', mode: 'code-card', reason: `HTTP ${status} / 反爬受限`, blocks: [] };
    }

    if (!evalRes.blocks || evalRes.blocks.length === 0) {
      if (evalRes.ogImage && /^https?:\/\//i.test(evalRes.ogImage)) {
        const okOg = await downloadImageFile(evalRes.ogImage, outOgImg, timeoutMs);
        if (okOg) {
          return {
            status: 'ok',
            mode: 'editorial-clip',
            assetPath: outOgImg,
            domain: new URL(url).hostname.replace(/^www\./, ''),
            pageTitle: evalRes.title,
            site: evalRes.ogSite,
            ogDesc: evalRes.ogDesc,
            blocks: [],
          };
        }
      }
      return { status: 'empty', mode: 'code-card', reason: '未提取到有效正文区块', blocks: [] };
    }

    await page.setViewportSize({ width: 1280, height: evalRes.captureH });
    await page.waitForTimeout(250);
    await page.screenshot({
      path: outPng,
      type: 'png',
      clip: { x: 0, y: 0, width: 1280, height: evalRes.captureH },
    });

    const size = fs.existsSync(outPng) ? fs.statSync(outPng).size : 0;
    if (size < 20000) {
      return { status: 'blank', mode: 'code-card', reason: `截图过小 (${size} bytes)`, blocks: [] };
    }

    return {
      status: 'ok',
      mode: 'evidence-image',
      assetPath: outPng,
      domain: new URL(url).hostname.replace(/^www\./, ''),
      pageTitle: evalRes.title,
      site: evalRes.ogSite,
      ogDesc: evalRes.ogDesc,
      captureW: evalRes.captureW,
      captureH: evalRes.captureH,
      blocks: evalRes.blocks,
    };
  } catch (err) {
    return { status: 'error', mode: 'code-card', reason: err.message, blocks: [] };
  } finally {
    await context.close();
  }
}

async function main() {
  const opts = parseArgs(process.argv);
  if (!opts.input) {
    console.error('用法: node 0_prefetch_blocks.mjs --raw-topics <json> --output <out.json>');
    process.exit(2);
  }

  const rawData = JSON.parse(fs.readFileSync(path.resolve(opts.input), 'utf-8'));
  const rawList = Array.isArray(rawData) ? rawData : (rawData.topics || rawData.items || []);
  const meta = Array.isArray(rawData) ? {} : (rawData.meta || {});
  const outPath = path.resolve(opts.output);
  const assetsDir = path.resolve(opts.assetsDir);

  fs.mkdirSync(path.dirname(outPath), { recursive: true });
  fs.mkdirSync(assetsDir, { recursive: true });

  const results = [];
  let browser = null;

  try {
    for (let idx = 0; idx < rawList.length; idx++) {
      const t = { ...rawList[idx] };
      const tid = String(t.id || String(idx + 1).padStart(2, '0'));
      t.id = tid;

      const url = t.url || t.evidenceUrl || t.evidence?.url || '';
      const videoUrl = t.videoUrl || t.evidence?.videoUrl || '';

      if (opts.skip || (!url && !videoUrl)) {
        t.prefetched = { status: opts.skip ? 'skipped' : 'no-url', mode: 'code-card', blocks: [] };
        results.push(t);
        continue;
      }

      if (videoUrl) {
        const outMp4 = path.join(assetsDir, `prefetch_${tid}.mp4`);
        if (tryFetchVideoClip(videoUrl, outMp4, opts.videoMaxSec, opts.proxy)) {
          t.prefetched = {
            status: 'ok',
            mode: 'video',
            assetPath: outMp4,
            domain: (() => { try { return new URL(videoUrl).hostname; } catch { return 'video'; } })(),
            blocks: [],
          };
          results.push(t);
          console.log(`[Prefetch ${tid}] 捕获视频素材 -> ${path.basename(outMp4)}`);
          continue;
        }
      }

      if (url) {
        if (!browser) {
          const launchOpts = { headless: true };
          if (opts.proxy) launchOpts.proxy = { server: opts.proxy };
          browser = await launchChromium(launchOpts);
        }
        const outPng = path.join(assetsDir, `prefetch_${tid}.png`);
        const outOg = path.join(assetsDir, `prefetch_${tid}_og.jpg`);
        console.log(`[Prefetch ${tid}] 预抓网页区块: ${url}`);
        const pf = await prefetchTopicPage(browser, url, outPng, outOg, opts.timeoutMs, opts.maxHeight);
        t.prefetched = pf;
        console.log(`[Prefetch ${tid}] mode=${pf.mode} blocks=${(pf.blocks || []).length}${pf.reason ? ` (${pf.reason})` : ''}`);
      }

      results.push(t);
    }
  } finally {
    if (browser) await browser.close();
  }

  const payload = { meta, topics: results };
  fs.writeFileSync(outPath, JSON.stringify(payload, null, 2), 'utf-8');
  console.log(`[Step 0-pre 完成] 共处理 ${results.length} 条选题 -> ${outPath}`);
}

main().catch((err) => {
  console.error('[Step 0-pre 异常]', err);
  process.exit(1);
});
