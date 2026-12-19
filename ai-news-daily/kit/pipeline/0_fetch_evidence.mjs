#!/usr/bin/env node
/**
 * Step 0b: 全自动真实信息源素材采集器 v3 (0_fetch_evidence.mjs)
 *
 * v3 核心升级:
 *   1. 【防抓偏相关性门禁】抓图前校验页面正文是否命中至少 1 个锚点关键词 (matchDom / focusKeywords)；
 *      若 0 命中（例如误填首页/新闻列表页导致无关配图），立即丢弃并自动回退到代码卡片，绝不出现图文不符！
 *   2. 【文章级长截图】捕获 1280 × up to 2200px 完整正文区域，配合前端自适应虚拟摄像机顺滑下滚追踪。
 *   3. 【TreeWalker + Range 像素级文本节点测框】不再猜 h1/p 标签，直接遍历真实 DOM 文本节点计算
 *      getBoundingClientRect() 百分比坐标，并保留 triggerBy 与中文 label 供语音时间轴精确锁定。
 *   4. 【纯脚本关键词兜底】即使未手写 anchors，也会自动从口播稿提取英文实体与数字去网页匹配。
 */

import fs from 'node:fs';
import path from 'node:path';
import { execFileSync } from 'node:child_process';
import { launchChromium } from './browser_launch.mjs';

function parseArgs(argv) {
  const opts = {
    input: '',
    output: '',
    assetsDir: 'build/assets',
    timeoutMs: 18000,
    videoMaxSec: 12,
    maxHeight: 2200,
    proxy: '',
    skip: false
  };
  for (let i = 2; i < argv.length; i++) {
    const k = argv[i];
    const v = argv[i + 1];
    if (k === '--input') opts.input = v;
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

function extractAutoAnchorsFromNarration(narration) {
  const clean = String(narration || '').replace(/[【】]/g, '');
  const tokens = clean.match(/[A-Za-z][A-Za-z0-9.-]{2,}(?:\s+[A-Z][A-Za-z0-9.-]+)?|\b\d+(?:\.\d+)?%?/g) || [];
  const uniq = [];
  const stop = new Set(['CEO', 'IPO', 'API', 'GPU', 'LLM', 'PR', 'CI', 'AI', 'The', 'And', 'For']);
  for (const t of tokens) {
    const s = t.trim();
    if (s.length < 3 || stop.has(s)) continue;
    if (!uniq.some(u => u.toLowerCase() === s.toLowerCase())) {
      uniq.push(s);
    }
    if (uniq.length >= 3) break;
  }
  return uniq.map(kw => ({
    matchDom: kw,
    triggerBy: kw,
    label: `原文实证：${kw}`
  }));
}

function normalizeAnchors(ev, item, sub) {
  if (Array.isArray(ev.anchors) && ev.anchors.length > 0) {
    return ev.anchors
      .filter(a => a && (a.matchDom || a.keyword))
      .map(a => ({
        matchDom: String(a.matchDom || a.keyword).trim(),
        triggerBy: String(a.triggerBy || a.matchDom || a.keyword).trim(),
        label: String(a.label || `原文焦点：${a.triggerBy || a.matchDom}`).trim()
      }));
  }
  if (Array.isArray(ev.focusKeywords) && ev.focusKeywords.length > 0) {
    return ev.focusKeywords.filter(Boolean).map(kw => ({
      matchDom: String(kw).trim(),
      triggerBy: String(kw).trim(),
      label: `原文焦点：${String(kw).trim()}`
    }));
  }
  return extractAutoAnchorsFromNarration(sub.narration || item.summary || item.headline);
}

function tryFetchVideoClip(videoUrl, outMp4, maxSec, proxyUrl) {
  try {
    const tmpRaw = outMp4.replace(/\.mp4$/, '_raw.mp4');
    if (/\.mp4(\?|$)/i.test(videoUrl)) {
      execFileSync('ffmpeg', [
        '-y', '-t', String(maxSec), '-i', videoUrl,
        '-an', '-vf', 'scale=1280:-2:flags=lanczos',
        '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-crf', '20',
        outMp4
      ], { stdio: 'ignore', timeout: 45000 });
      return fs.existsSync(outMp4) && fs.statSync(outMp4).size > 30000;
    }

    if (!hasCommand('yt-dlp')) {
      console.log('  [evidence] 未安装 yt-dlp，跳过非直链视频抓取');
      return false;
    }
    const ytArgs = [
      '-f', 'bv*[height<=1080][ext=mp4]/b[height<=1080][ext=mp4]/b',
      '--download-sections', `*0-${maxSec}`,
      '--no-playlist',
      '-o', tmpRaw,
      videoUrl
    ];
    if (proxyUrl) ytArgs.unshift('--proxy', proxyUrl);
    execFileSync('yt-dlp', ytArgs, { stdio: 'ignore', timeout: 60000 });

    if (!fs.existsSync(tmpRaw)) return false;
    execFileSync('ffmpeg', [
      '-y', '-i', tmpRaw, '-t', String(maxSec),
      '-an', '-vf', 'scale=1280:-2:flags=lanczos',
      '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-crf', '20',
      outMp4
    ], { stdio: 'ignore', timeout: 30000 });
    try { fs.unlinkSync(tmpRaw); } catch {}
    return fs.existsSync(outMp4) && fs.statSync(outMp4).size > 30000;
  } catch (e) {
    console.log(`  [evidence] 视频抓取失败，回退其他素材: ${e.message}`);
    return false;
  }
}

async function downloadImageFile(url, destPath, timeoutMs) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const resp = await fetch(url, {
      signal: controller.signal,
      headers: { 'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/128.0.0.0 Safari/537.36' }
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

const BLOCK_PATTERNS = [
  /access denied/i,
  /just a moment/i,
  /verify you are human/i,
  /attention required!.*cloudflare/i,
  /enable javascript and cookies/i,
  /page not found|404 not found/i,
  /403 forbidden/i,
  /subscribe to continue reading/i,
  /already a subscriber/i
];

async function captureWebEvidence(browser, url, anchors, outPng, outOgImg, timeoutMs, maxHeight) {
  const context = await browser.newContext({
    viewport: { width: 1280, height: 920 },
    deviceScaleFactor: 1.5,
    userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36',
    locale: 'en-US'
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

    // Hide cookie banners, sticky headers & modal popups
    await page.addStyleTag({
      content: `
        [class*="cookie" i], [id*="cookie" i], [class*="consent" i], [id*="consent" i],
        [class*="paywall" i], [class*="newsletter" i], [role="dialog"], .modal, .popup,
        [class*="ad-banner" i], [class*="sticky" i], header[class*="fixed" i], nav[class*="fixed" i] {
          display: none !important;
          visibility: hidden !important;
        }
      `
    });
    await page.waitForTimeout(300);

    // Trigger lazy-loaded images gently
    await page.evaluate(async () => {
      window.scrollTo(0, 600);
      await new Promise(r => setTimeout(r, 250));
      window.scrollTo(0, 0);
    });
    await page.waitForTimeout(300);

    const evalRes = await page.evaluate(({ anchorsList, maxH }) => {
      const getMeta = (sel) => document.querySelector(sel)?.getAttribute('content') || '';
      const title = document.title || '';
      const rawBody = document.body?.innerText || '';
      const ogImage = getMeta('meta[property="og:image"]') || getMeta('meta[name="twitter:image"]');
      const ogSite = getMeta('meta[property="og:site_name"]') || location.hostname;
      const ogDesc = getMeta('meta[property="og:description"]') || getMeta('meta[name="description"]');

      const docW = 1280;
      const fullH = Math.max(920, Math.min(maxH, document.documentElement.scrollHeight || 920));

      // Walk all visible text nodes inside article / main / body to locate exact DOM rects
      const rootEl = document.querySelector('article, main, [role="main"]') || document.body;
      const walker = document.createTreeWalker(rootEl, NodeFilter.SHOW_TEXT, null);
      const textNodes = [];
      let node;
      while ((node = walker.nextNode())) {
        const val = (node.nodeValue || '').replace(/\s+/g, ' ').trim();
        if (val.length < 2) continue;
        const parent = node.parentElement;
        if (!parent) continue;
        const tag = parent.tagName;
        if (['SCRIPT', 'STYLE', 'NOSCRIPT', 'SVG', 'BUTTON', 'INPUT'].includes(tag)) continue;
        const style = window.getComputedStyle(parent);
        if (style.display === 'none' || style.visibility === 'hidden' || Number(style.opacity) === 0) continue;
        textNodes.push({ node, val, parent });
      }

      const boxes = [];
      for (const anc of (anchorsList || []).slice(0, 4)) {
        const needle = (anc.matchDom || '').replace(/\s+/g, ' ').trim().toLowerCase();
        if (!needle) continue;

        let matchedRect = null;
        for (const item of textNodes) {
          const idx = item.val.toLowerCase().indexOf(needle);
          if (idx === -1) continue;

          // Climb to tightest readable block container for clean highlight framing
          let targetEl = item.parent;
          while (targetEl && targetEl !== rootEl && targetEl !== document.body) {
            const r = targetEl.getBoundingClientRect();
            const isBlock = ['P', 'H1', 'H2', 'H3', 'H4', 'LI', 'BLOCKQUOTE', 'DIV', 'SECTION'].includes(targetEl.tagName);
            if (isBlock && r.width >= 160 && r.height >= 20) break;
            targetEl = targetEl.parentElement;
          }

          let rect = (targetEl || item.parent).getBoundingClientRect();
          // If block container is huge (e.g. wrapper div), fall back to Range rect on the text node itself
          if (rect.height > 280 || rect.width < 40) {
            try {
              const range = document.createRange();
              range.selectNodeContents(item.node);
              rect = range.getBoundingClientRect();
            } catch {}
          }

          const absTop = rect.top + window.scrollY;
          const absLeft = rect.left + window.scrollX;
          if (rect.width >= 36 && rect.height >= 14 && rect.height <= 320 && absTop >= 10 && (absTop + rect.height) <= fullH - 20) {
            matchedRect = {
              x: Number(Math.max(1.0, ((absLeft / docW) * 100) - 0.8).toFixed(2)),
              y: Number(Math.max(0.5, ((absTop / fullH) * 100) - 0.5).toFixed(2)),
              w: Number(Math.min(98.0, ((rect.width / docW) * 100) + 1.6).toFixed(2)),
              h: Number(Math.min(35.0, ((rect.height / fullH) * 100) + 1.0).toFixed(2)),
              keyword: anc.matchDom,
              triggerBy: anc.triggerBy,
              label: anc.label,
              beatIndex: boxes.length
            };
            break;
          }
        }

        if (matchedRect) {
          boxes.push(matchedRect);
        }
      }

      return {
        title,
        bodyText: rawBody.slice(0, 2500),
        ogImage,
        ogSite,
        ogDesc,
        captureW: docW,
        captureH: fullH,
        boxes
      };
    }, { anchorsList: anchors, maxH: maxHeight });

    const isBlocked = status >= 400 || BLOCK_PATTERNS.some((re) => re.test(evalRes.title + ' ' + evalRes.bodyText));
    if (isBlocked) {
      if (evalRes.ogImage && /^https?:\/\//i.test(evalRes.ogImage)) {
        const okOg = await downloadImageFile(evalRes.ogImage, outOgImg, timeoutMs);
        if (okOg) {
          return { mode: 'editorial-clip', src: outOgImg, meta: evalRes };
        }
      }
      return { mode: 'fallback', reason: `页面受限或反爬拦截 (HTTP ${status})` };
    }

    // RELEVANCE GATE: If 0 anchors matched in DOM, reject screenshot to prevent off-topic homepage images!
    if (!evalRes.boxes || evalRes.boxes.length === 0) {
      return {
        mode: 'fallback',
        reason: `相关性门禁拦截：页面未命中任何锚点关键词 (${anchors.map(a => a.matchDom).join(', ')})，自动回退代码卡片`
      };
    }

    // Resize viewport height to capture clean long article screenshot up to captureH
    await page.setViewportSize({ width: 1280, height: evalRes.captureH });
    await page.waitForTimeout(250);
    await page.screenshot({
      path: outPng,
      type: 'png',
      clip: { x: 0, y: 0, width: 1280, height: evalRes.captureH }
    });

    const size = fs.existsSync(outPng) ? fs.statSync(outPng).size : 0;
    if (size < 20000) {
      return { mode: 'fallback', reason: `截图过小疑似白屏 (${size} bytes)` };
    }

    return { mode: 'evidence-image', src: outPng, highlights: evalRes.boxes, meta: evalRes };
  } catch (err) {
    return { mode: 'fallback', reason: err.message };
  } finally {
    await context.close();
  }
}

async function main() {
  const opts = parseArgs(process.argv);
  const inPath = path.resolve(opts.input);
  const outPath = path.resolve(opts.output);
  const assetsDir = path.resolve(opts.assetsDir);

  const sb = JSON.parse(fs.readFileSync(inPath, 'utf-8'));
  fs.mkdirSync(path.dirname(outPath), { recursive: true });
  fs.mkdirSync(assetsDir, { recursive: true });

  if (opts.skip) {
    fs.writeFileSync(outPath, JSON.stringify(sb, null, 2), 'utf-8');
    console.log('[Step 0b] 已按参数跳过真实素材抓取。');
    return;
  }

  const tasks = [];
  for (let i = 0; i < (sb.items || []).length; i++) {
    const item = sb.items[i];
    const subs = item.subScenes || [];
    for (let j = 0; j < subs.length; j++) {
      const sub = subs[j];
      const ev = sub.evidence || (j === 0 ? item.evidence : null);
      if (ev && (ev.url || ev.videoUrl)) {
        tasks.push({ i, j, item, sub, ev });
      }
    }
  }

  if (tasks.length === 0) {
    fs.writeFileSync(outPath, JSON.stringify(sb, null, 2), 'utf-8');
    console.log('[Step 0b] 当前剧本未配置 evidence.url/videoUrl，保留代码卡片。');
    return;
  }

  console.log(`[Step 0b] 开始全自动抓取 ${tasks.length} 处真实信息源素材（含相关性门禁）...`);
  let browser = null;
  let capturedCount = 0;

  try {
    for (const task of tasks) {
      const { i, j, item, sub, ev } = task;
      const tag = `ev_${String(i + 1).padStart(2, '0')}_${j + 1}`;
      const origSource = sub.visual?.source || `来源：${ev.url || ev.videoUrl}`;
      const anchors = normalizeAnchors(ev, item, sub);

      if (ev.videoUrl) {
        const outMp4 = path.join(assetsDir, `${tag}.mp4`);
        console.log(`  [${tag}] 尝试截取真实视频: ${ev.videoUrl}`);
        if (tryFetchVideoClip(ev.videoUrl, outMp4, opts.videoMaxSec, opts.proxy)) {
          sub.visual = {
            type: 'video',
            src: outMp4,
            source: origSource,
            badge: ev.badge || 'SOURCE VIDEO',
            domain: (() => { try { return new URL(ev.videoUrl).hostname; } catch { return 'video'; } })()
          };
          capturedCount++;
          console.log(`  [${tag}] 成功捕获视频素材 -> ${path.basename(outMp4)}`);
          continue;
        }
      }

      if (ev.url) {
        if (!browser) {
          const launchOpts = { headless: true };
          if (opts.proxy) launchOpts.proxy = { server: opts.proxy };
          browser = await launchChromium(launchOpts);
        }
        const outPng = path.join(assetsDir, `${tag}.png`);
        const outOg = path.join(assetsDir, `${tag}_og.jpg`);
        console.log(`  [${tag}] 抓取实拍网页: ${ev.url} (锚点: ${anchors.map(a => a.matchDom).join(' | ')})`);
        const res = await captureWebEvidence(browser, ev.url, anchors, outPng, outOg, opts.timeoutMs, opts.maxHeight);

        if (res.mode === 'evidence-image') {
          let domain = '';
          try { domain = new URL(ev.url).hostname.replace(/^www\./, ''); } catch {}
          sub.visual = {
            type: 'evidence-image',
            src: res.src,
            source: origSource,
            domain,
            pageTitle: res.meta?.title || item.headline,
            natW: res.meta?.captureW || 1280,
            natH: res.meta?.captureH || 920,
            highlights: res.highlights || []
          };
          capturedCount++;
          console.log(`  [${tag}] 截图并通过门禁（精确锁定 ${res.highlights.length} 处 DOM 坐标）`);
        } else if (res.mode === 'editorial-clip') {
          sub.visual = {
            type: 'editorial-clip',
            src: res.src,
            source: origSource,
            site: res.meta?.ogSite || 'PRESS CLIP',
            title: item.headline,
            excerpt: sub.pointText || res.meta?.ogDesc || ''
          };
          capturedCount++;
          console.log(`  [${tag}] 原页受限，已自动切换为真实头图剪报卡 (og:image)`);
        } else {
          console.log(`  [${tag}] ${res.reason}`);
        }
      }
    }
  } finally {
    if (browser) await browser.close();
  }

  fs.writeFileSync(outPath, JSON.stringify(sb, null, 2), 'utf-8');
  console.log(`[Step 0b 完成] 成功融合 ${capturedCount}/${tasks.length} 处真实素材 -> ${outPath}`);
}

main().catch((err) => {
  console.error('[Step 0b 异常]', err);
  process.exit(1);
});
