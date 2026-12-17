/* 监控列表（订阅中商品）+ 尺码订阅 + 预期价/刷新/暂停/删除 */

const monitorExpanded = new Set();

/* 按 6 位货号添加关注：走官方搜索接口，不依赖本地商品库。
   同一货号在官网可能拆成多个入口（不同 productCode，各管一批颜色），
   这里会把该货号下的全部入口一起加进来；只想加某一个入口时，
   在商城/详情里直接对那个入口点「关注降价」。 */
async function addByCode(btn){
  const el = $('addCode');
  const code = (el.value || '').trim();
  if(!/^\d{6}$/.test(code)){ show('请输入 6 位商品货号，如 486612', true); return; }
  // 防止连点重复提交（按钮会进入忙碌态；回车触发时没有 btn 就锁输入框）
  const done = btn ? busyBtn(btn, '查询中…') : null;
  if(!btn){ el.disabled = true; }
  show('<span class="spin"></span> 正在查询官方接口并采集库存…');
  try{
    const r = await postJson('/api/products', {code});
    const n = (r.added||[]).length + (r.upgraded||[]).length;
    const names = [].concat(r.added||[], r.upgraded||[])
      .map(a=>a.item_no+' ¥'+(a.cur_price??'-')).join(' · ');
    const skipped = (r.skipped||[]).length;
    let msg = '已加入监控 '+esc(code)+'：'+n+' 个入口';
    if(names) msg += '（'+esc(names)+'）';
    if(skipped) msg += '，'+skipped+' 个已在监控中';
    const kids = (r.kids||[]).length;
    if(kids) msg += '，'+kids+' 个童装入口已跳过';
    // 采集失败要告诉用户，否则「加进去了但没数据」看起来像没成功
    const bad = [].concat(r.added||[], r.upgraded||[]).filter(a=>a && a.ok === false);
    if(bad.length) msg += '；'+bad.length+' 个入口采集失败（稍后自动重试）';
    show(msg, !n);
    el.value = '';
    // 按货号添加会同时升级多个入口：走同步中心统一刷新，
    // 否则商城里的这些卡片要等下次刷新才显示「监控中」。
    (r.added||[]).concat(r.upgraded||[]).forEach(a => syncSubscribeChange(a.code, true));
    await loadMonitor();
  }catch(e){
    show('添加失败：'+esc(e.message), true);
  }finally{
    if(done) done();
    if(!btn) el.disabled = false;
  }
}

/* 提醒规则按商品分组：{product_code: [{size,color,size_no,color_no,...}]} */
function _watchesByProduct(watches){
  const m = {};
  (watches||[]).forEach(w=>{
    (m[w.product_code] = m[w.product_code] || []).push(w);
  });
  return m;
}

/* 商品身份标签（与商城卡片同口径）：超值精选 = 永久降价，限时特优 = 限时活动价。
   /api/products 返回的 identity 是 JSON 字符串（数据库原样），这里兼容数组/字符串两种。 */
function promoBadgesHtml(identity){
  let idn = identity;
  if(typeof idn === 'string'){
    try{ idn = JSON.parse(idn); }catch(e){ idn = []; }
  }
  if(!Array.isArray(idn)) idn = [];
  const out = [];
  if(idn.indexOf('time_doptimal') >= 0) out.push('<span class="tag hot">限时特优</span>');
  if(idn.indexOf('concessional_rate') >= 0) out.push('<span class="tag sale">超值精选</span>');
  return out.join('');
}

/* 一条提醒规则的可读描述 */
function watchLabel(w){
  if(!w.size && !w.color) return '整商品';
  const c = w.color || '任意色';
  const s = w.size || '任意码';
  return c + ' · ' + s;
}

/* 色码提醒 chips（卡片和底部汇总共用） */
function watchChipsHtml(list){
  return (list || []).filter(w=>w.size||w.color).map(w =>
    '<span class="wchip" title="点击移除这条提醒">'+
      esc(watchLabel(w))+
      '<button class="link" style="padding:0 0 0 5px;font-size:14px;line-height:1"'+
        ' onclick="event.stopPropagation();delWatch('+w.id+')" title="移除">×</button>'+
    '</span>').join('');
}

/* 只刷新某张关注卡片的「库存提醒」行（点矩阵格子后调用）。
   以前靠整页 loadMonitor 重载，会先变「加载中…」再重画 → 用户看到闪一下。
   现在只改这一小块 DOM，矩阵和其他卡片纹丝不动。 */
async function refreshMonitorChips(code, prefetched){
  const row = document.getElementById('alert_'+code);
  if(!row) return;
  try{
    const all = prefetched || await api('/api/watches');
    const wmap = _watchesByProduct(all);
    const mine = (wmap[code] || []).filter(w=>w.size||w.color);
    const box = row.querySelector('.wchips');
    if(mine.length){
      row.style.display = '';
      if(box) box.innerHTML = watchChipsHtml(mine);
    }else{
      row.style.display = 'none';
      if(box) box.innerHTML = '';
    }
    // 底部的色码提醒汇总也一起更新（不重绘关注卡片）
    loadWatches(all);
  }catch(e){ /* 局部刷新失败不影响主流程 */ }
}

/* 关注商品分组：与商城共用同一套自定义分类（taxonomy.py）：
   上衣 → 外套（羽绒服 / 摇粒绒 / 其他外套）、内搭（短袖 / 长袖）
   下装 → 裤装（外裤 / 里裤）、裙子、裙裤
   其他
   商品分类取自 /api/products 返回的 cat 字段（叶子 code），
   节点名称与层级取自 /api/categories（后端 taxonomy.NODES）。 */
async function monitorCatTree(){
  if(typeof shop !== 'undefined' && shop.cats && shop.cats.length) return shop.cats;
  try{
    const d = await api('/api/categories');
    if(typeof shop !== 'undefined'){ shop.cats = d.nodes || []; shop.counts = d.counts || {}; }
    return d.nodes || [];
  }catch(e){ return []; }
}

async function loadMonitor(){
  const box = $('products');
  // 关键：加载中不要清空已有内容。
  // 以前这里先把 #products 替换成「加载中…」，43 张卡片瞬间塌成一行，
  // 浏览器立即把滚动位置夹到 0；等数据回来重新渲染时页面已经在顶部了。
  // 轮询（每 20 秒）一检测到后台采集更新就会调 loadMonitor，于是表现为
  // 「关注页老是莫名其妙回到顶端」。只有首次空页面才显示 spinner。
  if(!box.querySelector('.card')) box.innerHTML = '<div class="empty"><span class="spin"></span> 加载中…</div>';
  const keepY = window.scrollY;
  try{
    const [rows, watches] = await Promise.all([api('/api/products'), api('/api/watches')]);
    const wmap = _watchesByProduct(watches);
    if(!rows.length){
      $('products').innerHTML = '<div class="empty">还没有关注商品。到「商城」点卡片右上角「加入监控」，'+
        '或在详情里订阅，即可开始监控价格与尺码库存。</div>';
      loadWatches(watches); return;
    }
    // 按自定义分类（cat）分组：先按叶子 code 归桶，再按 taxonomy 的树层级渲染。
    const catNodes = await monitorCatTree();
    const buckets = {};
    rows.forEach(p => {
      const c = p.cat || 'other';
      (buckets[c] = buckets[c] || []).push(p);
    });
    // 组内按折扣从高到低（当前折扣 = 已降百分比），同折扣按现价从高到低，
    // 再按货号稳定排序。折扣越高越接近清仓底价，更值得优先看。
    const discountPct = p => {
      const o = Number(p.origin_price), c = Number(p.cur_price);
      return (o > 0 && c > 0 && c < o) ? (o - c) / o : 0;
    };
    const byPrice = (a, b) => {
      // 点亮星标的置顶（同一小组内），其余再按折扣降序
      const sa = a.starred ? 1 : 0, sb = b.starred ? 1 : 0;
      if(sa !== sb) return sb - sa;
      const da = discountPct(a), db = discountPct(b);
      if(da !== db) return db - da;
      const pa = Number(a.cur_price), pb = Number(b.cur_price);
      if((pa || 0) !== (pb || 0)) return (pb || 0) - (pa || 0);
      return String(a.item_no || a.code).localeCompare(String(b.item_no || b.code));
    };
    const cardHtml = p => {
      // 折扣用百分比显示（与商城卡片口径一致），不再显示降价金额
      const downPct = (p.origin_price && p.cur_price && p.cur_price < p.origin_price)
        ? Math.round((p.origin_price - p.cur_price) / p.origin_price * 100) : 0;
      const down = downPct > 0
        ? '<span class="badge">已降 '+downPct+'%</span>' : '';
      // 「预期 ¥x」不再重复显示（下面期望价格输入框里就是它）；
      // 只有「已达标」这个状态值得单独标出来。
      const hit = (p.target_price != null && p.target_hit)
        ? '<span class="badge ok">已达标</span>' : '';
      const gone = !!p.gone_ts;
      const statusText = gone ? '已下架' : (p.enabled ? '监控中' : '已暂停');
      // 状态徽章就是「取消监控」的入口：点击 → 二次确认 → 取消关注。
      // 原来的「取消关注」按钮已删掉，入口收进这里。
      const status =
        '<button class="status'+(gone || !p.enabled ? ' off' : '')+'"'+
          ' data-status="'+p.code+'" data-label="'+statusText+'"'+
          ' title="点击取消监控"'+
          ' onclick="event.stopPropagation();delProduct(\''+p.code+'\')">'+
          statusText+'</button>';
      const goneNote = gone
        ? '<div class="meta-row" style="color:var(--muted)">连续多日未在官网出现，已暂停自动采集'+
          '（最后在售 '+fmtTime(p.last_seen_ts, false)+'）。重新上架后自动恢复。</div>'
        : '';
      const pic = p.main_pic
        ? imgTag(p.main_pic, null, 'thumb', '', 'onclick="event.stopPropagation();viewImg(this.src)"')
        : '<div class="thumb"></div>';
      // 星标放在图片正下方（原来在期望价格行最左，离图片太远）
      const starBtn =
        '<button class="starbtn'+(p.starred?' on':'')+'" data-star="'+p.code+'"'+
          ' title="'+(p.starred?'取消星标':'点亮星标')+'"'+
          ' onclick="event.stopPropagation();toggleStar(\''+p.code+'\',this)">'+
          (p.starred?'★':'☆')+'</button>';
      const thumbCol = '<div class="thumb-col">'+pic+starBtn+'</div>';

      // ---- 提醒规则（色码级）----
      const mine = (wmap[p.product_code] || []).filter(w=>w.size||w.color);
      const alertRow =
        '<div class="meta-row" id="alert_'+p.code+'" style="align-items:flex-start'+
          (mine.length?'':';display:none')+'">'+
          '<span style="min-width:64px;color:var(--muted)">库存提醒</span>'+
          '<span class="wchips" style="display:flex;gap:6px;flex-wrap:wrap;flex:1">'+
            watchChipsHtml(mine)+'</span>'+
        '</div>';

      return '<div class="card">'+
        '<div class="card-top">'+ thumbCol +
          '<div class="card-main">'+
            '<div class="card-head" onclick="toggleMatrix(\''+p.code+'\')">'+
              // 标题区（性别/名称/货号）点击打开商品详情；其余空白处仍可点开尺码表
              '<span class="card-title-link" title="查看商品详情"'+
                ' onclick="event.stopPropagation();openDetail(\''+p.code+'\')">'+
                (p.gender?genderTagHtml(p.gender):'')+
                '<span class="card-name" title="'+esc(p.name||p.code)+'">'+esc(shortName(p.name||p.code))+'</span>'+
                '<span class="card-code">'+esc((p.item_nos&&p.item_nos.length?p.item_nos.join('、'):'')||p.item_no||p.code)+'</span>'+
                promoBadgesHtml(p.identity)+
              '</span>'+
              '<span class="spacer" style="flex:1"></span>'+
              '<button class="link" onclick="event.stopPropagation();toggleMatrix(\''+p.code+'\')">查看尺码</button>'+
              status+
            '</div>'+
            goneNote+
            '<div class="price-row">'+
              '<span class="price">¥'+(p.cur_price??'-')+'</span>'+
              (p.origin_price&&p.origin_price!=p.cur_price
                ? '<span class="origin">¥'+p.origin_price+'</span>' : '')+
              down+hit+
            '</div>'+
            '<div class="meta-row">'+
              '<span>期望价格 ¥</span>'+
              '<input type="text" class="tgin num" id="tg_'+p.code+'" '+
                'value="'+(p.target_price!=null?p.target_price:'')+'" '+
                'onkeydown="if(event.key===\'Enter\'){event.stopPropagation();saveTarget(\''+p.code+'\')}">'+
              '<button class="link" data-tg-save="'+p.code+
                '" onclick="event.stopPropagation();saveTarget(\''+p.code+'\',this)">保存</button>'+
            '</div>'+
            alertRow+
          '</div>'+
        '</div>'+
        '<div class="matrix" id="m_'+p.code+'" style="display:none"></div>'+
      '</div>';
    };
    // 用分类树递归渲染：有卡片的节点才显示；叶子节点下面直接挂卡片。
    const byParent = {};
    catNodes.forEach(n => { (byParent[n.parent_code || ''] = byParent[n.parent_code || ''] || []).push(n); });
    const leafCards = code => (buckets[code] || []).slice().sort(byPrice);
    // 统计某节点（含子孙）下的卡片数
    const countOf = code => {
      let n = (buckets[code] || []).length;
      (byParent[code] || []).forEach(k => { n += countOf(k.code); });
      return n;
    };
    const renderNode = (n, depth) => {
      const kids = byParent[n.code] || [];
      const cnt = countOf(n.code);
      if(!cnt) return '';
      const head = depth === 1
        ? '<div class="mgroup-head"><b>'+esc(n.name)+'</b><span class="count-chip">'+cnt+' 件</span></div>'
        : (depth === 2
          ? '<div class="msub-head"><b>'+esc(n.name)+'</b><span class="count-chip">'+cnt+' 件</span></div>'
          : '<div class="msub-head" style="font-size:12px;margin:8px 0 4px"><b>'+esc(n.name)+'</b><span class="count-chip">'+cnt+' 件</span></div>');
      const body = kids.length
        ? kids.map(k => renderNode(k, depth + 1)).join('')
        : leafCards(n.code).map(cardHtml).join('');
      if(depth === 1){
        return '<div class="mgroup" data-group="'+n.code+'">'+head+body+'</div>';
      }
      return '<div class="msub" data-sub="'+n.code+'">'+head+body+'</div>';
    };
    $('products').innerHTML = (byParent[''] || []).map(n => renderNode(n, 1)).join('');
    // 重绘后还原滚动位置：整块 innerHTML 替换会让页面瞬间变短/变高，
    // 浏览器可能把滚动位置夹掉。还原到替换前的位置，除非用户已经滚到顶。
    if(keepY && window.scrollY !== keepY) window.scrollTo({top: keepY});
    monitorExpanded.forEach(c=>{ const el = $('m_'+c); if(el) renderMatrix(c, el); });
    loadWatches(watches);
  }catch(e){ $('products').innerHTML = '<div class="empty">加载失败：'+esc(e.message)+'</div>'; }
}

async function saveTarget(code, btn){
  const el = $('tg_'+code); if(!el) return;
  const v = el.value.trim();
  if(v !== '' && !(Number(v) >= 0)) return show('期望价格需为 0 或正数（0 = 任何降价都推）', true);
  const done = busyBtn(btn || document.querySelector('[data-tg-save="'+code+'"]'));
  try{
    const r = await postJson('/api/products/'+code+'/target',
                             {target_price: v === '' ? null : Number(v)});
    let msg;
    if(v === ''){
      msg = '已清空期望价格：不再推送降价（只记录）';
    }else if(Number(v) === 0){
      msg = '期望价格 ¥0：任何降价都会推送';
    }else if(r && r.monitored){
      msg = '已设置期望价格 ¥'+v+'，并开始监控（跌到该价才推）';
    }else{
      msg = '已设置期望价格 ¥'+v+'（跌到该价才推）';
    }
    show(msg);
    // 设置期望价格会自动开启监控：统一走同步中心，商城卡片/角标/详情
    // 一次全部对齐，不用这里逐个手写刷新。
    syncSubscribeChange(code, true);
    await loadMonitor();
  }catch(e){ show('保存失败：'+esc(e.message), true); }
  finally{ done(); }
}
/* 星标：纯视觉标记，方便挑出最想要的那几件；不影响采集和推送。 */
async function toggleStar(code, btn){
  if(!btn) return;
  const on = !btn.classList.contains('on');
  btn.disabled = true;
  try{
    await postJson('/api/products/'+code+'/star', {starred: on ? 1 : 0});
    btn.classList.toggle('on', on);
    btn.textContent = on ? '★' : '☆';
    btn.title = on ? '取消星标' : '点亮星标';
    // 星标置顶：点亮/取消后要重新排一次序。整页 loadMonitor 会重绘所有卡片
    // （保持滚动位置），只发生在星标操作时，可以接受。
    if(typeof loadMonitor === 'function') loadMonitor();
  }catch(e){
    show('星标操作失败：'+esc(e.message), true);
  }finally{
    btn.disabled = false;
  }
}

function toggleMatrix(code){
  const el = $('m_'+code); if(!el) return;
  if(el.style.display === 'none'){ el.style.display=''; monitorExpanded.add(code); renderMatrix(code, el); }
  else { el.style.display='none'; monitorExpanded.delete(code); }
}

const pullAllCd = {v:0};
async function collectAll(){
  const left = Math.ceil((pullAllCd.v-Date.now())/1000);
  if(left > 0) return show('全部刷新冷却中，'+left+' 秒后再试', true);
  pullAllCd.v = Date.now()+60000;
  show('<span class="spin"></span> 正在采集全部关注商品…');
  try{ const r = await api('/api/collect', {method:'POST'});
    show(r.summary, !r.ok);
    // 全部采集影响所有关注商品：可见卡片逐个对齐，列表整体重载
    if(tabVisible('shop') && typeof updateVisibleTiles === 'function') updateVisibleTiles();
    syncProductData([]);
    await loadMonitor();
    if(tabVisible('events')){ loadEvents(); loadLogs(); }
  }
  catch(e){ show('采集失败：'+esc(e.message), true); }
}

/* 取消关注：入口是卡片右上角的状态徽章（监控中 / 已暂停 / 已下架）。
   两步确认 + 倒计时，确认态显示剩余秒数，否则用户不知道再点一次是
   「确认」还是「取消」。 */
const delArm = {}, delTimer = {};
function _delReset(code){
  clearInterval(delTimer[code]); delete delTimer[code];
  delete delArm[code];
  const b = document.querySelector('[data-status="'+code+'"]');
  if(b){ b.textContent = b.dataset.label || '监控中'; b.style.color = ''; }
}
function delProduct(code){
  const btn = document.querySelector('[data-status="'+code+'"]');
  if(delArm[code]){
    clearInterval(delTimer[code]); delete delTimer[code]; delete delArm[code];
    if(btn){ btn.textContent = btn.dataset.label || '监控中'; btn.style.color = ''; }
    const done = busyBtn(btn);
    api('/api/subscribe/'+code, {method:'DELETE'})
      .then(r=>{
        // 取消关注 = 清空该商品的全部提醒（期望价格 + 所有色码标记）。
        // 后端 api_unsubscribe 会一起清掉，文案必须说清楚，否则用户以为
        // 标记还在、重新关注就能恢复。
        const w = (r && r.cleared) ? (r.cleared.watches || 0) : 0;
        show('已取消监控 '+code+'，并清空了期望价格'+
             (w ? ('和 '+w+' 个色码标记') : ''));
        syncSubscribeChange(code, false);
      })
      .catch(e=>show('操作失败：'+esc(e.message), true))
      .finally(()=>done());
    return;
  }
  const until = Date.now() + 4000;
  delArm[code] = until;
  clearInterval(delTimer[code]);
  const tick = () => {
    const left = Math.ceil((until - Date.now())/1000);
    if(left <= 0){ _delReset(code); return; }
    const b = document.querySelector('[data-status="'+code+'"]');
    if(b){ b.textContent='确认取消？'+left+'s'; b.style.color='var(--accent)'; }
  };
  tick();
  delTimer[code] = setInterval(tick, 200);
  show('再点一次「确认取消？」取消监控 '+code+'（4 秒内有效，不点则自动取消）');
}

/* ---------- 尺码提醒汇总（只列具体色码，整商品不再重复列出） ---------- */
async function loadWatches(prefetched){
  const target = $('watches'); if(!target) return;
  try{
    const all = prefetched || await api('/api/watches');
    const w = (all||[]).filter(x=>x.size||x.color);
    if(!w.length){
      target.innerHTML = '<div class="empty">还没有色码提醒。'+
        '在上方卡片的尺码表里点击「颜色 × 尺码」格子即可添加，'+
        '只有被点中的色码才会推送补货/低库存。</div>';
      return;
    }
    // 按商品分组，避免同一商品重复出现多次标题
    const groups = {};
    w.forEach(x=>{ (groups[x.product_code] = groups[x.product_code] || []).push(x); });
    const html = Object.keys(groups).map(pc=>{
      const list = groups[pc];
      const first = list[0];
      const pic = first.main_pic
        ? imgTag(first.main_pic, null, 'thumb-sm', '', 'onclick="viewImg(this.src)"')
        : '<div class="thumb-sm"></div>';
      return '<div class="ev">'+pic+
        '<span style="flex:1;min-width:0">'+
          '<span style="display:block" title="'+esc(first.name||pc)+'">'+esc(shortName(first.name||pc))+
            ' <span class="card-code">'+esc(first.item_no||pc)+'</span></span>'+
          '<span style="display:flex;gap:6px;flex-wrap:wrap;margin-top:3px">'+
            list.map(x=>'<span class="wchip">'+esc(watchLabel(x))+
              '<button class="link" style="padding:0 0 0 5px;font-size:14px;line-height:1"'+
              ' onclick="delWatch('+x.id+')" title="移除">×</button></span>').join('')+
          '</span>'+
        '</span></div>';
    }).join('');
    target.innerHTML = '<div class="card"><div style="font-size:13px;margin-bottom:6px">'+
      '色码提醒 '+w.length+' 条 · '+Object.keys(groups).length+' 个商品'+
      '（只有这些色码会推送补货/低库存）</div>'+html+'</div>';
  }catch(e){ target.innerHTML = '<div class="empty">'+esc(e.message)+'</div>'; }
}
async function delWatch(id){
  try{
    // 先查出这条提醒属于哪个商品：删除后只刷新那张卡片的 chips，
    // 不整页 loadMonitor（列表会闪一下）
    const all = await api('/api/watches');
    const target = all.find(x=>x.id===id);
    await api('/api/watches/'+id, {method:'DELETE'});
    show('已移除这条色码提醒');
    const code = target && target.product_code;
    if(code && target){
      // 矩阵里对应的红框也去掉（如果该商品尺码表正展开着）
      if(typeof setWatchCells === 'function'){
        setWatchCells(code, target.color||'', target.size||'',
                      target.color_no||'', target.size_no||'', false);
      }
      if(document.getElementById('alert_'+code)){
        await refreshMonitorChips(code);
        syncWatchChange({code: code, skipMonitorReload: true, skipDetail: false});
        return;
      }
    }
    // 兜底：卡片找不到时仍走原来的整页刷新
    syncWatchChange({code: code || (detail && detail.code)});
    if(tabVisible('monitor')) await loadMonitor();
  }catch(e){
    show('移除失败：'+esc(e.message), true);
  }
}
