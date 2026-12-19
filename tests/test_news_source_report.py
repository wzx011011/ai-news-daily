import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from news_source_report import audit, render
from fetch_aihot_candidates import DEFAULT_API_BASE


def sample():
    pool = dict(issue_date='2026-12-19',api_base=DEFAULT_API_BASE,
                stats=dict(raw_item_count=2,unique_item_count=1,bucket_counts_all={'ai_media':1},
                           body_fetch_stats={'ok':1}),
                candidates=[dict(id='1',original_url='https://example.org/item',source_name='官方')])
    topics = [dict(title='事件A',source='官方与社区',url='https://example.org/item/'),
              dict(title='事件B',source='原始公告',url='https://other.org/',discovery='search')]
    return pool, dict(meta={'date':'2026.12.19'},topics=topics)


def test_match_and_search():
    data=audit(*sample())
    assert data['api']=='https://hot.5945.top'
    assert data['supplemental_share']==.5
    assert '50.0%' in render(data)


def test_unknown_or_reviewed():
    pool,script=sample()
    topic=script['topics'][1]
    del topic['discovery']
    assert audit(pool,script)['supplemental_share'] is None
    topic['candidate_id']='1'
    assert audit(pool,script)['supplemental_share']==0
    topic['candidate_id']='wrong'
    with pytest.raises(ValueError):
        audit(pool,script)


def test_wrong_day():
    pool,script=sample()
    pool['issue_date']='2026-12-18'
    with pytest.raises(ValueError):
        audit(pool,script)
