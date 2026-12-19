const task = await useTaskSpace(draft.space);
const page = task.page(draft.page);
// Publishing does not need location. Scope this permission to the current Ego round.
const {targetInfo} = await page.cdp('Target.getTargetInfo');
await page.cdp('Browser.setPermission', {
  permission:{name:'geolocation'},setting:'denied',
  origin:'https://creator.xiaohongshu.com',browserContextId:targetInfo.browserContextId
});
await page.goto('https://creator.xiaohongshu.com/publish/publish?target=video');
await page.waitForFunction(() => location.pathname.includes('/login') ||
  !!document.querySelector('input[type=file]:is([accept*="video"],[accept*="mp4"])'), undefined, {timeout:30000});
if (await page.evaluate(() => location.pathname.includes('/login'))) {
  throw Error('共享 Ego Lite 小红书未登录，未上传');
}
const selector = 'input[type=file]:is([accept*="video"],[accept*="mp4"])';
if (!await page.evaluate(sel => location.origin === 'https://creator.xiaohongshu.com' &&
    location.pathname.startsWith('/publish/') && document.querySelectorAll(sel).length === 1,selector)) {
  throw Error('无法确认创作页，未上传');
}
await page.setInputFiles(selector,[draft.video]);
await page.waitForFunction(() => document.querySelector('input[placeholder*="填写标题"]') &&
  document.querySelector('p[data-placeholder*="输入正文描述"]') &&
  /上传成功|重新上传|编辑封面/.test(document.body.innerText), undefined,{timeout:600000});
const titleSelector = 'input[placeholder*="填写标题"]';
const editor = 'p[data-placeholder*="输入正文描述"]';
const tags = draft.tags.split(',').filter(Boolean).map(t=>'#'+t).join(' ');
const text = [draft.desc,tags].filter(Boolean).join('\n');
if (Array.from(text).length > 1000) throw Error('正文与标签超过 1000 字');
await page.snapshot();
await page.evaluate(({titleSelector,editor})=>{
  const el=document.querySelector(titleSelector);
  const body=document.querySelector(editor)?.closest('[contenteditable=true]');
  if(!body || body.innerText.trim() || el.value) throw Error('表单非空或编辑器不可用');
  body.setAttribute('data-ego-xhs-editor','active');
},{titleSelector,editor});
await page.fill(titleSelector,draft.title);
if (text) {
  await page.click('[data-ego-xhs-editor=active]');
  await page.keyboard.insertText(text);
}
const publish = draft.mode === 'publish';
const check = ({title,text,publish})=>{
  const clean = s => s.replace(/\s+/g,' ').trim();
  const editor = document.querySelector('[data-ego-xhs-editor=active]');
  if(location.origin!=='https://creator.xiaohongshu.com' ||
     !location.pathname.startsWith('/publish/') ||
     document.querySelector('input[placeholder*="填写标题"]')?.value!==title ||
     !editor || clean(editor.innerText)!==clean(text) ||
     /上传失败|上传中|安全验证|验证码|发布失败/.test(document.body.innerText)) return false;
  return true;
};
const expected={title:draft.title,text,publish};
async function resolveSubmit(wantPublish){
  if(!await page.evaluate(check,expected)) throw Error('表单校验未通过，未提交');
  // The creator toolbar may live outside the main document's querySelectorAll.
  const snapshot=await page.snapshot({scope:'full_page'});
  const candidates=snapshot.split('\n').filter(line=>!line.includes('disabled'))
    .map(line=>line.match(/^\s*button \[ref=(\d+), loc=role:button\[name="(发布|暂存离开|存草稿)"\]/))
    .filter(m=>m && (m[2]==='发布')===wantPublish);
  if(candidates.length!==1) throw Error('无法唯一确认可用提交按钮，未提交');
  return '@'+candidates[0][1];
}
const target = await resolveSubmit(draft.mode==='prepare'||publish);
if(draft.mode==='prepare'){
  console.log('表单已就绪，未提交');
  await task.handOff();
} else if(publish){
  const fs = await import('node:fs/promises');
  const record = status => JSON.stringify({status,title:draft.title,time:new Date().toISOString()});
  await fs.writeFile(draft.receipt,record('pending'),{flag:'wx',mode:0o600});
  if(!await page.evaluate(check,expected)) throw Error('页面已变化，请人工核查');
  await page.click(target);
  await page.waitForFunction(()=>location.origin==='https://creator.xiaohongshu.com' &&
    /^\/publish\/success\/?$/.test(location.pathname),undefined,{timeout:60000});
  await fs.writeFile(draft.receipt+'.tmp',record('submitted'));
  await fs.rename(draft.receipt+'.tmp',draft.receipt);
  console.log('小红书已进入发布成功页');
} else {
  await page.click(target);
  await page.waitForFunction(()=>/保存成功|草稿保存失败/.test(document.body.innerText),undefined,{timeout:20000});
  if(await page.evaluate(()=>/草稿保存失败/.test(document.body.innerText))) throw Error('草稿保存失败');
  console.log('草稿保存成功，未发布');
}
