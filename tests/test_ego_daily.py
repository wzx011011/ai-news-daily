import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import ego_daily


def kit(tmp_path):
    chain = tmp_path/'chain'/'kit_daily_chain.py'
    chain.parent.mkdir()
    chain.write_text('"src/ego_daily.py"\n'*3 + 'ego_xhs_draft.py')
    adapter = tmp_path/'kit/pipeline/browser_launch.mjs'
    adapter.parent.mkdir(parents=True)
    adapter.write_text("export { launchChromium } from '../../../../src/ego_daily.mjs';")
    return chain


def test_refuse_unadapted_kit(tmp_path):
    chain = kit(tmp_path)
    chain.write_text('old chain')
    with pytest.raises(RuntimeError, match='适配缺失'):
        ego_daily.run_chain([], chain, '2026.12.16')


@pytest.mark.parametrize('rc', [0, 1])
def test_one_space_one_execution(monkeypatch, tmp_path, rc):
    rounds, commands = [], []
    monkeypatch.delenv('DAILY_EGO_SPACE', raising=False)
    def round_call(script, *, timeout):
        assert timeout == ego_daily.CONTROL_TIMEOUT
        rounds.append(script)
    monkeypatch.setattr(ego_daily, 'run_round', round_call)
    monkeypatch.setattr(subprocess, 'check_output', lambda *a, **kw:'ready')
    def run(cmd, env):
        commands.append(cmd)
        assert json.dumps(env['DAILY_EGO_SPACE']) in rounds[0]
        assert env['DAILY_EGO_PAGE']=='p1'
        return subprocess.CompletedProcess(cmd,rc)
    monkeypatch.setattr(subprocess, 'run', run)
    assert ego_daily.run_chain(['kit'],kit(tmp_path),'2026.12.16').returncode==rc
    assert commands==[['kit']]
    assert 'createTaskSpace' in rounds[0]
    assert ('task.finish' in rounds[-1]) == (rc==0)


def test_conflict_stops_before_creation(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, 'check_output', lambda *a,**kw:'conflict')
    monkeypatch.setattr(ego_daily, 'run_round', lambda *_:pytest.fail('unexpected round'))
    with pytest.raises(RuntimeError, match='未就绪'):
        ego_daily.run_chain([],kit(tmp_path),'2026.12.16')


def test_ready_but_unresponsive_round_stops_before_chain(tmp_path, monkeypatch):
    monkeypatch.delenv("DAILY_EGO_SPACE", raising=False)
    monkeypatch.setattr(subprocess, "check_output", lambda *args, **kwargs: "ready")
    calls = []

    def run(cmd, *, timeout, **kwargs):
        assert cmd == [ego_daily.BROWSER, "nodejs"]
        assert timeout == ego_daily.CONTROL_TIMEOUT
        calls.append(kwargs["input"])
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(RuntimeError, match="预检超时"):
        ego_daily.run_chain(["kit"], kit(tmp_path), "2026.12.22")
    assert len(calls) == 1
    assert "createTaskSpace" in calls[0]


def test_publish_rejects_empty_video(tmp_path, monkeypatch):
    import ego_xhs_draft
    video = tmp_path/'test.mp4'
    video.touch()
    monkeypatch.setattr(sys, 'argv', ['ego_xhs_draft.py','--video',str(video),
                                     '--title','测试','--publish'])
    monkeypatch.setattr(ego_xhs_draft,'run_round',lambda *_:pytest.fail('unexpected upload'))
    with pytest.raises(SystemExit, match='视频为空'):
        ego_xhs_draft.main()


def test_draft_only_in_daily_space(tmp_path, monkeypatch):
    import ego_xhs_draft
    video = tmp_path/'test.mp4'
    video.touch()
    scripts=[]
    monkeypatch.setenv('DAILY_EGO_SPACE','test-daily')
    monkeypatch.setattr(sys,'argv',['ego_xhs_draft.py','--video',str(video),
                                    '--title','测试','--draft'])
    monkeypatch.setattr(ego_xhs_draft,'run_round',scripts.append)
    ego_xhs_draft.main()
    assert len(scripts)==1
    assert 'test-daily' in scripts[0]
    assert scripts[0].index('小红书未登录') < scripts[0].index('page.setInputFiles')
    assert '暂存离开|存草稿' in scripts[0]


@pytest.mark.parametrize('scenario', ['success', 'timeout', 'invalid', 'duplicate', 'draft'])
def test_xhs_submit_once(tmp_path, scenario):
    """Run the actual Ego round against an offline page double."""
    script = Path(ego_daily.__file__).with_name('ego_xhs_draft.mjs').read_text()
    receipt = tmp_path/'receipt.json'
    payload = dict(title='测试', desc='正文', tags='科普', mode='draft' if scenario=='draft' else 'publish',
                   video='fixture.mp4', receipt=str(receipt), space='test', page='p1')
    if scenario == 'duplicate':
        receipt.write_text('{"status":"pending"}')
    harness = """
const calls=[];
const location = {origin:'https://creator.xiaohongshu.com',pathname:'/publish/publish'};
const title = {value:''};
const editor = {innerText:'',setAttribute(){}};
const button = {innerText:draft.mode==='draft'?'暂存离开':'发布',offsetWidth:10,getAttribute:()=>null};
const document = {
 body:{innerText:'上传成功'},
 querySelectorAll:sel=>sel==='button'?[button]:[{}],
 querySelector:sel=>sel.startsWith('input[placeholder')?title:
    sel.startsWith('p[')?{closest:()=>editor}:editor
};
const stub={
 cdp:async(method,opts)=>{
   if(method==='Target.getTargetInfo')return {targetInfo:{browserContextId:'test'}};
   if(method!=='Browser.setPermission'||opts.setting!=='denied'||opts.permission.name!=='geolocation')
     throw Error('unexpected permission');
 },
 goto:async()=>{},snapshot:async()=> 'button [ref=27, loc=role:button[name="暂存离开"]]\\nbutton [ref=28, loc=role:button[name="发布"]]',setInputFiles:async()=>{},
 evaluate:async(fn,arg)=>fn(arg),
 waitForFunction:async fn=>{if(!fn())throw Error('timeout')},
 fill:async(sel,t)=>{title.value=scenario==='invalid'?'错误':t},
 keyboard:{insertText:async text=>{editor.innerText=text}},
 click:async sel=>{
   if(!sel.startsWith('@'))return;
   calls.push(sel);
   if(scenario==='success')location.pathname='/publish/success';
   if(scenario==='draft')document.body.innerText='保存成功';
 }
};
const useTaskSpace=async()=>({page:()=>stub});
try {
"""
    result = subprocess.run(['node','--input-type=module'], text=True, capture_output=True,
        input=f'const draft={json.dumps(payload)}, scenario={json.dumps(scenario)};'+harness+script+
        "\n} catch(e){console.error(e.message)} console.log(JSON.stringify(calls));")
    assert result.returncode == 0, result.stderr
    clicks = json.loads(result.stdout.splitlines()[-1])
    expected = {'success':['@28'], 'timeout':['@28'],
                'draft':['@27']}
    assert clicks == expected.get(scenario, []), result.stderr
    status = json.loads(receipt.read_text())['status'] if receipt.exists() else None
    assert status == {'success':'submitted','timeout':'pending','duplicate':'pending'}.get(scenario)
