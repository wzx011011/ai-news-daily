"""Apply the Ego Lite integration to the ignored local v2pro kit after an upgrade."""
from pathlib import Path

KIT = Path(__file__).resolve().parents[1] / 'work/ai-daily-video-kit-v2pro'
PIPE = KIT / 'kit/pipeline'


def changes():
    chain = KIT / 'chain/kit_daily_chain.py'
    text = chain.read_text().replace('"node", pipe_dir /',
        'mac_py, REPO_ROOT.parents[1] / "src/ego_daily.py", pipe_dir /')
    if text.count('"src/ego_daily.py"') != 3:
        raise ValueError('kit 浏览器步骤已变更')
    if '"publish_xhs.py"' in text:
        text = text.replace('"publish_xhs.py"', '"ego_xhs_draft.py"')
        i = text.index('                xhs_mode =')
        text = text[:i] + text[text.index('                xhs_cmd =', i):]
        i = text.index('                    "--headed" if xhs_headed')
        text = text[:i] + '                    "--draft",\n                ]\n' + text[text.index('                xr =', i):]
    if '"ego_xhs_draft.py"' not in text or 'xhs_cmd.append("--publish")' in text:
        raise ValueError('小红书草稿步骤已变更')
    if '"--xhs-publish"' not in text:
        text = text.replace('    ap.add_argument("--no-xhs",',
            '    ap.add_argument("--xhs-publish", action="store_true")\n    ap.add_argument("--no-xhs",')
        text = text.replace('                    "--draft",',
            '                    "--publish" if a.xhs_publish else "--draft",')
    text = text.replace('"--publish" if a.xhs_publish else "--draft"',
        '"--publish" if (a.xhs_publish or xhs_cfg.get("mode") == "publish") else "--draft"')
    if 'a.xhs_publish or xhs_cfg.get("mode") == "publish"' not in text or '"--xhs-publish"' not in text:
        raise ValueError('小红书发布开关适配失败')
    if '"ego_douyin.py"' not in text:
        marker = '    # Step 6: NAS Archive + MD5 Integrity Verification'
        if text.count(marker) != 1:
            raise ValueError('找不到归档前的抖音投稿位置')
        text = text.replace(marker, '''        dy = cfg.get("douyin", {})
        if dy.get("enabled") is True and not a.skip_qc:
            result = subprocess.run([
                str(mac_py), str(ext_repo / "src" / "ego_douyin.py"),
                "--date", a.date, "--video", str(final_mp4),
                "--title", a.title, "--tags", a.tags,
                "--desc-file", str(build / "desc.txt"),
                "--account", str(dy.get("account", "")),
            ])
            if result.returncode:
                print("[chain] 抖音投稿未确认，请核查回执，禁止重投，继续归档", flush=True)

''' + marker)
    yield chain, text
    yield PIPE / 'browser_launch.mjs', "export { launchChromium } from '../../../../src/ego_daily.mjs';\n"
    for name in ['0_prefetch_blocks', '0_fetch_evidence', '2_render_frames']:
        path = PIPE / (name + '.mjs')
        text = path.read_text().replace('\nmain().catch(', '\nawait main().catch(')
        text = text.replace('启动无头 Chromium', '连接共享 Ego Lite')
        if '  await page.route(' in text:
            start = text.index('  await page.route(')
            end = text.index('  try {',start)
            if 'route.continue()' not in text[start:end]:
                raise ValueError('页面拦截规则已变更')
            text = text[:start]+text[end:]
        text = text.replace(' [class*="newsletter" i]', ' form[class*="newsletter" i]')
        text = text.replace('!/timeout/i.test', '!/timeout|ERR_CONNECTION_CLOSED|ERR_CONNECTION_RESET/i.test')
        if 'await main().catch(' not in text or 'browser_launch.mjs' not in text or 'playwright' in text.lower().split('import { launchChromium')[0].split('import fs')[-1]:
            raise ValueError(f'{path} 浏览器入口已变更')
        yield path, text


if __name__ == '__main__':
    for path, text in list(changes()):
        if path.read_text() != text:
            path.write_text(text)
            print(path)
