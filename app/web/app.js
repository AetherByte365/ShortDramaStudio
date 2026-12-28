/* 短剧采集发布控制台 —— 前端逻辑（无构建步骤，原生 JS） */
'use strict';

const state = {
  view: 'dramas',
  filters: { q: '', platform: '', country: '', origin: '', sort: 'newest' },
  page: 1,
  pageSize: 24,
  dramas: [],
  total: 0,
  platforms: [],
  originPlatforms: {},
  publishCountries: [],
  settings: null,
  stats: null,
  currentDrama: null,
  currentEp: null,
  hls: null,
  crawlingRun: null,
  tasksSnapshot: {},
  downloadsPaused: false,
  failedCount: 0,
  modalOpen: false,
};

const VIEW_META = {
  dramas: ['剧库', '已抓取的新剧、封面、简介、分集与下载状态'],
  link: ['链接解析', '粘贴单部剧链接，解析全集并直接下载到指定路径（支持 ONShort 等平台）'],
  downloads: ['下载任务', '整剧或单集下载进度，HLS 分片并发 + ffmpeg 合并为 MP4'],
  publish: ['发布配置', '按国家站点维护 DramaTV 发布状态，生成发布包或调用接口直推'],
  settings: ['定时与平台', '设置每日刷新时间、抓取窗口、下载参数与各平台开关'],
};

const TASK_STATUS = {
  queued: ['排队中', 'pill-info'],
  running: ['下载中', 'pill-run'],
  done: ['已完成', 'pill-ok'],
  partial: ['失败项目', 'pill-err'],
  failed: ['失败项目', 'pill-err'],
  canceled: ['已取消', 'pill-muted'],
};

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function esc(v) {
  return String(v == null ? '' : v)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

function fmtTime(iso) {
  if (!iso) return '--';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return iso;
  const p = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function fmtSize(n) {
  n = Number(n || 0);
  if (n > 1073741824) return (n / 1073741824).toFixed(2) + ' GB';
  if (n > 1048576) return (n / 1048576).toFixed(1) + ' MB';
  if (n > 1024) return (n / 1024).toFixed(0) + ' KB';
  return n + ' B';
}

function platformName(key) {
  const p = state.platforms.find((x) => x.name === key);
  return p ? p.display_name : key;
}

function platformMeta(key) {
  return state.platforms.find((x) => x.name === key) || null;
}

// 多平台聚合镜像站（ONShort / ShortDramaTV / Dramagas）：读取 extra.origin_platform / origin_platform_slug 标出该剧收录自哪个源平台
function originPlatform(d) {
  if (!d) return null;
  const ex = d.extra && typeof d.extra === 'object' ? d.extra : {};
  const name = ex.origin_platform || ex.origin_platform_slug || '';
  if (!name) return null;
  return { name: String(name), slug: String(ex.origin_platform_slug || '') };
}

function isRepostPlatform(key) {
  if (!key) return false;
  if (key === 'onshort') return true;
  const pm = platformMeta(key);
  return !!(pm && pm.source_kind === 'repost');
}

function syncOriginFilterVisibility() {
  const sel = $('#filter-origin');
  if (!sel) return;
  const hasOrigins = Object.keys(state.originPlatforms || {}).length > 0;
  const plat = state.filters.platform || '';
  const show = hasOrigins && (plat === '' || isRepostPlatform(plat));
  sel.hidden = !show;
  if (!show && state.filters.origin) {
    state.filters.origin = '';
    sel.value = '';
  }
}

function renderPlatformCapLegend() {
  const box = $('#platform-cap-legend');
  if (!box || !state.platforms.length) return;
  const groups = [
    { level: 'ok', label: '可正常下载：' },
    { level: 'partial', label: '仅免费集可下（不能下全集）：' },
    { level: 'broken', label: '下载无有效画面（勿下）：' },
    { level: 'unverified', label: '当前网络爬取不了：' },
  ];
  const reposts = state.platforms.filter((p) => p.source_kind === 'repost');
  const originals = state.platforms.filter((p) => (p.source_kind || 'original') !== 'repost');
  let html = '<span class="cap-legend-title">各平台实测下载能力（点名称筛选）：</span>';
  groups.forEach((g) => {
    const items = originals.filter((p) => (p.download_level || 'unverified') === g.level);
    if (!items.length) return;
    html += `<span class="cap-legend-title" style="font-weight:400">${esc(g.label)}</span>`;
    items.forEach((p) => {
      const tip = `${p.download_notice || ''}${p.download_test_note ? '\n实测记录：' + p.download_test_note : ''}`;
      html += `<span class="cap-chip cap-${g.level}" title="${esc(tip)}" onclick="filterByPlatformCap('${esc(p.name)}')">${esc(p.display_name)}</span>`;
    });
  });
  if (reposts.length) {
    html += `<span class="cap-legend-title" style="font-weight:400">转载源（公开视频平台，非原站分集）：</span>`;
    reposts.forEach((p) => {
      const tip = `${p.download_notice || ''}${p.download_test_note ? '\n实测记录：' + p.download_test_note : ''}`;
      html += `<span class="cap-chip cap-repost" title="${esc(tip)}" onclick="filterByPlatformCap('${esc(p.name)}')">${esc(p.display_name)}</span>`;
    });
  }
  box.innerHTML = html;
  box.hidden = false;
}

function filterByPlatformCap(name) {
  state.filters.platform = name;
  state.page = 1;
  const sel = $('#filter-platform');
  if (sel) sel.value = name;
  syncOriginFilterVisibility();
  if (state.view !== 'dramas') switchView('dramas');
  else loadDramas(1);
}

function coverSrc(item) {
  if (item.cover_path) return '/media/' + item.cover_path;
  return item.cover_url || '';
}

async function api(path, opts = {}) {
  const init = { method: opts.method || 'GET', headers: {} };
  if (opts.body !== undefined) {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(opts.body);
  }
  const res = await fetch(path, init);
  let data = null;
  const ct = res.headers.get('content-type') || '';
  if (ct.includes('application/json')) data = await res.json().catch(() => null);
  else data = await res.text().catch(() => '');
  if (!res.ok) {
    let detail = data && data.detail ? data.detail : (typeof data === 'string' ? data : '');
    if (Array.isArray(detail)) detail = detail.map((d) => d.msg || JSON.stringify(d)).join('; ');
    throw new Error(detail || `请求失败（HTTP ${res.status}）`);
  }
  return data;
}

function toast(msg, type = '') {
  const el = document.createElement('div');
  el.className = 'toast ' + type;
  el.textContent = msg;
  $('#toast-wrap').appendChild(el);
  setTimeout(() => { el.style.opacity = '0'; el.style.transition = 'opacity .3s'; setTimeout(() => el.remove(), 320); }, 3600);
}

function busy(btn, on) {
  if (!btn) return;
  if (on) { btn.dataset.label = btn.innerHTML; btn.disabled = true; btn.innerHTML = '<span class="spin"></span> 处理中'; }
  else { btn.disabled = false; if (btn.dataset.label) btn.innerHTML = btn.dataset.label; }
}

/* ========================================================================== */
/* 初始化与导航                                                                */
/* ========================================================================== */
document.addEventListener('DOMContentLoaded', init);

async function init() {
  bindEvents();
  try {
    const meta = await api('/api/filters');
    state.platforms = meta.platforms;
    state.originPlatforms = meta.origin_platforms || {};
    state.publishCountries = meta.publish_countries;
    fillFilterOptions(meta.countries);
    syncOriginFilterVisibility();
    renderPlatformCapLegend();
  } catch (e) { toast('初始化失败：' + e.message, 'err'); }
  await refreshStats();
  await loadDramas(1);
  setInterval(globalTick, 3000);
}

function bindEvents() {
  $$('.nav-item').forEach((btn) => btn.addEventListener('click', () => switchView(btn.dataset.view)));
  $('#btn-refresh-now').addEventListener('click', () => startCrawl({}, $('#btn-refresh-now')));
  $('#btn-run-now').addEventListener('click', () => startCrawl({}, $('#btn-run-now')));

  let qTimer = null;
  $('#filter-q').addEventListener('input', (e) => {
    clearTimeout(qTimer);
    qTimer = setTimeout(() => { state.filters.q = e.target.value.trim(); loadDramas(1); }, 280);
  });
  $('#filter-platform').addEventListener('change', (e) => {
    state.filters.platform = e.target.value;
    syncOriginFilterVisibility();
    loadDramas(1);
  });
  $('#filter-origin').addEventListener('change', (e) => { state.filters.origin = e.target.value; loadDramas(1); });
  $('#filter-country').addEventListener('change', (e) => { state.filters.country = e.target.value; loadDramas(1); });
  $('#filter-sort').addEventListener('change', (e) => { state.filters.sort = e.target.value; loadDramas(1); });
  $('#btn-filter-reset').addEventListener('click', () => {
    state.filters = { q: '', platform: '', country: '', origin: '', sort: 'newest' };
    $('#filter-q').value = ''; $('#filter-platform').value = ''; $('#filter-origin').value = ''; $('#filter-country').value = ''; $('#filter-sort').value = 'newest';
    syncOriginFilterVisibility();
    loadDramas(1);
  });
  $('#btn-backfill-dates').addEventListener('click', (e) => backfillReleaseDates(e.currentTarget));
  $('#btn-clear-library').addEventListener('click', toggleClearLibraryPanel);
  $('#btn-clear-library-refresh').addEventListener('click', () => refreshClearPreview(true));
  $('#btn-clear-library-cancel').addEventListener('click', () => { $('#clear-library-panel').hidden = true; });
  $('#btn-clear-library-confirm').addEventListener('click', (e) => clearLibrary(e.currentTarget));
  $$('input[name="clear-scope"]').forEach((r) => r.addEventListener('change', () => refreshClearPreview(true)));

  $('#btn-goto-link').addEventListener('click', () => { switchView('link'); setTimeout(() => { const el = $('#link-url'); if (el) el.focus(); }, 60); });
  $('#btn-link-parse').addEventListener('click', (e) => submitLink(e.currentTarget, false));
  $('#btn-link-download').addEventListener('click', (e) => submitLink(e.currentTarget, true));
  $('#link-url').addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); submitLink($('#btn-link-parse'), false); } });

  $('#btn-reload-tasks').addEventListener('click', loadTasks);
  $('#btn-toggle-pause').addEventListener('click', (e) => toggleDownloadsPause(e.currentTarget));
  $('#btn-retry-failed').addEventListener('click', (e) => retryFailedTasks(e.currentTarget));
  $('#btn-clear-failed').addEventListener('click', (e) => clearFailedTasks(e.currentTarget));
  $('#btn-cancel-duplicates').addEventListener('click', (e) => cancelDuplicateTasks(e.currentTarget));
  $('#btn-task-download-dir').addEventListener('click', toggleTaskDirPanel);
  $('#btn-save-task-dir').addEventListener('click', (e) => saveTaskRootDir($('#task-root-dir-input').value, e.currentTarget));
  $('#btn-reset-task-dir').addEventListener('click', (e) => saveTaskRootDir('', e.currentTarget));
  $('#btn-download-tuning').addEventListener('click', toggleDownloadTuningPanel);
  $('#btn-save-download-tuning').addEventListener('click', (e) => saveDownloadTuning(e.currentTarget, false));
  $('#btn-reset-download-tuning').addEventListener('click', (e) => saveDownloadTuning(e.currentTarget, true));
  $('#btn-reload-runs').addEventListener('click', loadRuns);
  $('#btn-pub-refresh').addEventListener('click', loadPublish);
  $('#btn-pub-all').addEventListener('click', publishAll);
  $('#pub-form').addEventListener('submit', savePublisherForm);
  $('#schedule-form').addEventListener('submit', saveScheduleForm);
  $('#download-form').addEventListener('submit', saveDownloadForm);
  $('#btn-add-platform-tip').addEventListener('click', () => {
    toast('在项目 config/platforms.json 里按模板新增条目后重启即可接入更多平台；内置平台可在下方「配置」里改入口地址与规则。', '');
  });

  $('#modal-close').addEventListener('click', closeModal);
  $('#modal').addEventListener('mousedown', (e) => { if (e.target.id === 'modal') closeModal(); });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeModal(); });
}

function switchView(view) {
  if (!VIEW_META[view]) return;
  state.view = view;
  $$('.nav-item').forEach((b) => b.classList.toggle('active', b.dataset.view === view));
  $$('.view').forEach((v) => v.classList.toggle('active', v.id === 'view-' + view));
  $('#page-title').textContent = VIEW_META[view][0];
  $('#page-desc').textContent = VIEW_META[view][1];
  if (view === 'dramas') { loadDramas(state.page); refreshStats(); }
  if (view === 'downloads') loadTasks();
  if (view === 'publish') loadPublish();
  if (view === 'settings') { loadSettings(); loadPlatforms(); loadRuns(); }
}

function fillFilterOptions(countries) {
  const pSel = $('#filter-platform');
  const original = state.platforms.filter((p) => (p.source_kind || 'original') !== 'repost');
  const repost = state.platforms.filter((p) => p.source_kind === 'repost');
  const opt = (p) => `<option value="${esc(p.name)}">${esc(p.display_name)}</option>`;
  pSel.innerHTML = '<option value="">全部平台</option>'
    + (original.length ? `<optgroup label="原站平台">${original.map(opt).join('')}</optgroup>` : '')
    + (repost.length ? `<optgroup label="转载源（公开视频平台）">${repost.map(opt).join('')}</optgroup>` : '');
  const cSel = $('#filter-country');
  const names = Object.keys(countries || {});
  cSel.innerHTML = '<option value="">全部国家</option>' + names.map((c) => `<option value="${esc(c)}">${esc(c)}（${countries[c]}）</option>`).join('');
  const oSel = $('#filter-origin');
  if (oSel) {
    const origins = state.originPlatforms || {};
    const list = Object.keys(origins).sort((a, b) => origins[b] - origins[a]);
    oSel.innerHTML = '<option value="">全部源平台（聚合转载源）</option>'
      + list.map((name) => `<option value="${esc(name)}">${esc(name)}（${esc(origins[name])}）</option>`).join('');
  }
}

/* ========================================================================== */
/* 状态与统计                                                                  */
/* ========================================================================== */
async function refreshStats() {
  try {
    const s = await api('/api/stats');
    state.stats = s;
    $('#stat-total').textContent = s.total_dramas;
    $('#stat-total-sub').textContent = Object.entries(s.by_platform || {}).map(([k, v]) => `${platformName(k)} ${v}`).join(' · ') || '全部平台';
    $('#stat-today').textContent = s.new_today;
    $('#stat-done').textContent = s.episodes.done || 0;
    $('#stat-done-sub').textContent = `待下载 ${s.episodes.pending || 0} · 无法下载 ${s.episodes.failed || 0}`;
    $('#stat-tasks').textContent = s.active_tasks || 0;
    $('#stat-tasks-sub').textContent = s.downloads_paused
      ? (s.active_tasks ? '下载队列已暂停' : '下载队列已暂停（空闲）')
      : (s.active_tasks ? '下载队列运行中' : '下载队列空闲');

    // 侧边栏
    $('#side-next-run').textContent = s.next_run ? fmtTime(s.next_run) : '未启用';
    const settings = state.settings || await getSettingsCached();
    $('#side-schedule-sub').textContent = `每天 ${settings.daily_time || '09:00'}（${settings.timezone || 'Asia/Shanghai'}）`;
    const dotF = $('#dot-ffmpeg');
    dotF.className = 'dot ' + (s.ffmpeg ? 'ok' : 'err');
    $('#txt-ffmpeg').textContent = s.ffmpeg ? 'ffmpeg 就绪（可合并 MP4）' : '未找到 ffmpeg（将输出 TS）';
    const dotC = $('#dot-crawler');
    const running = s.downloading || state.crawlingRun;
    dotC.className = 'dot ' + (running ? 'busy' : 'ok');
    $('#txt-crawler').textContent = running ? '正在抓取新剧…' : '抓取器空闲';
    $('#last-crawl').textContent = s.last_crawl
      ? `上次抓取：${fmtTime(s.last_crawl.started_at)} · ${s.last_crawl.status === 'done' ? '成功' : s.last_crawl.status === 'failed' ? '失败' : '进行中'} · 新增 ${s.last_crawl.found_new} 部`
      : '尚未抓取';
    const badge = $('#nav-task-badge');
    if (s.active_tasks > 0) { badge.hidden = false; badge.textContent = s.active_tasks; } else { badge.hidden = true; }
    $('#next-run-display').textContent = s.next_run ? fmtTime(s.next_run) : '--';
  } catch (e) { /* 静默，避免轮询刷屏 */ }
}

let _settingsPromise = null;
async function getSettingsCached() {
  if (state.settings) return state.settings;
  if (!_settingsPromise) _settingsPromise = api('/api/settings').then((s) => { state.settings = s; return s; }).finally(() => { _settingsPromise = null; });
  return _settingsPromise;
}

function globalTick() {
  const s = state.stats;
  const hasActive = s && (s.active_tasks > 0 || s.downloading || state.crawlingRun);
  if (state.view === 'downloads') loadTasks();
  if (hasActive || state.view === 'dramas') refreshStats();
  // 任务完成后若详情弹窗打开，自动刷新详情
  if (state.modalOpen && state.currentDrama && hasActive) maybeRefreshModal();
}

async function maybeRefreshModal() {
  try {
    const tasks = await api('/api/downloads?limit=10');
    const activeForDrama = tasks.items.some((t) => t.drama_id === state.currentDrama.id && (t.status === 'running' || t.status === 'queued'));
    if (!activeForDrama) {
      const fresh = await api('/api/dramas/' + state.currentDrama.id);
      const changed = JSON.stringify(fresh.episodes.map((e) => [e.id, e.download_status])) !== JSON.stringify(state.currentDrama.episodes.map((e) => [e.id, e.download_status]));
      if (changed) { state.currentDrama = fresh; renderDetail(fresh); if (state.currentEp) restorePlayer(fresh); }
    }
  } catch (e) { /* ignore */ }
}

/* ========================================================================== */
/* 抓取                                                                       */
/* ========================================================================== */
async function startCrawl(payload, btn) {
  if (state.crawlingRun) { toast('已有抓取任务在进行中，请稍候'); return; }
  busy(btn, true);
  try {
    const res = await api('/api/crawl', { method: 'POST', body: payload });
    toast('已开始抓取，正在后台处理…');
    await waitForRun(res.run_id, (run) => {
      const extra = run.details ? Object.entries(run.details).map(([k, d]) => `${platformName(k)}：${d.new} 新`).join('，') : '';
      toast(`抓取${run.status === 'done' ? '完成' : run.status === 'failed' ? '失败' : '结束'}：${run.message}${extra ? '（' + extra + '）' : ''}`, run.status === 'failed' ? 'err' : 'ok');
      refreshStats();
      if (state.view === 'dramas') { api('/api/filters').then((m) => { state.platforms = m.platforms; fillFilterOptions(m.countries); }).catch(() => {}); loadDramas(1); }
      if (state.view === 'settings') { loadRuns(); loadPlatforms(); }
    });
  } catch (e) {
    toast(e.message, 'err');
  } finally {
    busy(btn, false);
    refreshStats();
  }
}

async function waitForRun(runId, onDone) {
  state.crawlingRun = runId;
  refreshStats();
  try {
    for (;;) {
      await sleep(1500);
      let run;
      try { run = await api('/api/crawl/runs/' + runId); } catch (e) { await sleep(1500); continue; }
      if (run.status !== 'running') { if (onDone) onDone(run); return run; }
    }
  } finally {
    state.crawlingRun = null;
    refreshStats();
  }
}

/* ========================================================================== */
/* 剧库                                                                       */
/* ========================================================================== */
/* ========================================================================== */
/* 链接解析下载                                                                */
/* ========================================================================== */
const LINK_SUPPORTED_HINT = '支持平台：ONShort（onshort.net）、NetShort、ShortMax（shorttv.live / shortmax.com）、ReelShort、GoodShort、MoboRels、FlickReels、ShortDramaTV（shortdramatv.net）、Dramagas（dramagas.com）';

async function submitLink(btn, downloadNow) {
  const url = ($('#link-url').value || '').trim();
  const dir = ($('#link-download-dir').value || '').trim();
  if (!url) { toast('请先粘贴剧集链接', 'err'); $('#link-url').focus(); return; }
  const box = $('#link-result');
  box.hidden = false;
  box.innerHTML = `<div class="link-loading"><span class="spin"></span> ${downloadNow ? '正在解析链接并创建下载任务…' : '正在解析链接、抓取剧目与分集清单…'}</div>`;
  busy(btn, true);
  try {
    const data = await api(downloadNow ? '/api/link/download' : '/api/link/parse', {
      method: 'POST', body: { url, download_dir: dir },
    });
    state.linkParsed = data;
    renderLinkResult(data, downloadNow);
    refreshStats();
    if (downloadNow) {
      toast(`已开始下载：《${data.title}》→ ${data.task_download_dir || data.resolved_download_dir}`, 'ok');
    } else {
      toast(`解析成功：《${data.title}》共 ${data.episode_count} 集`, 'ok');
    }
  } catch (e) {
    box.innerHTML = `<div class="link-error"><strong>解析失败：</strong>${esc(e.message || String(e))}<div class="hint" style="margin-top:6px;color:inherit;opacity:.8">${esc(LINK_SUPPORTED_HINT)}</div></div>`;
    toast('链接解析失败：' + e.message, 'err');
  } finally {
    busy(btn, false);
  }
}

function renderLinkResult(d, downloadNow) {
  const box = $('#link-result');
  const op = d.origin_platform
    ? `<span class="tag" style="background:rgba(111,227,181,.16);color:#8ff0c9" title="聚合站（ONShort / ShortDramaTV / Dramagas）收录的源平台标识：${esc(d.origin_platform_slug || d.origin_platform)}">源平台：${esc(d.origin_platform)}</span>`
    : '';
  const cap = d.download_capability || {};
  const capLv = cap.level || 'unverified';
  const capNotice = cap.drama_notice || cap.notice || '';
  const tags = (d.tags || []).slice(0, 8).map((t) => `<span class="tag">${esc(t)}</span>`).join('');
  const cover = d.cover_src
    ? `<img src="${esc(d.cover_src)}" alt="" onerror="this.style.display='none'">`
    : `<div class="cover-fallback">${esc((d.platform || '').slice(0, 2).toUpperCase())}</div>`;
  const pathText = d.resolved_download_dir || '';
  const doneInfo = d.done_episodes ? ` · 已下载 ${d.done_episodes} 集` : '';
  const resetInfo = downloadNow && d.reset_done_episodes ? `（${d.reset_done_episodes} 集已按新路径重新排队）` : '';
  const episodeLine = d.complete
    ? `已解析 ${d.episode_count} 集（${esc(d.complete_note || '全集完整')}）${doneInfo}`
    : `${esc(d.complete_note || `已解析 ${d.episode_count} 集（分集可能不全）`)}${doneInfo}`;
  box.innerHTML = `
    <div class="link-preview">
      <div class="link-cover">${cover}</div>
      <div class="link-info">
        <div class="link-title-row">
          <h3>${esc(d.title)}</h3>
          <span class="pill pill-info">${esc(d.platform_name || d.platform)}</span>
          ${op}
          ${d.is_new ? '<span class="pill pill-ok">新入库</span>' : '<span class="pill pill-muted">已存在·已更新解析</span>'}
        </div>
        <div class="detail-meta">
          <span>国家：${esc(d.country || '未知')}</span>
          <span>上线：${esc(d.release_date || '未知')}</span>
          <span>共 ${esc(d.total_episodes || 0)} 集</span>
          <span>${esc(episodeLine)}</span>
        </div>
        <div class="tags">${tags || '<span class="tag">暂无标签</span>'}</div>
        <div class="detail-synopsis">${esc(d.synopsis || '暂无简介')}</div>
        ${capNotice ? `<div class="dl-cap-banner cap-${esc(capLv)}"><strong>平台下载提示：${esc(cap.badge || '')}</strong><div>${esc(capNotice)}</div></div>` : ''}
        <div class="link-path-box">
          <div class="hint">实际保存目录（根目录\剧名）</div>
          <div class="link-path">${esc(pathText || '—')}</div>
          <div class="hint">${d.download_dir ? `保存根目录：${esc(d.download_dir)}` : '未指定自定义根目录：使用全局默认下载根目录'}；每部剧保存在自己的「剧名」子文件夹内（01.mp4、02.mp4…、简介.txt、cover.jpg）。</div>
        </div>
        ${downloadNow ? `
          <div class="link-done">
            <div><strong>✔ 已加入下载队列</strong> · 任务 #${esc(d.task_id || '')} · 状态：${esc(d.task_status || 'queued')} ${esc(resetInfo)}</div>
            <div class="row-gap" style="margin-top:8px">
              <button class="btn btn-primary btn-sm" onclick="switchView('downloads')">查看下载任务</button>
              <button class="btn btn-ghost btn-sm" onclick="openDrama(${Number(d.drama_id) || 0})">查看详情 / 分集预览</button>
            </div>
          </div>` : `
          <div class="row-gap" style="margin-top:10px">
            <button class="btn btn-primary" onclick="submitLink($('#btn-link-download'), true)">⬇ 开始下载全集到该路径</button>
            <button class="btn btn-ghost" onclick="openDrama(${Number(d.drama_id) || 0})">查看详情 / 分集预览</button>
            <a class="btn btn-ghost" href="${esc(d.source_url || '#')}" target="_blank" rel="noopener">打开原链接 ↗</a>
          </div>`}
      </div>
    </div>`;
  box.hidden = false;
}

async function loadDramas(page) {
  state.page = page || state.page || 1;
  const p = new URLSearchParams({ page: state.page, page_size: state.pageSize, sort: state.filters.sort });
  if (state.filters.q) p.set('q', state.filters.q);
  if (state.filters.platform) p.set('platform', state.filters.platform);
  if (state.filters.origin) p.set('origin_platform', state.filters.origin);
  if (state.filters.country) p.set('country', state.filters.country);
  try {
    const data = await api('/api/dramas?' + p.toString());
    state.dramas = data.items;
    state.total = data.total;
    renderDramas();
    renderPager();
  } catch (e) { toast('加载剧库失败：' + e.message, 'err'); }
}

function renderDramas() {
  const grid = $('#drama-grid');
  const empty = $('#drama-empty');
  if (!state.dramas.length) {
    grid.innerHTML = '';
    empty.hidden = false;
    const hasFilter = state.filters.q || state.filters.platform || state.filters.country || state.filters.origin;
    empty.querySelector('.empty-title').textContent = hasFilter ? '没有符合条件的剧' : '剧库还是空的';
    empty.querySelector('.empty-desc').textContent = hasFilter ? '换个关键词或重置筛选试试。' : '点击右上角「立即刷新新剧」抓取一轮，或到「定时与平台」里检查平台状态。';
    return;
  }
  empty.hidden = true;
  grid.innerHTML = state.dramas.map((d) => {
    const cover = coverSrc(d);
    const tags = (d.tags || []).slice(0, 3).map((t) => `<span class="tag">${esc(t)}</span>`).join('');
    const totalEps = d.ep_total || d.total_episodes || 0;
    const done = d.ep_done != null ? d.ep_done : 0;
    const pct = totalEps > 0 ? Math.min(100, Math.round((done / totalEps) * 100)) : 0;
    const isNew = d.first_seen_at && (Date.now() - new Date(d.first_seen_at).getTime()) < 2 * 86400000;
    const origin = originPlatform(d);
    return `
      <div class="drama-card">
        <div class="card-cover" onclick="openDrama(${d.id})">
          ${cover ? `<img src="${esc(cover)}" alt="" loading="lazy" onerror="this.style.opacity=0">` : ''}
          <div class="cover-fallback">${esc((d.platform || '').slice(0, 2).toUpperCase())}</div>
          <span class="badge badge-platform" title="${origin ? `ONShort 聚合收录 · 源平台 ${esc(origin.name)}（${esc(origin.slug || origin.name)}）` : esc(platformName(d.platform))}">${esc(platformName(d.platform))}</span>
          <span class="badge badge-date">${esc(d.release_date || '上线时间未知')}</span>
          ${isNew ? '<span class="badge badge-new" style="position:absolute;left:9px;top:40px">NEW</span>' : ''}
          <div class="cover-shade"></div>
          <div class="cover-eps">${d.ep_total ? d.ep_total + ' 集' : '分集待解析'} · ${esc(d.country || '未知国家')}</div>
        </div>
        <div class="card-body">
          <div class="card-title" onclick="openDrama(${d.id})">${esc(d.title)}</div>
          <div class="card-meta">${esc(d.country || '—')} · 上线 ${esc(d.release_date || '—')}</div>
          ${(() => { const pm = platformMeta(d.platform); if (!pm) return ''; const lv = pm.download_level || 'unverified'; const tags = []; if (origin) tags.push(`<span class="cap-tag cap-origin" title="聚合站收录的源平台：${esc(origin.name)}（${esc(origin.slug || origin.name)}）">源平台 · ${esc(origin.name)}</span>`); if (pm.source_kind === 'repost') tags.push('<span class="cap-tag cap-repost" title="公开视频平台转载长片，非原站分集">转载源</span>'); if (lv && lv !== 'ok') tags.push(`<span class="cap-tag cap-${lv}" title="${esc(pm.download_notice || '')}">${esc(pm.download_badge || '下载受限')}</span>`); return tags.length ? `<div>${tags.join(' ')}</div>` : ''; })()}
          <div class="tags">${tags || '<span class="tag">暂无标签</span>'}</div>
          <div class="card-synopsis">${esc(d.synopsis || '暂无简介')}</div>
          <div class="card-progress">
            <div class="bar"><i style="width:${pct}%"></i></div>
            <div class="card-progress-text"><span>已下载 ${done}/${totalEps} 集</span><span>${d.ep_total || 0} 集</span></div>
          </div>
          <div class="card-actions">
            <button class="btn btn-ghost btn-sm" onclick="openDrama(${d.id})">详情 / 预览</button>
            <button class="btn btn-primary btn-sm" onclick="downloadDrama(${d.id}, this)">下载全集</button>
          </div>
        </div>
      </div>`;
  }).join('');
}

function renderPager() {
  const pages = Math.max(1, Math.ceil(state.total / state.pageSize));
  const el = $('#pager');
  if (pages <= 1) { el.innerHTML = ''; return; }
  el.innerHTML = `
    <button class="btn btn-ghost" ${state.page <= 1 ? 'disabled' : ''} onclick="loadDramas(${state.page - 1})">‹ 上一页</button>
    <span class="pager-info">第 ${state.page} / ${pages} 页 · 共 ${state.total} 部</span>
    <button class="btn btn-ghost" ${state.page >= pages ? 'disabled' : ''} onclick="loadDramas(${state.page + 1})">下一页 ›</button>`;
}

async function downloadDrama(dramaId, btn, fromDetail = false) {
  // 下载前能力提示：对私有加密/MP4异常平台、只能下部分免费集的平台、当前网络爬不了的平台弹确认框
  let d = (fromDetail && state.currentDrama && state.currentDrama.id === dramaId) ? state.currentDrama : state.dramas.find((x) => x.id === dramaId);
  if (!d) { try { d = await api('/api/dramas/' + dramaId); } catch (e) {} }
  let cap = d && d.download_capability ? d.download_capability : null;
  if (!cap && d) {
    const pm = platformMeta(d.platform);
    cap = pm ? {
      level: pm.download_level, badge: pm.download_badge,
      notice: pm.download_notice, can_download_full: pm.can_download_full,
    } : null;
  }
  if (cap) {
    const lv = cap.level || 'unverified';
    if (lv === 'broken') {
      const msg = `【警告：该平台下载无有效视频画面】\n\n${cap.drama_notice || cap.notice || ''}\n\n程序已拦截私有加密流，本次下载预计会全部失败（不会生成坏 mp4）。确定仍要尝试吗？`;
      if (!window.confirm(msg)) return;
    } else if (cap.can_download_full === false || lv === 'partial' || lv === 'unverified') {
      const msg = `【提示：${cap.badge || '该平台下载受限'}】\n\n${cap.drama_notice || cap.notice || ''}\n\n确定仍要发起下载任务吗？`;
      if (!window.confirm(msg)) return;
    }
  }
  const old = btn ? btn.innerHTML : '';
  if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spin"></span>'; }
  try {
    const body = {};
    if (fromDetail) {
      const input = $('#drama-download-dir');
      if (input) body.download_dir = input.value.trim();
    }
    const res = await api(`/api/dramas/${dramaId}/download`, { method: 'POST', body });
    const dirTip = res.download_dir ? `，保存至：${res.download_dir}` : '';
    toast(`已加入下载队列（任务 #${res.task_id}）${dirTip}，可在「下载任务」查看进度`, 'ok');
    if (fromDetail && state.currentDrama && state.currentDrama.id === dramaId && res.download_dir) {
      const input = $('#drama-download-dir');
      state.currentDrama.download_dir = input ? input.value.trim() : state.currentDrama.download_dir;
      const hint = $('#drama-dl-dir-hint');
      if (hint) hint.textContent = '实际保存目录：' + res.download_dir + '（只影响尚未下载的集）';
    }
    refreshStats();
  } catch (e) {
    toast(e.message, 'err');
  } finally {
    if (btn) { btn.disabled = false; btn.innerHTML = old; }
  }
}

async function backfillReleaseDates(btn) {
  busy(btn, true);
  try {
    const res = await api('/api/dramas/backfill-release-dates', { method: 'POST', body: {} });
    toast(`补全完成：共 ${res.total} 部缺日期剧目，成功回填 ${res.updated} 部`, res.updated > 0 ? 'ok' : '');
    if (res.failed > 0) {
      const errs = Object.entries(res.by_platform || {})
        .filter(([, v]) => (v.errors || []).length)
        .map(([k, v]) => `${k}: ${(v.errors || [])[0]}`);
      if (errs.length) toast(`部分平台仍未取到日期（网络/源站限制）：${errs.join('；')}`.slice(0, 220), 'err');
    }
    loadDramas(1);
  } catch (e) {
    toast('补全上线日期失败：' + e.message, 'err');
  } finally {
    busy(btn, false);
  }
}

async function retryLockedDrama(dramaId, btn) {
  busy(btn, true);
  try {
    const input = $('#drama-download-dir');
    const body = { include_all: true };
    if (input) body.download_dir = input.value.trim();
    const res = await api(`/api/dramas/${dramaId}/download`, { method: 'POST', body });
    toast(`已提交重试未完成分集任务 #${res.task_id}`, 'ok');
    refreshStats();
  } catch (e) {
    toast('重试失败：' + e.message, 'err');
  } finally {
    busy(btn, false);
  }
}

async function saveDramaDownloadDir(dramaId, btn) {
  const input = $('#drama-download-dir');
  if (!input) return;
  busy(btn, true);
  try {
    const res = await api(`/api/dramas/${dramaId}`, { method: 'PATCH', body: { download_dir: input.value.trim() } });
    input.value = res.download_dir || '';
    if (state.currentDrama && state.currentDrama.id === dramaId) state.currentDrama.download_dir = res.download_dir || '';
    const hint = $('#drama-dl-dir-hint');
    if (hint) hint.textContent = '实际保存目录：' + res.resolved_download_dir + '（只影响尚未下载的集）';
    toast('下载目录已保存：' + res.resolved_download_dir, 'ok');
  } catch (e) {
    toast('保存目录失败：' + e.message, 'err');
  } finally {
    busy(btn, false);
  }
}

/* ========================================================================== */
/* 详情与预览                                                                  */
/* ========================================================================== */
function openModal() { $('#modal').hidden = false; state.modalOpen = true; document.body.style.overflow = 'hidden'; }
function closeModal() {
  destroyHls();
  const v = $('#player'); if (v) { try { v.pause(); v.removeAttribute('src'); v.load(); } catch (e) {} }
  $('#modal').hidden = true; state.modalOpen = false; document.body.style.overflow = '';
  state.currentDrama = null; state.currentEp = null; $('#modal-body').innerHTML = '';
}

async function openDrama(id) {
  try {
    const drama = await api('/api/dramas/' + id);
    state.currentDrama = drama;
    state.currentEp = null;
    renderDetail(drama);
    openModal();
  } catch (e) { toast('加载详情失败：' + e.message, 'err'); }
}

function renderDetail(d) {
  const cover = coverSrc(d);
  const total = d.episodes.length;
  const doneCount = d.episodes.filter((e) => e.download_status === 'done').length;
  const freeCount = d.episodes.filter((e) => e.is_free).length;
  const failedCount = d.episodes.filter((e) => e.download_status === 'failed' || e.download_status === 'locked').length;
  const canDownload = d.episodes.filter((e) => e.download_status !== 'done').length;
  const lockedCount = failedCount;
  const recMap = {};
  (d.publish_records || []).forEach((r) => { recMap[r.country_code] = r; });
  const chips = d.episodes.map((ep) => {
    let cls = '';
    if (ep.download_status === 'done') cls = 'done';
    else if (ep.download_status === 'failed' || ep.download_status === 'locked') cls = 'failed';
    if (state.currentEp === ep.id) cls += ' active';
    let title = `第 ${ep.ep_no} 集`;
    if (ep.title) title += ` · ${ep.title}`;
    if (ep.duration) title += ` · ${ep.duration}s`;
    if (ep.download_status === 'locked') title += ` · 无法下载：${ep.error || '会员/付费视频'}`;
    if (ep.download_status === 'failed') title += ` · 无法下载：${ep.error || ''}`;
    return `<button class="ep-chip ${cls}" data-ep="${ep.id}" title="${esc(title)}" onclick="playEpisode(${ep.id})">${ep.ep_no}</button>`;
  }).join('');

  const publishMini = state.publishCountries.map((c) => {
    const r = recMap[c.code];
    const st = r ? r.status : 'none';
    const label = st === 'published' ? '已发布' : st === 'failed' ? '失败' : st === 'pending' ? '待发布' : '未处理';
    const cls = st === 'published' ? 'published' : st === 'failed' ? 'failed' : st === 'pending' ? 'pending' : '';
    const tip = r && r.message ? ` title="${esc(r.message)}"` : '';
    return `<span class="mini-country ${cls}" ${tip} onclick="toggleCountryPublish(${d.id}, '${c.code}', '${st}')">${esc(c.name)} · ${label}</span>`;
  }).join('');

  $('#modal-body').innerHTML = `
    <div class="detail">
      <div>
        <div class="player-wrap" id="player-wrap">
          <div class="player-status" id="player-status">选择分集开始预览</div>
          <video id="player" controls playsinline poster="${esc(cover)}" hidden></video>
          <div class="player-empty" id="player-empty">
            <div class="big">▶</div>
            <div>点击右侧分集即可预览<br>已下载分集本地播放，未下载分集自动解析远端地址在线预览</div>
          </div>
        </div>
        <div class="ep-tip" id="player-tip">提示：已下载的剧集支持进度条拖动与本地秒开；未下载的分集会在预览时实时解析播放地址并走代理播放。</div>
      </div>
      <div class="detail-info">
        <h2>${esc(d.title)}</h2>
        <div class="detail-meta">
          <span class="tag" style="background:rgba(255,61,127,.16);color:#ff8ab3">${esc(platformName(d.platform))}</span>
          ${(() => { const op = originPlatform(d); return op ? `<span class="tag" style="background:rgba(111,227,181,.16);color:#8ff0c9" title="ONShort 聚合收录的源平台标识：${esc(op.slug || op.name)}">源平台：${esc(op.name)}</span>` : ''; })()}
          ${(() => { const pm = platformMeta(d.platform); return pm && pm.source_kind === 'repost' ? '<span class="tag" style="background:rgba(74,168,255,.16);color:#8ec8ff">转载源</span>' : ''; })()}
          <span>国家：${esc(d.country || '未知')}</span>
          <span>上线：${esc(d.release_date || '未知')}</span>
          <span>剧集 ID：${esc(d.platform_id)}</span>
          <span>入库：${esc(fmtTime(d.first_seen_at))}</span>
        </div>
        <div class="tags">${(d.tags || []).map((t) => `<span class="tag">${esc(t)}</span>`).join('') || '<span class="tag">暂无标签</span>'}</div>
        <div class="detail-synopsis">${esc(d.synopsis || '暂无简介')}</div>
        ${(() => {
          const c = d.download_capability;
          if (!c) return '';
          const lv = c.level || 'unverified';
          const body = (c.drama_notice || c.notice || '').split('\n').filter(Boolean).map((line) => `<div>${esc(line)}</div>`).join('');
          const sub = c.test_note ? `<div class="cap-sub">实测记录：${esc(c.test_note)}</div>` : '';
          return `<div class="dl-cap-banner cap-${esc(lv)}"><strong>${lv === 'ok' ? '✔' : lv === 'partial' ? '⚠' : '✖'} 平台下载提示：${esc(c.badge || '')}</strong>${body}${sub}</div>`;
        })()}
        <div class="detail-actions">
          <button class="btn btn-primary" id="btn-detail-download" onclick="downloadDrama(${d.id}, this, true)" ${canDownload === 0 ? 'disabled' : ''}>
            ${d.download_capability && d.download_capability.can_download_full === false ? `下载免费可播集（${canDownload} 集待下载）` : `下载全集（${canDownload} 集待下载）`}
          </button>
          ${lockedCount > 0 ? `<button class="btn btn-ghost" title="重新尝试下载未完成的分集（会员/付费或源站不提供播放源的集会跳过并保持为失败）" onclick="retryLockedDrama(${d.id}, this)">重试未完成分集（${lockedCount}）</button>` : ''}
          <button class="btn btn-ghost" onclick="publishOne(${d.id}, this)">发布到 DramaTV</button>
          <a class="btn btn-ghost" href="${esc(d.source_url)}" target="_blank" rel="noopener">打开原网址 ↗</a>
          <button class="btn btn-danger" onclick="deleteDrama(${d.id})">删除</button>
        </div>
        <div class="dl-dir-box">
          <label class="field" for="drama-download-dir">
            <span>单剧自定义根目录（可选，留空用全局目录；会在其下建「剧名」文件夹；已下载完成的集不会重复下载）</span>
          </label>
          <div class="dir-row" style="margin-top:6px">
            <input type="text" id="drama-download-dir" value="${esc(d.download_dir || '')}" placeholder="例如 D:\\ShortDrama（其下会自动新建剧名子文件夹）" onkeydown="if(event.key==='Enter'){event.preventDefault();saveDramaDownloadDir(${d.id}, this.parentElement.querySelector('button'))}">
            <button class="btn btn-ghost btn-sm" onclick="saveDramaDownloadDir(${d.id}, this)">保存目录</button>
          </div>
          <div class="hint" id="drama-dl-dir-hint" style="margin-top:6px;word-break:break-all">实际保存目录：${esc(d.resolved_download_dir || '')}（只影响尚未下载的集）</div>
        </div>
        <div class="ep-head"><h3>分集清单</h3><span>共 ${total} 集 · 已下载 ${doneCount}${failedCount ? ` · 无法下载 ${failedCount}` : ''}</span></div>
        <div class="ep-grid" id="ep-grid">${chips || '<span class="hint">暂无分集</span>'}</div>
        <div class="ep-legend">
          <span>✓ 已下载</span><span>红框 = 无法下载（会员/付费或下载失败）</span><span>▶ 当前预览</span>
        </div>
        <div class="publish-mini">
          <h3>DramaTV 发布状态 <span class="hint">（点击可切换/补标为已发布）</span></h3>
          <div class="mini-countries">${publishMini}</div>
        </div>
      </div>
    </div>`;
}

function destroyHls() {
  if (state._hlsBlobUrl) {
    try { URL.revokeObjectURL(state._hlsBlobUrl); } catch (e) {}
    state._hlsBlobUrl = null;
  }
  if (state.hls) { try { state.hls.destroy(); } catch (e) {} state.hls = null; }
}

async function playEpisode(epId) {
  const d = state.currentDrama;
  if (!d) return;
  const ep = d.episodes.find((e) => e.id === epId);
  if (!ep) return;
  state.currentEp = epId;
  state._playSeq = (state._playSeq || 0) + 1;
  const seq = state._playSeq;
  $$('#ep-grid .ep-chip').forEach((c) => c.classList.toggle('active', Number(c.dataset.ep) === epId));
  const video = $('#player'), empty = $('#player-empty'), status = $('#player-status');
  destroyHls();
  try { video.pause(); } catch (e) {}
  video.hidden = false;
  empty.hidden = true;
  status.textContent = `第 ${ep.ep_no} 集 · 正在解析…`;

  if (ep.download_status === 'done') {
    video.src = `/api/episodes/${epId}/stream`;
    video.load();
    video.play().catch(() => {});
    status.textContent = `本地播放 · 第 ${ep.ep_no} 集 · 已下载`;
    return;
  }
  try {
    const res = await fetch(`/api/episodes/${epId}/preview.m3u8`, { cache: 'no-store' });
    if (seq !== state._playSeq) return; // 已切换到其他分集或关闭弹窗：丢弃过期响应
    const ct = res.headers.get('content-type') || '';
    if (!res.ok) {
      let msg = `HTTP ${res.status}`;
      try { const j = await res.json(); msg = j.detail || msg; } catch (e) {}
      throw new Error(msg);
    }
    if (ct.includes('application/json')) {
      const j = await res.json();
      if (seq !== state._playSeq) return;
      video.src = j.stream_url;
      video.load();
      video.play().catch(() => {});
      status.textContent = `${j.local ? '本地播放' : '远端直链播放'} · 第 ${ep.ep_no} 集`;
      return;
    }
    const m3u8 = await res.text();
    if (seq !== state._playSeq) return;
    if (window.Hls && window.Hls.isSupported()) {
      const hls = new window.Hls({
        maxBufferLength: 45,
        maxMaxBufferLength: 90,
        backBufferLength: 30,
        manifestLoadingTimeOut: 30000,
        fragLoadingTimeOut: 30000,
        startFragPrefetch: true,
      });
      state.hls = hls;
      let networkRetries = 0;
      hls.on(window.Hls.Events.ERROR, (_, data) => {
        if (!data || !data.fatal) return;
        // 网络类错误自动重试（分片偶发 5xx/超时），媒体类错误尝试解码恢复
        if (data.type === window.Hls.ErrorTypes.NETWORK_ERROR && networkRetries < 3) {
          networkRetries += 1;
          status.textContent = `第 ${ep.ep_no} 集 · 网络抖动，正在重试（${networkRetries}/3）…`;
          try { hls.startLoad(); return; } catch (e) {}
        }
        if (data.type === window.Hls.ErrorTypes.MEDIA_ERROR) {
          try { hls.recoverMediaError(); return; } catch (e) {}
        }
        status.textContent = `第 ${ep.ep_no} 集 · 远端预览失败`;
        $('#player-tip').textContent = '远端预览失败（可能是播放地址过期或站点限制）。可点击「下载全集」后再本地播放。';
        destroyHls();
      });
      const blobUrl = URL.createObjectURL(new Blob([m3u8], { type: 'application/vnd.apple.mpegurl' }));
      state._hlsBlobUrl = blobUrl;
      hls.loadSource(blobUrl);
      hls.attachMedia(video);
      hls.on(window.Hls.Events.MANIFEST_PARSED, () => { video.play().catch(() => {}); });
      status.textContent = `远端预览 · 第 ${ep.ep_no} 集（HLS 代理）`;
    } else if (video.canPlayType('application/vnd.apple.mpegurl')) {
      // Safari 原生 HLS：同样用 Blob 地址，避免把 JSON 响应直接赋给 video.src
      const blobUrl = URL.createObjectURL(new Blob([m3u8], { type: 'application/vnd.apple.mpegurl' }));
      state._hlsBlobUrl = blobUrl;
      video.src = blobUrl;
      video.load();
      video.play().catch(() => {});
      status.textContent = `远端预览 · 第 ${ep.ep_no} 集`;
    } else {
      throw new Error('当前浏览器不支持 HLS 播放（hls.js 未加载），请先下载该集后本地播放');
    }
  } catch (e) {
    if (seq !== state._playSeq) return;
    status.textContent = `第 ${ep.ep_no} 集 · 无法预览`;
    $('#player-tip').textContent = '预览失败：' + e.message + '。可以点击「下载全集」下载后本地播放。';
    toast('预览失败：' + e.message, 'err');
  }
}

function restorePlayer(drama) {
  const ep = drama.episodes.find((e) => e.id === state.currentEp);
  if (!ep) return;
  if (ep.download_status === 'locked') return;
  playEpisode(ep.id);
}

async function publishOne(dramaId, btn) {
  busy(btn, true);
  try {
    const res = await api('/api/publish', { method: 'POST', body: { drama_ids: [dramaId] } });
    toast(`已处理：待发布 ${res.pending} · 已发布 ${res.published} · 失败 ${res.failed}`, res.failed ? 'err' : 'ok');
    const fresh = await api('/api/dramas/' + dramaId);
    state.currentDrama = fresh;
    state.currentEp = null;
    renderDetail(fresh);
    refreshStats();
  } catch (e) { toast('发布失败：' + e.message, 'err'); }
  finally { busy(btn, false); }
}

async function toggleCountryPublish(dramaId, code, current) {
  const target = current === 'published' ? 'pending' : 'published';
  try {
    await api('/api/publish/mark', { method: 'POST', body: { drama_id: dramaId, country: code, status: target } });
    toast(target === 'published' ? '已标记为已发布' : '已改回待发布');
    const fresh = await api('/api/dramas/' + dramaId);
    state.currentDrama = fresh;
    const keepEp = state.currentEp;
    renderDetail(fresh);
    state.currentEp = keepEp;
    if (keepEp) restorePlayer(fresh);
  } catch (e) { toast(e.message, 'err'); }
}

async function deleteDrama(id) {
  if (!confirm('确定从剧库删除这部剧吗？（已下载的视频文件会保留在 data/downloads 目录）')) return;
  try {
    await api('/api/dramas/' + id, { method: 'DELETE' });
    toast('已删除', 'ok');
    closeModal();
    loadDramas(state.page);
    refreshStats();
  } catch (e) { toast(e.message, 'err'); }
}

/* ========================================================================== */
/* 清除剧目                                                                   */
/* ========================================================================== */
function clearLibraryFilterParams() {
  const f = state.filters || {};
  const p = {};
  if (f.q) p.q = f.q;
  if (f.platform) p.platform = f.platform;
  if (f.country) p.country = f.country;
  if (f.origin) p.origin_platform = f.origin;
  return p;
}

function clearLibraryScope() {
  const checked = document.querySelector('input[name="clear-scope"]:checked');
  return checked ? checked.value : 'filtered';
}

function clearLibraryTargetCount(counts, scope) {
  const c = counts || {};
  if (scope === 'all') return Number(c.all || 0);
  if (scope === 'undownloaded') return Number(c.undownloaded || 0);
  return Number(c.filtered || 0);
}

async function toggleClearLibraryPanel() {
  const panel = $('#clear-library-panel');
  panel.hidden = !panel.hidden;
  if (!panel.hidden) await refreshClearPreview(false);
}

async function refreshClearPreview(showToast) {
  const hint = $('#clear-library-hint');
  if (hint) hint.textContent = '正在统计数量…';
  try {
    const qs = new URLSearchParams(clearLibraryFilterParams()).toString();
    const counts = await api('/api/library/clear-preview' + (qs ? '?' + qs : ''));
    $('#clear-count-filtered').textContent = counts.filtered;
    $('#clear-count-undownloaded').textContent = counts.undownloaded;
    $('#clear-count-all').textContent = counts.all;
    const scope = clearLibraryScope();
    const n = clearLibraryTargetCount(counts, scope);
    const label = { filtered: '当前筛选结果', undownloaded: '未下载任何分集的剧', all: '全部剧目' }[scope] || scope;
    if (hint) hint.textContent = `当前选择：${label} 共 ${n} 部，待清除将删除这些剧目记录`;
    if (showToast) toast(`已刷新数量：当前筛选 ${counts.filtered} 部 · 未下载 ${counts.undownloaded} 部 · 全部 ${counts.all} 部`);
  } catch (e) {
    if (hint) hint.textContent = '统计失败：' + e.message;
    toast('获取清除数量失败：' + e.message, 'err');
  }
}

async function clearLibrary(btn) {
  const scope = clearLibraryScope();
  const label = { filtered: '当前筛选结果', undownloaded: '未下载任何分集的剧', all: '全部剧目' }[scope] || scope;
  const deleteFiles = $('#clear-delete-files').checked;
  const deleteCovers = $('#clear-delete-covers').checked;
  const hint = $('#clear-library-hint');
  let n = 0;
  try {
    const qs = new URLSearchParams(clearLibraryFilterParams()).toString();
    const counts = await api('/api/library/clear-preview' + (qs ? '?' + qs : ''));
    n = clearLibraryTargetCount(counts, scope);
  } catch (e) {
    toast('获取清除数量失败：' + e.message, 'err');
    return;
  }
  if (!n) { toast(`「${label}」当前没有可清除的剧目`, ''); return; }
  const extra = [];
  if (deleteFiles) extra.push('删除本地剧文件夹（被其他剧目共用的目录会保留）');
  if (deleteCovers) extra.push('删除封面缓存');
  const tip = `将清除【${label}】共 ${n} 部剧目的剧库记录（含分集、发布记录、下载任务），`
    + (extra.length ? '并' + extra.join('、') + '；' : '保留本地文件与封面缓存；')
    + '正在下载的相关任务会被取消。此操作不可恢复，是否继续？';
  if (!confirm(tip)) return;
  busy(btn, true);
  if (hint) hint.textContent = `正在清除 ${n} 部剧目…`;
  try {
    const r = await api('/api/library/clear', {
      method: 'POST',
      body: { scope, ...clearLibraryFilterParams(), delete_files: deleteFiles, delete_covers: deleteCovers },
    });
    let msg = `已清除 ${r.removed != null ? r.removed : (r.dramas || 0)} 部剧目（分集 ${r.episodes || 0} 集、任务 ${r.tasks || 0} 条）`;
    if (r.covers_deleted) msg += `，删除封面缓存 ${r.covers_deleted} 张`;
    if (r.folders_deleted) msg += `，删除本地文件夹 ${r.folders_deleted} 个`;
    if (r.kept_shared) msg += `；${r.kept_shared} 个目录与其他剧目共用，已保留文件`;
    if (r.canceled_tasks) msg += `；取消进行中任务 ${r.canceled_tasks} 个`;
    if ((r.errors || []).length) msg += `；${r.errors.length} 个文件夹删除失败：${r.errors.map((x) => x.error).join('；')}`;
    toast(msg, (r.errors || []).length ? 'err' : 'ok');
    if (hint) hint.textContent = msg;
    if (state.modalOpen) closeModal();
    if (state.settings) state.settings = null;
    try {
      const meta = await api('/api/filters');
      state.platforms = meta.platforms;
      state.originPlatforms = meta.origin_platforms || {};
      state.publishCountries = meta.publish_countries;
      fillFilterOptions(meta.countries);
      syncOriginFilterVisibility();
      renderPlatformCapLegend();
    } catch (e) { /* 忽略筛选元数据刷新失败 */ }
    await loadDramas(1);
    await refreshStats();
    if (!$('#clear-library-panel').hidden) await refreshClearPreview(false);
  } catch (e) {
    if (hint) hint.textContent = '清除失败：' + e.message;
    toast('清除剧目失败：' + e.message, 'err');
  } finally {
    busy(btn, false);
  }
}

/* ========================================================================== */
/* 下载任务                                                                   */
/* ========================================================================== */
async function loadTasks() {
  try {
    const data = await api('/api/downloads?limit=60');
    applyDownloadsPaused(!!data.paused);
    state.failedCount = data.failed_count || 0;
    applyFailedButtons();
    renderTasks(data.items);
  } catch (e) { /* ignore polling errors */ }
  refreshTaskRootDir();
}

function applyFailedButtons() {
  const n = state.failedCount || 0;
  ['#btn-retry-failed', '#btn-clear-failed'].forEach((sel) => {
    const b = $(sel);
    if (!b) return;
    b.disabled = n === 0;
    b.title = n ? `当前有 ${n} 个失败项目` : '当前没有失败项目';
  });
}

async function retryFailedTasks(btn) {
  const n = state.failedCount || 0;
  if (!n) { toast('当前没有失败项目', ''); return; }
  if (!confirm(`将重新下载 ${n} 个失败项目中未完成的分集与封面/简介（每集最多刷新地址重试 7 次；会员/付费等无法下载的集会跳过，若仍不齐全将再次标记为失败项目并写明是哪一集）。是否继续？`)) return;
  busy(btn, true);
  try {
    const r = await api('/api/downloads/retry-failed', { method: 'POST' });
    const skipped = r.skipped || [];
    if (r.retried) {
      let msg = `已开始重试 ${r.retried} 个失败项目（共 ${r.episodes || 0} 集）`;
      if (skipped.length) msg += `；跳过 ${skipped.length} 个（${skipped.map((s) => s.reason).join('；')}）`;
      toast(msg, 'ok');
    } else {
      toast('没有可重试的失败项目' + (skipped.length ? '：' + skipped.map((s) => s.reason).join('；') : ''), 'err');
    }
  } catch (e) {
    toast('重试失败项目失败：' + e.message, 'err');
  } finally {
    busy(btn, false);
    await loadTasks();
    refreshStats();
  }
}

async function clearFailedTasks(btn) {
  const n = state.failedCount || 0;
  if (!n) { toast('当前没有失败项目', ''); return; }
  if (!confirm(`将把 ${n} 个失败项目从下载任务列表移除，并删除本地对应的剧名文件夹（连同里面已下载的前几集视频、cover.jpg 和 简介.txt）。此操作删除后不可恢复，是否继续？`)) return;
  busy(btn, true);
  try {
    const r = await api('/api/downloads/clear-failed', { method: 'POST' });
    let msg = `已清除 ${r.removed || 0} 个失败项目，删除本地剧名文件夹 ${r.deleted_dirs || 0} 个`;
    if (r.kept_shared) msg += `；${r.kept_shared} 个与其他任务共用目录，已保留文件`;
    if ((r.skipped || []).length) msg += `；跳过 ${r.skipped.length} 个`;
    if ((r.errors || []).length) msg += `；${r.errors.length} 个目录删除失败：${r.errors.map((x) => x.error).join('；')}`;
    toast(msg, (r.errors || []).length ? 'err' : 'ok');
  } catch (e) {
    toast('清除失败项目失败：' + e.message, 'err');
  } finally {
    busy(btn, false);
    await loadTasks();
    refreshStats();
  }
}

function applyDownloadsPaused(paused) {
  state.downloadsPaused = !!paused;
  const btn = $('#btn-toggle-pause');
  if (btn && !btn.disabled) {
    btn.textContent = paused ? '重启所有下载任务' : '暂停下载任务';
    btn.classList.toggle('btn-primary', !paused);
    btn.classList.toggle('btn-ok', paused);
  }
  const bar = $('#dl-pause-bar');
  if (bar) bar.hidden = !paused;
}

async function toggleDownloadsPause(btn) {
  const pausing = !state.downloadsPaused;
  busy(btn, true);
  try {
    if (pausing) {
      const r = await api('/api/downloads/pause', { method: 'POST' });
      state.downloadsPaused = true;
      toast(`已暂停下载：${r.stopping || 0} 个进行中的任务已停止并保留进度`, 'ok');
    } else {
      const r = await api('/api/downloads/resume', { method: 'POST' });
      state.downloadsPaused = false;
      toast(`已重启所有下载任务：恢复 ${r.resumed || 0} 个任务`, 'ok');
    }
  } catch (e) {
    toast('操作失败：' + e.message, 'err');
  } finally {
    busy(btn, false);
    applyDownloadsPaused(state.downloadsPaused);
    await loadTasks();
    refreshStats();
  }
}

async function cancelDuplicateTasks(btn) {
  if (!confirm('将取消重复的下载任务，每个剧目只保留最有效的一条记录。被移除的重复任务如果独占某个本地剧名文件夹（与保留任务的目录不同），会连同里面的视频、封面、简介一起删除，删除后不可恢复；与保留任务共用同一目录的文件会保留（避免删掉保留任务已下载的内容）。是否继续？')) return;
  busy(btn, true);
  try {
    const r = await api('/api/downloads/cancel-duplicates', { method: 'POST' });
    let msg = `已取消重复任务 ${r.canceled || 0} 个，清理重复记录 ${r.removed || 0} 条，删除本地剧名文件夹 ${r.deleted_dirs || 0} 个`;
    if (r.kept_shared) msg += `；${r.kept_shared} 个与保留任务共用目录，文件已保留`;
    if ((r.errors || []).length) msg += `；${r.errors.length} 个目录删除失败：${r.errors.map((x) => x.error).join('；')}`;
    toast(msg, (r.errors || []).length ? 'err' : 'ok');
  } catch (e) {
    toast('操作失败：' + e.message, 'err');
  } finally {
    busy(btn, false);
    await loadTasks();
    refreshStats();
  }
}

function defaultDownloadsLabel() {
  return '默认目录（data\\downloads）';
}

async function refreshTaskRootDir() {
  try {
    const s = await api('/api/settings');
    const root = s.download_dir || '';
    $('#task-root-dir-label').textContent = root || defaultDownloadsLabel();
    const input = $('#task-root-dir-input');
    if (input && $('#task-dir-panel').hidden) input.value = root;
    return s;
  } catch (e) { return null; }
}

async function toggleTaskDirPanel() {
  const panel = $('#task-dir-panel');
  panel.hidden = !panel.hidden;
  if (!panel.hidden) {
    const s = await refreshTaskRootDir();
    if (s) $('#task-root-dir-input').value = s.download_dir || '';
  }
}

async function saveTaskRootDir(value, btn) {
  busy(btn, true);
  const hint = $('#task-dir-hint');
  try {
    const saved = await api('/api/settings', { method: 'PUT', body: { download_dir: (value || '').trim() } });
    const root = saved.download_dir || '';
    $('#task-root-dir-input').value = root;
    $('#task-root-dir-label').textContent = root || defaultDownloadsLabel();
    const settingsField = document.querySelector('#download-form [name="download_dir"]');
    if (settingsField) settingsField.value = root;
    if (hint) hint.textContent = root ? '已保存！例如剧《She Knew My Name》会保存到：' + root + '\\She Knew My Name\\' : '已恢复默认目录（data\\downloads\\<该剧真实剧名>\\）';
    toast(root ? '下载目录已保存：' + root + '（每部剧按其真实标题单独建文件夹）' : '已恢复默认下载目录', 'ok');
  } catch (e) {
    if (hint) hint.textContent = '保存失败：' + e.message;
    toast('保存下载目录失败：' + e.message, 'err');
  } finally {
    busy(btn, false);
  }
}

const DOWNLOAD_TUNING_DEFAULTS = { download_concurrency: 4, episode_concurrency: 2, segment_concurrency: 12 };
const DOWNLOAD_TUNING_BOUNDS = {
  download_concurrency: [1, 16],
  episode_concurrency: [1, 12],
  segment_concurrency: [1, 64],
};

function applyDownloadTuningToForm(s) {
  const df = $('#download-form');
  if (!df || !s) return;
  ['download_concurrency', 'episode_concurrency', 'segment_concurrency'].forEach((k) => {
    if (df.elements[k] && s[k] != null) df.elements[k].value = s[k];
  });
}

async function toggleDownloadTuningPanel() {
  const panel = $('#download-tuning-panel');
  panel.hidden = !panel.hidden;
  if (panel.hidden) return;
  const hint = $('#download-tuning-hint');
  try {
    const s = await api('/api/settings');
    state.settings = s;
    Object.keys(DOWNLOAD_TUNING_BOUNDS).forEach((k) => {
      const el = $('#tuning-' + k.replace(/_/g, '-'));
      if (el) el.value = s[k] != null ? s[k] : DOWNLOAD_TUNING_DEFAULTS[k];
    });
    if (hint) {
      hint.className = 'hint';
      hint.textContent = `当前生效：同时下载 ${s.download_concurrency} 部剧 · 每部 ${s.episode_concurrency} 集并行 · 每集 ${s.segment_concurrency} 分片并发。修改后点「保存并立即生效」即可，无需重启。`;
    }
  } catch (e) {
    if (hint) hint.textContent = '读取当前设置失败：' + e.message;
    toast('读取下载数量设置失败：' + e.message, 'err');
  }
}

async function saveDownloadTuning(btn, reset) {
  const hint = $('#download-tuning-hint');
  const body = {};
  for (const [k, [lo, hi]] of Object.entries(DOWNLOAD_TUNING_BOUNDS)) {
    if (reset) { body[k] = DOWNLOAD_TUNING_DEFAULTS[k]; continue; }
    const el = $('#tuning-' + k.replace(/_/g, '-'));
    const raw = el ? String(el.value).trim() : '';
    const val = Number(raw);
    if (!raw || !Number.isInteger(val) || val < lo || val > hi) {
      toast(`${k === 'download_concurrency' ? '同时下载剧目数' : k === 'episode_concurrency' ? '每部剧分集并发数' : '每集分片并发数'}需要是 ${lo}–${hi} 的整数`, 'err');
      if (el) el.focus();
      return;
    }
    body[k] = val;
  }
  busy(btn, true);
  if (hint) { hint.className = 'hint'; hint.textContent = '正在保存并应用到下载队列…'; }
  try {
    const saved = await api('/api/settings', { method: 'PUT', body });
    state.settings = saved;
    Object.keys(DOWNLOAD_TUNING_BOUNDS).forEach((k) => {
      const el = $('#tuning-' + k.replace(/_/g, '-'));
      if (el) el.value = saved[k];
    });
    applyDownloadTuningToForm(saved);
    const msg = `已保存并立即生效：同时下载 ${saved.download_concurrency} 部剧 · 每部 ${saved.episode_concurrency} 集并行 · 每集 ${saved.segment_concurrency} 分片并发`;
    if (hint) { hint.className = 'hint ok'; hint.textContent = msg + '（排队中与正在运行的任务已按新数量调度）'; }
    toast(msg, 'ok');
    loadTasks();
  } catch (e) {
    if (hint) { hint.className = 'hint err'; hint.textContent = '保存失败：' + e.message; }
    toast('保存下载数量设置失败：' + e.message, 'err');
  } finally {
    busy(btn, false);
  }
}

function renderTasks(items) {
  const list = $('#task-list');
  const empty = $('#task-empty');
  if (!items.length) { list.innerHTML = ''; empty.hidden = false; return; }
  empty.hidden = true;
  list.innerHTML = items.map((t) => {
    const st = TASK_STATUS[t.status] || [t.status, 'pill-muted'];
    const total = t.total || 0;
    const doneN = t.done || 0;
    // 进度条表示真正下载完成的集数占比：失败项目即使已跳过无法下载的集，也不会显示成 100%
    const finished = t.status === 'done' ? (total || doneN) : doneN;
    const pct = total ? Math.min(100, Math.round((finished / total) * 100)) : (t.status === 'done' ? 100 : 0);
    const active = t.status === 'running' || t.status === 'queued';
    const failedEps = Array.isArray(t.failed_eps) ? t.failed_eps : [];
    const failedHtml = failedEps.length ? `
          <div class="task-failed-box">
            <div class="task-failed-title">未完成明细（共 ${failedEps.length} 项）</div>
            ${failedEps.slice(0, 20).map((f) => {
              const label = f.label ? esc(f.label) : `第 ${esc(f.ep_no)} 集`;
              return `<div class="task-failed-item"><b>${label}</b>${f.error ? '：' + esc(f.error) : ''}</div>`;
            }).join('')}
            ${failedEps.length > 20 ? `<div class="task-failed-more">… 另有 ${failedEps.length - 20} 项未完成，可在剧目详情里查看各集原因</div>` : ''}
          </div>` : '';
    return `
      <div class="task-item">
        <div class="task-top">
          <div>
            <span class="task-title">${esc(t.drama_title || '未命名')}</span>
            <span class="task-sub"> · ${esc(platformName(t.platform))} · 任务 #${t.id} · 创建于 ${esc(fmtTime(t.created_at))}</span>
          </div>
          <div class="row-gap">
            <span class="pill ${st[1]}">${st[0]}</span>
            <button class="btn btn-ghost btn-sm" onclick="openDrama(${t.drama_id})">查看剧目</button>
            ${active ? `<button class="btn btn-danger btn-sm" onclick="cancelTask(${t.id})">取消</button>` : ''}
          </div>
        </div>
        <div class="task-progress">
          <div class="bar"><i style="width:${pct}%"></i></div>
          <span class="task-sub">${finished}/${total} · ${pct}%</span>
        </div>
        <div class="task-msg">${esc(t.message || '')}</div>
        ${failedHtml}
        ${t.download_dir ? `<div class="task-sub" style="margin-top:4px;word-break:break-all">保存目录：${esc(t.download_dir)}</div>` : ''}
        <div class="task-sub" style="margin-top:4px">共 ${total} 集 · 已完成 ${t.done || 0} · 无法下载 ${t.failed || 0}${t.started_at ? ' · 开始 ' + fmtTime(t.started_at) : ''}${t.finished_at ? ' · 结束 ' + fmtTime(t.finished_at) : ''}</div>
      </div>`;
  }).join('');
}

async function cancelTask(taskId) {
  try {
    await api(`/api/downloads/${taskId}/cancel`, { method: 'POST' });
    toast('已发送取消指令');
    loadTasks();
  } catch (e) { toast(e.message, 'err'); }
}

/* ========================================================================== */
/* 发布                                                                       */
/* ========================================================================== */
async function loadPublish() {
  try {
    const [sum, settings] = await Promise.all([api('/api/publish/summary'), getSettingsCached()]);
    state.publishCountries = sum.countries;
    $('#pub-target').textContent = sum.target;
    const totals = sum.countries.reduce((a, c) => ({ published: a.published + c.published, pending: a.pending + c.pending, failed: a.failed + c.failed }), { published: 0, pending: 0, failed: 0 });
    $('#pub-summary').innerHTML = `
      <div class="pub-sum-item"><div class="label">剧库总数</div><div class="value">${sum.total_dramas}</div></div>
      <div class="pub-sum-item"><div class="label">已发布（全部站点合计）</div><div class="value" style="color:#6fe3b5">${totals.published}</div></div>
      <div class="pub-sum-item"><div class="label">待发布（已生成发布包）</div><div class="value" style="color:#ffc76a">${totals.pending}</div></div>
      <div class="pub-sum-item"><div class="label">失败</div><div class="value" style="color:#ff8a8a">${totals.failed}</div></div>`;
    $('#country-grid').innerHTML = sum.countries.map((c) => {
      const main = c.pending > 0 ? ['pending', `待发布 ${c.pending}`] : c.failed > 0 ? ['failed', `失败 ${c.failed}`] : (c.published > 0 ? ['published', `已发布 ${c.published}`] : ['pending', '待发布 0']);
      return `
        <div class="country-card">
          <div class="country-logo">DT</div>
          <div>
            <div class="country-name">${esc(c.name)}</div>
            <div class="country-sub">${esc(sum.target)} · ${esc(c.region)}</div>
          </div>
          <div class="country-meta">
            <span class="status-dot-line ${main[0]}">${main[1]}</span>
            <span class="country-counts">已发布 ${c.published} / 待发布 ${c.pending} / 共 ${c.total}</span>
          </div>
        </div>`;
    }).join('');
    // 发布表单
    const pub = settings.publisher || {};
    const f = $('#pub-form');
    ['mode', 'api_base_url', 'publish_endpoint', 'token_header', 'api_token', 'timeout'].forEach((k) => {
      const input = f.elements[k];
      if (input) input.value = pub[k] != null ? pub[k] : '';
    });
    $('#pub-hint').textContent = `导出目录：${sum.exports_dir}`;
    $('#pub-hint').className = 'hint';
  } catch (e) { toast('加载发布配置失败：' + e.message, 'err'); }
}

async function publishAll(ev) {
  const btn = $('#btn-pub-all');
  busy(btn, true);
  try {
    const res = await api('/api/publish', { method: 'POST', body: {} });
    toast(`完成：共 ${res.dramas} 部剧 × ${res.countries} 个国家 → 待发布 ${res.pending}，已发布 ${res.published}，失败 ${res.failed}`, res.failed ? 'err' : 'ok');
    await loadPublish();
    await refreshStats();
  } catch (e) { toast('发布失败：' + e.message, 'err'); }
  finally { busy(btn, false); }
}

async function savePublisherForm(ev) {
  ev.preventDefault();
  const f = ev.target;
  const publisher = {
    mode: f.elements.mode.value,
    api_base_url: f.elements.api_base_url.value.trim(),
    publish_endpoint: f.elements.publish_endpoint.value.trim() || '/api/content/publish',
    token_header: f.elements.token_header.value.trim() || 'Authorization',
    api_token: f.elements.api_token.value.trim(),
    timeout: Number(f.elements.timeout.value || 30),
  };
  try {
    const saved = await api('/api/settings', { method: 'PUT', body: { publisher } });
    state.settings = saved;
    $('#pub-hint').textContent = '发布设置已保存' + (publisher.mode === 'http' ? '，下次发布会按国家调用接口' : '，当前为导出发布包模式');
    $('#pub-hint').className = 'hint ok';
    toast('发布设置已保存', 'ok');
  } catch (e) { toast(e.message, 'err'); }
}

/* ========================================================================== */
/* 设置                                                                       */
/* ========================================================================== */
async function loadSettings() {
  try {
    const s = await api('/api/settings');
    state.settings = s;
    const sf = $('#schedule-form');
    sf.elements.daily_time.value = s.daily_time || '09:00';
    sf.elements.timezone.value = s.timezone || 'Asia/Shanghai';
    sf.elements.crawl_days.value = s.crawl_days;
    sf.elements.per_platform_limit.value = s.per_platform_limit;
    sf.elements.auto_publish.checked = !!s.auto_publish;
    sf.elements.auto_download.checked = !!s.auto_download;
    const df = $('#download-form');
    df.elements.quality.value = s.quality || 'best';
    df.elements.download_dir.value = s.download_dir || '';
    df.elements.download_concurrency.value = s.download_concurrency;
    df.elements.episode_concurrency.value = s.episode_concurrency;
    df.elements.segment_concurrency.value = s.segment_concurrency;
    df.elements.ffmpeg_path.value = s.ffmpeg_path || '';
    df.elements.http_proxy.value = s.http_proxy || '';
    $('#ffmpeg-hint').textContent = s._ffmpeg_found ? `当前使用：${s._ffmpeg_found}` : '未检测到可用的 ffmpeg，将输出 .ts 文件（也可把 ffmpeg.exe 放到 data/bin 目录）';
    $('#ffmpeg-hint').className = 'hint ' + (s._ffmpeg_found ? 'ok' : 'err');
    $('#next-run-display').textContent = s._scheduler && s._scheduler.next_run ? fmtTime(s._scheduler.next_run) : '--';
    $('#schedule-hint').textContent = s._scheduler && s._scheduler.next_run ? `下次执行：${fmtTime(s._scheduler.next_run)}` : '';
    $('#side-schedule-sub').textContent = `每天 ${s.daily_time}（${s.timezone}）`;
  } catch (e) { toast('加载设置失败：' + e.message, 'err'); }
}

async function saveScheduleForm(ev) {
  ev.preventDefault();
  const f = ev.target;
  const body = {
    daily_time: f.elements.daily_time.value,
    timezone: f.elements.timezone.value,
    crawl_days: Number(f.elements.crawl_days.value || 0),
    per_platform_limit: Number(f.elements.per_platform_limit.value || 30),
    auto_publish: f.elements.auto_publish.checked,
    auto_download: f.elements.auto_download.checked,
  };
  try {
    const s = await api('/api/settings', { method: 'PUT', body });
    state.settings = s;
    const next = s._scheduler && s._scheduler.next_run ? fmtTime(s._scheduler.next_run) : '--';
    $('#schedule-hint').textContent = `已保存，下次执行：${next}`;
    $('#schedule-hint').className = 'hint ok';
    $('#next-run-display').textContent = next;
    toast(`定时设置已保存：每天 ${body.daily_time}（${body.timezone}）自动刷新`, 'ok');
    refreshStats();
  } catch (e) { toast(e.message, 'err'); }
}

async function saveDownloadForm(ev) {
  ev.preventDefault();
  const f = ev.target;
  const body = {
    quality: f.elements.quality.value,
    download_dir: f.elements.download_dir.value.trim(),
    download_concurrency: Number(f.elements.download_concurrency.value || 4),
    episode_concurrency: Number(f.elements.episode_concurrency.value || 2),
    segment_concurrency: Number(f.elements.segment_concurrency.value || 12),
    ffmpeg_path: f.elements.ffmpeg_path.value.trim(),
    http_proxy: f.elements.http_proxy.value.trim(),
  };
  try {
    const s = await api('/api/settings', { method: 'PUT', body });
    state.settings = s;
    $('#ffmpeg-hint').textContent = s._ffmpeg_found ? `当前使用：${s._ffmpeg_found}` : '未检测到可用的 ffmpeg，将输出 .ts 文件';
    $('#ffmpeg-hint').className = 'hint ' + (s._ffmpeg_found ? 'ok' : 'err');
    toast('下载设置已保存', 'ok');
  } catch (e) { toast(e.message, 'err'); }
}

/* ========================================================================== */
/* 平台管理                                                                   */
/* ========================================================================== */
async function loadPlatforms() {
  try {
    const data = await api('/api/platforms');
    state.platforms = data.items;
    renderPlatforms();
    renderPlatformCapLegend();
  } catch (e) { toast('加载平台失败：' + e.message, 'err'); }
}

function renderPlatforms() {
  $('#platform-list').innerHTML = state.platforms.map((p) => {
    const cfg = p.config || {};
    const extraKeys = {};
    Object.keys(cfg).forEach((k) => { if (!['base_url', 'entry_urls', 'cookies'].includes(k)) extraKeys[k] = cfg[k]; });
    const status = p.last_crawl_at
      ? `<span class="hint">上次：${esc(fmtTime(p.last_crawl_at))} · <span style="color:${p.last_status === 'ok' ? '#6fe3b5' : '#ff8a8a'}">${p.last_status === 'ok' ? '正常' : '失败'}</span> ${esc((p.last_message || '').slice(0, 46))}</span>`
      : '<span class="hint">尚未抓取</span>';
    return `
      <div class="platform-item" data-name="${esc(p.name)}">
        <div class="platform-row">
          <button class="switch ${p.enabled ? 'on' : ''}" onclick="togglePlatform('${esc(p.name)}', ${!p.enabled})" title="启用 / 停用"></button>
          <span class="platform-name">${esc(p.display_name)}</span>
          <span class="pill ${p.verified ? 'pill-ok' : 'pill-run'}">${p.verified ? '已验证' : (p.builtin ? '试验性' : '模板')}</span>
          ${p.source_kind === 'repost' ? '<span class="pill pill-info">转载源</span>' : ''}
          <span class="pill ${({ ok: 'pill-ok', partial: 'pill-run', broken: 'pill-err', unverified: 'pill-muted' })[p.download_level || 'unverified'] || 'pill-muted'}" title="${esc(p.download_notice || '')}">${esc(p.download_badge || '未标注')}</span>
          ${p.builtin ? '' : '<span class="pill pill-info">config/platforms.json</span>'}
          ${status}
          <div class="platform-right">
            <button class="btn btn-ghost btn-sm" onclick="testPlatform('${esc(p.name)}', this)">测试抓取</button>
            <button class="btn btn-ghost btn-sm" onclick="toggleCfg('${esc(p.name)}')">配置</button>
          </div>
        </div>
        <div class="platform-notes">${esc(p.notes || '')}</div>
        ${p.download_notice ? `<div class="platform-cap-box cap-${esc(p.download_level || 'unverified')}"><div>${esc(p.download_notice)}</div>${p.download_test_note ? `<div style="opacity:.8;margin-top:4px">实测记录：${esc(p.download_test_note)}</div>` : ''}</div>` : ''}
        <div class="platform-cfg" id="cfg-${esc(p.name)}">
          <div class="cfg-grid">
            <label class="field"><span>官网地址 base_url</span><input id="cfg-base-${esc(p.name)}" value="${esc(cfg.base_url || p.base_url || '')}" placeholder="${esc(p.base_url || '')}"></label>
            <label class="field"><span>Cookie（可选：填你自己已开通会员/已解锁账号的 Cookie 后按你的账号权限解析）</span><input id="cfg-cookie-${esc(p.name)}" value="${esc(cfg.cookies || '')}" placeholder="例如 session=...（从你自己已登录的浏览器复制）"></label>
            <label class="field" style="grid-column:1/-1"><span>入口页 entry_urls（每行一个，可留空使用默认）</span><textarea id="cfg-entries-${esc(p.name)}" placeholder="${esc((p.entry_urls || []).join('\n'))}">${esc((cfg.entry_urls || []).join('\n'))}</textarea></label>
            <label class="field" style="grid-column:1/-1"><span>其他选项 JSON（如 language_id、headers、headers 里放自定义请求头）</span><textarea id="cfg-extra-${esc(p.name)}" placeholder='{"language_id":"1"}'>${esc(Object.keys(extraKeys).length ? JSON.stringify(extraKeys, null, 2) : '')}</textarea></label>
          </div>
          <div class="row-gap">
            <button class="btn btn-primary btn-sm" onclick="savePlatformCfg('${esc(p.name)}', this)">保存配置</button>
            <button class="btn btn-ghost btn-sm" onclick="resetPlatformCfg('${esc(p.name)}')">恢复默认</button>
            <span class="hint">修改 base_url / 入口页后，点「测试抓取」会按新配置跑一轮（最多 3 部）</span>
          </div>
        </div>
      </div>`;
  }).join('');
}

function toggleCfg(name) {
  const el = document.getElementById('cfg-' + name);
  if (el) el.classList.toggle('open');
}

async function togglePlatform(name, enabled) {
  try {
    await api('/api/platforms/' + name, { method: 'PATCH', body: { enabled } });
    await loadPlatforms();
    toast(`${platformName(name)} 已${enabled ? '启用' : '停用'}`, 'ok');
  } catch (e) { toast(e.message, 'err'); }
}

async function savePlatformCfg(name, btn) {
  const base = document.getElementById('cfg-base-' + name).value.trim();
  const cookies = document.getElementById('cfg-cookie-' + name).value.trim();
  const entries = document.getElementById('cfg-entries-' + name).value.split('\n').map((s) => s.trim()).filter(Boolean);
  const extraRaw = document.getElementById('cfg-extra-' + name).value.trim();
  let extra = {};
  if (extraRaw) {
    try { extra = JSON.parse(extraRaw); if (typeof extra !== 'object' || Array.isArray(extra)) throw new Error('需要是 JSON 对象'); }
    catch (e) { toast('其他选项 JSON 解析失败：' + e.message, 'err'); return; }
  }
  // 用空字符串清除旧值
  const config = { base_url: base, cookies, entry_urls: entries, ...extra };
  busy(btn, true);
  try {
    await api('/api/platforms/' + name, { method: 'PATCH', body: { config } });
    toast(`${platformName(name)} 配置已保存`, 'ok');
    await loadPlatforms();
  } catch (e) { toast(e.message, 'err'); }
  finally { busy(btn, false); }
}

async function resetPlatformCfg(name) {
  try {
    await api('/api/platforms/' + name + '/config', { method: 'DELETE' });
    toast('已恢复默认配置', 'ok');
    await loadPlatforms();
  } catch (e) { toast(e.message, 'err'); }
}

async function testPlatform(name, btn) {
  busy(btn, true);
  try {
    const res = await api('/api/crawl', { method: 'POST', body: { platforms: [name], limit: 3 } });
    toast(`正在测试 ${platformName(name)}（最多 3 部）…`);
    const run = await waitForRun(res.run_id);
    const d = run.details && run.details[name];
    if (d && d.status === 'ok') {
      toast(`${platformName(name)} 测试完成：发现 ${d.found} 部候选，新增 ${d.new} 部${d.errors && d.errors.length ? '；' + d.errors[0] : ''}`, d.new > 0 || d.found > 0 ? 'ok' : '');
    } else {
      toast(`${platformName(name)} 测试失败：${(d && d.message) || run.message}`, 'err');
    }
    await loadPlatforms();
    await loadRuns();
    await refreshStats();
  } catch (e) { toast(e.message, 'err'); }
  finally { busy(btn, false); }
}

/* ========================================================================== */
/* 抓取日志                                                                   */
/* ========================================================================== */
async function loadRuns() {
  try {
    const data = await api('/api/crawl/runs?limit=12');
    renderRuns(data.items || []);
  } catch (e) { /* ignore */ }
}

function renderRuns(items) {
  const el = $('#run-list');
  if (!items.length) { el.innerHTML = '<div class="empty small"><div class="empty-title">还没有抓取记录</div></div>'; return; }
  el.innerHTML = items.map((r) => {
    const st = r.status === 'done' ? ['完成', 'pill-ok'] : r.status === 'failed' ? ['失败', 'pill-err'] : r.status === 'running' ? ['进行中', 'pill-run'] : [r.status, 'pill-muted'];
    const details = Object.entries(r.details || {}).map(([name, d]) => {
      const txt = d.status === 'ok'
        ? `发现 ${d.found} · 新增 ${d.new} · 处理 ${d.processed} · ${d.seconds || 0}s`
        : `失败：${d.message || ''}`;
      return `<div class="run-detail-line"><b style="color:${d.status === 'ok' ? '#6fe3b5' : '#ff8a8a'}">${esc(platformName(name))}</b><span>${esc(txt)}</span>${d.errors && d.errors.length ? `<span style="color:#ff8a8a">${esc(d.errors.slice(0, 2).join(' | '))}</span>` : ''}</div>`;
    }).join('') || '<div class="run-detail-line">无平台明细</div>';
    return `
      <div class="run-item">
        <div class="run-top">
          <span class="pill ${st[1]}">${st[0]}</span>
          <span class="pill pill-muted">${r.trigger === 'schedule' ? '定时任务' : r.trigger === 'manual' ? '手动触发' : esc(r.trigger)}</span>
          <span class="run-time">${esc(fmtTime(r.started_at))} → ${esc(r.finished_at ? fmtTime(r.finished_at) : '进行中')}</span>
          <span class="run-time">新增 ${r.found_new} · 处理 ${r.processed}</span>
          <button class="btn btn-ghost btn-sm" style="margin-left:auto" onclick="this.closest('.run-item').querySelector('.run-details').classList.toggle('open')">平台明细</button>
        </div>
        <div class="run-msg">${esc(r.message || '')}</div>
        <div class="run-details">${details}</div>
      </div>`;
  }).join('');
}
