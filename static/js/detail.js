/* 商品详情抽屉：图集 / 价格历史 / 变价记录 / 色卡尺码 / 订阅 */

const detail = {code:null, data:null, color:null};
/* 已渲染的矩阵 HTML 缓存（按商品）：详情重建时直接复用，避免高度塌缩 */
const matrixCache = {};

const BADGE_TEXT = {
  time_doptimal: ['限时特优', 'hot'], concessional_rate: ['超值精选', 'sale'],
  new_product: ['新作商品', 'new'], revision: ['可修改裤长', ''],
};

function openDrawer(){
  $('mask').classList.add('on');
  $('drawer').classList.add('on');
  document.body.style.overflow = 'hidden';
}
function closeDrawer(){
  $('mask').classList.remove('on');
  $('drawer').classList.remove('on');
  document.body.style.overflow = '';
  detail.code = null; detail.data = null;
}

async function openDetail(code){
  detail.code = code; detail.color = null;
  $('dbody').innerHTML = '<div class="empty"><span class="spin"></span> 加载中…</div>';
  openDrawer();
  try{
    const d = await api('/api/catalog/'+code);
    // 竞态保护：请求期间用户可能又点了别的卡片，旧结果不能覆盖新详情
    if(detail.code !== code) return;
    detail.data = d;
    renderDetail();
    autoPullSizes(code);          // 自动拉尺码库存（新鲜期/冷却由后端判定）
  }catch(e){
    if(detail.code !== code) return;
    $('dbody').innerHTML = '<div class="empty">加载失败：'+esc(e.message)+'</div>';
  }
}

/* 打开卡片时自动拉取尺码库存：后端会判断数据是否还新鲜、是否在冷却期，
   不需要拉取时直接返回 skipped，不产生任何官网请求。 */
const autoPulled = new Map();       // 入口 -> 上次自动拉取的时间戳（会话内节流）
async function autoPullSizes(code){
  if(!code) return;
  // 前端节流：同一入口 5 分钟内不重复自动拉（后端还有新鲜期与冷却双重判断，
  // 这里只是省掉一次无谓的本地接口调用）。用时间而非永久集合，
  // 否则用户过一会儿重开同一张卡就再也拿不到新数据。
  // 注意：节流只跳过「请求官网」，不能跳过渲染 —— 区块显示由 renderDetail 负责。
  const last = autoPulled.get(code) || 0;
  if(Date.now() - last < 5 * 60 * 1000) return;
  autoPulled.set(code, Date.now());
  const sect = $('matrixSect');
  if(!sect) return;
  try{
    const r = await postJson('/api/catalog/'+code+'/auto-sizes', {});
    if(detail.code !== code) return;      // 期间切到别的卡片，丢弃结果
    if(r.ok && !r.skipped){               // 真的拉到了新数据
      detail.data = await api('/api/catalog/'+code);
      if(detail.code !== code) return;
      detail.data.has_stock_detail = true;
      await renderMatrix(code);
    }else if(r.skipped && r.reason === '自动拉取已关闭'){
      // 用户关掉了自动拉取：有本地数据就显示，没有就提示手动拉
      if(detail.data && detail.data.has_stock_detail){
        await renderMatrix(code);
      }else{
        setMatrixHint('自动拉取已关闭，可点右上角「拉取」获取');
      }
    }else if(!(detail.data && detail.data.has_stock_detail)){
      setMatrixHint((r.reason || '暂无尺码数据')+'，可点右上角「拉取」重试');
    }
  }catch(e){
    if(detail.code !== code) return;
    if(!(detail.data && detail.data.has_stock_detail)){
      setMatrixHint('自动拉取失败：'+esc(e.message)+'，可点右上角「拉取」重试');
    }
  }
}

/* 矩阵区的状态提示（不破坏标题栏里的「拉取」按钮） */
function setMatrixHint(html){
  const box = $('matrixBox');
  if(box) box.innerHTML = '<div class="hint">'+html+'</div>';
}

function renderDetail(){
  const d = detail.data, p = d.product;
  // 重建 dbody 会让抽屉内容短暂变矮（矩阵还没渲染），浏览器随即把 scrollTop
  // 夹到 0 —— 表现为「保存预期价后跳回顶部」。先记住位置，并在重建期间
  // 给抽屉一个最小高度兜底，避免高度塌陷。
  const drawer = document.querySelector('.drawer');
  const keepTop = drawer ? drawer.scrollTop : 0;
  const keepY = window.scrollY;
  // 重建 dbody 会让所有 <img> 重新加载，加载完成前它们高度为 0，
  // 抽屉内容随之变矮 → 浏览器把 scrollTop 夹紧 → 看起来像「跳回顶部」。
  // 用一个高度占位锁住，等图片加载完再解除。
  const dbodyEl = $('dbody');
  const lockH = (dbodyEl && keepTop) ? dbodyEl.offsetHeight : 0;
  if(lockH) dbodyEl.style.minHeight = lockH + 'px';
  const gone = !!p.gone_ts;
  const goneBadge = gone
    ? '<span class="tag" style="color:#fff;background:#8a8a8a;border-color:#8a8a8a">已下架</span>'
    : '';
  const disc = (p.origin_price && p.cur_price && p.cur_price < p.origin_price)
    ? Math.round((p.origin_price - p.cur_price)/p.origin_price*100) : 0;
  const badges = (p.identity||[]).map(k=>{
    const b = BADGE_TEXT[k]; if(!b) return '';
    return '<span class="tag '+(b[1]||'')+'">'+esc(b[0])+'</span>';
  }).join('') + (p.rank_new != null ? '<span class="tag new">新品</span>' : '') +
    goneBadge;

  // 卡内**实际商品**的货号（标题货号常与卡内 SKU 不符，如 482970 的卡里全是
  // 488223/491588 的颜色）。展示一律用实际货号，标题货号只在无法推导时兜底。
  const itemNos = (d.item_nos && d.item_nos.length) ? d.item_nos : (p.item_no ? [p.item_no] : []);
  const itemNosText = itemNos.join('、');

  // 一张卡片可能混着多个货号的颜色（官网的聚合逻辑），按货号分组展示，
  // 否则会出现两个「黑色」看不出属于哪个货号。
  const groups = d.color_groups || [];
  const multiGroup = groups.length > 1;
  const colorChip = c =>
      '<div class="c'+(detail.color===c.no?' on':'')+'" data-no="'+esc(c.no)+'"'+
        ' onclick="pickColor(\''+c.no+'\')">'+
        (c.chip||c.pic ? imgTag(c.chip||c.pic, null, '', c.name||c.no) : '') +
        '<span>'+esc(c.name||c.no)+'</span></div>';
  const colorHtml = !groups.length ? '' : (multiGroup
    ? groups.map(g =>
        '<div class="cg">'+
          '<div class="cghead">货号 '+esc(g.item_no||'—')+
            (g.is_card?' <span class="tag">本卡</span>':'')+
            ' <span class="hint" style="margin:0">'+g.colors.length+' 色</span></div>'+
          '<div class="colors">'+g.colors.map(colorChip).join('')+'</div>'+
        '</div>').join('')
    : '<div class="colors">'+groups[0].colors.map(colorChip).join('')+'</div>');

  // 同货号的其它入口：每个入口是独立商品（独立价格/颜色/库存），可单独打开
  // 这里按「卡内实际货号」匹配（见 db.siblings），所以标题里的货号也要用实际货号，
  // 否则会出现「写着 482970，列表里却是 488223 那张卡」的错位。
  const sibs = d.siblings || [];
  const siblingHtml = sibs.length
    ? '<div class="sect"><h3>同货号其它入口'+
      '<span class="hint">货号 '+esc(itemNosText||p.code)+' 在官网拆成 '+(sibs.length+1)+' 个入口</span>'+
      '</h3>'+
      '<div class="hint" style="margin-bottom:8px">每个入口的颜色和价格都不同，'+
      '点进去看的是那个入口自己的库存。</div>'+
      '<div class="siblist">'+sibs.map(s=>
        '<div class="sib" onclick="openDetail(\''+esc(s.code)+'\')">'+
          (s.main_pic ? imgTag(s.main_pic, null, 'thumb-sm', '') : '<div class="thumb-sm"></div>')+
          '<span style="flex:1;min-width:0">'+
            '<span style="display:block" title="'+esc(s.name||s.code)+'">'+esc(shortName(s.name||s.code))+
              (s.gone?' <span class="tag" style="color:#fff;background:#8a8a8a">已下架</span>':'')+'</span>'+
            '<span class="card-code">货号 '+esc((s.item_nos&&s.item_nos.length?s.item_nos.join('、'):'')||s.item_no||'')+
              ' · 入口 '+esc(String(s.product_code).slice(-4))+
              ' · '+(s.color_count||0)+' 色 · ¥'+(s.cur_price??'-')+
              (s.origin_price&&s.origin_price>s.cur_price?'（原价 ¥'+s.origin_price+'）':'')+
            '</span>'+
          '</span>'+
          '<span class="link">打开 ›</span>'+
        '</div>').join('')+'</div>'+
    '</div>'
    : '';

  const big = p.main_pic ? imgUrl(p.main_pic, 1000) : '';

  $('dbody').innerHTML =
    '<div class="dmain">'+
      // 左栏：图片 + 操作/期望价格，紧贴图片下方，避免右侧色卡较多时中间空一大块
      '<div class="dside">'+
        '<div class="big">'+(big ? '<img class="shot" src="'+esc(big)+'" alt="" '+
          'data-fb="'+esc(imgUrl(p.main_pic,null))+'" data-fb2="'+esc(imgProxyUrl(p.main_pic,null))+
          '" onerror="imgFallback(this)" onclick="viewImg(this.src)">' : '')+'</div>'+
        '<div class="dactions">'+
          '<button class="primary" id="subBtn" onclick="toggleSubscribe()"'+
            ((gone && !d.subscribed) ? ' disabled' : '')+'>'+
            (d.subscribed?'监控中 · 点击停止':'加入监控')+'</button>'+
          '<a class="link" style="align-self:center" href="https://h.uniqlo.cn/product?pid='+esc(p.product_code)+
            '" target="_blank" rel="noopener">官网页面 ↗</a>'+
        '</div>'+
        // 期望价格区与关注页卡片保持一致：无 placeholder、输入框收窄数字居中、
        // 「保存」为文字链接，不再显示清除按钮和说明文字。
        '<div class="dactions" style="margin-top:0">'+
          '<span style="align-self:center;font-size:12.5px;color:var(--muted)">期望价格 ¥</span>'+
          '<input type="text" class="tgin num" id="dTarget" '+
            'value="'+(p.target_price!=null?p.target_price:'')+'"'+(gone?' disabled':'')+
            ' onkeydown="if(event.key===\'Enter\')saveDetailTarget()">'+
          '<button class="link" data-target-save onclick="saveDetailTarget(this)"'+(gone?' disabled':'')+'>保存</button>'+
        '</div>'+
      '</div>'+
      '<div class="dinfo">'+
        // 上半区：左=名称/价格/历史最低/标签；右=材质图（官网材质成分是图片，
        // /hmall/test/{pc}/material/1.jpg，点击可看大图）
        '<div class="dinfo-top">'+
          '<div class="dinfo-main">'+
            '<h2 class="dname" title="'+esc(p.name||p.code)+'">'+(p.gender?genderTagHtml(p.gender)+' ':'')+esc(shortName(p.name||p.code))+'</h2>'+
            '<div class="dsub">编号 '+esc(itemNosText||p.code)+'</div>'+
            '<div class="dprice"><span class="p">¥'+(p.cur_price??'-')+'</span>'+
              (p.origin_price&&p.origin_price>p.cur_price
                ? '<span class="o">¥'+p.origin_price+'</span><span class="d">-'+disc+'%</span>' : '')+
            '</div>'+
            '<div class="dsub">'+(p.hist_low_price!=null?'历史最低 ¥'+p.hist_low_price:'')+'</div>'+
            '<div class="dbadges">'+badges+'</div>'+
            (gone ? '<div class="dsub" style="color:var(--accent)">'+
              '该商品已被判定下架（最后在售 '+fmtTime(p.last_seen_ts,false)+'），'+
              '不再自动采集；重新上架后自动恢复</div>' : '')+
          '</div>'+
          (d.material_pic ? '<div class="dmat">'+
            '<div class="dmat-head">材质</div>'+
            '<img class="matimg" loading="lazy" src="'+esc(imgProxyUrl(d.material_pic, null))+'"'+
              ' alt="材质成分" title="点击查看大图"'+
              ' onclick="viewImg(this.src)"'+
              ' onerror="this.parentNode.style.display=\'none\'">'+
          '</div>' : '')+
        '</div>'+
        // 颜色 / 尺码放在图片右侧信息列里（价格下方），打开详情即可直接选色
        '<div class="dcolors">'+
          '<div class="dcolors-head">颜色 / 尺码'+
            '<span class="spacer" style="flex:1"></span>'+
            '<button class="fchip" onclick="openSizeChart()" '+
              'title="查看该商品的官方尺码表（后肩衣长/肩宽/身宽等）">尺码表</button>'+
          '</div>'+
          colorHtml+
        '</div>'+
      '</div>'+
    '</div>'+
    siblingHtml+
    '<div class="sect" id="matrixSect"><h3>尺码库存'+
      '<span class="spacer" style="flex:1"></span>'+
      '<span id="pullNote" style="font-size:12px;color:var(--muted)"></span>'+
      '<button class="fchip" id="pullBtn" onclick="pullSizes()"'+(gone?' disabled':'')+
        ' title="从官网重新拉取该入口的实时库存">拉取</button>'+
      '</h3>'+
      '<div id="matrixBox">'+(matrixCache[p.code]||'')+'</div></div>';

  // 关键顺序：先把滚动位置还原（此时 dbody 已是完整 HTML，高度正常），
  // 再触发异步的矩阵渲染。若反过来，renderMatrix 会先塞一个 spinner，
  // 期间抽屉高度骤降到视口高度，scrollTop 就被浏览器夹到 0 了。
  if(drawer && keepTop) drawer.scrollTop = keepTop;
  if(window.scrollY !== keepY) window.scrollTo({top: keepY});
  renderMatrixIfAny(p.code).then(() => {
    if(drawer && keepTop) drawer.scrollTop = keepTop;
    if(window.scrollY !== keepY) window.scrollTo({top: keepY});
    // 解除占位高度前必须确认「内容已经真的长回来了」。
    // 只看 img.complete 不可靠：图片可能已在缓存里，但布局尚未完成，
    // 这时撤掉 minHeight 会让高度瞬间回落，滚动位置又被夹一次。
    const target = lockH;
    // 用子元素累加高度判断内容是否长回来 —— 不要动 minHeight 去测量，
    // 那一下撤除/恢复本身就会触发重排，把滚动位置挤掉。
    const contentH = () => {
      if(!dbodyEl) return 0;
      let h = 0;
      for(const ch of dbodyEl.children){
        const r = ch.getBoundingClientRect();
        h += r.height + (parseFloat(getComputedStyle(ch).marginTop) || 0)
                      + (parseFloat(getComputedStyle(ch).marginBottom) || 0);
      }
      return Math.round(h);
    };
    const release = (tries = 0) => {
      const real = contentH();
      if(real + 4 >= target || tries > 40){
        if(drawer && keepTop) drawer.scrollTop = keepTop;
        if(dbodyEl) dbodyEl.style.minHeight = '';
        if(drawer && keepTop) drawer.scrollTop = keepTop;
        if(window.scrollY !== keepY) window.scrollTo({top: keepY});
        return;
      }
      requestAnimationFrame(() => release(tries + 1));
    };
    release();
  });
}

/* 有本地尺码数据就渲染矩阵，否则给一句等待提示（后台会自动去拉） */
async function renderMatrixIfAny(code){
  const box = $('matrixBox'); if(!box) return;
  if(detail.data && detail.data.has_stock_detail){
    await renderMatrix(code);
  }else{
    box.innerHTML = '<div class="empty"><span class="spin"></span> 正在获取尺码库存…</div>';
  }
}

/* 重新拉取并重绘当前详情（状态同步中心用）。

   只在抽屉正开着同一个商品时才有意义：别的地方改了数据（比如监控页
   暂停了商品、后台采集到了新库存），抽屉里显示的按钮/矩阵必须跟着变，
   否则用户得关掉再打开才能看到新状态。 */
async function refreshDetail(code){
  const target = code || detail.code;
  if(!target || !detailOpen(target)) return;
  try{
    const d = await api('/api/catalog/'+target);
    // 请求期间用户可能已经切到别的商品
    if(detail.code !== target) return;
    detail.data = d;
    renderDetail();
  }catch(e){
    /* 详情刷新失败不该打断用户：保留旧内容，下轮轮询再试 */
  }
}

function pickColor(no){
  detail.color = (detail.color === no) ? null : no;
  const c = (detail.data.colors||[]).find(x=>x.no===detail.color);
  if(c && c.pic){
    const im = document.querySelector('#dbody .big img');
    if(im){
      im.removeAttribute('data-fb-used');
      im.removeAttribute('data-fb2-used');
      im.setAttribute('data-fb', imgUrl(c.pic, null));
      im.setAttribute('data-fb2', imgProxyUrl(c.pic, null));
      im.src = imgUrl(c.pic, 1000);
    }
  }
  // 色卡按货号分组后，DOM 顺序与 colors 数组顺序不一致，不能按索引找，
  // 必须用 data-no 精确定位，否则会高亮到别的颜色。
  document.querySelectorAll('#dbody .colors .c').forEach(el=>{
    el.classList.toggle('on', !!detail.color && el.dataset.no === detail.color);
  });
}

async function toggleSubscribe(){
  const code = detail.code; if(!code) return;
  const btn = $('subBtn');
  const done = busyBtn(btn);
  try{
    if(detail.data.subscribed){
      const r = await api('/api/subscribe/'+code, {method:'DELETE'});
      const w = r && r.cleared ? (r.cleared.watches||0) : 0;
      show('已停止监控 '+code+'，并清空了期望价格'+(w?('和 '+w+' 个色码标记'):''));
    }else{
      const r = await postJson('/api/subscribe', {code});
      show('已加入监控 '+code+'（SKU '+(r.collect&&r.collect.skus||0)+'）。'+
           '监控本身不发通知：设期望价格收降价提醒，点色码格子收补货提醒');
    }
    detail.data = await api('/api/catalog/'+code);
    renderDetail();
    // 关注状态变了：商城卡片、角标、关注页统一走同步中心。
    syncSubscribeChange(code, !!detail.data.subscribed);
  }catch(e){ show('操作失败：'+esc(e.message), true); }
  finally{ done(); }
}

/* 期望价格：页内输入（不用 window.prompt —— 系统对话框在预览/iframe 环境不可靠）
   语义：空 = 关闭价格提醒；0 = 任何降价都推；> 0 = 跌到该价才推。 */
async function saveDetailTarget(btn){
  const el = $('dTarget'); if(!el) return;
  const v = el.value.trim();
  if(v !== '' && !(Number(v) >= 0)) return show('期望价格需为 0 或正数（0 = 任何降价都推）', true);
  const done = busyBtn(btn || document.querySelector('[data-target-save]'));
  try{
    const r = await postJson('/api/products/'+detail.code+'/target',
                             {target_price: v === '' ? null : Number(v)});
    let msg;
    if(v === ''){
      msg = '已清空期望价格：价格提醒关闭（降价只记录，不推送）';
    }else if(Number(v) === 0){
      msg = '期望价格 ¥0：任何降价都会推送' + ((r && r.monitored) ? '，并已开始监控' : '');
    }else if(r && r.monitored){
      msg = '已设置期望价格 ¥'+v+'，并开始监控（跌到该价才推）';
    }else{
      msg = '已设置期望价格 ¥'+v+'（跌到该价才推）';
    }
    show(msg);
    detail.data = await api('/api/catalog/'+detail.code);
    renderDetail();
    // 设置期望价格会自动开启监控（后端 monitored=true）：商城卡片、
    // 角标、关注页都要同步，否则关掉抽屉会看到状态不一致。
    syncSubscribeChange(detail.code, !!detail.data.subscribed);
  }catch(e){ show('保存失败：'+esc(e.message), true); }
  finally{ done(); }
}
function clearDetailTarget(btn){
  const el = $('dTarget'); if(el){ el.value=''; saveDetailTarget(btn); }
}

const pullCd = {};
async function pullSizes(){
  const code = detail.code; if(!code) return;
  const left = Math.ceil(((pullCd[code]||0)-Date.now())/1000);
  if(left > 0) return show('拉取冷却中，'+left+' 秒后再试', true);
  pullCd[code] = Date.now() + 30000;
  autoPulled.set(code, Date.now());       // 手动拉过，重置自动拉取节流
  const box = $('matrixBox');
  // 不要清空整个容器：高度塌缩会让抽屉的 scrollTop 被夹紧（跳回顶部），
  // 而且「拉取」按钮就在矩阵标题栏，清空后它会消失。
  // 只把按钮换成进度提示，原表格保持不动。
  const done = busyBtn($('pullBtn'), '拉取中…');
  const note = document.getElementById('pullNote');
  if(note) note.textContent = '正在拉取官网尺码库存…';
  try{
    await postJson('/api/catalog/'+code+'/pull-sizes', {});
    detail.data = await api('/api/catalog/'+code);
    if(detail.code !== code) return;
    detail.data.has_stock_detail = true;
    await renderMatrix(code);
    show('已拉取最新尺码库存');
    // 价格/库存刚更新：商城卡片和关注页的数字也要跟着变
    syncProductData([code]);
  }catch(e){
    const b = $('matrixBox');
    if(b) b.innerHTML = '<div style="color:#8a2b2b;font-size:12.5px">'+esc(e.message)+'</div>';
  }finally{
    done();
    if(note) note.textContent = '';
  }
}

/* 颜色 × 尺码 矩阵（复用监控口径；单元格点击 = 订阅/取消该色码） */
async function renderMatrix(code, boxEl){
  const box = boxEl || $('matrixBox'); if(!box) return;
  // 保留滚动位置：重绘时若先把内容清空成 spinner，容器高度会瞬间塌缩，
  // 浏览器随即把 scrollTop 夹到新高度 —— 表现为「闪一下 + 跳回顶部」。
  // 这里记住所有可滚动祖先的位置，重绘后还原。
  const scrollers = [];
  for(let el = box.parentElement; el; el = el.parentElement){
    if(el.scrollTop) scrollers.push([el, el.scrollTop]);
    if(el === document.body) break;
  }
  const winY = window.scrollY;
  const hasContent = box.querySelector('table');   // 已有内容就不显示 spinner，避免闪烁
  if(!hasContent) box.innerHTML = '<span class="spin"></span>';
  try{
    const [d, w] = await Promise.all([api('/api/products/'+code+'/matrix'), api('/api/watches')]);
    if(!d.rows.length){ box.innerHTML =
      '<div class="hint">暂无尺码数据，点右上角「拉取」获取。</div>'; return; }
    const idx = {};
    d.rows.forEach(r=>{ idx[r.display_color+'|'+r.size] = r; });
    const head = '<tr><th>颜色 \\ 尺码</th>' + d.sizes.map(s=>'<th>'+esc(s)+'</th>').join('') + '</tr>';
    const groups = d.color_groups && d.color_groups.length ? d.color_groups
      : [{item_no:'', is_card:true, colors:d.colors}];
    const multi = groups.length > 1;
    let h = '';
    groups.forEach(g=>{
      // 一张卡含多个货号时，每个货号一张小表，标题标出货号
      if(multi){
        h += '<div class="cghead" style="margin-top:10px">货号 '+esc(g.item_no||'—')+
             (g.is_card?' <span class="tag">本卡</span>':'')+
             ' <span class="hint" style="margin:0">'+g.colors.length+' 色</span></div>';
      }
      h += '<table>'+head;
      g.colors.forEach(c=>{
        const fr = d.rows.find(r=>r.display_color===c);
        const cp = fr && d.color_pic_map ? d.color_pic_map[fr.color_no] : '';
        const chip = cp ? imgTag(cp, null, 'chip', c,
          'onclick="event.stopPropagation();viewImg(this.src)"') : '';
        h += '<tr><th class="cname">'+chip+'<span>'+esc(c)+'</span></th>';
        d.sizes.forEach(s=>{
          const r = idx[c+'|'+s];
          if(!r){ h += '<td class="q-out">-</td>'; return; }
          const q = r.express;
          let cls = 'q-out', txt = q==null?'-':q;
          if(q>0 && q<=2) cls='q-low'; else if(q>2) cls='q-in';
          const rpc = r.product_code;     // 每个 SKU 属于某个具体入口
          // 只有「具体色码」提醒才标红框；优先用官方色号/尺码号比对（权威）
          const same = (x) => {
            if(x.product_code !== rpc) return false;
            if(!x.size && !x.color) return false;
            const okSize = x.size_no ? (x.size_no === r.size_no)
                                     : (!x.size || x.size === s);
            const okColor = x.color_no ? (x.color_no === r.color_no)
                                       : (!x.color || x.color === c);
            return okSize && okColor;
          };
          const watched = w.some(same);
          const args = [rpc, c, s, r.color_no || '', r.size_no || '']
            .map(v=>esc(String(v||'')).replace(/'/g,'')).map(v=>"'"+v+"'").join(',');
          // data-* 用于点击后就地切换红框（不重绘整个矩阵 → 不会闪）
          h += '<td class="cell '+cls+(watched?' watched':'')+'"'+
               ' data-pc="'+esc(rpc)+'" data-cno="'+esc(r.color_no||'')+'"'+
               ' data-sno="'+esc(r.size_no||'')+'" data-color="'+esc(c)+'" data-size="'+esc(s)+'"'+
               ' title="快递 '+(q??'-')+
               ' | 前置仓 '+(r.bpl??'-')+' | 大仓 '+(r.dc??'-')+' | 在途 '+(r.transit??'-')+
               '\n入口 '+esc(rpc)+
               '\n点击订阅/取消 '+esc(c)+' '+esc(s)+'" onclick="toggleWatch('+args+',this)">'+txt+'</td>';
        });
        h += '</tr>';
      });
      h += '</table>';
    });
    h += '</table>';
    box.innerHTML = h;
    // 缓存渲染结果：renderDetail 重建 dbody 时直接把这段 HTML 填回去，
    // 避免「先空后补」造成的高度塌缩（那会把滚动位置夹到 0）。
    if(box === $('matrixBox')) matrixCache[code] = h;
    // 还原滚动位置（顺序：先内层再外层，避免外层夹紧影响内层）
    scrollers.forEach(([el, top]) => { el.scrollTop = top; });
    if(window.scrollY !== winY) window.scrollTo({top: winY});
  }catch(e){ box.innerHTML = '<span style="color:#8a2b2b">'+esc(e.message)+'</span>'; }
}

/* 就地切换所有矩阵里对应色码格子的红框（不重绘矩阵）。
   匹配口径与渲染时一致：优先官方色号/尺码号，没有则退回展示名。 */
function setWatchCells(pc, color, size, colorNo, sizeNo, on){
  document.querySelectorAll('td.cell').forEach(td=>{
    if(td.dataset.pc !== pc) return;
    const okC = colorNo ? td.dataset.cno === colorNo : td.dataset.color === color;
    const okS = sizeNo ? td.dataset.sno === sizeNo : td.dataset.size === size;
    if(okC && okS) td.classList.toggle('watched', !!on);
  });
}

async function toggleWatch(pc, color, size, colorNo, sizeNo, cell){
  try{
    const w = await api('/api/watches');
    // 优先按官方色号/尺码号匹配，退回到展示名
    const exist = w.find(x=>{
      if(x.product_code !== pc) return false;
      if(colorNo || sizeNo){
        return (colorNo ? x.color_no === colorNo : x.color === color) &&
               (sizeNo ? x.size_no === sizeNo : x.size === size);
      }
      return x.size === size && x.color === color;
    });
    if(exist){
      await api('/api/watches/'+exist.id, {method:'DELETE'});
      show('已移除提醒：'+color+' '+size);
    }else{
      await postJson('/api/watches', {
        product_code: pc, size, color, color_no: colorNo || '', size_no: sizeNo || ''});
      show('已添加提醒：'+color+' '+size+'（降价 / 补货 / 低库存）');
    }
    const added = !exist;
    // 就地切换所有矩阵里对应格子的红框，不重绘整个矩阵。
    // 之前这里会重新拉矩阵 + 整页 loadMonitor，整个列表会先变「加载中…」
    // 再重画，看起来就是「点一下突然闪一下」。
    setWatchCells(pc, color, size, colorNo, sizeNo, added);
    // 点色码会顺带把商品升级为「监控中」（后端 add_watch 自动做）。
    // 详情抽屉正开着同一商品时重拉并重绘，保证按钮/期望价格状态一致。
    let subscribed;
    const detailWasOpen = !!detail.code && detail.code === pc;
    if(detailWasOpen){
      const fresh = await api('/api/catalog/'+detail.code);
      if(detail.code && fresh){
        detail.data = fresh;
        subscribed = !!fresh.subscribed;
        renderDetail();                 // 重绘详情（按钮 + 矩阵都跟着更新）
      }
    }
    // 关注页卡片的「库存提醒」chips 就地更新（不整页重载 → 不闪）
    const inMonitor = !!document.getElementById('alert_'+pc);
    if(inMonitor && typeof refreshMonitorChips === 'function') refreshMonitorChips(pc);
    // 把关注状态一起传下去：点标记会自动关注，商城卡片必须同步成「监控中」。
    // 卡片已在关注列表里时跳过 loadMonitor 整页重载，避免闪烁。
    syncWatchChange({code: pc, subscribed: subscribed, skipMonitorReload: inMonitor,
                     skipDetail: detailWasOpen});
  }catch(e){ show('操作失败：'+esc(e.message), true); }
}

/* ---------- 官方尺码表（弹窗） ----------
   官网的尺码表不是结构化数据，而是一张图片：
     /hmall/test/{productCode}/measurement/1.jpg
   里面含「商品尺寸(cm)」：后肩衣长/肩宽/身宽/连肩袖长等，按 XS~4XL 列出。
   走本地 /img 代理显示（避免前端直连 CDN 被 TLS 指纹拦截，也不盗链）。
   并非所有商品都有这张图，加载失败时提示「该商品无官方尺码表」。 */
let _scPrevOverflow = null;      // 打开尺码表前的 body overflow，关闭时精确恢复

function openSizeChart(){
  const d = detail.data; if(!d) return;
  const p = d.product || {};
  const pc = p.product_code || p.code;
  if(!pc) return;
  const box = $('sizeChartModal');
  if(!box) return;
  const src = imgProxyUrl('/hmall/test/' + pc + '/measurement/1.jpg', null);
  box.innerHTML =
    '<div class="scmask" onclick="closeSizeChart(event)">'+
      '<div class="scbox" onclick="event.stopPropagation()">'+
        '<div class="schead">'+
          '<b>官方尺码表</b>'+
          '<span class="hint" style="margin:0 0 0 8px">'+
            esc((d.item_nos||[]).join('、') || p.item_no || '')+'</span>'+
          '<span class="spacer" style="flex:1"></span>'+
          '<button class="link" onclick="closeSizeChart()">关闭 ✕</button>'+
        '</div>'+
        '<div class="scbody">'+
          '<img src="'+esc(src)+'" alt="尺码表" '+
            'onerror="sizeChartFailed(this)" '+
            'onclick="viewImg(this.src)" title="点击查看大图">'+
          '<div class="schint">数据与官网「尺码助手」一致；图片来自优衣库官网，'+
            '不同商品表格项目可能不同（如羽绒服会额外列出充绒量）。</div>'+
        '</div>'+
      '</div>'+
    '</div>';
  box.style.display = '';
  _scPrevOverflow = document.body.style.overflow;
  document.body.style.overflow = 'hidden';
}

function closeSizeChart(ev){
  if(ev && ev.target && !ev.target.classList.contains('scmask')) return;
  const box = $('sizeChartModal');
  if(box){ box.style.display = 'none'; box.innerHTML = ''; }
  // 恢复打开前的滚动状态（而不是无条件清空）：详情抽屉本身也会锁滚动，
  // 直接清空会让背景跟着滚。
  document.body.style.overflow = (_scPrevOverflow === null ? '' : _scPrevOverflow);
  _scPrevOverflow = null;
}

function sizeChartFailed(img){
  img.style.display = 'none';
  const wrap = img.parentNode;
  if(wrap && !wrap.querySelector('.scfail')){
    const div = document.createElement('div');
    div.className = 'scfail';
    div.textContent = '该商品没有官方尺码表（官网未提供这张图）。';
    wrap.insertBefore(div, wrap.firstChild);
  }
}

// Esc 关闭尺码表弹窗
document.addEventListener('keydown', function(e){
  if(e.key === 'Escape'){
    const box = $('sizeChartModal');
    if(box && box.style.display !== 'none') closeSizeChart();
  }
});
