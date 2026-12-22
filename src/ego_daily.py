"""Run kit browser stages inside the shared Ego Lite task space."""
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

BROWSER = Path.home() / '.orca/ego-pilot-72/browser'
CONTROL_TIMEOUT = 30
STAGES = {'0_prefetch_blocks.mjs', '0_fetch_evidence.mjs', '2_render_frames.mjs'}


def run_round(script, timeout=None):
    subprocess.run([BROWSER, 'nodejs'], input=script, text=True, check=True, timeout=timeout)


def main():
    stage = Path(sys.argv[1]).resolve()
    if stage.name not in STAGES:
        raise SystemExit('不支持的浏览器阶段')
    space = json.dumps(os.environ['DAILY_EGO_SPACE'])
    label = json.dumps(os.environ.get('DAILY_EGO_PAGE', 'p1'))
    args = json.dumps(['node', str(stage), *sys.argv[2:]])
    run_round(f"""
const task = await useTaskSpace({space});
globalThis.dailyEgoPage = task.page({label});
process.env.PATH = "/opt/homebrew/bin:/usr/local/bin:" + process.env.PATH;
process.chdir({json.dumps(str(stage.parent))});
process.argv = {args};
await import({json.dumps(stage.as_uri())});
""")



def run_chain(cmd, chain, date):
    """Only enter the shared task after the caller has acquired its daily lock."""
    source = chain.read_text()
    pipeline = chain.parents[1] / 'kit/pipeline'
    if (source.count('"src/ego_daily.py"') != 3 or
            'ego_xhs_draft.py' not in source or
            (pipeline / 'browser_launch.mjs').read_text().strip() !=
            "export { launchChromium } from '../../../../src/ego_daily.mjs';"):
        raise RuntimeError('kit 浏览器适配缺失，已阻止启动外部浏览器')
    try:
        status = subprocess.check_output([BROWSER, 'status'], text=True, timeout=CONTROL_TIMEOUT).strip()
        if status == 'inactive':
            subprocess.run([BROWSER, 'start'], check=True, timeout=CONTROL_TIMEOUT)
            status = subprocess.check_output([BROWSER, 'status'], text=True, timeout=CONTROL_TIMEOUT).strip()
    except subprocess.TimeoutExpired:
        raise RuntimeError('共享 Ego Lite 状态预检超时，已停止生产入口') from None
    if status != 'ready':
        raise RuntimeError('共享 Ego Lite 未就绪')
    name = f'AI快讯 {date} {uuid.uuid4().hex[:8]}'
    if os.environ.get('DAILY_EGO_SPACE'):
        name = os.environ['DAILY_EGO_SPACE']
        env = os.environ.copy()
    else:
        try:
            run_round(f'await createTaskSpace({json.dumps(name)});', timeout=CONTROL_TIMEOUT)
        except subprocess.TimeoutExpired:
            raise RuntimeError('共享 Ego Lite 任务空间预检超时，结果未知，请先核对再操作') from None
        env = dict(os.environ, DAILY_EGO_SPACE=name, DAILY_EGO_PAGE='p1')
    result = subprocess.run(cmd, env=env)
    if result.returncode == 0:
        try:
            run_round(f'const task=await useTaskSpace({json.dumps(name)}); await task.finish({{keep:[]}});',
                      timeout=CONTROL_TIMEOUT)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            print('[警告] Ego Lite 任务清理失败，请勿重复投稿', file=sys.stderr)
    return result


if __name__ == '__main__':
    main()
