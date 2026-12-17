/* 商城：官方分类导航 + 瀑布流 + 无限滚动 + 搜索/排序 */

const shop = {
  path: [],            // 已选分类路径 [{code,name}]：0=全部，1=L1，2=L1+L2 …（官方共 4 级）
  sort: 'overall',
  q: '',
  onlyNew: false,
  onlyDiscount: false,
  minDiscount: 0,      // 折扣力度下限（%），0=不限
  onlyDoptimal: false,
  page: 1,
  pageSize: 40,
  total: 0,
  loading: false,
  done: false,
  cursor: null,         // keyset 游标：扫描期间数据变动也不会重复/漏项
  seen: new Set(),      // 已渲染商品 code：前端兜底去重
  retry: 0,             // 连续「整页都是重复项」的次数（防死循环）
  cats: [],            // 分类节点（含 level / parent_code）
  counts: {},
  scrollBound: false,
  curTier: null,       // 当前正在追加的「价格梯度」段（见 tierOf）
};

/* ---------- 价格梯度（默认排序 overall 用） ----------
   梯度 3（原价 ≥699）→ 梯度 2（199~698）→ 梯度 1（<199），
   同一梯度内按折扣从高到低（后端已排好）。前端按梯度分段渲染并加标题，
   不同梯度之间用明显的分隔条区分。 */
function tierOf(it){
  const o = Number(it && it.origin_price);
  if(!(o > 0)) return 1;
  if(o >= 699) return 3;
  if(o >= 199) return 2;
  return 1;
}
const TIER_META = {
  3: {label: '梯度 3 · 原价 ¥699 以上', sub: '高档'},
  2: {label: '梯度 2 · 原价 ¥199–698', sub: '中档'},
  1: {label: '梯度 1 · 原价 ¥199 以下', sub: '低档'},
};

const SORTS = [
  ['overall', '官方推荐'], ['newest', '最新上架'], ['new', '新品优先'],
  ['priceAsc', '价格从低到高'], ['priceDesc', '价格从高到低'], ['discount', '折扣力度'],
];

/* ---------- 分类导航 ---------- */
async function loadCategories(){
  try{
    const d = await api('/api/categories');
    shop.cats = d.nodes || [];
    shop.counts = d.counts || {};
    // 「全部」的件数 = 所有一级分类之和（后端 counts 只按叶子分类统计）
    shop.allCount = (d.roots || []).reduce((s, c) => s + (shop.counts[c.code] || 0), 0);
  }catch(e){ shop.cats = []; shop.counts = {}; }
  renderCatbar();
}

function _children(code){
  return shop.cats.filter(c => (c.parent_code || '') === (code || ''));
}
function _node(code, name){
  return shop.cats.find(c => c.code === code) || {code: code, name: name || code};
}
function _cnt(code){ return code === 'ALL' ? (shop.allCount || 0) : (shop.counts[code] || 0); }
function catCode(){ return shop.path.length ? shop.path[shop.path.length-1].code : 'ALL'; }
function catName(){
  return shop.path.length ? (shop.path[shop.path.length-1].name || catCode()) : '全部商品';
}

/* ---------- 商城状态 <-> URL ----------
   搜索词/分类/排序/筛选都写进 query string，刷新或分享链接后能完整还原，
   不会「搜了个词，一刷新就回到全部商品」。
   参数刻意用短名（q/cat/sort/f 等），地址栏不至于太长。 */
function shopStateToQuery(){
  const p = new URLSearchParams();
  if(shop.q) p.set('q', shop.q);
  if(shop.path.length) p.set('cat', shop.path.map(n=>n.code).join(','));
  // 排序固定为「价格梯度 + 折扣降序」，不再写进 URL
  const f = [];
  if(shop.minDiscount) f.push('disc' + shop.minDiscount);
  if(f.length) p.set('f', f.join(','));
  return p.toString();
}

/* 把当前商城状态写回 URL（不动页签 hash）。
   默认 replace：分类/排序/筛选的连续调整不该在浏览器历史里堆一长串，
   否则用户按一次后退只退掉一个筛选条件，很烦。 */
function syncShopUrl(replace){
  if(typeof TAB_LIST !== 'undefined' && typeof tabFromHash === 'function'){
    // 不在商城页签时不写商城参数，避免污染其他页签的地址
    if(tabFromHash() !== 'shop') return;
  }
  const qs = shopStateToQuery();
  const url = location.pathname + (qs ? '?' + qs : '') + (location.hash || '');
  if(url !== location.pathname + location.search + location.hash){
    if(replace === false) history.pushState(null, '', url);
    else history.replaceState(null, '', url);
  }
}

/* 从 URL 还原商城状态（页面启动时调用，categories 必须先加载好） */
function applyShopStateFromUrl(){
  const p = new URLSearchParams(location.search);
  shop.q = p.get('q') || '';
  const cat = p.get('cat') || '';
  shop.path = cat
    ? cat.split(',').filter(Boolean).map(c => _node(c))
    : [];
  // 旧的 sort 参数（如 ?sort=new）已废弃：排序固定为梯度+折扣
  shop.sort = 'overall';
  // 「只看新品 / 只看打折 / 限时特优」三个开关已删除：旧链接里的
  // f=new 等标记忽略，否则用户会被锁在筛选状态且没有按钮可以取消。
  shop.onlyNew = false;
  shop.onlyDiscount = false;
  shop.onlyDoptimal = false;
  const f = (p.get('f') || '').split(',').filter(Boolean);
  const disc = f.find(x => /^disc\d+$/.test(x));
  shop.minDiscount = disc ? Number(disc.slice(4)) || 0 : 0;
  // 搜索框回填，否则刷新后输入框是空的但结果已过滤，看着很怪
  const el = $('searchInput');
  if(el) el.value = shop.q;
  // 还原路径后重画分类栏，否则刷新带 cat 参数的链接时，
  // 列表已按分类过滤（件数也对），但分类栏还停在「全部」。
  renderCatbar();
}

/* L1 选择（'ALL' = 全部商品） */
function pickRoot(code){
  shop.path = (code === 'ALL') ? [] : [_node(code)];
  syncShopUrl(); renderCatbar(); loadShop(true);
}
/* 深层选择：levelIndex 0=L1 1=L2 2=L3 3=L4，路径截断到该层后选中 */
function pickCat(code, levelIndex){
  // 一级的「全部」不是真实分类节点：选中它等于清空路径，
  // 否则面包屑会变成「全部商品 › 全商品」并多出一个无用的「上级」按钮。
  if(levelIndex === 0 && code === 'ALL'){ pickRoot('ALL'); return; }
  shop.path = shop.path.slice(0, levelIndex).concat([_node(code)]);
  syncShopUrl(); renderCatbar(); loadShop(true);
}
function goUp(){
  if(!shop.path.length) return;
  shop.path = shop.path.slice(0, -1);
  syncShopUrl(); renderCatbar(); loadShop(true);
}

const LEVEL_LABEL = ['二级', '三级', '四级'];

/* 分类 chip：全部平铺（换行即多行，不做折叠） */
function _chips(nodes, level){
  return nodes.map(k => '<button class="fchip' + (k.sel ? ' on' : '') +
    (_cnt(k.code) ? '' : ' empty') + '" onclick="pickCat(\'' + k.code + '\',' + level +
    ')" title="' + esc(k.name) + '">' + esc(k.name) +
    '<span class="n">' + _cnt(k.code) + '</span></button>').join('');
}

function renderCatbar(){
  const bar = $('catbar');
  const roots = shop.cats.filter(c => !c.parent_code && c.code !== 'ALL');
  if(!roots.length){
    bar.innerHTML = '<div class="note">分类树尚未抓取（首次扫描时自动同步官方分类）。可先点右上角「更新商品库」。</div>';
    return;
  }
  let h = '<div class="catpanel">';

  // 面包屑
  h += '<div class="crumb">' +
    '<span class="cpart' + (shop.path.length ? '' : ' on') + '" onclick="pickRoot(\'ALL\')">全部商品</span>' +
    shop.path.map((n, i) =>
      '<span class="sep">›</span><span class="cpart' + (i === shop.path.length - 1 ? ' on' : '') +
      '" onclick="pickCat(\'' + n.code + '\',' + i + ')">' + esc(n.name) + '</span>').join('') +
    '<span class="spacer"></span>' +
    '<span class="cnum">' + shop.total + ' 件</span>' +
    (shop.path.length ? '<button class="crumb-back" onclick="goUp()" title="返回上一级">↑ 上级</button>' : '') +
  '</div>';

  // 一级：全部 / 上衣 / 下装 / 其他
  const allNode = {code: 'ALL', name: '全部', sel: shop.path.length === 0};
  const l1 = [allNode].concat(
    roots.map(c => ({code: c.code, name: c.name, sel: !!(shop.path[0] && shop.path[0].code === c.code)})));
  h += '<div class="catrow"><span class="lvl">一级</span><div class="chips">' +
       _chips(l1, 0) + '</div></div>';

  // 二/三/四级：当前层级有子类才出现
  h += '<div class="catrows">';
  for(let lvl = 0; lvl < 3; lvl++){
    const parent = shop.path[lvl];
    if(!parent) break;
    const kids = _children(parent.code);
    if(!kids.length) break;
    const sel = shop.path[lvl + 1];
    const nodes = kids.map(k => ({code: k.code, name: k.name, sel: !!(sel && sel.code === k.code)}));
    h += '<div class="catrow"><span class="lvl">' + LEVEL_LABEL[lvl] + '</span><div class="chips">' +
         _chips(nodes, lvl + 1) + '</div></div>';
  }
  h += '</div></div>';
  bar.innerHTML = h;
  // 让当前选中的 chip 在行内可见（只动该行横向滚动，不滚动整页）
  const on = bar.querySelector('.fchip.on');
  const row = on && on.closest('.chips');
  if(on && row && row.scrollWidth > row.clientWidth){
    const r = on.getBoundingClientRect(), rr = row.getBoundingClientRect();
    if(r.left < rr.left || r.right > rr.right) row.scrollLeft += (r.left - rr.left) - 8;
  }
}

/* ---------- 工具条：只剩折扣筛选 ---------- */
function renderToolbar(){
  const tb = $('toolbar');
  tb.innerHTML =
    (shop.q ? '<span class="count-chip">搜索：' + esc(shop.q) + '</span>' : '') +
    '<label style="min-width:0">折扣 ≥</label>' +
    '<select id="discSel" onchange="setDiscount(this.value)">' +
      [0,20,30,50].map(v=>'<option value="'+v+'"'+(shop.minDiscount===v?' selected':'')+'>'+
        (v?('≥'+v+'%'):'不限')+'</option>').join('') +
    '</select>' +
    '<span class="spacer"></span>';
}

/* 折扣改动：先同步 URL 再重新加载，刷新或分享链接能还原档位。
   （排序已固定为「价格梯度 + 折扣降序」，不再提供排序下拉框。） */
function setDiscount(v){
  shop.minDiscount = Number(v) || 0; syncShopUrl(); loadShop(true);
}

/* ---------- 入口 ---------- */
async function loadShop(reset){
  if(reset){ shop.page = 1; shop.done = false; shop.total = 0; shop.retry = 0;
    shop.cursor = null; shop.seen.clear(); shop.curTier = null;
    $('grid').innerHTML = '<div class="tier-grid">'+skeleton(8)+'</div>'; }
  if(shop.loading || shop.done) return;
  shop.loading = true;
  try{
    const p = new URLSearchParams({page: shop.page, page_size: shop.pageSize,
      sort: shop.sort, category: catCode() === 'ALL' ? '' : catCode(), q: shop.q,
      only_new: shop.onlyNew ? 1 : 0, only_discount: shop.onlyDiscount ? 1 : 0,
      only_doptimal: shop.onlyDoptimal ? 1 : 0,
      min_discount: shop.minDiscount || 0});
    if(shop.cursor) p.set('cursor', shop.cursor);
    const d = await api('/api/catalog?' + p.toString());
    shop.total = d.total;
    renderToolbar();
    // 面包屑里的件数随结果更新（分类刚切换时先渲染的画面是上一档的数字）
    const chip = document.querySelector('#catbar .crumb .cnum');
    if(chip) chip.textContent = d.total + ' 件';
    // 兜底去重：即便后端分页异常或切换竞态，同一 code 也只渲染一次
    const items = d.items || [];
    const fresh = items.filter(it => {
      if(!it || !it.code || shop.seen.has(it.code)) return false;
      shop.seen.add(it.code);
      return true;
    });
    // 按价格梯度分段渲染：每段一个标题 + 自己的瀑布流容器（.tier-grid）。
    // 跨页时可能正好停在某个梯度中间，延续该段追加到它的容器里。
    const appendTiles = (items) => {
      const grid = $('grid');
      if(!items.length) return;
      if(shop.page === 1) grid.innerHTML = '';
      // 把 items 按连续相同梯度切块
      const blocks = [];
      for(const it of items){
        const t = tierOf(it);
        const last = blocks[blocks.length - 1];
        if(last && last.tier === t) last.items.push(it);
        else blocks.push({tier: t, items: [it]});
      }
      for(const b of blocks){
        let sec = null;
        const secs = grid.querySelectorAll('.tier-sec');
        if(secs.length && secs[secs.length - 1].dataset.tier === String(b.tier)){
          sec = secs[secs.length - 1];        // 延续当前最后一段
        }
        if(!sec){
          const meta = TIER_META[b.tier];
          grid.insertAdjacentHTML('beforeend',
            '<div class="tier-sec" data-tier="'+b.tier+'">'+
              '<div class="tier-head"><span class="tier-label">'+esc(meta.label)+'</span>'+
                '<span class="tier-sub">'+esc(meta.sub)+'</span></div>'+
              '<div class="tier-grid"></div></div>');
          sec = grid.querySelectorAll('.tier-sec')[grid.querySelectorAll('.tier-sec').length - 1];
        }
        const tg = sec.querySelector('.tier-grid');
        tg.insertAdjacentHTML('beforeend', b.items.map(tileHtml).join(''));
      }
    };
    appendTiles(fresh);
    shop.page += 1;
    shop.cursor = d.next_cursor || null;
    const reachedEnd = !items.length || !d.next_cursor ||
      (!shop.cursor && (shop.page-1)*shop.pageSize >= d.total);
    if(reachedEnd){
      shop.done = true;
      if(!d.total){
        const hasFilter = shop.q || shop.onlyNew || shop.onlyDiscount ||
          shop.onlyDoptimal || shop.minDiscount || shop.path.length;
        $('grid').innerHTML = '<div class="empty">' +
          (hasFilter ? '当前筛选条件下没有商品，试试取消部分筛选。'
                     : '暂无商品。点右上角「更新商品库」开始抓取官方商品（约 1–2 分钟）。') +
          '</div>';
      }
    }else if(!fresh.length && shop.retry < 3){
      // 整页都是已渲染过的商品：继续取下一页，避免滚动到底后卡住
      shop.retry += 1;
      shop.loading = false;
      return loadShop(false);
    }else{
      shop.retry = 0;
    }
  }catch(e){
    $('grid').innerHTML = '<div class="empty">加载失败：'+esc(e.message)+'</div>';
  }
  shop.loading = false;
  bindScroll();
}

/* 无限滚动 */
function bindScroll(){
  if(shop.scrollBound) return;
  shop.scrollBound = true;
  const sent = $('sentinel');
  if(!window.IntersectionObserver){ return; }
  new IntersectionObserver(entries=>{
    if(entries[0].isIntersecting && !$('tab-shop').style.display) loadShop(false);
  }, {rootMargin:'600px'}).observe(sent);
}

/* ---------- 卡片 ---------- */
function tagsHtml(it){
  const t = [];
  if(it.is_new) t.push('<span class="tag new">新品</span>');
  const idn = it.identity || [];
  if(idn.indexOf('time_doptimal') >= 0) t.push('<span class="tag hot">限时特优</span>');
  if(idn.indexOf('concessional_rate') >= 0) t.push('<span class="tag sale">超值精选</span>');
  if(idn.indexOf('revision') >= 0) t.push('<span class="tag">可改裤长</span>');
  if(it.subscribed) t.push('<span class="tag sub">已关注</span>');
  return t.join('');
}

/* 折扣档位 → 颜色深浅：50%+ 最深、30%+ 次之、10%+ 最浅；
   <10% 视为几乎没打折，不用红色（价格保持默认黑、折扣标签灰色）。 */
function discTierClass(pct){
  const d = Number(pct) || 0;
  if(d >= 50) return 'd50';
  if(d >= 30) return 'd30';
  if(d >= 10) return 'd10';
  return '';
}

function tileHtml(it){
  const hasDisc = it.discount_pct > 0;
  const tierCls = discTierClass(it.discount_pct);
  const disc = hasDisc
    ? '<span class="d">-'+it.discount_pct+'%</span>' : '';
  const origin = (it.origin_price && it.origin_price > it.cur_price)
    ? '<span class="o">¥'+it.origin_price+'</span>' : '';
  const pic = it.main_pic
    ? imgTag(it.main_pic, null, 'pic', it.name)
    : '<div class="pic"></div>';
  // 只显示卡内**实际商品**的货号（标题货号常与卡内 SKU 不符，如 482970 的卡里
  // 全是 488223/491588 的颜色）。多个货号时全部列出。
  const nos = it.item_nos || (it.item_no ? [it.item_no] : []);
  const entry = nos.length
    ? '<span class="card-code">'+esc(nos.join('、'))+'</span>'
    : '';
  // 性别放在标题前（男款/男女同款 这种写法），尺码基准一眼可见
  const genderTag = genderTagHtml(it.gender);
  // 布局：图片在左，文字信息在右（价格放大突出）；整张卡片一块浅色底纹
  return '<div class="tile" data-code="'+it.code+'" onclick="openDetail(\''+it.code+'\')">'+
      '<div class="tile-inner">'+
        '<div class="tile-pic">'+
          pic +
          '<button class="subbtn'+(it.subscribed?' on':'')+'" onclick="event.stopPropagation();'+
            'quickSubscribe(\''+it.code+'\',this)">'+(it.subscribed?'监控中':'加入监控')+'</button>'+
          '<button class="delbtn" data-delcard="'+it.code+'" title="从商城移除（不会自动加回来）"'+
            ' onclick="event.stopPropagation();hideCard(\''+it.code+'\',this)">✕</button>'+
        '</div>'+
        '<div class="tile-info">'+
          '<div class="nm">'+genderTag+'<span class="nm-text" title="'+esc(it.name||it.code)+'">'+esc(shortName(it.name||it.code))+'</span></div>'+
          '<div class="pr'+(tierCls?' '+tierCls:'')+'"><span class="p">¥'+(it.cur_price??'-')+'</span>'+origin+disc+'</div>'+
          '<div class="tags">'+tagsHtml(it)+entry+'</div>'+
        '</div>'+
      '</div>'+
    '</div>';
}

function skeleton(n){
  let h = '';
  for(let i=0;i<n;i++){
    const w = 150 + Math.round(Math.random()*70);
    h += '<div class="tile"><div class="skel" style="height:'+w*1.33+'px"></div>'+
      '<div class="skel" style="height:14px;margin:9px 0 6px"></div>'+
      '<div class="skel" style="height:14px;width:40%"></div></div>';
  }
  return h;
}

/* 局部同步某张卡片的「已关注」状态（不整页重载）。
   在详情页点了关注/取消后调用：背后的商城卡片要立刻跟着变，
   否则关掉抽屉会看到「详情说监控中、卡片还说加入监控」的矛盾。
   只改按钮和标签，不动图片——整页 loadShop 会让所有图片重新请求、滚动跳位。 */
function syncTileSubscribed(code, subscribed){
  const tile = document.querySelector('.tile[data-code="'+code+'"]');
  if(!tile) return;
  const on = !!subscribed;
  // 右上角按钮：文字 + 绿色高亮态
  const btn = tile.querySelector('.subbtn');
  if(btn){
    btn.textContent = on ? '监控中' : '加入监控';
    btn.classList.toggle('on', on);
  }
  // 标签行里的「已关注」：存在则保留，不存在则补上（保持在 tagsHtml 的原位置）
  const tags = tile.querySelector('.tags');
  if(tags){
    const has = !!tags.querySelector('.tag.sub');
    if(on && !has){
      const el = document.createElement('span');
      el.className = 'tag sub';
      el.textContent = '已关注';
      tags.insertBefore(el, tags.firstChild);
    }else if(!on && has){
      const el = tags.querySelector('.tag.sub');
      if(el) el.remove();
    }
  }
}

/* ---------- 卡片局部更新（不重载列表） ----------
   整页 loadShop 会让所有图片重新请求、滚动位置跳位，所以「数据变了」
   这类同步必须走局部更新：只改数字和按钮，不动 <img>。 */

/* 用一批最新数据刷新单张卡片的可见状态 */
function patchTile(tile, it){
  if(!tile || !it) return;
  // 关注状态（按钮 + 「已关注」标签）
  syncTileSubscribed(it.code, !!it.subscribed);
  // 价格
  const pr = tile.querySelector('.pr');
  if(pr){
    const hasDisc = it.discount_pct > 0;
    const disc = hasDisc ? '<span class="d">-'+it.discount_pct+'%</span>' : '';
    const origin = (it.origin_price && it.origin_price > it.cur_price)
      ? '<span class="o">¥'+it.origin_price+'</span>' : '';
    const tierCls = discTierClass(it.discount_pct);
    pr.classList.remove('d50','d30','d10');
    if(tierCls) pr.classList.add(tierCls);
    pr.innerHTML = '<span class="p">¥'+(it.cur_price??'-')+'</span>'+origin+disc;
  }
  // 标签（新品/活动）可能变化，但保留货号那一项
  const tags = tile.querySelector('.tags');
  if(tags){
    const codeEl = tags.querySelector('.card-code');
    const codeHtml = codeEl ? codeEl.outerHTML : '';
    tags.innerHTML = tagsHtml(it) + codeHtml;
  }
}

/* 按 code 列表更新指定卡片 */
async function updateTiles(codes){
  const list = (codes || []).filter(Boolean);
  if(!list.length || !tabVisible('shop')) return;
  try{
    const d = await api('/api/tiles?codes=' + encodeURIComponent(list.join(',')));
    (d.items || []).forEach(it => {
      patchTile(document.querySelector('.tile[data-code="'+it.code+'"]'), it);
    });
  }catch(e){ /* 局部刷新失败不影响主流程 */ }
}

/* 更新当前屏幕上可见的卡片（轮询发现数据变化时调用）。
   用 IntersectionObserver 之外的简单判断：卡片在视口内或附近才算可见，
   避免一页 40 张卡全部请求。 */
async function updateVisibleTiles(){
  if(!tabVisible('shop')) return;
  const vh = window.innerHeight || 800;
  const codes = [];
  document.querySelectorAll('.tile[data-code]').forEach(t => {
    const r = t.getBoundingClientRect();
    if(r.bottom > -200 && r.top < vh + 400) codes.push(t.dataset.code);
  });
  await updateTiles(codes);
}

/* ---------- 顶栏动作 ---------- */
function doSearch(){
  const q = $('searchInput').value.trim();
  shop.q = q;
  if(!tabVisible('shop')){
    // 在关注/变价等页签里搜索：必须切回商城才能看到结果。
    // 先把 URL 改好（去掉 hash、带上新的 q），再用 replace 切页签，
    // 避免在历史记录里多压一条「中间态」。
    const qs = shopStateToQuery();
    history.pushState(null, '', location.pathname + (qs ? '?' + qs : ''));
    switchTab('shop', true);      // switchTab 内部会 loadShop(true)
    return;
  }
  // 搜索用 push：用户按后退能回到上一个搜索词，符合直觉
  syncShopUrl(false);
  loadShop(true);
}
function clearSearch(){
  $('searchInput').value=''; shop.q=''; syncShopUrl(false); loadShop(true);
}

/* 从商城移除卡片（隐藏，不是物理删除）。
   两步确认：第一次点变成「确认移除？」，4 秒内再点才执行。
   不用 window.confirm —— 在 iframe/预览环境里 confirm 会直接返回 false。 */
const hideArm = {}, hideTimer = {};
function hideCard(code, btn){
  if(hideArm[code]){
    clearTimeout(hideTimer[code]); delete hideTimer[code]; delete hideArm[code];
    if(btn){ btn.disabled = true; btn.textContent = '…'; }
    postJson('/api/catalog/'+code+'/hide', {})
      .then(r=>{
        // 直接移除 DOM，避免整页重排导致滚动位置跳动
        const tile = document.querySelector('.tile[data-code="'+code+'"]');
        if(tile) tile.remove();

        // 总件数同步减一
        shop.total = Math.max(0, (shop.total||1) - 1);
        const chip = document.querySelector('#catbar .crumb .cnum');
        if(chip) chip.textContent = shop.total + ' 件';
        show('已从商城移除'+(r && r.name ? '：'+esc(r.name) : '')+
             '（可在「已隐藏」标签页恢复）');
        // 隐藏后分类件数、已隐藏角标都要更新（不重载商城，卡片已就地移除）
        syncHiddenChange({reloadShop: false});
      })
      .catch(e=>{
        show('移除失败：'+esc(e.message), true);
        if(btn){ btn.disabled = false; btn.textContent = '✕'; }
      });
    return;
  }
  hideArm[code] = true;
  if(btn){ btn.textContent = '确认?'; btn.style.background = 'var(--accent)';
           btn.style.color = '#fff'; }
  hideTimer[code] = setTimeout(()=>{
    delete hideTimer[code]; delete hideArm[code];
    if(btn){ btn.textContent = '✕'; btn.style.background = ''; btn.style.color = ''; }
  }, 4000);
}

async function quickSubscribe(code, btn){
  const on = btn.classList.contains('on');
  const done = busyBtn(btn);
  let nextOn = on;
  try{
    if(on){
      const r = await api('/api/subscribe/'+code, {method:'DELETE'});
      nextOn = false;
      const w = r && r.cleared ? (r.cleared.watches||0) : 0;
      show('已停止监控 '+code+'，并清空了期望价格'+(w?('和 '+w+' 个色码标记'):''));
    }else{
      const r = await postJson('/api/subscribe', {code});
      nextOn = true;
      // 监控只负责采集，本身不发通知。必须再设「期望价格」或点色码才会推。
      show('已加入监控 '+code+
           (r.collect && r.collect.ok ? '（已采集 SKU '+(r.collect.skus||0)+'）' : '')+
           '。监控本身不发通知：要收降价提醒请设期望价格，要收补货提醒请点具体色码格子。');
      if(typeof loadMonitor === 'function' && $('tab-monitor').style.display !== 'none') loadMonitor();
    }
  }catch(e){
    show('操作失败：'+esc(e.message), true);
  }finally{
    // 关键：把新状态交给 done()，否则它会用忙碌前的旧文字覆盖掉。
    // class 也交给它——done 内部会整体替换 className，外面再 toggle 是无效的。
    const txt = nextOn ? '监控中' : '加入监控';
    done(txt, nextOn ? 'subbtn on' : 'subbtn');
    // 同步标签行里的「已关注」（按钮变了但标签没变会自相矛盾）
    syncTileSubscribed(code, nextOn);
  }
  // 角标、关注页、设置页统计统一走同步中心
  syncSubscribeChange(code, nextOn);
}

/* 关注数角标 = 正在监控的商品数（不是提醒规则条数） */
async function refreshBadges(){
  try{
    const st = await api('/api/catalog/stats');
    const el = $('badge-monitor');
    const n = st.monitoring || 0;
    if(el) el.textContent = n ? String(n) : '';
  }catch(e){}
}
