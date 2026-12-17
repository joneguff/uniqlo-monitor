/* 状态同步中心
   ------------------------------------------------------------------
   问题：每个操作各自零散地刷新一部分视图，经常漏掉某些地方，表现为
   「操作成功了，但界面还是旧的，要手动刷新才看到」。

   做法：所有写操作完成后只调用这里的一个语义化函数，由它统一决定
   需要刷新哪些视图。调用点不用再自己记「还要刷新角标/商城/详情」。

   原则：
   1. 可见的视图必须立刻更新；
   2. 不可见的视图不主动拉数据（切过去时 switchTab 会加载），
      避免无谓的请求和图片重载；
   3. 能用局部更新的就不整页重绘（商城卡片整页重载会让图片重新
      请求、滚动位置跳动）。
   ------------------------------------------------------------------ */

/* 页签当前是否可见 */
function tabVisible(t){
  const el = $('tab-' + t);
  return !!el && el.style.display !== 'none';
}

/* 详情抽屉是否正打开着某个商品 */
function detailOpen(code){
  return !!(detail && detail.code && (!code || detail.code === code));
}

/* 关注角标 + 商品库统计（两者都依赖商品计数，一起刷新） */
function syncBadges(){
  if(typeof refreshBadges === 'function') refreshBadges();
  if(typeof refreshHiddenBadge === 'function' && tabVisible('hidden')) refreshHiddenBadge();
}

/* ---------- 关注状态变化（加入/取消/暂停/恢复） ----------
   code 的商品从「未关注」变成「关注」或反之。
   影响：商城卡片按钮、关注角标、关注页列表、详情抽屉、设置页统计。 */
function syncSubscribeChange(code, subscribed){
  if(code && typeof syncTileSubscribed === 'function'){
    syncTileSubscribed(code, subscribed);
  }
  syncBadges();
  if(tabVisible('monitor') && typeof loadMonitor === 'function') loadMonitor();
  if(tabVisible('settings') && typeof loadStats === 'function') loadStats();
  // 详情抽屉正开着同一个商品：按钮和矩阵都要跟着变，
  // 否则关掉抽屉再打开才能看到新状态。
  if(code && detailOpen(code) && typeof refreshDetail === 'function'){
    refreshDetail(code);
  }
}

/* ---------- 色码标记变化 ----------
   影响：矩阵里的红框、关注页的提醒汇总、商城卡片按钮。
   注意：后端 add_watch 会**自动把商品升级为关注**，所以这里必须同步
   卡片的「监控中」按钮——否则点完色码，详情说监控中、背后的商城卡片
   还写着「加入监控」，用户以为没生效。 */
async function syncWatchChange(opts){
  const o = opts || {};
  // 商品是否已被升级为关注，以服务端为准（点标记会自动关注）。
  // 调用方没传时自己查一次：这个判断很关键，不能靠猜。
  let on = o.subscribed;
  if(on === undefined && o.code){
    try{
      const d = await api('/api/catalog/'+o.code);
      on = !!d.subscribed;
    }catch(e){ /* 查不到就不同步卡片，别把状态改错 */ }
  }
  if(o.code && on !== undefined && typeof syncTileSubscribed === 'function'){
    syncTileSubscribed(o.code, !!on);
  }
  syncBadges();
  // 调用方已就地更新关注卡片（如矩阵点选）时跳过整页重载，避免列表闪烁
  if(!o.skipMonitorReload && tabVisible('monitor') && typeof loadMonitor === 'function') loadMonitor();
  if(tabVisible('settings') && typeof loadStats === 'function') loadStats();
  if(!o.skipDetail && o.code && detailOpen(o.code) && typeof refreshDetail === 'function'){
    refreshDetail(o.code);
  }
}

/* ---------- 商品数据变化（采集/拉取尺码后） ----------
   价格、库存、下架状态可能都变了。
   影响：商城卡片（价格/折扣）、关注页卡片、详情抽屉、角标、统计。 */
function syncProductData(codes){
  const list = (codes || []).filter(Boolean);
  // 商城：只改这些卡片的可见数字，不整页重载
  if(typeof updateTiles === 'function') updateTiles(list);
  syncBadges();
  if(tabVisible('monitor') && typeof loadMonitor === 'function') loadMonitor();
  if(tabVisible('settings') && typeof loadStats === 'function') loadStats();
  list.forEach(c => {
    if(detailOpen(c) && typeof refreshDetail === 'function') refreshDetail(c);
  });
}

/* ---------- 隐藏/恢复卡片 ----------
   影响：商城列表、已隐藏角标、已隐藏列表、分类计数（件数会变）。 */
function syncHiddenChange(opts){
  const o = opts || {};
  if(typeof refreshHiddenBadge === 'function') refreshHiddenBadge();
  if(tabVisible('hidden') && typeof loadHidden === 'function') loadHidden();
  // 分类 chip 上的件数来自 /api/categories，隐藏/恢复后必须重算
  if(typeof loadCategories === 'function') loadCategories();
  if(o.reloadShop && tabVisible('shop') && typeof loadShop === 'function'){
    loadShop(true);
  }
}

/* ---------- 设置变化 ----------
   后端会对数值做范围收敛（如间隔最小 5 分钟），保存后必须回读一次，
   否则输入框还停在用户填的非法值，看着像「没生效」。 */
function syncSettingsChanged(){
  if(typeof loadSettings === 'function') loadSettings();
  if(typeof loadNetInfo === 'function' && tabVisible('settings')) loadNetInfo();
}

/* ---------- 轮询：别的设备/标签页改了数据，本页自动跟上 ----------
   不重绘整页，只做「按需对齐」：
     - user 版本变了 → 用户操作（关注/暂停/期望价/色码标记/隐藏），
       必须整体对齐，否则会看到「另一台取消了关注，这台还显示监控中」
     - data 版本变了 → 后台采集带来的价格/库存变化，只刷新可见数字，
       不重载列表（重载会让图片重新请求、滚动跳位）
   首次调用只记录版本，不触发任何刷新。 */
const _stateSeen = {user: null, data: null, sweepRunning: null};

async function pollState(){
  let s;
  try{
    s = await api('/api/state');
  }catch(e){
    return;                       // 断网/服务重启：静默跳过，下轮再试
  }
  // 扫描状态每次都比对（不依赖版本号）：扫描开始/结束不改数据库修订号，
  // 但按钮必须同步——否则另一个标签页/设备还显示「更新商品库」可点。
  const sweepRunning = !!(s.sweep && s.sweep.running);
  if(_stateSeen.sweepRunning === null || _stateSeen.sweepRunning !== sweepRunning){
    _stateSeen.sweepRunning = sweepRunning;
    if(typeof applySweepState === 'function') applySweepState(sweepRunning);
  }
  const first = _stateSeen.user === null && _stateSeen.data === null;
  const userChanged = _stateSeen.user !== null && _stateSeen.user !== s.user;
  const dataChanged = _stateSeen.data !== null && _stateSeen.data !== s.data;
  _stateSeen.user = s.user;
  _stateSeen.data = s.data;
  if(first) return;               // 首次只记录

  // ---- 用户操作变化：整体对齐 ----
  if(userChanged){
    syncBadges();
    if(tabVisible('monitor') && typeof loadMonitor === 'function') loadMonitor();
    if(tabVisible('hidden') && typeof loadHidden === 'function') loadHidden();
    if(tabVisible('settings') && typeof loadStats === 'function') loadStats();
    if(tabVisible('shop') && typeof updateVisibleTiles === 'function') updateVisibleTiles();
    if(detail && detail.code && typeof refreshDetail === 'function') refreshDetail(detail.code);
    return;                       // 整体对齐已包含数据刷新，不必再走一遍
  }

  // ---- 后台数据变化：只更新可见数字 ----
  if(dataChanged){
    if(tabVisible('shop') && typeof updateVisibleTiles === 'function') updateVisibleTiles();
    if(tabVisible('monitor') && typeof loadMonitor === 'function') loadMonitor();
    if(tabVisible('changes') && typeof loadChanges === 'function') loadChanges();
    if(tabVisible('events') && typeof loadEvents === 'function'){ loadEvents(); loadLogs(); }
    // 详情抽屉开着：库存/价格可能已被后台采集更新
    if(detail && detail.code && typeof refreshDetail === 'function') refreshDetail(detail.code);
  }
}

function startStatePolling(sec){
  if(startStatePolling._t) clearInterval(startStatePolling._t);
  // 立刻同步一次（页面打开时若扫描正在进行，按钮要马上显示「正在扫描…」），
  // 但这次不触发数据刷新（_stateSeen 为空时 pollState 只记录版本）。
  pollState();
  startStatePolling._t = setInterval(pollState, (sec || 20) * 1000);
}
