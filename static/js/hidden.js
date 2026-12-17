/* 已隐藏商品（从商城移除的卡片）：列出 + 恢复。
   隐藏用的是 products.enabled=0，不是物理删除——所以这里恢复后商品会
   立刻带着完整的价格历史/库存回到商城，无需重新扫描。 */

async function loadHidden(){
  const box = $('hiddenList'); if(!box) return;
  box.innerHTML = '<div class="empty"><span class="spin"></span> 加载中…</div>';
  try{
    const d = await api('/api/catalog/hidden');
    const items = d.items || [];
    refreshHiddenBadge(items.length);
    if(!items.length){
      box.innerHTML = '<div class="empty">没有已隐藏的商品。'+
        '在商城卡片左上角点 ✕ 即可把不想要的商品移到这里。</div>';
      return;
    }
    box.innerHTML = '<div class="card">'+items.map(hiddenRowHtml).join('')+'</div>';
  }catch(e){
    box.innerHTML = '<div class="empty">加载失败：'+esc(e.message)+'</div>';
  }
}

function hiddenRowHtml(p){
  const pic = p.main_pic
    ? imgTag(p.main_pic, null, 'thumb-sm', '',
             'onclick="event.stopPropagation();viewImg(this.src)"')
    : '<div class="thumb-sm"></div>';
  const nos = (p.item_nos && p.item_nos.length) ? p.item_nos.join('、') : (p.item_no || '');
  const price = (p.cur_price != null) ? '¥' + p.cur_price : '—';
  const gone = p.gone_ts
    ? '<span class="tag" style="color:#fff;background:#8a8a8a;border-color:#8a8a8a">已下架</span>'
    : '';
  return '<div class="ev" data-hidden="'+esc(p.code)+'">'+
      pic +
      '<span style="flex:1;min-width:0">'+
        '<span style="display:block">'+
          (p.gender ? genderTagHtml(p.gender) : '')+
          '<span title="'+esc(p.name||p.code)+'">'+esc(shortName(p.name||p.code))+'</span> '+gone+
        '</span>'+
        '<span class="card-code">'+esc(nos)+
          (p.hist_low_price != null ? ' · 史低 ¥'+p.hist_low_price : '')+
          ' · '+esc(price)+
        '</span>'+
      '</span>'+
      '<button class="link" onclick="unhideCard(\''+esc(p.code)+'\',this)">恢复</button>'+
    '</div>';
}

async function unhideCard(code, btn){
  if(!code) return;
  const done = busyBtn(btn);
  try{
    const r = await postJson('/api/catalog/'+code+'/hide', {hidden: 0});
    // 直接从列表移除，避免整页重载导致滚动跳动
    const row = document.querySelector('[data-hidden="'+code+'"]');
    if(row) row.remove();
    show('已恢复'+(r && r.name ? '：'+esc(r.name) : '')+'，可到「商城」查看');
    // 剩余为空时补个空态提示；角标直接用剩余条数更新（不依赖异步请求）
    const box = $('hiddenList');
    const left = box ? box.querySelectorAll('[data-hidden]').length : 0;
    refreshHiddenBadge(left);
    if(!left && box) loadHidden();
    // 恢复后分类件数会变，商城列表也要能立刻看到这张卡
    syncHiddenChange({reloadShop: true});
  }catch(e){
    show('恢复失败：'+esc(e.message), true);
  }finally{ done(); }
}

/* 标签上的数量角标：有隐藏商品时显示数量，方便一眼看到「还有东西被移走了」 */
function refreshHiddenBadge(n){
  const el = $('badge-hidden'); if(!el) return;
  if(n === undefined){
    api('/api/catalog/hidden').then(d=>{
      el.textContent = (d.total ? String(d.total) : '');
    }).catch(()=>{});
    return;
  }
  el.textContent = n ? String(n) : '';
}
