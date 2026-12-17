/* 通用工具：DOM / 请求 / 格式化 / 灯箱（全局，无模块化构建） */
const $ = id => document.getElementById(id);

function esc(s){ return String(s==null?'':s).replace(/[&<>"]/g,c=>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }

/* 展示用商品名：只保留第一个「/」前的部分。
   官网商品名常带「/长袖衬衣休闲纯棉薄外套」「/水洗产品」这类补充关键词，
   是给搜索用的，界面里显性显示很啰嗦。原始 name 仍保留在数据里用于搜索/alt。 */
function shortName(name){
  const s = String(name == null ? '' : name);
  const i = s.search(/[\/／]/);
  return i > 0 ? s.slice(0, i).trim() : s;
}

function show(msg, isErr){
  $('msg').innerHTML = '<div class="msg' + (isErr?' err':'') + '">' + msg + '</div>';
  if(!isErr) setTimeout(()=>{ if($('msg').innerText===msg) $('msg').innerHTML=''; }, 6000);
}
function clearMsg(){ $('msg').innerHTML=''; }

/* 按钮忙碌态：点击后立刻禁用并显示 spinner，避免「点了没反应」的错觉。
   用法：const done = busyBtn(btn); ... await ...; done();
   重复点击在忙碌期间会被直接忽略（按钮已 disabled）。 */
function busyBtn(btn, label){
  if(!btn || btn.disabled) return ()=>{};
  const html = btn.innerHTML;
  const cls = btn.className;
  btn.disabled = true;
  btn.dataset.busy = '1';
  btn.innerHTML = '<span class="spin"></span>' + (label ? ' ' + label : '');
  /* done(newText, newClass)：恢复按钮。
     - 不传参：恢复点击前的文字和样式（最常用）
     - 传 newText：用新文字替代（例如「加入监控」→「监控中」），
       否则忙碌态结束后会把刚设的新文字又覆盖回旧的，
       表现为「状态其实变了，但按钮看起来没变，要刷新才对」。 */
  return function(newText, newClass){
    btn.disabled = false;
    delete btn.dataset.busy;
    if(newText !== undefined){
      btn.textContent = newText;
      if(newClass !== undefined) btn.className = newClass;
    }else{
      btn.innerHTML = html;
      btn.className = cls;
    }
  };
}

/* 按选择器找按钮并进入忙碌态（onclick 里常用 this，但有些是程序调用） */
function busySel(sel, label){
  return busyBtn(document.querySelector(sel), label);
}

/* 性别标签（卡片/监控/详情共用）。
   官网把中性款标成「男装/男女同款」或「女装/男女同款」——两者尺码基准不同
   （男装 XS 与女装 XS 的实际围度差很多），所以必须保留基准版型。
   g 形如：男装 / 女装 / 男女同款（男装）/ 男女同款（女装）/ 男女同款
   展示成「男款/男女同款」「女款/男女同款」——与官网原写法一致，
   基准版型在前、中性在后，用户一眼看出该按哪个版型选码。 */
function genderText(g){
  if(!g) return '';
  const m = String(g).match(/^男女同款（(.+)）$/);
  if(m){
    const base = m[1].replace('装', '款');     // 男装 -> 男款
    return base + '/男女同款';
  }
  // 单性别也用「款」保持口径一致：男装 -> 男款
  return String(g).replace('装', '款');
}
function genderTagHtml(g){
  if(!g) return '';
  const txt = genderText(g);
  const m = String(g).match(/^男女同款（(.+)）$/);
  const tip = m ? '男女同款，按' + m[1] + '版型与尺码基准' : '';
  return '<span class="tag gender"' + (tip ? ' title="'+esc(tip)+'"' : '') + '>' +
    esc(txt) + '</span>';
}

async function api(url, opt){
  const r = await fetch(url, opt);
  if(!r.ok){ let d={}; try{d=await r.json()}catch(e){}
    throw new Error(d.detail || ('HTTP '+r.status)); }
  return r.json();
}
const postJson = (url, body) => api(url, {method:'POST',
  headers:{'Content-Type':'application/json'}, body:JSON.stringify(body||{})});

/* 图片 URL
   实测（2026-09-21）：
   1) 官网图片 CDN 按 TLS 指纹拦截 Python/OpenSSL（HTTP 567 AccessDeny），curl/浏览器正常
      → 前端直连 CDN，失败时逐级回退到后端 /img 代理；
   2) 分辨率档位并非都存在：/main/first/ 只有 561(1200px) 与 1000(2100px)，225 会 404；
      /sku/ 的 225(480px)/561/1000 均可用。
   因此默认用接口返回的原路径（保证存在），仅详情大图主动升到 1000 并在失败时回退。*/
const IMG_BASE = 'https://www.uniqlo.cn/';

function _imgPath(pic, w){
  let p = String(pic).replace(/^\//,'');
  if(w) p = p.replace(/\/(first|sku)\/\d+\//, '/$1/' + w + '/');
  return p;
}
function imgUrl(pic, w){
  if(!pic) return '';
  return IMG_BASE + _imgPath(pic, w);
}
function imgProxyUrl(pic, w){
  if(!pic) return '';
  const p = _imgPath(pic, w);
  return '/img/' + p + (w ? ('?w=' + w) : '');
}
/* <img>：w 为空 = 用原路径；失败链 高清档 → 原路径 → 本地代理 → 隐藏 */
function imgTag(pic, w, cls, alt, extraAttrs){
  if(!pic) return '';
  return '<img class="'+esc(cls||'')+'" loading="lazy" src="'+esc(imgUrl(pic,w))+
    '" data-fb="'+esc(imgUrl(pic,null))+'" data-fb2="'+esc(imgProxyUrl(pic,null))+'" alt="'+esc(alt||'')+
    '" onerror="imgFallback(this)" '+(extraAttrs||'')+'>';
}
function imgFallback(el){
  if(!el.getAttribute('data-fb-used')){
    el.setAttribute('data-fb-used','1');
    const fb = el.getAttribute('data-fb');
    if(fb && el.src !== fb){ el.src = fb; return; }
  }
  if(!el.getAttribute('data-fb2-used')){
    el.setAttribute('data-fb2-used','1');
    const fb2 = el.getAttribute('data-fb2');
    if(fb2){ el.src = fb2; return; }
  }
  el.style.visibility = 'hidden';
}

function fmtTime(ts, withTime){
  if(!ts) return '未采集';
  const d = new Date(ts*1000);
  const opt = withTime===false
    ? {month:'numeric',day:'numeric'}
    : {month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false};
  return d.toLocaleString('zh-CN', opt);
}
function fmtDay(ts){
  if(!ts) return '';
  return new Date(ts*1000).toLocaleDateString('zh-CN',{month:'numeric',day:'numeric'});
}
function kindText(k){
  return {OUT:'断货',IN:'补货',LOW:'低库存',TRANSIT:'在途',
          PRICE_DOWN:'降价',PRICE_UP:'涨价',TARGET_HIT:'达标',GONE:'下架'}[k]||k;
}

/* ---------- 灯箱 ---------- */
let gallery = [], gIdx = 0, gScale = 1, gX = 0, gY = 0, gDrag = null;

function collectGallery(){
  gallery = [...document.querySelectorAll('img.thumb, img.thumb-sm, img.chip, img.shot')]
    .filter(i=>i.style.display!=='none' && i.src)
    .map(i=>i.src);
}
function applyZoom(){ $('lbi').style.transform = 'translate('+gX+'px,'+gY+'px) scale('+gScale+')'; }
function updateCount(){ $('lbcount').textContent = gallery.length ? (gIdx+1)+' / '+gallery.length : ''; }
function resetView(){ gScale = 1; gX = 0; gY = 0; applyZoom(); }
function viewImg(src){
  collectGallery();
  gIdx = Math.max(0, gallery.indexOf(src));
  resetView();
  $('lbi').src = src;
  $('lb').style.display = 'flex';
  updateCount();
}
function lbNav(d){
  if(!gallery.length) return;
  gIdx = (gIdx + d + gallery.length) % gallery.length;
  resetView();
  $('lbi').src = gallery[gIdx];
  updateCount();
}
function toggleZoom(e){
  e.stopPropagation();
  gScale = gScale > 1.5 ? 1 : 2;
  if(gScale===1){ gX=0; gY=0; }
  applyZoom();
}
function hideImg(){
  $('lb').style.display = 'none';
  $('lbi').src = '';
  gallery = []; gDrag = null;
}
document.addEventListener('keydown', e=>{
  const lb = $('lb');
  if(lb && lb.style.display==='flex'){
    if(e.key==='Escape') hideImg();
    else if(e.key==='ArrowRight') lbNav(1);
    else if(e.key==='ArrowLeft') lbNav(-1);
    return;
  }
  if(e.key==='Escape' && typeof closeDrawer==='function') closeDrawer();
});
document.addEventListener('wheel', e=>{
  if($('lb').style.display!=='flex') return;
  e.preventDefault();
  gScale = Math.min(4, Math.max(0.6, gScale + (e.deltaY<0?0.2:-0.2)));
  applyZoom();
}, {passive:false});
document.addEventListener('mousedown', e=>{
  if($('lb').style.display!=='flex') return;
  if(e.target.id!=='lbi') return;
  e.preventDefault();
  gDrag = {x:e.clientX, y:e.clientY, ox:gX, oy:gY};
  $('lbi').style.cursor = 'grabbing';
});
document.addEventListener('mousemove', e=>{
  if(!gDrag) return;
  gX = gDrag.ox + (e.clientX - gDrag.x);
  gY = gDrag.oy + (e.clientY - gDrag.y);
  applyZoom();
});
document.addEventListener('mouseup', ()=>{
  if(gDrag){ gDrag = null; $('lbi').style.cursor = 'grab'; }
});

/* ---------- 页签 ---------- */
const TAB_LIST = ['shop','monitor','changes','events','hidden','settings'];

/* 切换页签并同步到 URL（#monitor 等）。
   hash 部分标记页签，query 部分保留商城状态——切到别的页签再切回来，
   搜索词和筛选条件还在（地址栏也还留着，刷新可还原）。
   replace 模式用于「初始化时回填」，避免在浏览器历史里堆一条。 */
function switchTab(t, replace){
  if(TAB_LIST.indexOf(t) < 0) t = 'shop';
  document.querySelectorAll('.tab').forEach(x=>x.classList.toggle('on', x.dataset.tab===t));
  TAB_LIST.forEach(x=>{
    const el = $('tab-'+x); if(el) el.style.display = (x===t?'':'none');
  });
  // 同步 URL：商城用空 hash（地址栏更干净），其他页签带 #name。
  // query 原样保留——它承载商城的搜索/分类/筛选状态。
  const want = (t === 'shop') ? '' : '#' + t;
  const url = location.pathname + location.search + want;
  if(url !== location.pathname + location.search + location.hash){
    if(replace) history.replaceState(null, '', url);
    else history.pushState(null, '', url);
  }
  if(t==='monitor' && typeof loadMonitor==='function') loadMonitor();
  if(t==='changes' && typeof loadChanges==='function') loadChanges();
  if(t==='events' && typeof loadEvents==='function') loadEvents();
  if(t==='hidden' && typeof loadHidden==='function') loadHidden();
  if(t==='settings' && typeof loadSettings==='function') loadSettings();
  if(t==='settings' && typeof loadNetInfo==='function') loadNetInfo();
  if(t==='shop' && typeof loadShop==='function') loadShop(true);
  window.scrollTo({top:0});
}

/* 从 hash 解析页签（刷新/直接访问带 hash 的链接时用） */
function tabFromHash(){
  const h = (location.hash || '').replace(/^#/, '').trim();
  return TAB_LIST.indexOf(h) >= 0 ? h : 'shop';
}

/* 浏览器前进/后退：URL 可能同时改了页签(hash)和商城状态(query)，
   两者都要跟随，否则后退回搜索页会看到「搜索框空了但地址带 q」。 */
window.addEventListener('popstate', function(){
  const t = tabFromHash();
  const on = document.querySelector('.tab.on');
  if(!on || on.dataset.tab !== t){
    switchTab(t, true);
    return;
  }
  // 同一页签但 query 变了（商城前进后退）：按新 URL 还原状态并重载
  if(t === 'shop' && typeof applyShopStateFromUrl === 'function'){
    applyShopStateFromUrl();
    loadShop(true);
  }
});
/* hash 直接手改（如手动在地址栏改 #settings）也要跟随 */
window.addEventListener('hashchange', function(){
  const t = tabFromHash();
  const on = document.querySelector('.tab.on');
  if(on && on.dataset.tab === t) return;
  switchTab(t, true);
});
