// Each tab owns an unprivileged view. Popups inherit the opener's browsing session.
// Independent pages and previews have isolated storage. GitHub uses its own profile.
// 主要引用方包括 `bridge-v2.cjs`。
const {WebContentsView,session:electronSession}=require('electron');
const crypto=require('node:crypto');
const githubPartition='persist:modot-github-web';
function githubUrl(value,resource=false) {
  try {
    const url=new URL(value);
    if(url.protocol!=='https:'||url.port||url.username||url.password)return null;
    if(url.hostname==='github.com'||resource&&(
      url.hostname==='github.githubassets.com'||url.hostname.endsWith('.githubusercontent.com')||
      url.hostname==='githubusercontent.com'||url.hostname==='api.github.com'))return url;
  } catch {}
  return null;
}
function githubPage(value) {
  const url=githubUrl(value);
  const match=url?.pathname.match(/^\/([A-Za-z0-9-]{1,39}\/[A-Za-z0-9_.-]{1,100})\/pull\/([1-9][0-9]{0,11})(?:\/(files|checks|commits))?\/?$/);
  if(!match)return null;
  const [,repository,number,section]=match;
  const check=url.searchParams.get('check_run_id');
  const checkId=section==='checks'&&/^[1-9][0-9]{0,17}$/.test(check||'')?check:null;
  const safeUrl='https://github.com/'+repository+'/pull/'+number+(section?'/'+section:'')+(checkId?'?check_run_id='+checkId:'');
  return {repository,number:Number(number),section:section||'conversation',checkId,url:safeUrl};
}
const signInPage=value=>/^\/(login|logout|session|sessions|settings|account|accounts|signup|two-factor|orgs\/[^/]+\/sso)(?:\/|$)/i.test(githubUrl(value)?.pathname||'');
module.exports=function browserController({getWindow,record,displayLanguage,macDesktopHost=null,publishGitHub=()=>{},onAgentTabOpened=()=>{}}){
  const tabs=new Map();
  let clearingGitHub=false;
  let host=null,visible=null;
  const monitor=require('./browser-monitor.cjs')({displayLanguage,macDesktopHost,isOnScreen:tab=>visible===tab});
  const log=(tab,value)=>{
    if(tab.github)value={operation:value.operation,id:tab.id,url:githubPage(value.url)?.url||'https://github.com/'};
    try{record(value);}catch{tab.notice='浏览操作记录未保存，请核对磁盘空间；未报告引用已留痕';}
  };
  function publish(tab) {
    if(!tab.github)return null;
    const wc=tab.view.webContents;
    const data={...tab.github,id:tab.id,version:tab.version,active:tab.active&&!tab.blocked,
      page:tab.navigating||tab.needsUser||tab.failedUrl||tab.httpStatus>=400?null:githubPage(wc.getURL()),
      status:tab.needsUser||signInPage(wc.getURL())?'needs-user':tab.navigating?'loading':tab.failedUrl||tab.httpStatus>=400?'unavailable':'ready',
      ...(tab.receipt?{receipt:tab.receipt}:{})};
    const fingerprint=JSON.stringify(data);
    if(fingerprint!==tab.published||Date.now()-tab.publishTime>=2000){
      if(publishGitHub(tab.id,{...data,updatedAt:Date.now()})===false)return null;
      tab.published=fingerprint;tab.publishTime=Date.now();
    }
    return data;
  }
  const snapshot=tab=>{
    const {view,id,notice,preview}=tab,wc=view.webContents;
    return {open:true,id,url:tab.failedUrl||wc.getURL(),title:wc.getTitle(),loading:wc.isLoading(),
      canBack:wc.navigationHistory.canGoBack(),canForward:wc.navigationHistory.canGoForward(),
      loadFailed:!!tab.failedUrl,notice,previewId:preview?.id};
  };
  function detach() {
    if(host&&!host.isDestroyed()){
      host.webContents.removeListener('did-start-navigation',closeAll);
      host.webContents.removeListener('render-process-gone',closeAll);
      host.removeListener('closed',closeAll);
    }
    host=null;
  }
  function closeAll() {
    for(const id of tabs.keys())close(id);
    detach();
  }
  function close(id){
    const old=tabs.get(id);
    if(!old)return {open:false};
    monitor.stop(old);
    tabs.delete(id);
    if(visible===old)visible=null;
    clearInterval(old.timer);
    if(old.github)publishGitHub(id,null);
    // 网页自己调用 window.close() 时 WebContents 已被释放，只需回收标签和视图。
    const wc=old.view.webContents;
    if(wc&&!wc.isDestroyed()&&wc.debugger.isAttached())wc.debugger.detach();
    if(host&&!host.isDestroyed())host.contentView.removeChildView(old.view);
    if(wc&&!wc.isDestroyed())wc.close({waitForBeforeUnload:false});
    if(!old.github&&![...tabs.values()].some(tab=>tab.session===old.session))old.session.clearStorageData().catch(()=>{});
    if(!tabs.size)detach();
    return {open:false};
  }
  function allowed(value,preview,resource=false,github=false){
    if(github)return !!githubUrl(value,resource);
    try{const u=new URL(value);if(u.username||u.password)return false;
      if(preview){const source=new URL(preview.url);return u.hostname===source.hostname&&u.port===source.port&&(u.protocol===source.protocol||resource&&u.protocol==='ws:'&&source.protocol==='http:');}
      return ['http:','https:'].includes(u.protocol)||resource&&['ws:','wss:'].includes(u.protocol);
    }catch{return false;}
  }
  function load(tab,url,actor='human'){
    const wc=tab.view.webContents;
    tab.failedUrl=undefined;
    tab.notice='';
    tab.pendingNavActor=actor||'human';
    const complete=wc.loadURL(url).catch(error=>{
      if(wc.isDestroyed()||error.code==='ERR_ABORTED'||error.errno===-3)return;
      tab.failedUrl=url;
      tab.notice=tab.github?'GitHub 页面未能加载，请重试。':'页面加载失败：'+error.message;
      tab.navigating=false;
      publish(tab);
    });
    if(actor!=='agent')return complete;
    // 只等待主文档可用。资源下载可以继续，页面导航失败仍由原加载回执报告。
    let ready;
    const documentReady=new Promise(resolve=>{ready=resolve;wc.once('dom-ready',ready);});
    return Promise.race([documentReady,complete]).finally(()=>wc.removeListener('dom-ready',ready));
  }
  function tabInfo(tab) {
    const wc=tab.view.webContents;
    const url=tab.failedUrl||wc.getURL()||tab.initialUrl;
    return {conversationId:tab.ownerConversationId,tabId:tab.id,targetId:'tab:'+tab.id,
      url,title:wc.getTitle()||url,loading:wc.isLoading(),loadFailed:!!tab.failedUrl};
  }
  function openPopup(parent,details) {
    const {url}=details;
    if(parent.github||parent.preview||parent.blocked||!(url==='about:blank'||allowed(url))){
      parent.notice='新窗口的目标地址超出当前浏览范围，未打开。';
      return {action:'deny'};
    }
    const action=parent.action;
    return {action:'allow',outlivesOpener:true,createWindow:options=>{
      // 采用 Electron 交给我们的原生子页，避免重发一次请求或把表单提交变成 GET。
      const view=new WebContentsView(options);
      const tab=attachTab(host,view,{conversationId:parent.ownerConversationId});
      const wc=view.webContents;
      tab.initialUrl=url;
      tab.pendingNavActor=action?'agent':'human';
      action?.push(tab);
      log(tab,{operation:'open',id:tab.id,openerId:parent.id,url,actor:tab.pendingNavActor});
      onAgentTabOpened(tabInfo(tab));
      wc.once('dom-ready',()=>onAgentTabOpened({...tabInfo(tab),updateOnly:true}));
      wc.once('destroyed',()=>{
        if(!tabs.has(tab.id))return;
        close(tab.id);
        onAgentTabOpened({conversationId:tab.ownerConversationId,tabId:tab.id,closed:true});
      });
      return wc;
    }};
  }
  // 独立打开的网页各用一份存储。网页自己创建的子页沿用 Chromium 的原始请求和会话。
  function attachTab(win,view,{preview,lookupPreview,github,conversationId}) {
      const permits=(url,resource=false)=>allowed(url,preview,resource,github);
      const wc=view.webContents,session=wc.session;
      const value={id:crypto.randomUUID(),view,session,preview,lookupPreview,github,notice:'',timer:null,blocked:false,
        ownerConversationId:conversationId||null,active:false,version:0,navigating:!!github,httpStatus:0};
      // 尚未在侧栏露面的后台页也要有可绘制的视口。之后由面板接管尺寸。
      view.setBounds({x:0,y:0,width:960,height:600});
      tabs.set(value.id,value);
      view.setVisible(false);win.contentView.addChildView(view);
      wc.setWebRTCIPHandlingPolicy('disable_non_proxied_udp');
      session.setPermissionRequestHandler((_wc,_permission,callback)=>callback(false));
      session.setPermissionCheckHandler(()=>false);
      const blockDownload=(event,_item,source)=>{
        if(source!==wc)return;
        event.preventDefault();value.notice='此网页下载未保存。已核验本地应用请使用“打开隔离预览”另存下载。';
        log(value,{operation:'download-blocked',id:value.id,url:wc.getURL()});
      };
      session.on('will-download',blockDownload);
      wc.once('destroyed',()=>session.removeListener('will-download',blockDownload));
      session.webRequest.onBeforeRequest((details,callback)=>{
        const resource=details.resourceType!=='mainFrame';
        if(resource&&(details.url.startsWith('data:')||details.url.startsWith('blob:')))return callback({cancel:false});
        if(!permits(details.url,resource))return callback({cancel:true});
        if(!lookupPreview)return callback({cancel:false});
        lookupPreview(true).then(app=>callback({cancel:app.state!=='ready'||new URL(app.url).origin!==new URL(preview.url).origin}),()=>callback({cancel:true}));
      });
      wc.setWindowOpenHandler(details=>openPopup(value,details));
      for(const event of ['will-navigate','will-redirect'])wc.on(event,(event,url)=>{
        if(!permits(url)){
          event.preventDefault();value.notice=github?'此跳转需要在系统浏览器中完成。':'目标地址超出当前浏览范围，未导航';
          if(github){value.needsUser=true;publish(value);}
        }
      });
      wc.on('will-attach-webview',event=>event.preventDefault());
      wc.on('did-start-navigation',(_event,_url,inPage,main)=>{
        if(github&&main&&!inPage){
          value.version++;value.navigating=true;value.receipt=null;value.needsUser=false;publish(value);
        }
      });
      wc.on('did-navigate',(_event,url,status)=>{
        value.pointerReady=false;
        if(value.failedUrl)value.notice='';
        value.failedUrl=undefined;
        value.httpStatus=status;value.navigating=false;publish(value);
        value.location=github?JSON.stringify([githubPage(url),signInPage(url)]):undefined;
        const navActor=value.pendingNavActor||'human';
        value.pendingNavActor=null;
        log(value,{operation:'navigate',id:value.id,url,actor:navActor});
      });
      wc.on('did-navigate-in-page',(_event,url,main)=>{
        if(!github||!main)return;
        const location=JSON.stringify([githubPage(url),signInPage(url)]);
        if(location!==value.location){
          value.location=location;value.version++;value.receipt=null;publish(value);
        }
      });
      wc.on('did-fail-load',(_event,code,description,url,isMain)=>{
        if(isMain&&code!==-3&&permits(url)){
          value.failedUrl=url;
          value.notice=github?'GitHub 页面未能加载，请重试。':'页面加载失败：'+description;
          value.navigating=false;publish(value);
        }
      });
      wc.on('render-process-gone',()=>{monitor.stop(value);value.notice='网页进程已退出；可显式重新打开';value.blocked=true;view.setVisible(false);publish(value);});
      if(lookupPreview){
        const blockPreview=notice=>{
          if(!tabs.has(value.id))return;
          monitor.stop(value);
          value.blocked=true;
          value.notice=notice;
          view.setVisible(false);
          wc.stop();
        };
        value.timer=setInterval(async()=>{
          try{if((await lookupPreview(true)).state!=='ready')blockPreview('本地预览已失效，页面已停止');}
          catch{blockPreview('预览授权已变化，页面已停止');}
        },2000);
        value.timer.unref();
      }
      return value;
  }
  async function command(body,{lookupPreview}={}){
    if(!body||typeof body.operation!=='string')throw Error('浏览器操作无效');
    const win=getWindow();if(!win||win.isDestroyed())throw Error('主窗口已关闭');
    if(body.operation==='github-clear'){
      if(clearingGitHub)throw Error('正在清除 GitHub 网页登录。');
      clearingGitHub=true;
      try {
        for(const tab of tabs.values())if(tab.github)close(tab.id);
        const profile=electronSession.fromPartition(githubPartition);
        await profile.clearStorageData();
        await profile.clearCache();
        return {open:false};
      } finally {clearingGitHub=false;}
    }
    if(body.operation==='open'){
      let preview=null;
      if(lookupPreview){
        const owner=win.webContents;
        let navigated=false;
        const invalidate=()=>{navigated=true;};
        owner.once('did-start-navigation',invalidate);
        owner.once('render-process-gone',invalidate);
        try{preview=await lookupPreview();}
        finally{
          if(!owner.isDestroyed()){
            owner.removeListener('did-start-navigation',invalidate);
            owner.removeListener('render-process-gone',invalidate);
          }
        }
        if(navigated||win.isDestroyed()||getWindow()!==win)throw Error('主窗口已变化，请重新打开预览');
        if(preview.state!=='ready')throw Error('所选预览未就绪');
      }
      let github=null;
      if(body.github){
        const {owner,pluginId,pluginRevision}=body.github;
        if(clearingGitHub||preview||typeof owner!=='string'||!/^[A-Za-z0-9_-]{0,100}$/.test(owner)||
          typeof pluginId!=='string'||!/^[A-Za-z0-9._-]{1,160}$/.test(pluginId)||!Number.isSafeInteger(pluginRevision)||pluginRevision<1)
          throw Error('GitHub 工作间身份已变化，请重新打开。');
        github={owner,pluginId,pluginRevision};
      }
      const target=preview?.url||body.url;
      const permits=(url,resource=false)=>allowed(url,preview,resource,github);
      if(!permits(target))throw Error(github?'GitHub 工作间支持 github.com 的 HTTPS 地址。':'请输入有效的 HTTP 或 HTTPS 网页地址');
      if(host&&host!==win)closeAll();
      if(body.id)close(body.id);
      if(!host){
        host=win;
        win.once('closed',closeAll);
        win.webContents.once('did-start-navigation',closeAll);
        win.webContents.once('render-process-gone',closeAll);
      }
      const view=new WebContentsView({webPreferences:{partition:github?githubPartition:'browser-'+crypto.randomUUID(),sandbox:true,
        contextIsolation:true,nodeIntegration:false,nodeIntegrationInSubFrames:false,nodeIntegrationInWorker:false,
        webSecurity:true,webviewTag:false,allowRunningInsecureContent:false,safeDialogs:true,
        safeDialogsMessage:'阻止此页面继续弹出确认框',disableDialogs:false,backgroundThrottling:false}});
      const value=attachTab(win,view,{preview,lookupPreview,github,conversationId:body.conversationId});
      // Navigation errors are visible state, not an exception which discards
      // the page's address and user's draft.
      if(!body.deferLoad)void load(value,target,body.actor||'human');
      log(value,{operation:'open',id:value.id,url:target,previewId:preview?.id,actor:body.actor||'human'});
      return snapshot(value);
    }
    if(body.operation==='close')return close(body.id);
    if(body.operation==='clear-focus')return cdpFocus(null,{clear:true,monitorRun:body.monitorRun});
    const value=tabs.get(body.id);
    // 子页可以自行关闭，侧栏已发出的布局通知仍可能在路上。此时视图已不存在。
    if(!value&&body.operation==='bounds')return {open:false};
    if(!value||host!==win)throw Error('浏览器实例已变化，请重新打开');
    const wc=value.view.webContents;
    if(body.operation==='github-capture'){
      const state=publish(value);
      return state?.active&&state.owner===body.owner?{id:value.id,version:state.version}:null;
    }
    if(body.operation==='github-authority'){
      const {owner,pluginId,pluginRevision}=body;
      if(!value.github||value.github.owner!==owner||value.github.pluginId!==pluginId||
        !Number.isSafeInteger(pluginRevision)||pluginRevision<value.github.pluginRevision)
        throw Error('GitHub 连接身份已变化。');
      value.github.pluginRevision=pluginRevision;
      publish(value);
      return snapshot(value);
    }
    if(body.operation==='github-navigate'){
      const current=publish(value),target=githubPage(body.url);
      if(!current?.active||current.owner!==body.owner||current.version!==body.version||!current.page||
        !target||target.url!==body.url||!['files','checks'].includes(target.section)||
        target.repository.toLowerCase()!==current.page.repository.toLowerCase()||target.number!==current.page.number)
        return {outcome:'stale'};
      await load(value,target.url);
      if(!tabs.has(value.id)||!value.active)return {outcome:'stale'};
      if(value.needsUser||signInPage(wc.getURL()))return {outcome:'needs-user'};
      if(value.version!==body.version+1)return {outcome:'stale'};
      if(value.failedUrl||value.httpStatus!==200||githubPage(wc.getURL())?.url!==target.url)return {outcome:'missing'};
      // Verify the site's active section or selected check, returning no DOM text.
      const selected=await wc.executeJavaScript(`((target)=>{
        const pathMatches=link=>link?.pathname===new URL(target.url).pathname;
        if(target.checkId)return [...document.querySelectorAll('#js-selected-check-run a')].some(link=>
          link.pathname.endsWith('/job/'+target.checkId)||(pathMatches(link)&&new URL(link.href).searchParams.get('check_run_id')===target.checkId));
        return [...document.querySelectorAll('a[aria-current="page"]')].some(pathMatches);
      })(${JSON.stringify(target)})`).catch(()=>false);
      if(!tabs.has(value.id)||!value.active||value.version!==body.version+1||githubPage(wc.getURL())?.url!==target.url)
        return {outcome:'stale'};
      if(selected!==true)return {outcome:'missing'};
      value.receipt={id:body.requestId,url:target.url,version:value.version};
      if(!publish(value))return {outcome:'missing'};
      return {outcome:'opened'};
    }
    if(body.operation==='bounds'){
      const {x,y,width,height}=body;
      if(![x,y,width,height].every(n=>Number.isFinite(n)&&n>=0&&n<=20000))throw Error('浏览器区域无效');
      // BrowserPane reports CSS pixels. Electron child views are positioned in window DIPs.
      const zoom=win.webContents.getZoomFactor(),size=win.getContentBounds();
      const left=Math.min(size.width,Math.round(x*zoom)),top=Math.min(size.height,Math.round(y*zoom));
      const right=Math.min(size.width,Math.round((x+width)*zoom)),bottom=Math.min(size.height,Math.round((y+height)*zoom));
      // 收起侧栏会传 0×0。隐藏即可，保留原视口和指针坐标，避免后台页重排。
      if(right>left&&bottom>top)value.view.setBounds({x:left,y:top,width:right-left,height:bottom-top});
      const show=!!body.visible&&right>left&&bottom>top&&!value.blocked;
      // 独立绘制期间仍记录侧栏最终选中的标签，交还主窗时再应用它的显隐状态。
      if(show){
        if(visible&&visible!==value&&!monitor.renders(visible))visible.view.setVisible(false);
        visible=value;
      }else if(visible===value)visible=null;
      if(!monitor.renders(value))value.view.setVisible(show);
      value.active=body.active===true;
      monitor.sync();
      publish(value);
      return snapshot(value);
    }
    if(body.operation==='navigate'){
      if(!allowed(body.url,value.preview,false,value.github))throw Error(value.github?'请在系统浏览器中打开站外地址。':'地址超出当前浏览范围');
      await load(value,body.url);
    }else if(body.operation==='back'){if(wc.navigationHistory.canGoBack())wc.navigationHistory.goBack();}
    else if(body.operation==='forward'){if(wc.navigationHistory.canGoForward())wc.navigationHistory.goForward();}
    else if(body.operation==='refresh'){
      // Failed navigation can leave Chromium on the previously committed URL.
      if(value.failedUrl)await load(value,value.failedUrl);
      else{value.notice='';wc.reload();}
    }
    else if(body.operation==='quote'){
      if(value.failedUrl)throw Error('当前页面未加载，请重试后再引用');
      if(value.preview&&value.lookupPreview){const app=await value.lookupPreview(true);if(app.state!=='ready')throw Error('页面来源已失效，未生成引用');}
      if(value.github&&signInPage(wc.getURL()))throw Error('登录和账号管理页面不能引用。');
      const version=value.version;
      const quote=await wc.executeJavaScript(`(()=>{const selected=String(window.getSelection()||'');const text=selected||(${value.github?'""':"document.body?.innerText||''"});return {url:location.href,title:document.title,text:text.slice(0,12000),selection:!!selected,complete:text.length<=12000};})()`);
      if(!tabs.has(value.id)||version!==value.version||!allowed(quote.url,value.preview,false,value.github))throw Error('页面已经变化，未生成引用');
      if(value.github){
        if(!quote.selection)throw Error('请先在网页中选中要引用的文字。');
        const url=githubUrl(quote.url);
        if(signInPage(quote.url))throw Error('登录和账号管理页面不能引用。');
        quote.url=githubPage(quote.url)?.url||url.origin+url.pathname;
      }
      const evidence={...quote,at:new Date().toISOString(),browserId:value.id,previewId:value.preview?.id,previewRevision:value.preview?.revision};
      if(value.github)log(value,{operation:'quote',url:evidence.url});
      else record({operation:'quote',...evidence});
      return evidence;
    }else if(body.operation!=='state')throw Error('没有此浏览器操作');
    return snapshot(value);
  }
  // ─────────────────── 内置浏览器 CDP 零干扰操控（不抢主桌面键鼠/焦点） ───────────────────
  let cdpSnapSeq=0;
  function ensureDebugger(wc){
    if(wc.isDestroyed())throw Error('内置浏览器标签页已关闭');
    if(!wc.debugger.isAttached())wc.debugger.attach('1.3');
    return wc.debugger;
  }
  function cdpKeyDef(name){
    const k=String(name||'').trim();
    const low=k.toLowerCase();
    const special={
      enter:{key:'Enter',code:'Enter',keyCode:13},return:{key:'Enter',code:'Enter',keyCode:13},
      esc:{key:'Escape',code:'Escape',keyCode:27},escape:{key:'Escape',code:'Escape',keyCode:27},
      tab:{key:'Tab',code:'Tab',keyCode:9},backspace:{key:'Backspace',code:'Backspace',keyCode:8},
      delete:{key:'Delete',code:'Delete',keyCode:46},del:{key:'Delete',code:'Delete',keyCode:46},
      space:{key:' ',code:'Space',keyCode:32},
      up:{key:'ArrowUp',code:'ArrowUp',keyCode:38},down:{key:'ArrowDown',code:'ArrowDown',keyCode:40},
      left:{key:'ArrowLeft',code:'ArrowLeft',keyCode:37},right:{key:'ArrowRight',code:'ArrowRight',keyCode:39},
      home:{key:'Home',code:'Home',keyCode:36},end:{key:'End',code:'End',keyCode:35},
      pageup:{key:'PageUp',code:'PageUp',keyCode:33},pagedown:{key:'PageDown',code:'PageDown',keyCode:34},
    };
    if(special[low])return special[low];
    if(k.length===1){
      const upper=k.toUpperCase();
      return {key:k,code:/^[A-Z]$/.test(upper)?'Key'+upper:/^[0-9]$/.test(upper)?'Digit'+upper:'',keyCode:upper.charCodeAt(0)};
    }
    return {key:k,code:k,keyCode:0};
  }
  // ─────────────────── 内置页 Modot 独立模拟焦点（Shadow DOM，不吃点击/不抢焦点/不进截屏） ───────────────────
  async function setTabFocusOverlay(tab,spec={}){
    if(!tab||tab.view.webContents.isDestroyed())return {ok:false,errorCode:'window_closed'};
    const wc=tab.view.webContents;
    if(spec.clear){
      await wc.mainFrame.executeJavaScript(`(()=>{const r=document.getElementById('__modot_sim_focus_root');if(r)r.remove();if(window.__modotFocusCleanup){try{window.__modotFocusCleanup();}catch{}window.__modotFocusCleanup=null;}return true;})()`).catch(()=>{});
      return {ok:true,cleared:true,overlayVisibility:'cleared'};
    }
    const payload={
      stage:String(spec.stage||'observing')==='executed'?'acted':String(spec.stage||'observing'),
      label:String(spec.label||''),
      locale:String(spec.locale||process.env.MODOT_UI_LOCALE||'zh-CN'),
      elementId:spec.elementId?String(spec.elementId):'',
      bounds:Array.isArray(spec.bounds)&&spec.bounds.length===4?spec.bounds:(Array.isArray(spec.elementBounds)&&spec.elementBounds.length===4?spec.elementBounds:null),
      pointerXY:Array.isArray(spec.pointerXY)&&spec.pointerXY.length===2?spec.pointerXY:null,
      pulse:!!spec.pulse,
    };
    const res=await wc.mainFrame.executeJavaScript(`((p)=>{
      if(window.__modotFocusCleanup){try{window.__modotFocusCleanup();}catch{}window.__modotFocusCleanup=null;}
      let host=document.getElementById('__modot_sim_focus_root');
      if(!host){
        host=document.createElement('div');
        host.id='__modot_sim_focus_root';
        host.style.cssText='position:fixed;inset:0;pointer-events:none !important;z-index:2147483647;user-select:none;overflow:hidden;';
        document.documentElement.appendChild(host);
      }
      host.dataset.stage=p.stage;
      const shadow=host.shadowRoot||host.attachShadow({mode:'open'});
      const isEn=String(p.locale||'').toLowerCase().startsWith('en');
      const accent=p.stage==='verified'?'#14A37F':'#FF7A1A';
      const stageText=isEn
        ?(p.stage==='preparing'?'Preparing':p.stage==='acted'?'Executed':p.stage==='verified'?'Verified':'Inspecting')
        :(p.stage==='preparing'?'准备操作':p.stage==='acted'?'已执行':p.stage==='verified'?'已确认结果':'正在查看');
      const badgeText=p.label?(stageText+' · '+p.label):stageText;
      shadow.innerHTML=\`
        <style>
          :host{all:initial;pointer-events:none !important;}
          .wrap{position:fixed;inset:0;pointer-events:none;}
          .frame{position:fixed;inset:2px;border:2px solid \${accent};border-radius:6px;opacity:0.78;box-sizing:border-box;}
          .frame-pill{position:fixed;top:10px;right:12px;display:inline-flex;align-items:center;gap:6px;padding:4px 10px;border-radius:999px;background:rgba(28,26,34,0.92);color:#fff;font:600 12px/1.3 "Microsoft YaHei UI",system-ui,sans-serif;border:1px solid \${accent};box-shadow:0 4px 12px rgba(0,0,0,0.28);white-space:nowrap;max-width:66vw;overflow:hidden;text-overflow:ellipsis;}
          .dot{width:8px;height:8px;border-radius:999px;background:\${accent};flex:none;}
          .box{position:fixed;border:2px solid \${accent};border-radius:6px;background:rgba(255,122,26,0.09);box-sizing:border-box;transition:all 120ms cubic-bezier(0.2,0,0,1);}
          .cursor{position:fixed;left:0;top:0;transform:translate(-2px,-2px);transition:left 140ms cubic-bezier(0.2,0,0,1),top 140ms cubic-bezier(0.2,0,0,1);display:flex;align-items:flex-start;gap:4px;}
          .cursor svg{width:22px;height:22px;filter:drop-shadow(0 2px 4px rgba(0,0,0,0.45));flex:none;}
          .tag{margin-top:14px;padding:3px 8px;border-radius:999px;background:rgba(28,26,34,0.94);color:#fff;font:600 11px/1.25 "Microsoft YaHei UI",system-ui,sans-serif;border:1px solid \${accent};white-space:nowrap;max-width:240px;overflow:hidden;text-overflow:ellipsis;}
          .pulse{position:fixed;width:28px;height:28px;margin:-14px 0 0 -14px;border-radius:999px;border:2px solid \${accent};animation:mp 460ms ease-out forwards;}
          @keyframes mp{0%{transform:scale(0.35);opacity:0.95;}100%{transform:scale(1.65);opacity:0;}}
        </style>
        <div class="wrap"></div>
      \`;
      const wrap=shadow.querySelector('.wrap');
      const resolveRect=()=>{
        if(p.elementId){
          const el=document.querySelector('[data-modot-el="'+CSS.escape(p.elementId)+'"]');
          if(el){
            const r=el.getBoundingClientRect();
            if(r.width>0||r.height>0)return [Math.round(r.left),Math.round(r.top),Math.round(r.width),Math.round(r.height)];
          }
        }
        return p.bounds;
      };
      const render=()=>{
        wrap.innerHTML='';
        const rect=resolveRect();
        let px=p.pointerXY?Number(p.pointerXY[0]):null;
        let py=p.pointerXY?Number(p.pointerXY[1]):null;
        if(rect&&(px===null||py===null)){
          px=Math.round(rect[0]+rect[2]/2);
          py=Math.round(rect[1]+rect[3]/2);
        }
        if(!rect&&px===null){
          const fr=document.createElement('div');fr.className='frame';
          const pill=document.createElement('div');pill.className='frame-pill';
          pill.innerHTML='<span class="dot"></span><span></span>';
          pill.querySelector('span:last-child').textContent='Modot · '+badgeText;
          wrap.appendChild(fr);wrap.appendChild(pill);
          return {mode:'window',rect:null,pointer:null};
        }
        if(rect){
          const box=document.createElement('div');box.className='box';
          box.style.left=rect[0]+'px';box.style.top=rect[1]+'px';
          box.style.width=Math.max(4,rect[2])+'px';box.style.height=Math.max(4,rect[3])+'px';
          wrap.appendChild(box);
        }
        if(px!==null&&py!==null){
          const cur=document.createElement('div');cur.className='cursor';
          cur.style.left=px+'px';cur.style.top=py+'px';
          cur.innerHTML='<svg viewBox="0 0 24 24" fill="none"><path d="M4 3L19 11.2L12.4 13.1L9.6 19.6L4 3Z" fill="#1C1A22" stroke="#FFFFFF" stroke-width="1.8" stroke-linejoin="round"/><circle cx="17.5" cy="17.5" r="4.5" fill="'+accent+'" stroke="#1C1A22" stroke-width="1.4"/><circle cx="17.5" cy="17.5" r="1.7" fill="#FFFFFF"/></svg><span class="tag"></span>';
          cur.querySelector('.tag').textContent='Modot · '+badgeText;
          wrap.appendChild(cur);
          if(p.pulse){
            const ring=document.createElement('div');ring.className='pulse';
            ring.style.left=px+'px';ring.style.top=py+'px';
            wrap.appendChild(ring);
          }
        }
        return {mode:'target',rect,pointer:px!==null?[px,py]:null};
      };
      const out=render();
      const onMove=()=>{try{render();}catch{}};
      window.addEventListener('scroll',onMove,{passive:true,capture:true});
      window.addEventListener('resize',onMove,{passive:true});
      window.__modotFocusCleanup=()=>{
        window.removeEventListener('scroll',onMove,true);
        window.removeEventListener('resize',onMove);
      };
      return {ok:true,mode:out.mode,elementBounds:out.rect,pointerXY:out.pointer,viewport:{width:window.innerWidth,height:window.innerHeight,w:window.innerWidth,h:window.innerHeight}};
    })(${JSON.stringify(payload)})`).catch(e=>({ok:false,error:e?.message||String(e)}));
    return {...res,stage:payload.stage,overlayVisibility:tab.active&&!tab.blocked?'visible':'background_tab'};
  }
  async function cdpFocus(id,spec={}){
    if(spec.clear&&!id){
      monitor.stop(null,spec.monitorRun);
      for(const t of tabs.values())await setTabFocusOverlay(t,{clear:true});
      return {ok:true,cleared:true};
    }
    const tab=tabs.get(id);
    if(!tab||tab.view.webContents.isDestroyed())return {ok:false,errorCode:'window_closed'};
    if(spec.clear)monitor.stop(tab,spec.monitorRun);
    else monitor.follow(host,tab,spec);
    if(spec.reveal){
      const wc=tab.view.webContents;
      try{
        onAgentTabOpened({
          conversationId:spec.conversationId||tab.ownerConversationId||null,
          tabId:tab.id,
          url:tab.failedUrl||wc.getURL()||'',
          title:wc.getTitle()||wc.getURL()||'',
          loadFailed:!!tab.failedUrl,
        });
      }catch{}
    }
    if(!spec.clear){
      for(const other of tabs.values()){
        if(other.id!==id)await setTabFocusOverlay(other,{clear:true});
      }
    }
    return setTabFocusOverlay(tab,spec);
  }
  async function ensurePointerFrame(tab,dbg){
    if(tab.pointerReady)return;
    const frame=tab.view.webContents.mainFrame;
    if(!await frame.executeJavaScript("performance.getEntriesByType('paint').length > 0")){
      // 隐藏的新页已有 DOM，但没有绘制时，按下和抬起可能被静默丢弃。
      // 按原视口唤起绘制，裁剪会让监看小窗也短暂拿到裁过的画面。
      // 下一帧开始就可以操作，不必等编码完成。本机取图不进入模型回执。
      await Promise.race([
        dbg.sendCommand('Page.captureScreenshot',{format:'jpeg',quality:1}),
        frame.executeJavaScript('new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(()=>done(true))))'),
      ]);
    }
    tab.pointerReady=true;
  }
  const SUPPORTED_BROWSER_ACTIONS='click, click_at, double_click, right_click, move, drag, scroll, scroll_at, scroll_until, invoke, toggle, set_value, select, type_text, paste_text, press_key, keypress, hotkey, navigate, wait_ms, verify_input_text, assert_changed, sequence, batch, annotate';
  const FIND_EL_JS=`const __find=(id)=>{if(!id)return null;const m=window.__modotElMap&&window.__modotElMap[id];if(m&&m.el&&m.el.isConnected){let ox=0,oy=0;if(m.frame&&m.frame.isConnected){const fr=m.frame.getBoundingClientRect();ox=fr.left;oy=fr.top;}return {el:m.el,ox,oy};}const direct=document.querySelector('[data-modot-el="'+CSS.escape(id)+'"]');return direct?{el:direct,ox:0,oy:0}:null;};`;
  async function resolveElementCenter(wc,elId){
    if(!elId)return null;
    return wc.mainFrame.executeJavaScript(`((elId)=>{
      ${FIND_EL_JS}
      const hit=__find(elId);
      if(!hit)return null;
      const {el}=hit;
      let r=el.getBoundingClientRect();
      if(hit.ox===0&&hit.oy===0&&(r.bottom<0||r.top>window.innerHeight||r.right<0||r.left>window.innerWidth)){
        try{el.scrollIntoView({block:'center',inline:'center',behavior:'instant'});}catch{}
        r=el.getBoundingClientRect();
      }
      const left=r.left+hit.ox,top=r.top+hit.oy;
      return {
        bounds:[Math.round(left),Math.round(top),Math.round(r.width),Math.round(r.height)],
        center:[Math.round(left+r.width/2),Math.round(top+r.height/2)],
      };
    })(${JSON.stringify(String(elId))})`).catch(()=>null);
  }
  async function cdpPerformSetValue(wc,elId,value){
    return wc.mainFrame.executeJavaScript(`((elId,value)=>{
      ${FIND_EL_JS}
      const hit=elId?__find(elId):null;
      const el=hit?hit.el:document.activeElement;
      const ox=hit?hit.ox:0,oy=hit?hit.oy:0;
      if(!el||el===document.body||el===document.documentElement)return {ok:false,errorCode:'element_not_found',error:'未在当前页面找到目标输入元素，请先重新观测'};
      el.focus();
      const r=el.getBoundingClientRect();
      const elementBounds=[Math.round(r.left+ox),Math.round(r.top+oy),Math.round(r.width),Math.round(r.height)];
      const pointerXY=[Math.round(r.left+ox+r.width/2),Math.round(r.top+oy+r.height/2)];
      const viewport={width:window.innerWidth,height:window.innerHeight,w:window.innerWidth,h:window.innerHeight};
      if(el.isContentEditable){
        el.textContent=String(value);
        el.dispatchEvent(new Event('input',{bubbles:true}));
        return {ok:true,status:'control_acted',action:'set_value',elementBounds,pointerXY,viewport,verifiedValue:String(el.textContent||''),valueMatched:String(el.textContent||'')===String(value)};
      }
      const win=el.ownerDocument?.defaultView||window;
      const proto=el.tagName==='TEXTAREA'?win.HTMLTextAreaElement.prototype:win.HTMLInputElement.prototype;
      const setter=Object.getOwnPropertyDescriptor(proto,'value')?.set;
      if(setter)setter.call(el,String(value));else el.value=String(value);
      el.dispatchEvent(new Event('input',{bubbles:true}));
      el.dispatchEvent(new Event('change',{bubbles:true}));
      const isPassword=el.tagName==='INPUT'&&String(el.type||'').toLowerCase()==='password';
      return {ok:true,status:'control_acted',action:'set_value',elementBounds,pointerXY,viewport,
        ...(isPassword?{valueMatched:String(el.value||'')===String(value)}:{verifiedValue:String(el.value||''),valueMatched:String(el.value||'')===String(value)})};
    })(${JSON.stringify(String(elId||''))},${JSON.stringify(String(value??''))})`);
  }
  async function cdpPerformScroll(wc,step={}){
    const elId=String(step.element_id||'');
    const dirRaw=String(step.direction||step.value||'down').trim().toLowerCase();
    const pages=Number(step.pages);
    const delta=step.delta!=null?Number(step.delta):null;
    return wc.mainFrame.executeJavaScript(`((elId,dirRaw,pages,delta)=>{
      let target=null;
      let elementBounds=null;
      let pointerXY=null;
      if(elId){
        target=document.querySelector('[data-modot-el="'+CSS.escape(elId)+'"]');
        if(!target)return {ok:false,errorCode:'element_not_found',error:'未在当前页面找到目标滚动元素（'+elId+'），请先重新观测'};
        const r=target.getBoundingClientRect();
        elementBounds=[Math.round(r.left),Math.round(r.top),Math.round(r.width),Math.round(r.height)];
        pointerXY=[Math.round(r.left+r.width/2),Math.round(r.top+r.height/2)];
      }else{
        target=document.scrollingElement||document.documentElement||document.body;
        pointerXY=[Math.round(window.innerWidth/2),Math.round(window.innerHeight/2)];
      }
      const beforeX=elId?Math.round(target.scrollLeft||0):Math.round(window.scrollX||target.scrollLeft||0);
      const beforeY=elId?Math.round(target.scrollTop||0):Math.round(window.scrollY||target.scrollTop||0);
      let dx=0,dy=0;
      const baseV=Number.isFinite(pages)&&pages>0?Math.round(window.innerHeight*Math.min(4,pages)):360;
      const baseH=Number.isFinite(pages)&&pages>0?Math.round(window.innerWidth*Math.min(4,pages)):320;
      if(delta!==null&&Number.isFinite(delta)&&delta!==0){
        if(dirRaw==='left'||dirRaw==='right')dx=dirRaw==='left'?-Math.abs(delta):Math.abs(delta);
        else if(dirRaw==='up')dy=-Math.abs(delta);
        else if(dirRaw==='down')dy=Math.abs(delta);
        else dy=-delta;
      }else if(dirRaw==='up'){dy=-baseV;}
      else if(dirRaw==='left'){dx=-baseH;}
      else if(dirRaw==='right'){dx=baseH;}
      else if(dirRaw==='top'){dy=-Math.max(beforeY,99999);}
      else if(dirRaw==='bottom'){dy=Math.max(target.scrollHeight||99999,99999);}
      else{dy=baseV;}
      if(elId)target.scrollBy(dx,dy);
      else window.scrollBy(dx,dy);
      const afterX=elId?Math.round(target.scrollLeft||0):Math.round(window.scrollX||target.scrollLeft||0);
      const afterY=elId?Math.round(target.scrollTop||0):Math.round(window.scrollY||target.scrollTop||0);
      const totalScrollH=Math.round(target.scrollHeight||0);
      const maxY=Math.max(0,totalScrollH-(elId?target.clientHeight:window.innerHeight));
      const viewport={width:window.innerWidth,height:window.innerHeight,w:window.innerWidth,h:window.innerHeight};
      return {ok:true,status:'control_acted',action:'scroll',
        moved:(afterX!==beforeX||afterY!==beforeY),
        deltaY:afterY-beforeY,
        scrollHeight:totalScrollH,
        beforeScroll:[beforeX,beforeY],scroll:[afterX,afterY],
        atTop:afterY<=0,atBottom:afterY>=maxY-2,
        ...(elementBounds?{elementBounds}:{}),pointerXY,viewport};
    })(${JSON.stringify(elId)},${JSON.stringify(dirRaw)},${Number.isFinite(pages)?pages:'null'},${delta!==null&&Number.isFinite(delta)?delta:'null'})`);
  }
  function makeActionError(code,msg,extra={}){const e=new Error(msg);e.errorCode=code;Object.assign(e,extra);return e;}
  async function cdpCaptureDomSignature(wc){
    if(!wc||wc.isDestroyed())return '';
    return wc.mainFrame.executeJavaScript(`(()=>{
      const a=document.activeElement;
      let val='';
      if(a){if(typeof a.value==='string')val=a.value;else if(a.isContentEditable)val=a.textContent||'';}
      const txt=(document.body&&document.body.innerText||'').slice(0,4000);
      const htmlLen=(document.body&&document.body.innerHTML||'').length;
      return JSON.stringify([location.href,Math.round(window.scrollX||0),Math.round(window.scrollY||0),a?a.tagName:'',val,htmlLen,txt.length,txt.slice(-300)]);
    })()`).catch(()=>'');
  }
  async function cdpDispatchInputSteps(dbg,steps,tab=null,locale=''){
    const list=Array.isArray(steps)?steps:[];
    const ALLOWED_STEP_KINDS=new Set([
      'move','click','click_at','double_click','right_click','drag','scroll','scroll_at',
      'set_value','type_text','paste_text','keypress','press_key','hotkey','verify_input_text','wait_ms','assert_changed'
    ]);
    // 执行前全量预校验，杜绝后置步骤不支持时前半截已落地修改页面
    for(let preI=0;preI<list.length;preI++){
      const s=list[preI];
      if(!s||typeof s!=='object'){
        throw makeActionError('invalid_arguments','第 '+(preI+1)+' 步必须是对象（执行前已拦截，未执行任何动作）',{completedStepIndex:0,failedStepIndex:preI});
      }
      const pk=String(s.action||s.type||'').toLowerCase();
      if(!ALLOWED_STEP_KINDS.has(pk)){
        throw makeActionError('unsupported_action','第 '+(preI+1)+' 步不支持的内置浏览器输入动作：'+pk+'（执行前已拦截，未执行任何动作；支持：'+SUPPORTED_BROWSER_ACTIONS+'）',{completedStepIndex:0,failedStepIndex:preI});
      }
      if((pk==='keypress'||pk==='press_key'||pk==='hotkey')&&!String(s.key||s.keys||s.value||'').trim()){
        throw makeActionError('invalid_arguments','第 '+(preI+1)+' 步 '+pk+' 缺少 key 参数（执行前已拦截）',{completedStepIndex:0,failedStepIndex:preI});
      }
    }
    let completed=0;
    let lastXY=null;
    let lastBounds=null;
    let lastElId='';
    let assertionsPassed=0;
    const isEn=String(locale||process.env.MODOT_UI_LOCALE||'').toLowerCase().startsWith('en');
    const wc=tab&&!tab.view.webContents.isDestroyed()?tab.view.webContents:null;
    const hasAssert=list.some(s=>String(s?.action||s?.type||'').toLowerCase()==='assert_changed');
    let lastSig=hasAssert&&wc?await cdpCaptureDomSignature(wc):'';
    for(let idx=0;idx<list.length;idx++){
      const step=list[idx];
      const kind=String(step?.action||step?.type||'').toLowerCase();
      try{
      if(hasAssert&&wc&&kind!=='assert_changed'&&kind!=='wait_ms'&&kind!=='verify_input_text'){
        lastSig=await cdpCaptureDomSignature(wc);
      }
      if(tab&&['move','click','click_at','double_click','right_click','drag','scroll_at'].includes(kind)){
        await ensurePointerFrame(tab,dbg);
      }
      if(kind==='move'){
        const x=Number(step.x||0),y=Number(step.y||0);
        lastXY=[x,y];
        if(tab)await setTabFocusOverlay(tab,{stage:'preparing',pointerXY:[x,y],label:isEn?'Moving pointer':'移动指针',locale});
        await dbg.sendCommand('Input.dispatchMouseEvent',{type:'mouseMoved',x,y});
      }else if(kind==='click'||kind==='click_at'||kind==='double_click'||kind==='right_click'){
        let x=step.x!=null?Number(step.x):null;
        let y=step.y!=null?Number(step.y):null;
        let bounds=null;
        if((x===null||y===null||!Number.isFinite(x)||!Number.isFinite(y))&&step.element_id&&wc){
          const resolved=await resolveElementCenter(wc,step.element_id);
          if(!resolved)throw makeActionError('element_not_found','未在当前页面找到目标元素（'+step.element_id+'），请先重新观测');
          x=resolved.center[0];y=resolved.center[1];bounds=resolved.bounds;
        }
        if(x===null||y===null||!Number.isFinite(x)||!Number.isFinite(y)){
          throw makeActionError('invalid_arguments','click 动作需要提供 x/y 坐标或有效的 element_id');
        }
        lastXY=[x,y];
        if(bounds)lastBounds=bounds;
        if(tab)await setTabFocusOverlay(tab,{stage:'preparing',elementId:step.element_id||undefined,bounds,pointerXY:[x,y],label:isEn?'Clicking target':'点击目标',locale});
        const button=kind==='right_click'?'right':'left';
        const clicks=kind==='double_click'?2:1;
        await dbg.sendCommand('Input.dispatchMouseEvent',{type:'mouseMoved',x,y});
        for(let c=1;c<=clicks;c++){
          await dbg.sendCommand('Input.dispatchMouseEvent',{type:'mousePressed',x,y,button,clickCount:c});
          await dbg.sendCommand('Input.dispatchMouseEvent',{type:'mouseReleased',x,y,button,clickCount:c});
        }
        if(tab)await setTabFocusOverlay(tab,{stage:'acted',elementId:step.element_id||undefined,bounds,pointerXY:[x,y],label:isEn?'Clicked':'已点击',pulse:true,locale});
      }else if(kind==='drag'){
        const x1=Number(step.from_x??step.from?.[0]??0),y1=Number(step.from_y??step.from?.[1]??0);
        const x2=Number(step.to_x??step.to?.[0]??0),y2=Number(step.to_y??step.to?.[1]??0);
        const segs=Math.max(4,Math.min(20,Number(step.steps||8)));
        if(tab)await setTabFocusOverlay(tab,{stage:'preparing',pointerXY:[x1,y1],label:isEn?'Preparing drag':'准备拖拽',locale});
        await dbg.sendCommand('Input.dispatchMouseEvent',{type:'mouseMoved',x:x1,y:y1});
        await dbg.sendCommand('Input.dispatchMouseEvent',{type:'mousePressed',x:x1,y:y1,button:'left',clickCount:1});
        for(let i=1;i<=segs;i++){
          const ix=x1+(x2-x1)*i/segs,iy=y1+(y2-y1)*i/segs;
          await dbg.sendCommand('Input.dispatchMouseEvent',{type:'mouseMoved',x:ix,y:iy,button:'left',buttons:1});
          if(tab&&(i===Math.floor(segs/2)||i===segs))await setTabFocusOverlay(tab,{stage:i===segs?'acted':'preparing',pointerXY:[Math.round(ix),Math.round(iy)],label:i===segs?(isEn?'Drag finished':'拖拽完成'):(isEn?'Dragging':'拖拽中'),pulse:i===segs,locale});
        }
        await dbg.sendCommand('Input.dispatchMouseEvent',{type:'mouseReleased',x:x2,y:y2,button:'left',clickCount:1});
        lastXY=[x2,y2];
      }else if(kind==='scroll_at'){
        const x=Number(step.x||0),y=Number(step.y||0);
        const dirRaw=String(step.direction||'').trim().toLowerCase();
        const rawDelta=step.delta!=null?Number(step.delta):null;
        const pages=step.pages!=null?Number(step.pages):null;
        let deltaY=120;
        if(rawDelta!==null&&Number.isFinite(rawDelta)&&rawDelta!==0){
          if(dirRaw==='down')deltaY=Math.abs(rawDelta);
          else if(dirRaw==='up')deltaY=-Math.abs(rawDelta);
          else deltaY=-rawDelta;
        }else if(pages!==null&&Number.isFinite(pages)&&pages>0){
          const stepPx=Math.round(360*Math.min(4,pages));
          deltaY=dirRaw==='up'?-stepPx:stepPx;
        }else{
          deltaY=dirRaw==='up'?-120:120;
        }
        lastXY=[x,y];
        if(tab)await setTabFocusOverlay(tab,{stage:'acted',pointerXY:[x,y],label:isEn?'Scrolled page':'滚动页面',pulse:true,locale});
        // 记录落点处最近的可滚容器（支持 overflow:auto 内嵌容器），若非前景 WebContentsView 的 mouseWheel 未驱动滚动则兜底 scrollBy
        const beforeTop=wc?await wc.mainFrame.executeJavaScript(`((px,py)=>{
          let node=document.elementFromPoint(px,py);
          while(node&&node!==document.body&&node!==document.documentElement){
            const cs=getComputedStyle(node);
            if((cs.overflowY==='auto'||cs.overflowY==='scroll'||cs.overflowY==='overlay')&&node.scrollHeight>node.clientHeight+1){
              window.__modotLastWheelTarget=node;
              return Math.round(node.scrollTop||0);
            }
            node=node.parentElement;
          }
          const root=document.scrollingElement||document.documentElement||document.body;
          window.__modotLastWheelTarget=root;
          return Math.round(window.scrollY||root?.scrollTop||0);
        })(${x},${y})`).catch(()=>null):null;
        await dbg.sendCommand('Input.dispatchMouseEvent',{type:'mouseWheel',x,y,deltaX:0,deltaY});
        if(wc&&beforeTop!==null&&deltaY!==0){
          await new Promise(r=>setTimeout(r,45));
          await wc.mainFrame.executeJavaScript(`((beforeTop,dy)=>{
            const target=window.__modotLastWheelTarget||document.scrollingElement||document.documentElement||document.body;
            if(!target)return false;
            const isDoc=target===document.scrollingElement||target===document.documentElement||target===document.body;
            const curTop=isDoc?Math.round(window.scrollY||target.scrollTop||0):Math.round(target.scrollTop||0);
            if(curTop===beforeTop){
              if(isDoc)window.scrollBy(0,dy);
              else target.scrollBy(0,dy);
            }
            return true;
          })(${beforeTop},${deltaY})`).catch(()=>{});
        }
      }else if(kind==='scroll'){
        if(!wc)throw makeActionError('window_closed','目标内置浏览器标签页已关闭');
        const scRes=await cdpPerformScroll(wc,step);
        if(!scRes?.ok)throw makeActionError(scRes?.errorCode||'scroll_failed',scRes?.error||'滚动失败');
        if(scRes.pointerXY)lastXY=scRes.pointerXY;
        if(scRes.elementBounds)lastBounds=scRes.elementBounds;
        if(tab&&scRes.pointerXY)await setTabFocusOverlay(tab,{stage:'acted',bounds:scRes.elementBounds||null,pointerXY:scRes.pointerXY,label:isEn?'Scrolled page':'滚动页面',pulse:true,locale});
      }else if(kind==='set_value'){
        if(!wc)throw makeActionError('window_closed','目标内置浏览器标签页已关闭');
        const svRes=await cdpPerformSetValue(wc,step.element_id,step.value??step.text??'');
        if(!svRes?.ok)throw makeActionError(svRes?.errorCode||'set_value_failed',svRes?.error||'设置输入值失败');
        if(svRes.pointerXY)lastXY=svRes.pointerXY;
        if(svRes.elementBounds)lastBounds=svRes.elementBounds;
        if(tab&&svRes.pointerXY)await setTabFocusOverlay(tab,{stage:svRes.valueMatched?'verified':'acted',elementId:step.element_id||undefined,bounds:svRes.elementBounds||null,pointerXY:svRes.pointerXY,label:isEn?'Value set':'已填入内容',pulse:true,locale});
      }else if(kind==='type_text'||kind==='paste_text'){
        if(step.element_id&&wc){
          const focused=await wc.mainFrame.executeJavaScript(`((elId)=>{
            ${FIND_EL_JS}
            const hit=__find(elId);
            if(!hit)return null;
            const {el,ox,oy}=hit;
            el.focus();
            const r=el.getBoundingClientRect();
            return {bounds:[Math.round(r.left+ox),Math.round(r.top+oy),Math.round(r.width),Math.round(r.height)],center:[Math.round(r.left+ox+r.width/2),Math.round(r.top+oy+r.height/2)]};
          })(${JSON.stringify(String(step.element_id))})`).catch(()=>null);
          if(!focused)throw makeActionError('element_not_found','未在当前页面找到目标输入元素（'+step.element_id+'），请先重新观测');
          lastXY=focused.center;lastBounds=focused.bounds;lastElId=String(step.element_id);
        }
        if(step.select_all){
          if(wc){
            await wc.mainFrame.executeJavaScript(`(()=>{let a=document.activeElement;while(a&&a.shadowRoot&&a.shadowRoot.activeElement)a=a.shadowRoot.activeElement;if(a&&typeof a.select==='function'){try{a.select();}catch{}}})()`).catch(()=>{});
          }
          await dbg.sendCommand('Input.dispatchKeyEvent',{type:'rawKeyDown',modifiers:2,key:'a',code:'KeyA',windowsVirtualKeyCode:65,nativeVirtualKeyCode:65});
          await dbg.sendCommand('Input.dispatchKeyEvent',{type:'keyUp',modifiers:2,key:'a',code:'KeyA',windowsVirtualKeyCode:65,nativeVirtualKeyCode:65});
        }
        await dbg.sendCommand('Input.insertText',{text:String(step.text??step.value??'')});
      }else if(kind==='keypress'||kind==='press_key'||kind==='hotkey'){
        const targetElId=String(step.element_id||lastElId||'');
        if(targetElId&&wc){
          await wc.mainFrame.executeJavaScript(`((elId)=>{
            ${FIND_EL_JS}
            const hit=__find(elId);
            if(hit&&hit.el){
              let a=document.activeElement;
              while(a&&a.shadowRoot&&a.shadowRoot.activeElement)a=a.shadowRoot.activeElement;
              if(a!==hit.el)hit.el.focus();
            }
          })(${JSON.stringify(targetElId)})`).catch(()=>{});
        }
        const parts=String(step.key||step.keys||step.value||'').split('+').map(s=>s.trim()).filter(Boolean);
        if(!parts.length)throw makeActionError('invalid_arguments','press_key/keypress 需要提供 key 或 keys 参数');
        let modifiers=0;
        const mainParts=[];
        for(const p of parts){
          const low=p.toLowerCase();
          if(low==='alt'||low==='menu')modifiers|=1;
          else if(low==='ctrl'||low==='control')modifiers|=2;
          else if(low==='meta'||low==='win'||low==='cmd'||low==='command')modifiers|=4;
          else if(low==='shift')modifiers|=8;
          else mainParts.push(p);
        }
        const def=cdpKeyDef(mainParts[0]||parts[parts.length-1]||'');
        const isEnter=def.key==='Enter'&&!(modifiers&6);
        if(isEnter){
          // 使用 CDP keyDown（含 text:'\r'）+ keyUp，确保在非前景 WebContentsView 中也能触发 Blink 原生 <form> 回车提交
          await dbg.sendCommand('Input.dispatchKeyEvent',{type:'keyDown',modifiers,key:def.key,code:def.code,windowsVirtualKeyCode:def.keyCode,nativeVirtualKeyCode:def.keyCode,text:'\r',unmodifiedText:'\r'});
          await dbg.sendCommand('Input.dispatchKeyEvent',{type:'keyUp',modifiers,key:def.key,code:def.code,windowsVirtualKeyCode:def.keyCode,nativeVirtualKeyCode:def.keyCode});
        }else{
          await dbg.sendCommand('Input.dispatchKeyEvent',{type:'rawKeyDown',modifiers,key:def.key,code:def.code,windowsVirtualKeyCode:def.keyCode,nativeVirtualKeyCode:def.keyCode});
          if(def.key.length===1&&!(modifiers&6)){
            await dbg.sendCommand('Input.dispatchKeyEvent',{type:'char',modifiers,text:def.key,unmodifiedText:def.key});
          }
          await dbg.sendCommand('Input.dispatchKeyEvent',{type:'keyUp',modifiers,key:def.key,code:def.code,windowsVirtualKeyCode:def.keyCode,nativeVirtualKeyCode:def.keyCode});
        }
      }else if(kind==='verify_input_text'){
        if(wc){
          const expected=String(step.expected??'');
          const checkElId=String(step.element_id||lastElId||'');
          const actual=await wc.mainFrame.executeJavaScript(`((elId)=>{
            ${FIND_EL_JS}
            let a=document.activeElement;
            while(a&&a.shadowRoot&&a.shadowRoot.activeElement)a=a.shadowRoot.activeElement;
            if((!a||a===document.body||a===document.documentElement)&&elId){
              const hit=__find(elId);
              if(hit&&hit.el)a=hit.el;
            }
            if(!a)return null;
            if(typeof a.value==='string')return a.value;
            if(a.isContentEditable)return a.textContent||'';
            return null;
          })(${JSON.stringify(checkElId)})`).catch(()=>null);
          if(actual!==null&&expected&&!actual.includes(expected)){
            throw makeActionError('input_verification_failed','输入框内容与预期不一致（实际：'+actual.slice(0,80)+'）');
          }
        }
      }else if(kind==='wait_ms'){
        const ms=Math.max(0,Math.min(5000,Number(step.ms||100)));
        await new Promise(r=>setTimeout(r,ms));
      }else if(kind==='assert_changed'){
        const timeoutMs=Math.max(80,Math.min(5000,Number(step.timeout_ms||650)));
        const deadline=Date.now()+timeoutMs;
        let changed=false;
        let curSig=lastSig;
        while(Date.now()<=deadline){
          curSig=await cdpCaptureDomSignature(wc);
          if(!lastSig||(curSig&&curSig!==lastSig)){changed=true;break;}
          await new Promise(r=>setTimeout(r,60));
        }
        if(!changed){
          throw makeActionError('assertion_failed','微宏链第 '+(idx+1)+' 步页面变化断言未通过（等待 '+timeoutMs+'ms 后 DOM/输入值/滚动位置均未变化），已熔断后续步骤',{completedStepIndex:completed,failedStepIndex:idx});
        }
        lastSig=curSig;
        assertionsPassed++;
      }else{
        throw makeActionError('unsupported_action','不支持的内置浏览器输入动作：'+kind+'（支持的动作：'+SUPPORTED_BROWSER_ACTIONS+'）',{completedStepIndex:completed,failedStepIndex:idx});
      }
      }catch(stepErr){
        if(stepErr&&typeof stepErr==='object'){
          if(stepErr.completedStepIndex==null)stepErr.completedStepIndex=completed;
          if(stepErr.failedStepIndex==null)stepErr.failedStepIndex=idx;
        }
        throw stepErr;
      }
      completed++;
    }
    return {completed,lastXY,lastBounds,assertionsPassed};
  }
  function cdpList(query=''){
    const q=String(query||'').trim().toLowerCase();
    const out=[];
    let totalTabCount=0;
    for(const tab of tabs.values()){
      const wc=tab.view.webContents;
      if(wc.isDestroyed())continue;
      totalTabCount++;
      const url=tab.failedUrl||wc.getURL();
      const title=wc.getTitle()||url;
      if(q&&!title.toLowerCase().includes(q)&&!url.toLowerCase().includes(q))continue;
      out.push({id:tab.id,title,url,active:tab.active,blocked:tab.blocked,loading:wc.isLoading(),
        loadFailed:!!tab.failedUrl,ownerConversationId:tab.ownerConversationId||null,
        previewId:tab.preview?.id||null,isGithub:!!tab.github});
    }
    return {ok:true,tabs:out,totalTabCount};
  }
  async function cdpOpen({url,conversationId=null}={}){
    const target=String(url||'').trim();
    if(!allowed(target,null,false,false)){
      return {ok:false,errorCode:'invalid_url',error:'请输入有效的 HTTP 或 HTTPS 网页地址（不含内嵌凭据）',
        isolatedInput:true,inputOccupied:false,focusStolenByApp:false};
    }
    let created;
    try{
      created=await command({operation:'open',url:target,conversationId,deferLoad:true,actor:'agent'});
    }catch(err){
      return {ok:false,errorCode:'open_failed',error:err?.message||String(err),
        isolatedInput:true,inputOccupied:false,focusStolenByApp:false};
    }
    const tab=tabs.get(created.id);
    if(!tab||tab.view.webContents.isDestroyed()){
      return {ok:false,errorCode:'window_closed',error:'新建内置浏览器标签页未能保持打开',
        isolatedInput:true,inputOccupied:false,focusStolenByApp:false};
    }
    const wc=tab.view.webContents;
    await load(tab,target,'agent');
    if(tab.failedUrl){
      // 加载失败时不抢占或覆盖当前面板里的原标签页，保留该失败标签句柄供诊断或显式关闭
      return {ok:false,errorCode:'navigation_failed',status:'load_failed',
        targetId:'tab:'+tab.id,tabId:tab.id,loadFailed:true,failedUrl:tab.failedUrl,
        url:tab.failedUrl,title:wc.getTitle()||tab.failedUrl,httpStatus:tab.httpStatus||0,
        error:tab.notice||'网页加载失败',isolatedInput:true,inputOccupied:false,focusStolenByApp:false};
    }
    try{
      onAgentTabOpened({
        conversationId:tab.ownerConversationId,
        tabId:tab.id,
        url:wc.getURL()||target,
        title:wc.getTitle()||wc.getURL()||target,
        loadFailed:false,
      });
    }catch{}
    return {ok:true,status:'opened',targetId:'tab:'+tab.id,tabId:tab.id,
      url:wc.getURL()||target,title:wc.getTitle()||wc.getURL()||target,
      httpStatus:tab.httpStatus||200,loadFailed:false,loading:wc.isLoading(),
      isolatedInput:true,inputOccupied:false,focusStolenByApp:false};
  }
  async function cdpObserve(id,{capture='none',crop_bounds=null,element_id=null,max_nodes=160,text_offset=0,max_text_chars=6000,zoom_scale=1.0}={}){
    const tab=tabs.get(id);
    if(!tab||tab.view.webContents.isDestroyed())return {ok:false,errorCode:'window_closed',error:'目标内置浏览器标签页已关闭'};
    const wc=tab.view.webContents;
    if(tab.blocked)return {ok:false,errorCode:'tab_blocked',error:'目标标签页已停止或不可用'};
    if(tab.github&&signInPage(wc.getURL()))return {ok:false,errorCode:'signin_protected',error:'GitHub 登录与账号页受保护，不执行自动观测'};
    const dbg=ensureDebugger(wc);
    const t0=Date.now();
    let axCount=0;
    try{
      await dbg.sendCommand('Accessibility.enable');
      const ax=await dbg.sendCommand('Accessibility.getFullAXTree',{depth:6});
      axCount=(ax.nodes||[]).length;
    }catch{}
    const limit=Math.max(10,Math.min(Number(max_nodes)||160,400));
    const textOff=Math.max(0,Math.floor(Number(text_offset)||0));
    const textLim=Math.max(200,Math.min(Math.floor(Number(max_text_chars)||6000),20000));
    const zScale=Math.min(3,Math.max(1,Number(zoom_scale)||1));
    // WebContents.executeJavaScript 等到所有资源加载完才执行。直接操作当前主文档并递归穿透 open Shadow DOM 与同源 iframe。
    const domResult=await wc.mainFrame.executeJavaScript(`((limit,textOff,textLim)=>{
      const SEL='button,a[href],input,textarea,select,canvas,[role],[contenteditable="true"],h1,h2,h3';
      const elMap=Object.create(null);
      window.__modotElMap=elMap;
      const out=[];
      const textParts=[];
      const seen=new Set();
      function collectRoot(root,ox,oy,frameEl,inShadow,inIframe){
        if(!root||out.length>=limit)return;
        let nodes=[];
        try{nodes=[...root.querySelectorAll(SEL)];}catch{}
        for(const el of nodes){
          if(out.length>=limit)break;
          if(seen.has(el))continue;
          seen.add(el);
          if(el.closest&&el.closest('#__modot_sim_focus_root'))continue;
          const r=el.getBoundingClientRect();
          if(r.width<=0&&r.height<=0)continue;
          const left=r.left+ox,top=r.top+oy;
          const tag=el.tagName.toLowerCase();
          const inputType=tag==='input'?String(el.type||'text').toLowerCase():'';
          const isPassword=tag==='input'&&inputType==='password';
          const isCheckbox=tag==='input'&&inputType==='checkbox';
          const isRadio=tag==='input'&&inputType==='radio';
          const isRange=tag==='input'&&inputType==='range';
          const role=el.getAttribute('role')||(isCheckbox?'CheckBox':isRadio?'RadioButton':isRange?'Slider':tag==='a'?'Hyperlink':tag==='button'?'Button':tag==='canvas'?'Canvas':(tag==='input'||tag==='textarea')?'Edit':tag==='select'?'ComboBox':tag);
          let lbl='';
          if((isCheckbox||isRadio)&&el.id){
            const lNode=root.querySelector&&root.querySelector('label[for="'+CSS.escape(el.id)+'"]');
            if(lNode)lbl=String(lNode.innerText||lNode.textContent||'').trim();
          }
          if(!lbl&&(isCheckbox||isRadio)&&el.closest&&el.closest('label')){
            lbl=String(el.closest('label').innerText||el.closest('label').textContent||'').trim();
          }
          const name=(el.getAttribute('aria-label')||lbl||el.innerText||((isPassword||isCheckbox||isRadio)?'':el.value)||el.getAttribute('placeholder')||el.id||'').trim().slice(0,160);
          const pats=[];
          if(isCheckbox||isRadio){pats.push('Toggle');}
          else{
            if(tag==='button'||tag==='a'||role==='button'||el.onclick)pats.push('Invoke');
            if(tag==='input'||tag==='textarea'||el.isContentEditable)pats.push('Value');
            if(tag==='select'||tag==='option')pats.push('SelectionItem');
            if(tag==='canvas')pats.push('CanvasCoordinates');
          }
          const modotId='modot_el_'+out.length;
          try{el.setAttribute('data-modot-el',modotId);}catch{}
          elMap[modotId]={el,frame:frameEl||null};
          const row={elementId:modotId,role,name,aid:el.id||'',enabled:!el.disabled,
            ...(isPassword?{isPassword:true}:{}),
            ...(isCheckbox||isRadio?{checked:Boolean(el.checked)}:{}),
            ...(isRange?{min:String(el.min||'0'),max:String(el.max||'100')}:{}),
            ...(inShadow?{inShadowDom:true}:{}),
            ...(inIframe?{inIframe:true}:{}),
            offscreen:(top+r.height<0||left+r.width<0||top>window.innerHeight||left>window.innerWidth),
            patterns:pats,bounds:[Math.round(left),Math.round(top),Math.round(r.width),Math.round(r.height)],
            ...(typeof el.value==='string'&&!isPassword&&!isCheckbox&&!isRadio?{value:el.value.slice(0,200)}:{})};
          out.push(row);
        }
        // 穿透 open Shadow DOM 与同源 iframe
        let allEls=[];
        try{allEls=[...root.querySelectorAll('*')];}catch{}
        for(const hostEl of allEls){
          if(hostEl.id==='__modot_sim_focus_root')continue;
          if(hostEl.shadowRoot){
            const srTxt=String(hostEl.shadowRoot.textContent||'').trim();
            if(srTxt)textParts.push(srTxt);
            collectRoot(hostEl.shadowRoot,ox,oy,frameEl,true,inIframe);
          }
          if(hostEl.tagName==='IFRAME'){
            try{
              const doc=hostEl.contentDocument;
              if(doc&&doc.body){
                const fr=hostEl.getBoundingClientRect();
                const ifTxt=String(doc.body.innerText||'').trim();
                if(ifTxt)textParts.push(ifTxt);
                collectRoot(doc,ox+fr.left,oy+fr.top,hostEl,false,true);
              }
            }catch{}
          }
        }
      }
      const mainTxt=String(document.body?.innerText||'').trim();
      if(mainTxt)textParts.push(mainTxt);
      collectRoot(document,0,0,null,false,false);
      // 统计当前处于打开且可见状态的 HTML <dialog open> / ARIA modal 对话框数量，供 desktop_wait(until="dialog_closed") 精准判定
      let openDialogCount=0;
      const dlgSeen=new Set();
      function countDialogs(root){
        if(!root)return;
        let dlgs=[];
        try{dlgs=[...root.querySelectorAll('dialog[open],[role="dialog"]:not([hidden]),[role="alertdialog"]:not([hidden]),[aria-modal="true"]:not([hidden])')];}catch{}
        for(const d of dlgs){
          if(dlgSeen.has(d))continue;
          dlgSeen.add(d);
          if(d.closest&&d.closest('#__modot_sim_focus_root'))continue;
          if(d.tagName==='DIALOG'&&!d.open)continue;
          const cs=getComputedStyle(d);
          if(cs.display==='none'||cs.visibility==='hidden'||Number(cs.opacity)===0)continue;
          const r=d.getBoundingClientRect();
          if(r.width>0&&r.height>0)openDialogCount++;
        }
        let hosts=[];
        try{hosts=[...root.querySelectorAll('*')];}catch{}
        for(const h of hosts){
          if(h.id==='__modot_sim_focus_root')continue;
          if(h.shadowRoot)countDialogs(h.shadowRoot);
        }
      }
      countDialogs(document);
      const rawText=textParts.join('\\n').replace(/\\r\\n/g,'\\n').replace(/\\n{3,}/g,'\\n\\n').trim();
      const slice=rawText.slice(textOff,textOff+textLim);
      const hasMore=(textOff+slice.length)<rawText.length;
      return {
        title:document.title,
        url:location.href,
        viewport:[window.innerWidth,window.innerHeight],
        scroll:[Math.round(window.scrollX||0),Math.round(window.scrollY||0)],
        openDialogCount,
        controls:out,
        pageText:slice,
        pageTextOffset:textOff,
        pageTextLength:rawText.length,
        pageTextHasMore:hasMore,
        ...(hasMore?{pageTextNextOffset:textOff+slice.length}:{}),
        pageTextComplete:!hasMore,
      };
    })(${limit},${textOff},${textLim})`);
    cdpSnapSeq++;
    const snapVer='bv_'+String(cdpSnapSeq).padStart(4,'0');
    tab.cdpSnapshots=tab.cdpSnapshots||new Map();
    tab.cdpSnapshots.set(snapVer,domResult.controls);
    if(tab.cdpSnapshots.size>12){const first=tab.cdpSnapshots.keys().next().value;tab.cdpSnapshots.delete(first);}
    const returnedControls=element_id?domResult.controls.filter(c=>c.elementId===element_id):domResult.controls;
    let image=null,captureError=null;
    if(capture==='window'||capture==='region'){
      // 截屏前临时隐藏页内模拟焦点层，避免把 Modot 指针或边框反复截进模型画面
      await wc.mainFrame.executeJavaScript(`(()=>{const r=document.getElementById('__modot_sim_focus_root');if(r){r.dataset.prevDisplay=r.style.display;r.style.display='none';}})()`).catch(()=>{});
      try{
        let clip=null;
        if(capture==='region'){
          let rect=Array.isArray(crop_bounds)&&crop_bounds.length===4?crop_bounds:null;
          if(!rect&&element_id){
            const hit=domResult.controls.find(c=>c.elementId===element_id);
            if(hit)rect=hit.bounds;
          }
          if(rect)clip={x:Math.max(0,Number(rect[0])),y:Math.max(0,Number(rect[1])),width:Math.max(1,Number(rect[2])),height:Math.max(1,Number(rect[3])),scale:zScale};
        }else if(zScale>1){
          const vw=Math.max(1,Number(domResult.viewport?.[0])||1280);
          const vh=Math.max(1,Number(domResult.viewport?.[1])||800);
          clip={x:0,y:0,width:vw,height:vh,scale:zScale};
        }
        let pngBuf=null;
        try{
          const shot=await Promise.race([
            dbg.sendCommand('Page.captureScreenshot',{format:'png',...(clip?{clip}:{})}),
            new Promise((_,rej)=>setTimeout(()=>rej(new Error('cdp_screenshot_timeout')),1500)),
          ]);
          pngBuf=Buffer.from(shot.data,'base64');
        }catch{
          const nativeImg=await Promise.race([
            wc.capturePage(clip?{x:Math.round(clip.x),y:Math.round(clip.y),width:Math.round(clip.width),height:Math.round(clip.height)}:undefined),
            new Promise((_,rej)=>setTimeout(()=>rej(new Error('capture_page_timeout')),1500)),
          ]);
          pngBuf=nativeImg.toPNG();
        }
        if(pngBuf&&pngBuf.length>=24){
          const w=pngBuf.readUInt32BE(16),h=pngBuf.readUInt32BE(20);
          const hash=crypto.createHash('sha256').update(pngBuf).digest('hex');
          image={name:`tab_${id.slice(0,8)}_${snapVer}.png`,bytes:pngBuf.length,hash,mime:'image/png',format:'PNG',
            width:w,height:h,data_url:'data:image/png;base64,'+pngBuf.toString('base64'),
            source:{kind:'desktop-capture',targetId:'tab:'+id,captureMode:capture,zoomScale:zScale,crop:clip?[clip.x,clip.y,clip.width,clip.height]:null}};
        }
      }catch(e){captureError=e.message||String(e);}
      finally{
        await wc.mainFrame.executeJavaScript(`(()=>{const r=document.getElementById('__modot_sim_focus_root');if(r){r.style.display=r.dataset.prevDisplay||'';delete r.dataset.prevDisplay;}})()`).catch(()=>{});
      }
    }
    return {ok:true,targetId:'tab:'+id,snapshotVersion:snapVer,title:domResult.title,url:domResult.url,
      canObserve:true,canDomControl:true,isolatedInput:true,
      loadFailed:!!tab.failedUrl,loading:wc.isLoading(),...(tab.notice?{notice:tab.notice}:{}),
      viewport:{width:domResult.viewport[0],height:domResult.viewport[1],w:domResult.viewport[0],h:domResult.viewport[1]},
      scroll:{x:domResult.scroll[0],y:domResult.scroll[1]},
      openDialogCount:Number(domResult.openDialogCount||0),
      axNodeCount:axCount,
      elapsedMs:Date.now()-t0,controlCount:returnedControls.length,controls:returnedControls,
      ...(domResult.pageTextLength?{pageText:domResult.pageText,pageTextOffset:domResult.pageTextOffset,
        pageTextLength:domResult.pageTextLength,pageTextHasMore:domResult.pageTextHasMore,
        ...(domResult.pageTextHasMore?{pageTextNextOffset:domResult.pageTextNextOffset}:{}),
        pageTextComplete:domResult.pageTextComplete,pageTextSource:'visible_dom_text'}:{}),
      ...(image?{image}:{}),...(captureError?{captureError}:{})};
  }
  async function cdpAct(id,spec={}){
    const tab=tabs.get(id);
    if(!tab||tab.view.webContents.isDestroyed())return {ok:false,errorCode:'window_closed',error:'目标内置浏览器标签页已关闭'};
    const wc=tab.view.webContents;
    if(tab.blocked)return {ok:false,errorCode:'tab_blocked',error:'目标标签页已停止或不可用'};
    if(tab.github&&signInPage(wc.getURL()))return {ok:false,errorCode:'signin_protected',error:'GitHub 登录与账号页受保护，不执行自动操作'};
    monitor.follow(host,tab,spec);
    const opened=[];
    tab.action=opened;
    try{
      const result=await actOnPage(tab,spec);
      const children=opened.filter(t=>tabs.has(t.id)).map(tabInfo);
      if(children.length)result.openedTab=children[0];
      if(children.length>1)result.openedTabs=children;
      return result;
    }finally{
      if(tab.action===opened)delete tab.action;
    }
  }
  async function actOnPage(tab,spec){
    const {id}=tab,wc=tab.view.webContents;
    // 切换操作目标前先清理其他标签页上的旧模拟焦点
    for(const other of tabs.values()){
      if(other.id!==id)await setTabFocusOverlay(other,{clear:true});
    }
    const dbg=ensureDebugger(wc);
    const locale=String(spec.locale||process.env.MODOT_UI_LOCALE||'');
    if(Array.isArray(spec.input_steps)&&spec.input_steps.length){
      try{
        const {completed,lastXY,lastBounds,assertionsPassed}=await cdpDispatchInputSteps(dbg,spec.input_steps,tab,locale);
        const lastStep=spec.input_steps[spec.input_steps.length-1]||{};
        const fallbackXY=Array.isArray(lastStep.to)?lastStep.to:(lastStep.x!=null&&lastStep.y!=null?[Number(lastStep.x),Number(lastStep.y)]:null);
        const finalXY=lastXY||fallbackXY;
        return {ok:true,status:'completed_by_cdp_input',completedStepIndex:completed,totalSteps:spec.input_steps.length,
          ...(assertionsPassed?{assertionsPassed}:{}),
          ...(lastBounds?{elementBounds:lastBounds}:{}),...(finalXY?{pointerXY:finalXY}:{}),
          overlayVisibility:tab.active&&!tab.blocked?'visible':'background_tab',
          inputOccupied:false,focusStolenByApp:false};
      }catch(err){
        return {ok:false,errorCode:err?.errorCode||'cdp_input_failed',error:err?.message||String(err),
          completedStepIndex:Number(err?.completedStepIndex??0),
          ...(err?.failedStepIndex!=null?{failedStepIndex:Number(err.failedStepIndex)}:{}),
          totalSteps:spec.input_steps.length,
          inputOccupied:false,focusStolenByApp:false};
      }
    }
    const action=String(spec.action||'').toLowerCase();
    if(['move','click','click_at','double_click','right_click','drag','scroll_at','type_text','paste_text','keypress','press_key','hotkey','wait_ms','assert_changed'].includes(action)){
      try{
        const {completed,lastXY,lastBounds}=await cdpDispatchInputSteps(dbg,[spec],tab,locale);
        const fallbackXY=Array.isArray(spec.to)?spec.to:(spec.x!=null&&spec.y!=null?[Number(spec.x),Number(spec.y)]:null);
        const finalXY=lastXY||fallbackXY;
        return {ok:true,status:'completed_by_cdp_input',completedStepIndex:completed,totalSteps:1,
          ...(lastBounds?{elementBounds:lastBounds}:{}),...(finalXY?{pointerXY:finalXY}:{}),
          overlayVisibility:tab.active&&!tab.blocked?'visible':'background_tab',
          inputOccupied:false,focusStolenByApp:false};
      }catch(err){
        return {ok:false,errorCode:err?.errorCode||'cdp_input_failed',error:err?.message||String(err),
          inputOccupied:false,focusStolenByApp:false};
      }
    }
    if(action==='scroll'||action==='scroll_until'){
      const focusLabel=String(spec.highlight_label||spec.label||(action==='scroll_until'?'滚动查找':'滚动页面'));
      if(action==='scroll'){
        const scRes=await cdpPerformScroll(wc,spec);
        if(!scRes?.ok)return {...scRes,inputOccupied:false,focusStolenByApp:false};
        const ov=await setTabFocusOverlay(tab,{stage:'acted',label:focusLabel,elementId:spec.element_id||undefined,bounds:scRes.elementBounds||null,pointerXY:scRes.pointerXY||null,pulse:true,locale});
        return {...scRes,title:wc.getTitle()||wc.getURL()||'',url:wc.getURL()||'',focusStage:'acted',
          overlayVisibility:ov?.overlayVisibility||(tab.active&&!tab.blocked?'visible':'background_tab'),
          inputOccupied:false,focusStolenByApp:false};
      }
      const stopText=String(spec.stop_text||spec.target_text||'').trim();
      const stopRegexRaw=String(spec.stop_regex||'').trim();
      // 严格遵循 pages / max_steps 步数上限，且每次迭代只滚 1 屏（不把 pages=3 叠乘成单步 3 屏）
      const maxSteps=Math.max(1,Math.min(20,Number(spec.max_steps||spec.pages||8)));
      const perStepSpec={...spec,pages:1};
      const dirLow=String(spec.direction||'down').trim().toLowerCase();
      const checkViewportJs=`((st,sr)=>{
        const re=sr?(()=>{try{return new RegExp(sr,'i');}catch{return null;}})():null;
        const vh=window.innerHeight,vw=window.innerWidth;
        function inViewMatch(root,ox,oy){
          const walker=document.createTreeWalker(root,NodeFilter.SHOW_TEXT);
          let node;
          while((node=walker.nextNode())){
            const t=String(node.nodeValue||'').trim();
            if(!t)continue;
            const parent=node.parentElement;
            if(!parent||parent.closest&&parent.closest('#__modot_sim_focus_root'))continue;
            const r=parent.getBoundingClientRect();
            if(r.width<=0&&r.height<=0)continue;
            const top=r.top+oy,bottom=r.bottom+oy,left=r.left+ox,right=r.right+ox;
            if(bottom<=0||top>=vh||right<=0||left>=vw)continue;
            if(st&&t.includes(st))return true;
            if(re&&re.test(t))return true;
          }
          for(const el of root.querySelectorAll('*')){
            if(el.shadowRoot&&inViewMatch(el.shadowRoot,ox,oy))return true;
          }
          return false;
        }
        return document.body?inViewMatch(document.body,0,0):false;
      })(${JSON.stringify(stopText)},${JSON.stringify(stopRegexRaw)})`;
      let matched=false,stepsDone=0,lastSc=null,stopReason='max_pages';
      const stepDeltas=[];
      for(let i=0;i<maxSteps;i++){
        const hit=(stopText||stopRegexRaw)?await wc.mainFrame.executeJavaScript(checkViewportJs).catch(()=>false):false;
        if(hit){matched=true;stopReason='matched_stop_target';break;}
        lastSc=await cdpPerformScroll(wc,perStepSpec);
        if(!lastSc?.ok)return {...lastSc,inputOccupied:false,focusStolenByApp:false};
        stepsDone++;
        stepDeltas.push(Number(lastSc.deltaY||0));
        if(!lastSc.moved){
          stopReason=lastSc.atTop?'reached_top':(lastSc.atBottom?'reached_bottom':'scroll_stuck');
          break;
        }
        if(dirLow==='up'&&lastSc.atTop){stopReason='reached_top';break;}
        if(dirLow==='down'&&lastSc.atBottom){stopReason='reached_bottom';break;}
        await new Promise(r=>setTimeout(r,120));
      }
      if(!matched&&(stopText||stopRegexRaw)){
        matched=await wc.mainFrame.executeJavaScript(checkViewportJs).catch(()=>false);
        if(matched)stopReason='matched_stop_target';
      }
      const ov=await setTabFocusOverlay(tab,{stage:'acted',label:focusLabel,pointerXY:lastSc?.pointerXY||null,pulse:true,locale});
      return {ok:true,status:matched?'matched':'scroll_end',stopReason,action:'scroll_until',matched,steps:stepsDone,maxPages:maxSteps,stepDeltas,
        ...(lastSc?{scroll:lastSc.scroll,scrollHeight:lastSc.scrollHeight,atTop:lastSc.atTop,atBottom:lastSc.atBottom,viewport:lastSc.viewport}:{}),
        title:wc.getTitle()||wc.getURL()||'',url:wc.getURL()||'',
        overlayVisibility:ov?.overlayVisibility||(tab.active&&!tab.blocked?'visible':'background_tab'),
        inputOccupied:false,focusStolenByApp:false};
    }
    if(action==='navigate'){
      if(!allowed(spec.value,tab.preview,false,tab.github))return {ok:false,errorCode:'navigation_denied',error:'目标地址超出当前标签页允许范围',inputOccupied:false,focusStolenByApp:false};
      await load(tab,spec.value,'agent');
      if(tab.failedUrl){
        return {ok:false,errorCode:'navigation_failed',status:'load_failed',loadFailed:true,
          failedUrl:tab.failedUrl,url:tab.failedUrl,httpStatus:tab.httpStatus||0,
          error:tab.notice||'网页加载失败',inputOccupied:false,focusStolenByApp:false};
      }
      return {ok:true,status:'navigated',url:wc.getURL(),title:wc.getTitle()||wc.getURL(),
        httpStatus:tab.httpStatus||200,loadFailed:false,loading:wc.isLoading(),inputOccupied:false,focusStolenByApp:false};
    }
    if(!['invoke','toggle','set_value','select','scroll'].includes(action)){
      return {ok:false,errorCode:'unsupported_action',error:'不支持的页面动作：'+action+'（支持的动作：'+SUPPORTED_BROWSER_ACTIONS+'）',inputOccupied:false,focusStolenByApp:false};
    }
    const elId=String(spec.element_id||'');
    const value=spec.value??'';
    const focusLabel=String(spec.highlight_label||spec.label||action||'操作控件');
    // 语义控件操作前先读取控件矩形并渲染「准备操作」轮廓框与 Modot 指针
    const preProbe=elId?await resolveElementCenter(wc,elId):null;
    if(preProbe){
      await setTabFocusOverlay(tab,{stage:'preparing',label:focusLabel,elementId:elId,bounds:preProbe.bounds,pointerXY:preProbe.center,locale});
    }
    const outcome=await wc.mainFrame.executeJavaScript(`((elId,action,value,supported)=>{
      ${FIND_EL_JS}
      const hit=elId?__find(elId):null;
      if(!hit)return {ok:false,errorCode:'element_not_found',error:'未在当前页面找到目标元素，请先重新观测'};
      const {el,ox,oy}=hit;
      const isVisible=(node)=>{
        if(!node)return false;
        const rect=node.getBoundingClientRect();
        const cs=(node.ownerDocument?.defaultView||window).getComputedStyle(node);
        return rect.width>0&&rect.height>0&&cs.display!=='none'&&cs.visibility!=='hidden';
      };
      const isDisabled=(node)=>!!(node&&(node.disabled||node.getAttribute?.('aria-disabled')==='true'));
      const r=el.getBoundingClientRect();
      const elementBounds=[Math.round(r.left+ox),Math.round(r.top+oy),Math.round(r.width),Math.round(r.height)];
      const pointerXY=[Math.round(r.left+ox+r.width/2),Math.round(r.top+oy+r.height/2)];
      const viewport={width:window.innerWidth,height:window.innerHeight,w:window.innerWidth,h:window.innerHeight};
      if(action==='invoke'||action==='toggle'){
        if(!isVisible(el))return {ok:false,errorCode:'element_not_visible',error:'目标控件当前不可见或尺寸为 0×0，未执行点击，请重新观测页面选择可见控件',elementBounds,pointerXY,viewport};
        if(isDisabled(el))return {ok:false,errorCode:'element_disabled',error:'目标控件处于禁用状态，未执行点击',elementBounds,pointerXY,viewport};
        el.click();
        const isChk=el.tagName==='INPUT'&&(el.type==='checkbox'||el.type==='radio');
        return {ok:true,status:'control_acted',action,elementBounds,pointerXY,viewport,...(isChk?{checked:Boolean(el.checked)}:{})};
      }
      if(action==='set_value'){
        const win=el.ownerDocument?.defaultView||window;
        let target=null;
        if(el.tagName==='INPUT'||el.tagName==='TEXTAREA'||el.isContentEditable){
          target=el;
        }else{
          const inner=el.querySelector?.('input:not([type="hidden"]),textarea,[contenteditable="true"],[contenteditable=""]');
          if(inner)target=inner;
        }
        if(!target)return {ok:false,errorCode:'not_editable',error:'该控件不是可直接设值的输入框（如复合容器），请定位内部输入框或先点击再输入文字',elementBounds,pointerXY,viewport};
        if(!isVisible(target))return {ok:false,errorCode:'element_not_visible',error:'目标输入框当前不可见或尺寸为 0×0，未写入内容，请先展开或重新观测页面',elementBounds,pointerXY,viewport};
        if(isDisabled(target)||target.readOnly)return {ok:false,errorCode:'element_disabled',error:'目标输入框处于禁用或只读状态，未写入内容',elementBounds,pointerXY,viewport};
        const tr=target.getBoundingClientRect();
        const tBounds=[Math.round(tr.left+ox),Math.round(tr.top+oy),Math.round(tr.width),Math.round(tr.height)];
        const tPointer=[Math.round(tr.left+ox+tr.width/2),Math.round(tr.top+oy+tr.height/2)];
        try{
          target.focus();
          const tWin=target.ownerDocument?.defaultView||win;
          if(target.isContentEditable){
            target.textContent=String(value);
          }else{
            const proto=target.tagName==='TEXTAREA'?tWin.HTMLTextAreaElement.prototype:tWin.HTMLInputElement.prototype;
            const setter=Object.getOwnPropertyDescriptor(proto,'value')?.set;
            if(setter)setter.call(target,String(value));else target.value=String(value);
          }
          target.dispatchEvent(new Event('input',{bubbles:true}));
          target.dispatchEvent(new Event('change',{bubbles:true}));
          const isPassword=target.tagName==='INPUT'&&String(target.type||'').toLowerCase()==='password';
          const actual=target.isContentEditable?String(target.textContent||''):String(target.value||'');
          return {ok:true,status:'control_acted',action,elementBounds:tBounds,pointerXY:tPointer,viewport,
            ...(isPassword?{valueMatched:actual===String(value)}:{verifiedValue:actual,valueMatched:actual===String(value)})};
        }catch(err){
          return {ok:false,errorCode:'set_value_failed',error:'无法直接设置控件值，请改用点击后输入（'+(err?.message||String(err))+'）',elementBounds:tBounds,pointerXY:tPointer,viewport};
        }
      }
      if(action==='select'){
        if(!isVisible(el))return {ok:false,errorCode:'element_not_visible',error:'目标选项控件当前不可见或尺寸为 0×0，未执行选择',elementBounds,pointerXY,viewport};
        if(isDisabled(el))return {ok:false,errorCode:'element_disabled',error:'目标选项控件处于禁用状态',elementBounds,pointerXY,viewport};
        if(el.tagName==='SELECT'){el.value=String(value);el.dispatchEvent(new Event('change',{bubbles:true}));}
        else el.click();
        return {ok:true,status:'control_acted',action,elementBounds,pointerXY,viewport};
      }
      if(action==='scroll'){
        const dir=String(value||'down').toLowerCase();
        el.scrollBy(dir==='right'?300:dir==='left'?-300:0,dir==='up'?-300:300);
        return {ok:true,status:'control_acted',action,elementBounds,pointerXY,viewport};
      }
      return {ok:false,errorCode:'unsupported_action',error:'不支持的页面动作：'+action+'（支持的动作：'+supported+'）'};
    })(${JSON.stringify(elId)},${JSON.stringify(action)},${JSON.stringify(value)},${JSON.stringify(SUPPORTED_BROWSER_ACTIONS)})`).catch(err=>({
      ok:false,errorCode:'page_action_error',error:'页面控件操作失败：'+(err?.message||String(err)),
    }));
    if(outcome&&outcome.ok){
      const doneStage=outcome.valueMatched===true?'verified':'acted';
      const ov=await setTabFocusOverlay(tab,{
        stage:doneStage,
        label:focusLabel,
        elementId:elId,
        bounds:outcome.elementBounds||preProbe?.bounds||null,
        pointerXY:outcome.pointerXY||preProbe?.center||null,
        pulse:true,
        locale,
      });
      return {...outcome,title:wc.getTitle()||wc.getURL()||'',url:wc.getURL()||'',
        focusStage:doneStage,overlayVisibility:ov?.overlayVisibility||(tab.active&&!tab.blocked?'visible':'background_tab'),
        inputOccupied:false,focusStolenByApp:false};
    }
    return {...outcome,inputOccupied:false,focusStolenByApp:false};
  }
  return {command,close,cdpList,cdpOpen,cdpObserve,cdpAct,cdpFocus};
};
