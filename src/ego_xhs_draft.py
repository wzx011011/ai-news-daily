"""Shared Ego Lite upload. Draft unless --publish is explicitly selected."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import uuid

from ego_daily import BROWSER, run_round
from ai_news_links import social_text
from publish_xhs import adapt_title, adapt_tags, build_parser

LEDGER = Path(__file__).resolve().parents[1] / 'work/studio/xhs-receipts'


def main():
    args = build_parser().parse_args()
    mode = args.submit_mode
    video = args.video.resolve()
    if not video.is_file():
        raise SystemExit('成片不存在')
    title, shortened = adapt_title(args.title)
    body = args.desc_file.read_text(encoding="utf-8").strip() if args.desc_file else args.desc.strip()
    if shortened and args.title not in body:
        body = args.title + "\n\n" + body
    desc = social_text(body, adapt_tags(args.tags), '本期使用 AI 配音。')
    receipt = None
    if mode == 'publish':
        if not video.is_file() or not video.stat().st_size:
            raise SystemExit('视频为空')
        with video.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        LEDGER.mkdir(exist_ok=True, parents=True)
        receipt = LEDGER / (digest + '.json')
        if receipt.exists():
            raise SystemExit(f'该视频已有发布记录，禁止重放，请核查 {receipt}')
    space = os.environ.get('DAILY_EGO_SPACE')
    own = not space
    if own:
        status = subprocess.check_output([BROWSER, 'status'], text=True).strip()
        if status == 'inactive':
            status = subprocess.check_output([BROWSER, 'start'], text=True).strip()
        if status != 'ready':
            raise SystemExit(f'共享 Ego Lite 状态异常 {status}')
        space = '小红书投稿 ' + uuid.uuid4().hex[:10]
        run_round(f'await createTaskSpace({json.dumps(space)});')
    payload = dict(video=str(video), title=title, mode=mode,
                   desc=desc, tags="", space=space,
                   receipt=str(receipt) if receipt else None,
                   page='p1' if own else os.environ.get('DAILY_EGO_PAGE', 'p1'))
    run_round('const draft = '+json.dumps(payload)+';\n'+
              Path(__file__).with_suffix('.mjs').read_text())
    if receipt and (not receipt.exists() or json.loads(receipt.read_text())['status'] != 'submitted'):
        raise SystemExit('未确认发布结果，请核查创作中心，禁止自动重试')
    if own and mode != 'prepare':
        run_round(f'const t=await useTaskSpace({json.dumps(space)}); await t.finish({{keep:[]}});')


if __name__ == '__main__':
    main()
