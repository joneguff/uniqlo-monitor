/* 变价信息（全站价格变动流） + 变更日志（关注商品的库存/价格事件） */

const changes = {days: 3, direction: '', promo: '', loading: false};

async function loadChanges(){
  const box = $('changes'); if(!box) return;
  box.innerHTML = '<div class="empty"><span class="spin"></span> 加载中…</div>';
  try{
    const p = new URLSearchParams({days: changes.days, limit: 200,
      direction: changes.direction, promo: changes.promo});
    const d = await api('/api/price-changes?' + p.toString());
    const bar = $('changesBar');
    if(bar) bar.innerHTML =
      '<span>时间范围</span>' +
      [1,3,7,30].map(n=>'<button class="fchip'+(changes.days===n?' on':'')+
        '" onclick="setChangesDays('+n+')">'+n+' 天</button>').join('') +
      '<span class="spacer"></span>' +
      [['','全部'],['down','只看降价'],['up','只看涨价']].map(x=>
        '<button class="fchip'+(changes.direction===x[0]?' on':'')+
        '" onclick="setChangesDir(\''+x[0]+'\')">'+x[1]+'</button>').join('') +
      '<span style="width:1px;height:16px;background:var(--line);margin:0 3px"></span>' +
      [['','不限活动'],['sale','超值精选'],['hot','限时特优']].map(x=>
        '<button class="fchip'+(changes.promo===x[0]?' on':'')+
        '" onclick="setChangesPromo(\''+x[0]+'\')">'+x[1]+'</button>').join('') +
      '<span class="count-chip">'+d.total+' 条</span>';
    if(!d.items.length){
      box.innerHTML = '<div class="empty">该时间段内没有价格变动。'+
        '（商品库每 6 小时扫描一次，价格变化才会记录）</div>'; return;
    }
    box.innerHTML = '<div class="card">' + d.items.map(c=>{
      const diff = (c.old_price!=null && c.new_price!=null) ? (c.new_price - c.old_price) : null;
      const cls = diff < 0 ? 'delta-down' : 'delta-up';
      const pic = c.main_pic
        ? imgTag(c.main_pic, null, 'thumb-sm', '', 'onclick="viewImg(this.src)"')
        : '<div class="thumb-sm"></div>';
      // 营销标签：与商城卡片同口径（超值精选 / 限时特优），方便判断这次降价是不是活动价
      const idn = c.identity || [];
      const promo = (idn.indexOf('time_doptimal') >= 0
          ? '<span class="tag hot">限时特优</span>' : '') +
        (idn.indexOf('concessional_rate') >= 0
          ? '<span class="tag sale">超值精选</span>' : '');
      return '<div class="ev" style="cursor:pointer" onclick="openDetail(\''+c.code+'\')">'+
        '<span class="k k-'+(diff<0?'PRICE_DOWN':'PRICE_UP')+'">'+(diff<0?'降价':'涨价')+'</span>'+
        pic +
        '<span style="flex:1;min-width:0">'+
          '<span style="display:block" title="'+esc(c.name||c.code)+'">'+esc(shortName(c.name||c.code))+
          ' <span class="card-code">'+esc((c.item_nos&&c.item_nos.length?c.item_nos.join('、'):'')||c.item_no||c.code)+'</span>'+
          '</span>'+
          '<span class="card-code">¥'+c.old_price+' → ¥'+c.new_price+
          (c.hist_low_price!=null?' · 史低 ¥'+c.hist_low_price:'')+'</span>'+
          (promo ? '<span style="display:flex;gap:5px;margin-top:4px">'+promo+'</span>' : '')+
        '</span>'+
        '<span class="'+cls+'">'+(diff>0?'+':'')+diff.toFixed(0)+'</span>'+
        '<span class="t">'+fmtTime(c.ts)+'</span></div>';
    }).join('') + '</div>';
  }catch(e){ box.innerHTML = '<div class="empty">加载失败：'+esc(e.message)+'</div>'; }
}

function setChangesDays(n){ changes.days = n; loadChanges(); }
function setChangesDir(d){ changes.direction = d; loadChanges(); }
function setChangesPromo(p){ changes.promo = p; loadChanges(); }

/* ---------- 变更日志（关注商品的细粒度事件） ---------- */
async function loadEvents(){
  const box = $('events'); if(!box) return;
  box.innerHTML = '<div class="empty"><span class="spin"></span></div>';
  try{
    const evs = await api('/api/events?limit=200');
    // 送达状态：delivered=1 才是真的发到手机；否则显示没发的原因。
    // 旧数据没有这两列时按「未记录」处理，不谎称已发送。
    const sendTag = (e) => {
      if(e.delivered) return '<span class="k" style="background:#e7f6ec;color:#1a7f37">已推送</span>';
      if(e.skip_reason) return '<span class="k" style="background:var(--soft);color:var(--muted)" title="'+
        esc(e.skip_reason)+'">未推送</span>';
      return '<span class="k" style="background:var(--soft);color:var(--muted)">待推送</span>';
    };
    box.innerHTML = evs.length ? ('<div class="card">'+evs.map(e=>
      '<div class="ev"><span class="k k-'+e.kind+'">'+kindText(e.kind)+'</span>'+
      sendTag(e)+
      '<span>'+esc(e.title)+'</span>'+
      (e.detail?'<span style="color:var(--muted)">'+esc(e.detail)+'</span>':'')+
      '<span class="spacer" style="flex:1"></span>'+
      '<span class="t">'+fmtTime(e.ts)+'</span></div>').join('')+'</div>')
      : '<div class="empty">暂无变更记录。关注商品后，库存或价格变化会出现在这里。</div>';
  }catch(e){ box.innerHTML = '<div class="empty">'+esc(e.message)+'</div>'; }
}

async function loadLogs(){
  const box = $('logs'); if(!box) return;
  try{
    const rows = await api('/api/logs?limit=30');
    box.innerHTML = rows.length ? ('<div class="card">'+rows.map(r=>
      '<div class="ev"><span class="k">'+(r.ok?'OK':'失败')+'</span>'+
      '<span style="flex:1;min-width:0">'+esc(r.message)+'</span>'+
      '<span class="t">'+fmtTime(r.ts)+'</span></div>').join('')+'</div>')
      : '<div class="empty">暂无日志</div>';
  }catch(e){ box.innerHTML = '<div class="empty">'+esc(e.message)+'</div>'; }
}
