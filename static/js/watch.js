/* 监控列表（订阅中商品）+ 尺码订阅 + 预期价/刷新/暂停/删除 */

const monitorExpanded = new Set();

/* 按 6 位货号添加关注：走官方搜索接口，不依赖本地商品库。
   同一货号在官网可能拆成多个入口（不同 productCode，各管一批颜色），
   这里会把该货号下的全部入口一起加进来；只想加某一个入口时，
   在商城/详情里直接对那个入口点「关注降价」。 */
async function addByCode(){
  const el = $('addCode');
  const code = (el.value || '').trim();
  if(!/^\d{6}$/.test(code)){ show('请输入 6 位商品货号，如 486612', true); return; }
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
    show(msg);
    el.value = '';
    await loadMonitor();
    if(typeof refreshBadges === 'function') refreshBadges();
  }catch(e){
    show('添加失败：'+esc(e.message), true);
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

/* 一条提醒规则的可读描述 */
function watchLabel(w){
  if(!w.size && !w.color) return '整商品';
  const c = w.color || '任意色';
  const s = w.size || '任意码';
  return c + ' · ' + s;
}

async function loadMonitor(){
  $('products').innerHTML = '<div class="empty"><span class="spin"></span> 加载中…</div>';
  try{
    const [rows, watches] = await Promise.all([api('/api/products'), api('/api/watches')]);
    const wmap = _watchesByProduct(watches);
    if(!rows.length){
      $('products').innerHTML = '<div class="empty">还没有关注商品。到「商城」点卡片右上角「关注降价」，'+
        '或在详情里订阅，即可开始监控价格与尺码库存。</div>';
      loadWatches(watches); return;
    }
    $('products').innerHTML = rows.map(p=>{
      const down = (p.origin_price && p.cur_price && p.cur_price < p.origin_price)
        ? '<span class="badge">已降 ¥'+(p.origin_price-p.cur_price).toFixed(0)+'</span>' : '';
      const hit = p.target_price
        ? (p.target_hit ? '<span class="badge ok">已达标</span>'
                        : '<span style="font-size:12px;color:var(--muted)">预期 ¥'+p.target_price+'</span>')
        : '';
      const gone = !!p.gone_ts;
      const status = gone
        ? '<span class="status off">已下架</span>'
        : '<span class="status'+(p.enabled?'':' off')+'">'+(p.enabled?'监控中':'已暂停')+'</span>';
      const goneNote = gone
        ? '<div class="meta-row" style="color:var(--muted)">连续多日未在官网出现，已暂停自动采集'+
          '（最后在售 '+fmtTime(p.last_seen_ts, false)+'）。重新上架后自动恢复；'+
          '也可点「刷新」强制核对一次。</div>'
        : '';
      const pic = p.main_pic
        ? imgTag(p.main_pic, null, 'thumb', '', 'onclick="event.stopPropagation();viewImg(this.src)"')
        : '<div class="thumb"></div>';

      // ---- 提醒规则（色码级）----
      const mine = (wmap[p.product_code] || []).filter(w=>w.size||w.color);
      const chips = mine.map(w =>
        '<span class="wchip" title="点击移除这条提醒">'+
          esc(watchLabel(w))+
          '<button class="link" style="padding:0 0 0 5px;font-size:14px;line-height:1"'+
            ' onclick="event.stopPropagation();delWatch('+w.id+')" title="移除">×</button>'+
        '</span>').join('');
      const alertRow =
        '<div class="meta-row" style="align-items:flex-start">'+
          '<span style="min-width:64px;color:var(--muted)">库存提醒</span>'+
          (mine.length
            ? '<span style="display:flex;gap:6px;flex-wrap:wrap;flex:1">'+chips+'</span>'
            : '<span style="color:var(--muted);flex:1">未设置 — 只推价格，不推补货/低库存</span>')+
          '<button class="link" onclick="event.stopPropagation();addWatchHint(\''+p.code+'\')">'+
            (mine.length?'添加':'去设置')+'</button>'+
        '</div>';

      return '<div class="card">'+
        '<div class="card-top">'+ pic +
          '<div class="card-main">'+
            '<div class="card-head" onclick="toggleMatrix(\''+p.code+'\')">'+
              (p.gender?genderTagHtml(p.gender):'')+
              '<span class="card-name">'+esc(p.name||p.code)+'</span>'+
              '<span class="card-code">'+esc((p.item_nos&&p.item_nos.length?p.item_nos.join('、'):'')||p.item_no||p.code)+'</span>'+
              '<span class="spacer" style="flex:1"></span>'+
              status+
            '</div>'+
            goneNote+
            '<div class="price-row">'+
              '<span class="price">¥'+(p.cur_price??'-')+'</span>'+
              (p.origin_price&&p.origin_price!=p.cur_price
                ? '<span class="origin">¥'+p.origin_price+'</span>' : '')+
              down+hit+
              '<span class="meta-right">'+
                (p.hist_low_price!=null?'<span class="lowv">史低 ¥'+p.hist_low_price+'</span> · ':'')+
                '在售 '+p.in_stock_count+'/'+p.sku_count+' · '+fmtTime(p.last_ts)+
              '</span>'+
            '</div>'+
            '<div class="meta-row">'+
              '<span style="min-width:64px;color:var(--muted)">价格提醒</span>'+
              '<span>期望价格 ¥</span>'+
              '<input type="text" class="tgin" id="tg_'+p.code+'" placeholder="留空=不提醒" '+
                'value="'+(p.target_price!=null?p.target_price:'')+'" '+
                'onkeydown="if(event.key===\'Enter\'){event.stopPropagation();saveTarget(\''+p.code+'\')}">'+
              '<button class="link" data-tg-save="'+p.code+
                '" onclick="event.stopPropagation();saveTarget(\''+p.code+'\',this)">保存</button>'+
              (p.target_price!=null?'<button class="link" onclick="event.stopPropagation();clearTarget(\''+
                p.code+'\',this)">清除</button>':'')+
              '<span style="color:var(--muted)">'+
                (p.target_price==null
                  ? '未设 = 不推降价'
                  : (Number(p.target_price)===0 ? '任何降价都推'
                     : '跌到 ¥'+p.target_price+' 才推'))+
              '</span>'+
            '</div>'+
            alertRow+
            '<div class="meta-row" style="border-top:1px solid var(--line);padding-top:8px">'+
              '<button class="link" onclick="event.stopPropagation();toggleMatrix(\''+p.code+'\')">查看尺码</button>'+
              '<button class="link" onclick="event.stopPropagation();openDetail(\''+p.code+'\')">价格详情</button>'+
              '<button class="link" onclick="event.stopPropagation();collectOne(\''+p.code+'\')">刷新</button>'+
              '<a class="link" href="https://h.uniqlo.cn/product?pid='+p.product_code+
                '" target="_blank" rel="noopener">官网页面 ↗</a>'+
              '<button class="link" data-pause="'+p.code+
                '" onclick="event.stopPropagation();togglePause(\''+p.code+'\')">'+
                (p.enabled?'暂停':'恢复')+'</button>'+
              '<button class="link" data-del="'+p.code+
                '" onclick="event.stopPropagation();delProduct(\''+p.code+'\')">取消关注</button>'+
            '</div>'+
          '</div>'+
        '</div>'+
        '<div class="matrix" id="m_'+p.code+'" style="display:none"></div>'+
      '</div>';
    }).join('');
    monitorExpanded.forEach(c=>{ const el = $('m_'+c); if(el) renderMatrix(c, el); });
    loadWatches(watches);
  }catch(e){ $('products').innerHTML = '<div class="empty">加载失败：'+esc(e.message)+'</div>'; }
}

/* 没有色码提醒时的引导：直接打开详情并滚动到尺码表 */
function addWatchHint(code){
  show('在下方尺码表里点击具体颜色 × 尺码格子即可添加提醒');
  toggleMatrix(code);
  setTimeout(()=>{
    const el = $('m_'+code);
    if(el) el.scrollIntoView({block:'center', behavior:'smooth'});
  }, 300);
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
    await loadMonitor();
    // 设置期望价格会自动开启监控：同步商城里的那张卡片
    if(typeof syncTileSubscribed === 'function'){
      syncTileSubscribed(code, true);   // 设了预期价必然是关注状态
    }
    if(typeof refreshBadges === 'function') refreshBadges();
  }catch(e){ show('保存失败：'+esc(e.message), true); }
  finally{ done(); }
}
function clearTarget(code, btn){ const el = $('tg_'+code); if(el) el.value=''; saveTarget(code, btn); }

function toggleMatrix(code){
  const el = $('m_'+code); if(!el) return;
  if(el.style.display === 'none'){ el.style.display=''; monitorExpanded.add(code); renderMatrix(code, el); }
  else { el.style.display='none'; monitorExpanded.delete(code); }
}

const refreshCd = {}, pullAllCd = {v:0};
async function collectOne(code){
  const left = Math.ceil(((refreshCd[code]||0)-Date.now())/1000);
  if(left > 0) return show(code+' 刷新冷却中，'+left+' 秒后再试', true);
  refreshCd[code] = Date.now()+60000;
  show('<span class="spin"></span> 正在采集 '+code+'…');
  try{
    const r = await api('/api/collect/'+code, {method:'POST'});
    show(r.ok ? r.message : ('采集失败：'+r.message), !r.ok);
    loadMonitor();
  }catch(e){ show('采集失败：'+esc(e.message), true); }
}

async function collectAll(){
  const left = Math.ceil((pullAllCd.v-Date.now())/1000);
  if(left > 0) return show('全部刷新冷却中，'+left+' 秒后再试', true);
  pullAllCd.v = Date.now()+60000;
  show('<span class="spin"></span> 正在采集全部关注商品…');
  try{ const r = await api('/api/collect', {method:'POST'});
    show(r.summary, !r.ok); loadMonitor(); }
  catch(e){ show('采集失败：'+esc(e.message), true); }
}

/* 取消关注：两步确认 + 倒计时。
   确认态必须显示剩余秒数，否则用户不知道再点一次是「确认」还是「取消」。 */
const delArm = {}, delTimer = {};
function _delReset(code){
  clearInterval(delTimer[code]); delete delTimer[code];
  delete delArm[code];
  const b = document.querySelector('[data-del="'+code+'"]');
  if(b){ b.textContent='取消关注'; b.style.color=''; }
}
function delProduct(code){
  const btn = document.querySelector('[data-del="'+code+'"]');
  if(delArm[code]){
    clearInterval(delTimer[code]); delete delTimer[code]; delete delArm[code];
    if(btn){ btn.textContent='取消关注'; btn.style.color=''; }
    const done = busyBtn(btn);
    api('/api/subscribe/'+code, {method:'DELETE'})
      .then(r=>{
        // 只停止监控，色码提醒规则保留（重新关注后自动生效）
        show('已停止监控 '+code+
          ((r && r.kept_watches) ? '（保留了 '+r.kept_watches+' 条色码提醒，重新关注后生效）' : ''));
        loadMonitor(); refreshBadges();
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
    const b = document.querySelector('[data-del="'+code+'"]');
    if(b){ b.textContent='确认取消？'+left+'s'; b.style.color='var(--accent)'; }
  };
  tick();
  delTimer[code] = setInterval(tick, 200);
  show('再点一次「确认取消？」停止监控 '+code+'（4 秒内有效，不点则自动取消）');
}

async function togglePause(code){
  const btn = document.querySelector('[data-pause="'+code+'"]');
  const done = busyBtn(btn);
  try{
    const r = await api('/api/products/'+code+'/toggle', {method:'POST'});
    show(r.enabled ? ('已恢复监控 '+code) : ('已暂停监控 '+code+'（不再采集，提醒保留）'));
    await loadMonitor();
  }catch(e){
    show('操作失败：'+esc(e.message), true);
  }finally{ done(); }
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
          '<span style="display:block">'+esc(first.name||pc)+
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
    await api('/api/watches/'+id, {method:'DELETE'});
    show('已移除这条色码提醒');
    await loadMonitor(); refreshBadges();
  }catch(e){
    show('移除失败：'+esc(e.message), true);
  }
}
