from pathlib import Path
import sys
import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
import ego_douyin as dy


def test_daily_post(tmp_path, monkeypatch):
    ledger=tmp_path/'receipts'
    monkeypatch.setattr(dy,'LEDGER',ledger)
    video=tmp_path/'daily.mp4'
    video.write_bytes(b'video')
    def build(date):
        return dy.build_post(video,date,'AI快讯·12月18日:谷歌边听边说,Meta生成三十秒有声视频','今日简介','AI快讯,大模型','test')
    post=build('2026.12.18')
    assert len(post['title'])<=30 and '#大模型' in post['text'] and 'AI 配音' in post['text']
    ledger.mkdir()
    Path(post['receipt']).write_text(post['digest'])
    with pytest.raises(RuntimeError):
        build('2026.12.19')
    video.write_bytes(b'changed')
    with pytest.raises(RuntimeError):
        build('2026.12.18')
