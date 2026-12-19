const task=await useTaskSpace(post.space);
const page=task.page(post.page);
const base='https://creator.douyin.com/creator-micro';
const {targetInfo}=await page.cdp('Target.getTargetInfo');
await page.cdp('Browser.setPermission',{permission:{name:'geolocation'},setting:'denied',
  origin:'https://creator.douyin.com',browserContextId:targetInfo.browserContextId});
await page.goto(base+'/home');
await page.waitForFunction(()=>/抖音号|扫码登录/.test(document.body.innerText),undefined,{timeout:25000});
if(!await page.evaluate(id=>location.origin==='https://creator.douyin.com' &&
  document.body.innerText.match(/抖音号[：:]\s*(\S+)/)?.[1]===id,post.account))
  throw Error('共享抖音账号不匹配或未登录，停止上传');
await page.goto(base+'/content/manage');
await page.waitForFunction(()=>/作品\s*\(0\)|编辑作品/.test(document.body.innerText),undefined,{timeout:25000});
if(await page.evaluate(({title,date})=>{
  const [,m,d]=date.split('.').map(Number);
  return document.body.innerText.split('\n').some(s=>s.includes(title)||
    (/AI\s*快讯/i.test(s)&&(s.includes(m+'月'+d+'日')||s.includes(m+'.'+d))));
},post)) throw Error('作品列表已有当期快讯，停止上传');
await page.goto(base+'/content/upload');
const file='input[type=file][accept*="video/mp4"]';
await page.waitForSelector(file,{state:'attached',timeout:30000});
await page.snapshot();
if(!await page.evaluate(sel=>location.origin==='https://creator.douyin.com' &&
  location.pathname==='/creator-micro/content/upload' &&
  document.querySelectorAll(sel).length===1,file)) throw Error('上传入口异常');
await page.setInputFiles(file,[post.video]);
await page.waitForFunction(()=>location.pathname==='/creator-micro/content/post/video' &&
  !!document.querySelector('input[placeholder*="填写作品标题"]'),undefined,{timeout:60000});
await page.waitForFunction(()=>document.body.innerText.includes('重新上传')&&document.querySelector('video')?.duration>0,undefined,{timeout:600000});
await page.snapshot();
const title='input[placeholder*="填写作品标题"]',editor='[contenteditable=true].zone-container';
if(!await page.evaluate(({title,editor})=>document.querySelector(title)?.value===''&&document.querySelector(editor)?.innerText.replace(/[\s\u200b]/g,'')==='',{title,editor}))throw Error('表单非空');
await page.fill(title,post.title);
await page.click(editor);
await page.keyboard.insertText(post.text);
await page.click('text="请选择自主声明"');
await page.waitForFunction(()=>document.body.innerText.includes('请选择声明类型'));
await page.snapshot();
await page.click('text="内容由AI生成"');
await page.click('loc=role:button[name="确定"]');
await page.waitForFunction(()=>!document.body.innerText.includes("请选择声明类型")&&document.body.innerText.includes("内容由AI生成"));
await page.waitForFunction(()=>document.body.innerText.includes('作者声明：内容由AI生成'));
const fs=await import('node:fs/promises');
await page.snapshot();
if(!await page.evaluate(post=>{
 const clean=s=>s.replace(/[\s\u200b]/g,'');
 const checked=[...document.querySelectorAll("input:checked")].map(e=>e.closest('label')?.innerText.trim());
 return location.origin==='https://creator.douyin.com'&&location.pathname==='/creator-micro/content/post/video'&&
 document.querySelector('input[placeholder*="填写作品标题"]').value===post.title&&
 clean(document.querySelector('.zone-container').innerText)===clean(post.text)&&
 ['公开','立即发布','不同时发布'].every(x=>checked.includes(x))&&
 document.body.innerText.includes('作者声明：内容由AI生成')&&
 !/上传失败|发布失败|安全验证/.test(document.body.innerText)&&
 [...document.querySelectorAll('button')].filter(b=>b.innerText==='发布'&&!b.disabled).length===1;
},post))throw Error('发布前校验未通过');
const record=status=>JSON.stringify({status,title:post.title,date:post.date,digest:post.digest,time:new Date().toISOString()});
await fs.mkdir((await import('node:path')).dirname(post.receipt),{recursive:true});
await fs.writeFile(post.receipt,record('pending'),{flag:'wx',mode:0o600});
await page.click('loc=role:button[name="发布"]');
await page.waitForFunction(()=>location.pathname==='/creator-micro/content/manage'||document.body.innerText.includes('接收短信验证码'),undefined,{timeout:90000});
if(await page.evaluate(()=>document.body.innerText.includes('接收短信验证码'))){
 await task.handOff();
 throw Error('抖音需本人短信验证，禁止重复投稿');
}
// The redirect may initially display a cached list. Only refresh the read-only manager.
if(await page.evaluate(()=>location.origin==='https://creator.douyin.com' &&
   location.pathname==='/creator-micro/content/manage')) await page.reload();
await page.waitForFunction(title=>location.origin==='https://creator.douyin.com'&&location.pathname==='/creator-micro/content/manage'&&document.body.innerText.includes(title),post.title,{timeout:30000});
await fs.writeFile(post.receipt+'.tmp',record('submitted'));
await fs.rename(post.receipt+'.tmp',post.receipt);
console.log('已在抖音作品管理核对标题');
