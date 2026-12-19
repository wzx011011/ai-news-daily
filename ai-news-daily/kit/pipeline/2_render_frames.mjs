#!/usr/bin/env node
/**
 * Step 2: 1080p 确定性逐帧渲染器 (v2 Pro · 针对 Apple Silicon M6 深度优化)
 *
 * 升级亮点:
 *   1. 支持 Apple Silicon 硬件编码 (`--encoder h264_videotoolbox`)，自动检测失败时平滑回退 libx264。
 *   2. 管道格式默认升级为高质量 JPEG (`quality: 94`)，画质肉眼无损且大幅减少 Chromium->FFmpeg 吞吐开销。
 *   3. 智能静态帧复用 (`--static-skip`)：通过前端 `window.getRenderStateHash(t)` 判断画面稳态，
 *      静止区间直接复用上一帧 Buffer 写入管道，渲染速度可提速 2~3 倍。
 *   4. 自动在首条新闻稳态帧导出封面缩略图 (`--thumb-out output/frames/item1.jpg`)，供封面脚本直接使用。
 */

import fs from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { spawn, execFileSync } from 'node:child_process';
import { once } from 'node:events';
import { launchChromium } from './browser_launch.mjs';

function parseArgs(argv) {
  const opts = {
    manifest: 'build/manifest.json',
    html: '../web/ai-daily-studio.html',
    output: 'build/video_only.mp4',
    thumbOut: '',
    fps: 30,
    width: 1920,
    height: 1080,
    encoder: 'h264_videotoolbox',
    bitrate: '8M',
    crf: 16,
    frameFormat: 'jpeg',
    jpegQuality: 94,
    staticSkip: true
  };
  for (let i = 2; i < argv.length; i++) {
    const k = argv[i];
    const v = argv[i + 1];
    if (k === '--manifest') opts.manifest = v;
    else if (k === '--html') opts.html = v;
    else if (k === '--output') opts.output = v;
    else if (k === '--thumb-out') opts.thumbOut = v;
    else if (k === '--fps') opts.fps = Number(v);
    else if (k === '--encoder') opts.encoder = v;
    else if (k === '--bitrate') opts.bitrate = v;
    else if (k === '--crf') opts.crf = Number(v);
    else if (k === '--frame-format') opts.frameFormat = v;
    else if (k === '--jpeg-quality') opts.jpegQuality = Number(v);
    else if (k === '--no-static-skip') opts.staticSkip = false;
  }
  return opts;
}

function supportsVideotoolbox() {
  try {
    const out = execFileSync('ffmpeg', ['-hide_banner', '-encoders'], { encoding: 'utf-8' });
    return out.includes('h264_videotoolbox');
  } catch {
    return false;
  }
}

async function main() {
  const opts = parseArgs(process.argv);
  const manifestPath = path.resolve(opts.manifest);
  const htmlPath = path.resolve(opts.html);
  const outputPath = path.resolve(opts.output);

  if (!fs.existsSync(manifestPath)) {
    console.error(`[错误] 找不到 manifest 文件: ${manifestPath}`);
    process.exit(1);
  }
  if (!fs.existsSync(htmlPath)) {
    console.error(`[错误] 找不到 HTML 舞台文件: ${htmlPath}`);
    process.exit(1);
  }

  fs.mkdirSync(path.dirname(outputPath), { recursive: true });
  const manifest = JSON.parse(fs.readFileSync(manifestPath, 'utf-8'));

  // Resolve local file paths in visual.src into file:// URLs
  const kitRoot = path.resolve(path.dirname(htmlPath), '..');
  for (const item of manifest.items || []) {
    for (const sub of item.subScenes || []) {
      const v = sub.visual;
      if (v && v.src && !/^(https?:|data:|file:|blob:)/i.test(v.src)) {
        const abs = path.isAbsolute(v.src) ? v.src : path.resolve(kitRoot, v.src);
        if (fs.existsSync(abs)) {
          v.src = pathToFileURL(abs).href;
        }
      }
    }
  }

  const useVT = opts.encoder === 'h264_videotoolbox' && supportsVideotoolbox();
  const activeEncoder = useVT ? 'h264_videotoolbox' : 'libx264';
  const useJpeg = opts.frameFormat === 'jpeg';

  console.log(`[Step 2] 启动无头 Chromium (${opts.width}x${opts.height} @ ${opts.fps}fps | 编码: ${activeEncoder} | 帧格式: ${opts.frameFormat} | 静态跳过: ${opts.staticSkip})...`);

  const browser = await launchChromium({
    headless: true,
    args: ['--allow-file-access-from-files', '--disable-web-security']
  });

  const page = await browser.newPage({
    viewport: { width: opts.width, height: opts.height },
    deviceScaleFactor: 1
  });

  const stageUrl = `${pathToFileURL(htmlPath).href}?render=1`;
  await page.goto(stageUrl, { waitUntil: 'networkidle' });
  await page.waitForFunction(() => window.__STUDIO_READY__ === true);
  await page.evaluate(() => document.fonts.ready);

  const info = await page.evaluate(async (m) => window.loadManifest(m), manifest);
  const totalDuration = info.totalDuration;
  const totalFrames = Math.ceil(totalDuration * opts.fps);

  // Auto-export up to 3 settled right-panel visual cards (+ item1.jpg full frame) for magazine cover
  if (opts.thumbOut) {
    const thumbPath = path.resolve(opts.thumbOut);
    const thumbDir = path.dirname(thumbPath);
    fs.mkdirSync(thumbDir, { recursive: true });
    let cursorT = Number(manifest.meta?.coverDuration) || 10.0;
    const itemsList = manifest.items || [];
    for (let idx = 0; idx < itemsList.length; idx++) {
      const subs = itemsList[idx].subScenes || [];
      const firstDur = Number(subs[0]?.duration) || 8.0;
      if (idx < 3) {
        const settleT = Math.min(totalDuration - 0.5, cursorT + Math.min(firstDur * 0.62, 3.6));
        await page.evaluate(async (sec) => { await window.seekToTime(sec); }, settleT);
        if (idx === 0) {
          await page.screenshot({ path: thumbPath, type: 'jpeg', quality: 92 });
          console.log(`[Step 2] 已导出封面主缩略图 -> ${thumbPath}`);
        }
        const panelClip = { x: 691, y: 120, width: 1165, height: 824 };
        const cardOut = path.join(thumbDir, `cover_card_${idx + 1}.jpg`);
        await page.screenshot({ path: cardOut, type: 'jpeg', quality: 93, clip: panelClip });
        console.log(`[Step 2] 已导出右栏展示卡 -> ${cardOut}`);
      }
      for (const s of subs) {
        cursorT += Number(s.duration) || 8.0;
      }
    }
  }

  console.log(`[Step 2] 总时长: ${totalDuration.toFixed(2)}s | 总帧数: ${totalFrames} 帧`);

  const ffArgs = [
    '-y',
    '-f', 'image2pipe',
    '-vcodec', useJpeg ? 'mjpeg' : 'png',
    '-framerate', String(opts.fps),
    '-i', '-',
    '-vf', `scale=in_range=full:out_range=tv:out_color_matrix=bt709,format=yuv420p,setsar=1,settb=1/15360,setpts=N/(${opts.fps}*TB)`,
    '-c:v', activeEncoder,
    '-bf', '0',
    '-pix_fmt', 'yuv420p',
    '-color_range', 'tv',
    '-colorspace', 'bt709',
    '-color_primaries', 'bt709',
    '-color_trc', 'bt709',
    '-fps_mode', 'cfr',
    '-r', String(opts.fps),
    '-video_track_timescale', '15360',
  ];
  if (useVT) {
    ffArgs.push('-b:v', opts.bitrate, '-allow_sw', '1');
  } else {
    ffArgs.push('-crf', String(opts.crf), '-preset', 'medium');
  }
  ffArgs.push('-use_editlist', '0', '-avoid_negative_ts', 'make_non_negative', '-movflags', '+faststart', outputPath);

  const ffmpeg = spawn('ffmpeg', ffArgs, { stdio: ['pipe', 'ignore', 'pipe'] });
  let ffmpegErr = '';
  ffmpeg.stderr.on('data', (d) => { ffmpegErr += d.toString(); });

  const t0 = Date.now();
  let lastHash = null;
  let lastBuf = null;
  let skippedCount = 0;

  for (let f = 0; f < totalFrames; f++) {
    const t = f / opts.fps;
    let frameBuf = null;

    if (opts.staticSkip) {
      const hash = await page.evaluate((sec) => {
        return typeof window.getRenderStateHash === 'function' ? window.getRenderStateHash(sec) : null;
      }, t);
      if (hash && hash === lastHash && lastBuf) {
        frameBuf = lastBuf;
        skippedCount++;
      } else {
        await page.evaluate(async (sec) => { await window.seekToTime(sec); }, t);
        frameBuf = await page.screenshot(useJpeg ? { type: 'jpeg', quality: opts.jpegQuality } : { type: 'png' });
        lastHash = hash;
        lastBuf = frameBuf;
      }
    } else {
      await page.evaluate(async (sec) => { await window.seekToTime(sec); }, t);
      frameBuf = await page.screenshot(useJpeg ? { type: 'jpeg', quality: opts.jpegQuality } : { type: 'png' });
    }

    if (!ffmpeg.stdin.write(frameBuf)) {
      await once(ffmpeg.stdin, 'drain');
    }

    if (f % opts.fps === 0 || f === totalFrames - 1) {
      const pct = (((f + 1) / totalFrames) * 100).toFixed(1);
      const elapsed = (Date.now() - t0) / 1000;
      const eta = ((elapsed / (f + 1)) * (totalFrames - f - 1)).toFixed(0);
      process.stdout.write(`\r  渲染进度: ${pct}% (${f + 1}/${totalFrames}, 静态复用 ${skippedCount} 帧) | 已用 ${elapsed.toFixed(1)}s | 预计剩余 ${eta}s   `);
    }
  }
  process.stdout.write('\n');

  ffmpeg.stdin.end();
  const [code] = await once(ffmpeg, 'close');
  await browser.close();

  if (code !== 0) {
    console.error('[错误] FFmpeg 编码失败:\n' + ffmpegErr);
    process.exit(code);
  }

  console.log(`[Step 2 完成] 纯画面视频已输出至: ${outputPath}（静态复用率 ${((skippedCount / Math.max(1, totalFrames)) * 100).toFixed(1)}%）`);
}

main().catch((err) => {
  console.error('[Step 2 异常]', err);
  process.exit(1);
});
