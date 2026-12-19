"""Build the daily source audit without rendering or posting."""
import argparse
from collections import Counter
from datetime import date
import json
from pathlib import Path

from fetch_aihot_candidates import atomic_write_text, normalize_url

WORK = Path(__file__).resolve().parents[1] / 'work'


def audit(pool, script):
    day = pool['issue_date']
    if script['meta']['date'].replace('.', '-') != day:
        raise ValueError('候选池与剧本日期不匹配')
    candidates = {c['id']: c for c in pool['candidates']}
    urls = {normalize_url(c['original_url']): c['id'] for c in candidates.values()
            if c.get('original_url')}
    rows = []
    for topic in script['topics']:
        # A secondary confirmation alone does not count as a supplementary lead.
        key = topic.get('candidate_id') or urls.get(normalize_url(topic['url']))
        if key and key not in candidates:
            raise ValueError(f"候选 ID 不在当期列表中 {key}")
        if key and topic.get('discovery') == 'search':
            raise ValueError('补搜独有选题与候选记录冲突')
        origin = '候选池' if key else '补搜' if topic.get('discovery') == 'search' else '待核'
        rows.append(dict(title=topic['title'], source=topic['source'], url=topic['url'],
                         origin=origin, candidate_id=key,
                         candidate_source=candidates[key]['source_name'] if key else None))
    counts = Counter(r['origin'] for r in rows)
    ratio = None if counts['待核'] or not rows else counts['补搜'] / len(rows)
    stats = pool['stats']
    return dict(date=day, api=pool['api_base'], raw=stats['raw_item_count'],
                unique=stats['unique_item_count'], selected=len(candidates),
                all_sources=stats.get('source_counts_all'), buckets=stats['bucket_counts_all'],
                candidate_sources=dict(Counter(c['source_name'] for c in candidates.values())),
                body_fetch=stats['body_fetch_stats'], adopted=rows, counts=dict(counts),
                supplemental_share=ratio)


def render(data):
    def distribution(d):
        return '、'.join(f'{name} {n}' for name,n in Counter(d).most_common()) or '无'
    ratio = data['supplemental_share']
    share = '待核' if ratio is None else f'{ratio:.1%}'
    lines = ['## 新闻来源统计', '',
             f"{data['date']} 从 {data['api']} 拉取 {data['raw']} 条，去重后 {data['unique']} 条，入选 {data['selected']} 条。",
             f"- 全量分类为 {distribution(data['buckets'])}",
             f"- 候选来源为 {distribution(data['candidate_sources'])}",
             f"- 正文预抓结果为 {distribution(data['body_fetch'])}",
             f"- 采用 {len(data['adopted'])} 条，其中{distribution(data['counts'])}。补搜独有选题占比为 {share}，交叉核验不计作补搜选题。", '']
    for row in data['adopted']:
        label = row['candidate_source'] or row['origin']
        lines.append(f"- [{row['title']}]({row['url']}) · {label} · {row['source']}")
    return '\n'.join(lines)+'\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--date', required=True, type=date.fromisoformat)
    parser.add_argument('--topics', type=Path)
    args = parser.parse_args()
    mmdd = args.date.strftime('%m%d')
    pool = WORK / f'ai-news-candidates/candidates-{mmdd}.json'
    script = args.topics or WORK / f'ai-daily-video-kit-v2pro/data/raw-topics-{mmdd}.json'
    data = audit(json.loads(pool.read_text()), json.loads(script.read_text()))
    if data['date'] != args.date.isoformat():
        raise ValueError('文件年份或日期不符')
    base = WORK / f'studio/kit-daily-{mmdd}-sources'
    atomic_write_text(base.with_suffix('.json'), json.dumps(data,ensure_ascii=False,indent=2)+'\n')
    atomic_write_text(base.with_suffix('.md'), render(data))
    print(render(data))


if __name__ == '__main__':
    main()
