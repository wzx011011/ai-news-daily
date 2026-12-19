"""Post one QC-approved daily video in the shared Ego Lite session."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re

from ego_daily import run_round
from ai_news_links import social_text

LEDGER = Path(__file__).resolve().parents[1] / 'work/studio/douyin-receipts'


def build_post(video, date, title, desc, tags, account):
    if not re.fullmatch(r'\d{4}\.\d{2}\.\d{2}', date):
        raise ValueError('制作日期应为 YYYY.MM.DD')
    if not account or not video.is_file() or not video.stat().st_size:
        raise ValueError('缺少指定账号或成片')
    with video.open('rb') as f:
        digest = hashlib.file_digest(f, 'sha256').hexdigest()
    receipt = LEDGER / f'{date}.json'
    if receipt.exists() or any(digest in path.read_text() for path in LEDGER.glob('*.json')):
        raise RuntimeError('同日或相同成片已有抖音记录，请核查，禁止自动重投')
    short = title.replace('AI快讯·', 'AI快讯 ').replace(',', '，')
    if len(short)>30:
        short = short.split('，')[0][:30]
    body = social_text(desc, tags, "本期使用 AI 配音。")
    if not short.strip() or not desc.strip() or len(body)>1000:
        raise ValueError('请核查标题与简介长度')
    return dict(title=short, text=body, date=date, video=str(video.resolve()), digest=digest,
                receipt=str(receipt), account=account)


def main():
    parser = argparse.ArgumentParser()
    for key in ('video','date','title','desc-file','tags','account'):
        parser.add_argument('--'+key, required=True)
    args = parser.parse_args()
    post = build_post(Path(args.video),args.date,args.title,Path(args.desc_file).read_text(),
                      args.tags,args.account)
    post.update(space=os.environ['DAILY_EGO_SPACE'],page=os.environ.get('DAILY_EGO_PAGE','p1'))
    LEDGER.mkdir(parents=True,exist_ok=True)
    run_round('const post='+json.dumps(post)+';\n'+Path(__file__).with_suffix('.mjs').read_text())
    receipt=Path(post['receipt'])
    if not receipt.exists() or json.loads(receipt.read_text())['status']!='submitted':
        raise SystemExit('抖音提交结果待核，禁止自动重投')


if __name__=='__main__':
    main()
