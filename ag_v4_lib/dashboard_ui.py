from __future__ import annotations


DASHBOARD_HTML = r'''<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <meta name="pg-token" content="__CSRF_TOKEN__">
  <meta name="color-scheme" content="dark">
  <title>Pure Gemini · 本地工作台</title>
  <style nonce="__CSP_NONCE__">
    :root { --bg:#10151c; --side:#131a23; --panel:#18212c; --panel-soft:#141d27; --line:#2b3745; --ink:#e5edf4; --muted:#98a9ba; --quiet:#738698; --accent:#a3dfcf; --accent-bg:#223d3d; --warn:#e7c58b; --warn-bg:#3c3325; --bad:#f0a7ab; --bad-bg:#3e292f; --radius:12px; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif; font-size:14px; }
    * { box-sizing:border-box; }
    body { margin:0; color:var(--ink); background:var(--bg); line-height:1.6; }
    button,input,select,textarea { font:inherit; }
    button { cursor:pointer; color:var(--ink); background:#202c39; border:1px solid #354354; padding:9px 14px; border-radius:7px; transition:background .15s,border-color .15s; }
    button:hover:not(:disabled) { background:#2b3a49; border-color:#627a8b; }
    button:disabled { opacity:.43; cursor:not-allowed; }
    button.primary { background:var(--accent); color:#122b28; border-color:var(--accent); font-weight:650; }
    button.primary:hover:not(:disabled) { background:#c1ecdf; border-color:#c1ecdf; }
    button.ghost { background:transparent; border-color:transparent; color:var(--muted); }
    button.ghost:hover:not(:disabled) { color:var(--ink); background:#26313e; }
    button.small { padding:5px 10px; font-size:12px; }
    :focus-visible { outline:2px solid var(--accent); outline-offset:3px; }
    input,select,textarea { width:100%; color:var(--ink); background:#101922; border:1px solid #3b4a5c; padding:9px 11px; border-radius:7px; min-width:0; }
    input::placeholder,textarea::placeholder { color:#718497; }
    textarea { resize:vertical; min-height:94px; line-height:1.6; }
    label { display:block; font-size:12px; color:var(--muted); margin-bottom:6px; }
    h1,h2,h3,p { margin:0; }
    h1 { font-size:28px; line-height:1.3; letter-spacing:-.7px; font-weight:650; overflow-wrap:anywhere; }
    h2 { font-size:16px; font-weight:650; }
    h3 { font-size:13px; font-weight:650; }
    code,pre,.mono { font-family:ui-monospace,SFMono-Regular,Menlo,Monaco,Consolas,monospace; }
    code { font-size:.88em; overflow-wrap:anywhere; }
    pre { white-space:pre-wrap; overflow-wrap:anywhere; margin:0; font-size:12px; line-height:1.7; }
    [hidden] { display:none !important; }
    .app { display:grid; grid-template-columns:250px minmax(0,1fr); min-height:100vh; }
    .sidebar { background:var(--side); border-right:1px solid var(--line); padding:27px 18px 18px; display:flex; flex-direction:column; position:sticky; top:0; height:100vh; min-width:0; }
    .brand { display:flex; align-items:center; gap:11px; margin:0 8px 33px; }
    .brand-icon { width:34px; height:36px; border:1px solid #6c9b93; border-radius:9px; display:grid; place-items:center; font-weight:700; color:var(--accent); font-size:19px; background:#203432; }
    .brand-name { font-weight:680; font-size:16px; letter-spacing:-.3px; line-height:1.4; }
    .brand-note { color:var(--quiet); font-size:10px; letter-spacing:2px; }
    .section-label { color:var(--quiet); font-size:11px; letter-spacing:1px; font-weight:600; }
    .sidebar-heading { display:flex; justify-content:space-between; align-items:center; padding:0 9px; margin-bottom:10px; }
    .slot-list { display:flex; flex-direction:column; gap:5px; overflow-y:auto; }
    .slot { text-align:left; padding:12px 11px; background:transparent; border:1px solid transparent; width:100%; }
    .slot.active { background:#23333d; border-color:#3d5c60; }
    .slot-title { display:flex; align-items:center; gap:9px; font-size:13px; font-weight:600; }
    .slot-name { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
    .slot-subtitle { color:var(--muted); font-size:11px; margin:4px 0 0 17px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
    .dot { width:7px; height:7px; border-radius:50%; background:var(--quiet); flex-shrink:0; display:inline-block; }
    .dot.good { background:var(--accent); }
    .dot.warn { background:var(--warn); }
    .dot.bad { background:var(--bad); }
    .new-slot { width:100%; margin-top:13px; border-style:dashed; background:transparent; color:var(--muted); }
    .sidebar-footer { border-top:1px solid var(--line); padding:16px 8px 2px; margin-top:auto; }
    .service-line { display:flex; align-items:center; gap:8px; font-size:12px; }
    .sidebar-footer p { font-size:11px; color:var(--quiet); margin-top:6px; }
    .main { padding:27px 38px 50px; min-width:0; max-width:1680px; width:100%; margin:0 auto; }
    .topbar { display:flex; justify-content:space-between; align-items:center; gap:15px; margin-bottom:31px; }
    .breadcrumb { font-size:12px; color:var(--muted); }
    .breadcrumb span { color:var(--quiet); margin:0 9px; }
    .topbar-meta { display:flex; gap:10px; align-items:center; }
    .local-tag { font-size:10px; letter-spacing:1px; color:var(--muted); padding:3px 7px; border:1px solid var(--line); border-radius:5px; }
    .page-heading { display:flex; justify-content:space-between; align-items:flex-end; gap:18px; margin-bottom:25px; }
    .eyebrow { color:var(--accent); font-size:11px; letter-spacing:1.8px; margin-bottom:8px; }
    .page-subtitle { color:var(--muted); font-size:12px; margin-top:9px; display:flex; flex-wrap:wrap; gap:8px 16px; }
    .page-subtitle code { color:#b0becc; font-size:11px; }
    .actions { display:flex; align-items:center; gap:9px; flex-wrap:wrap; }
    .badge { display:inline-flex; align-items:center; gap:6px; font-size:11px; font-weight:550; color:var(--muted); border:1px solid #3b4756; padding:3px 8px; border-radius:5px; white-space:nowrap; }
    .badge.good { color:var(--accent); border-color:#3b655e; background:#1b3230; }
    .badge.warn { color:var(--warn); border-color:#67543b; background:#302c24; }
    .badge.bad { color:var(--bad); border-color:#734650; background:#34262d; }
    .banner { padding:12px 15px; border:1px solid #4b625e; border-radius:8px; color:var(--accent); background:#1b302f; margin-bottom:19px; font-size:12px; overflow-wrap:anywhere; }
    .banner.warn { color:var(--warn); background:var(--warn-bg); border-color:#635038; }
    .banner.bad { color:var(--bad); background:var(--bad-bg); border-color:#6a4149; }
    .tabs { display:flex; border-bottom:1px solid var(--line); gap:25px; margin-bottom:24px; }
    .tab { padding:10px 2px 13px; border:0; border-radius:0; background:transparent; color:var(--muted); position:relative; font-size:13px; }
    .tab[aria-selected="true"] { color:var(--accent); }
    .tab[aria-selected="true"]::after { content:""; position:absolute; bottom:-1px; left:0; right:0; height:2px; background:var(--accent); }
    .tab:hover:not(:disabled) { background:transparent; color:var(--ink); }
    .tab-count { padding:0 5px; margin-left:5px; border-radius:4px; color:var(--quiet); background:#24303e; font-size:10px; }
    .stats { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:15px; margin-bottom:22px; }
    .stat { background:var(--panel); border:1px solid var(--line); border-radius:var(--radius); padding:19px 21px; min-height:131px; }
    .stat-label { color:var(--muted); font-size:12px; display:flex; align-items:center; justify-content:space-between; }
    .stat-value { font-size:23px; font-weight:620; letter-spacing:-.5px; line-height:1.4; margin:10px 0 5px; }
    .stat-value.good { color:var(--accent); }
    .stat-value.warn { color:var(--warn); }
    .stat-value.bad { color:var(--bad); }
    .stat-note { color:var(--quiet); font-size:11px; overflow-wrap:anywhere; }
    .overview-grid { display:grid; grid-template-columns:minmax(0,1.35fr) minmax(270px,1fr); gap:20px; align-items:start; }
    .panel { background:var(--panel); border:1px solid var(--line); border-radius:var(--radius); overflow:hidden; }
    .panel-header { display:flex; justify-content:space-between; align-items:center; gap:14px; padding:17px 20px; border-bottom:1px solid var(--line); }
    .panel-body { padding:19px 20px; }
    .panel-intro { color:var(--muted); font-size:12px; margin-top:4px; }
    .muted { color:var(--muted); }
    .quiet { color:var(--quiet); }
    .fine { font-size:11px; }
    .empty { text-align:center; padding:42px 25px; color:var(--muted); }
    .empty-symbol { color:#6b898b; font-size:27px; margin-bottom:12px; }
    .empty h2 { color:#c5d2de; margin-bottom:7px; }
    .empty p { font-size:12px; max-width:410px; margin:0 auto 17px; }
    .empty.compact { padding:25px 19px; }
    .kv { display:grid; grid-template-columns:112px minmax(0,1fr); gap:13px 16px; font-size:12px; margin:0; }
    .kv dt { color:var(--muted); }
    .kv dd { margin:0; overflow-wrap:anywhere; }
    .kv code { font-size:11px; }
    .file-item { display:flex; align-items:flex-start; gap:11px; border-bottom:1px solid #273342; padding:11px 20px; font-size:12px; }
    .file-item:last-child { border-bottom:0; }
    .file-marker { color:var(--accent); font-family:monospace; font-size:11px; flex-shrink:0; width:14px; }
    .file-item code { color:#bbc9d6; overflow-wrap:anywhere; }
    .info-note { color:var(--muted); font-size:11px; background:#131e28; padding:13px 16px; border-radius:7px; margin-top:18px; border:1px solid var(--line); }
    .jobs { margin-top:22px; }
    .job { padding:13px 20px; border-top:1px solid var(--line); }
    .job:first-child { border-top:0; }
    .job-head { display:flex; align-items:center; gap:10px; min-width:0; }
    .job-title { font-size:12px; font-weight:550; }
    .job-slot { color:var(--quiet); font-size:11px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
    .job-head .badge { margin-left:auto; }
    details summary { cursor:pointer; color:var(--muted); font-size:11px; margin-top:7px; }
    details pre { color:#b6c5d3; background:#111b25; padding:12px; border-radius:6px; margin-top:9px; max-height:260px; overflow:auto; }
    .evidence-layout { display:grid; gap:18px; }
    .evidence-text { min-height:130px; max-height:540px; overflow:auto; padding:20px; background:#111b25; color:#c0cedb; }
    .review-toolbar { display:flex; align-items:center; justify-content:space-between; gap:12px; flex-wrap:wrap; margin-bottom:16px; }
    .review-meta { color:var(--muted); font-size:11px; display:flex; gap:12px; flex-wrap:wrap; }
    .review-layout { display:grid; grid-template-columns:minmax(0,1fr) 310px; gap:18px; align-items:start; }
    .diff-files { min-width:0; display:grid; gap:16px; }
    .diff-file { min-width:0; background:var(--panel-soft); border:1px solid var(--line); border-radius:9px; overflow:hidden; }
    .diff-file-header { display:flex; gap:10px; align-items:center; padding:12px 14px; background:#1d2834; border-bottom:1px solid var(--line); }
    .diff-file-header code { font-size:11px; flex:1; }
    .diff-count { color:var(--accent); font-size:10px; white-space:nowrap; }
    .diff-scroll { overflow-x:auto; }
    .diff-table { border-collapse:collapse; width:100%; font-size:11px; font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace; line-height:1.75; }
    .diff-table td { padding:1px 0; }
    .diff-table .line-no { color:#708498; width:35px; min-width:35px; text-align:right; padding-right:7px; user-select:none; border-right:1px solid #273341; }
    .diff-table .line-sign { color:#76899b; width:20px; min-width:20px; text-align:center; user-select:none; }
    .diff-table .line-code { white-space:pre; padding-right:18px; }
    .diff-table .hunk { background:#202f40; color:#8dabca; }
    .diff-table .hunk td { padding:7px 12px; white-space:pre; }
    .diff-line.add { background:#18352f; color:#c1e5d7; }
    .diff-line.del { background:#3c272e; color:#e5b7bd; }
    .diff-line.meta { color:var(--quiet); font-style:italic; }
    .diff-line[data-commentable] { cursor:pointer; }
    .diff-line[data-commentable]:hover,.diff-line.selected { background:#314b55; }
    .diff-line.has-comment .line-sign { color:#e9ca8a; font-weight:bold; }
    .review-side { position:sticky; top:20px; display:grid; gap:15px; min-width:0; }
    .review-side .panel-header { padding:14px 16px; }
    .review-side .panel-body { padding:15px 16px; }
    .review-side h2 { font-size:13px; }
    .review-side select { font-size:12px; }
    .save-review { width:100%; margin-top:13px; }
    .draft-label { color:var(--quiet); font-size:11px; margin-top:9px; }
    .draft-label.unsaved { color:var(--warn); }
    .comments { max-height:660px; overflow:auto; }
    .comment { padding:15px; border-top:1px solid var(--line); }
    .comment:first-child { border-top:0; }
    .comment.resolved { opacity:.7; }
    .comment-location { color:#9bbabd; font-size:10px; overflow-wrap:anywhere; margin-bottom:8px; }
    .comment textarea { font-size:12px; min-height:78px; margin:8px 0; }
    .comment-bottom { display:flex; align-items:center; justify-content:space-between; gap:8px; }
    .check-label { display:flex; gap:7px; align-items:center; font-size:11px; margin:0; }
    input[type="checkbox"] { width:14px; height:14px; accent-color:var(--accent); margin:0; }
    .review-status { font-size:11px; overflow-wrap:anywhere; margin-top:11px; }
    .review-status.bad { color:var(--bad); }
    .review-status.good { color:var(--accent); }
    dialog { width:min(540px,calc(100vw - 32px)); padding:0; color:var(--ink); background:#18222e; border:1px solid #435367; border-radius:13px; box-shadow:0 24px 100px #0008; }
    dialog::backdrop { background:#070d14bc; backdrop-filter:blur(3px); }
    .dialog-header { display:flex; align-items:center; justify-content:space-between; padding:21px 24px 17px; border-bottom:1px solid var(--line); }
    .dialog-body { padding:20px 24px; }
    .dialog-body p { font-size:12px; color:var(--muted); margin-bottom:18px; }
    .field { margin-bottom:17px; }
    .field:last-child { margin-bottom:0; }
    .field-help { font-size:11px; color:var(--quiet); margin-top:6px; }
    .field-row { display:grid; grid-template-columns:1fr 1fr; gap:14px; }
    .dialog-footer { display:flex; gap:9px; align-items:center; justify-content:flex-end; padding:15px 24px 21px; }
    .dialog-error { color:var(--bad); font-size:12px; margin-top:12px; overflow-wrap:anywhere; }
    .composer-target { font-size:11px; color:var(--accent); overflow-wrap:anywhere; margin-bottom:12px; }
    .composer-code { background:#111922; padding:10px; color:var(--muted); border-radius:6px; margin-bottom:16px; max-height:100px; overflow:auto; }
    .page-footer { margin-top:24px; color:var(--quiet); font-size:10px; display:flex; gap:15px; justify-content:space-between; flex-wrap:wrap; }
    @media (min-width:1600px) { .main { padding-left:52px; padding-right:52px; } .review-layout { grid-template-columns:minmax(0,1fr) 340px; } }
    @media (max-width:1150px) { .app { grid-template-columns:215px minmax(0,1fr); } .main { padding:24px; } .overview-grid { grid-template-columns:1fr; } .review-layout { grid-template-columns:minmax(0,1fr); } .review-side { position:static; grid-template-columns:1fr 1.5fr; } .comments { max-height:470px; } }
    @media (max-width:760px) { .app { display:block; } .sidebar { position:static; height:auto; padding:17px 18px; border-right:0; border-bottom:1px solid var(--line); } .brand { margin:0 0 17px; } .brand-icon { width:29px; height:31px; font-size:16px; } .sidebar-heading,.sidebar-footer { display:none; } .slot-list { flex-direction:row; overflow-x:auto; gap:7px; } .slot { width:auto; flex-shrink:0; max-width:190px; padding:8px 12px; background:#1a2430; border-color:var(--line); } .slot-subtitle { margin-left:16px; } .new-slot { margin-top:10px; padding:6px; font-size:12px; } .main { padding:21px 18px 32px; } .topbar { margin-bottom:24px; } .breadcrumb { font-size:11px; } .local-tag { display:none; } .page-heading { align-items:flex-start; flex-direction:column; gap:16px; } h1 { font-size:25px; } .actions { width:100%; } .actions button { flex:1; font-size:12px; } .stats { gap:9px; } .stat { padding:13px 11px; min-height:127px; } .stat-label { font-size:10px; } .stat-value { font-size:19px; margin-top:12px; } .stat-note { font-size:10px; } .review-side { grid-template-columns:1fr; } .tabs { gap:23px; } .panel-header,.panel-body { padding:15px; } .kv { grid-template-columns:85px minmax(0,1fr); gap:12px; } .review-toolbar { align-items:flex-start; } .review-toolbar .actions button { flex:none; } .dialog-body { padding:18px; } .dialog-header,.dialog-footer { padding-left:18px; padding-right:18px; } .field-row { grid-template-columns:1fr; gap:0; } }
    @media (prefers-reduced-motion:reduce) { * { transition:none !important; } }
  </style>
</head>
<body>
<div class="app">
  <aside class="sidebar" aria-label="工作区导航">
    <div class="brand"><div class="brand-icon" aria-hidden="true">P</div><div><div class="brand-name">Pure Gemini</div><div class="brand-note">LOCAL WORKBENCH</div></div></div>
    <div class="sidebar-heading"><span class="section-label">工作区</span><span id="slotCount" class="fine quiet">—</span></div>
    <nav id="slotList" class="slot-list" aria-label="工作区列表"><div class="fine muted">正在连接本地服务…</div></nav>
    <button id="newSlotButton" class="new-slot">＋ 新建工作区</button>
    <div class="sidebar-footer"><div class="service-line"><span id="connectionDot" class="dot"></span><span id="connectionText">连接中</span></div><p id="supervisorText">Supervisor 状态待确认</p><p>客户端接入未验证</p></div>
  </aside>
  <main class="main">
    <div class="topbar"><div class="breadcrumb">工作台<span>/</span><span id="breadcrumbSlot">概览</span></div><div class="topbar-meta"><span class="local-tag">LOCAL ONLY</span><button id="refreshButton" class="ghost small" title="刷新工作区概览，不覆盖审阅草稿">↻ 刷新</button></div></div>
    <div id="connectionBanner" class="banner bad" role="status" hidden></div>
    <div id="notice" class="banner" role="status" hidden></div>
    <div class="page-heading"><div><div class="eyebrow">YOUR LOCAL WORKSPACE</div><h1 id="pageTitle">本地工作台</h1><div id="pageSubtitle" class="page-subtitle"><span>验证有据，审阅可追溯。</span></div></div><div class="actions"><button id="impactButton" disabled>运行影响测试</button><button id="verifyButton" class="primary" disabled>运行完整验证</button></div></div>
    <div class="tabs" role="tablist" aria-label="工作区页面">
      <button class="tab" id="tab-overview" role="tab" aria-selected="true" aria-controls="view-overview" data-tab="overview">工作区概览</button>
      <button class="tab" id="tab-evidence" role="tab" aria-selected="false" aria-controls="view-evidence" data-tab="evidence" tabindex="-1">验证证据</button>
      <button class="tab" id="tab-review" role="tab" aria-selected="false" aria-controls="view-review" data-tab="review" tabindex="-1">变更审阅<span id="reviewCount" class="tab-count">—</span></button>
    </div>
    <section id="view-overview" role="tabpanel" aria-labelledby="tab-overview">
      <div id="overviewEmpty" class="panel empty"><div class="empty-symbol" aria-hidden="true">◇</div><h2>连接你的第一个项目</h2><p>从本地 Git 仓库创建独立工作区，查看变更、运行验证，并直接保存审阅意见。</p><button class="primary" id="emptyNewSlotButton">新建工作区</button></div>
      <div id="overviewContent" hidden>
        <div class="stats">
          <article class="stat"><div class="stat-label">验证状态<span class="quiet">01</span></div><div id="verifyStat" class="stat-value">待验证</div><div id="verifyNote" class="stat-note">尚无当前工作树的验证证据</div></article>
          <article class="stat"><div class="stat-label">工作树变更<span class="quiet">02</span></div><div id="changesStat" class="stat-value">—</div><div id="changesNote" class="stat-note">相对于当前 HEAD</div></article>
          <article class="stat"><div class="stat-label">运行器<span class="quiet">03</span></div><div id="runnerStat" class="stat-value">待确认</div><div id="runnerNote" class="stat-note">客户端接入未验证</div></article>
        </div>
        <div class="overview-grid"><article class="panel"><div class="panel-header"><h2>工作树变更</h2><span id="dirtyCount" class="fine quiet">0 个文件</span></div><div id="dirtyFiles"></div></article><article class="panel"><div class="panel-header"><h2>工作区信息</h2><span id="isolationBadge" class="badge">本地</span></div><div class="panel-body"><dl id="workspaceDetails" class="kv"></dl><div class="info-note">未配置测试配方不代表测试通过。只有与当前工作树匹配的执行证据，才会显示为当前验证通过。</div></div></article></div>
      </div>
      <article class="panel jobs"><div class="panel-header"><h2>最近任务</h2><span id="jobsSummary" class="fine quiet">串行执行</span></div><div id="jobsList"><div class="empty compact"><p>尚无任务。运行验证后，执行结果会显示在这里。</p></div></div></article>
    </section>
    <section id="view-evidence" role="tabpanel" aria-labelledby="tab-evidence" hidden>
      <div id="evidenceEmpty" class="panel empty"><div class="empty-symbol" aria-hidden="true">↗</div><h2>等待验证证据</h2><p>选择工作区并运行验证，查看运行编号、工作树版本与原始结果。</p></div>
      <div id="evidenceContent" class="evidence-layout" hidden><div id="evidenceBanner" class="banner warn"></div><article class="panel"><div class="panel-header"><h2>最近一次验证</h2><span id="evidenceBadge" class="badge">待验证</span></div><div class="panel-body"><dl id="evidenceDetails" class="kv"></dl></div></article><article class="panel"><div class="panel-header"><h2>执行证据</h2><span class="fine quiet">只读 · 原始输出</span></div><pre id="evidenceText" class="evidence-text"></pre></article></div>
    </section>
    <section id="view-review" role="tabpanel" aria-labelledby="tab-review" hidden>
      <div class="review-toolbar"><div id="reviewMeta" class="review-meta">行级审阅 · 意见保存到当前工作区</div><div class="actions"><button id="renderReviewButton" class="small" disabled>生成最新审阅</button><button id="reloadReviewButton" class="small" disabled>刷新审阅</button></div></div>
      <div id="reviewBanner" class="banner warn" role="status" hidden></div>
      <div id="reviewEmpty" class="panel empty"><div class="empty-symbol" aria-hidden="true">≋</div><h2 id="reviewEmptyTitle">尚未生成审阅</h2><p id="reviewEmptyText">先选择工作区，再生成最新审阅。点击差异中的代码行，即可留下意见。</p></div>
      <div id="reviewContent" class="review-layout" hidden><div id="diffFiles" class="diff-files"></div><aside class="review-side" aria-label="审阅意见"><article class="panel"><div class="panel-header"><h2>审阅结论</h2><span id="draftBadge" class="badge">已载入</span></div><div class="panel-body"><label for="reviewDecision">整体结论</label><select id="reviewDecision"><option value="approved">通过审阅</option><option value="changes_requested">需要修改</option></select><div class="field-help">未解决的「必须修复」意见会阻止检查点提交。</div><button id="saveReviewButton" class="primary save-review">保存审阅意见</button><div id="draftStatus" class="draft-label">与已保存版本一致</div><div id="reviewSaveStatus" class="review-status" role="status"></div></div></article><article class="panel"><div class="panel-header"><h2>行级意见 <span id="commentCount" class="quiet">0</span></h2><span class="fine quiet">点击代码行添加</span></div><div id="comments" class="comments"></div></article></aside></div>
    </section>
    <footer class="page-footer"><span>Pure Gemini <span id="version"></span> · 所有操作均在本机执行</span><span id="lastUpdated">等待连接</span></footer>
  </main>
</div>
<dialog id="newSlotDialog" aria-labelledby="newSlotTitle"><form id="newSlotForm"><div class="dialog-header"><h2 id="newSlotTitle">新建工作区</h2><button type="button" class="ghost small" data-close="newSlotDialog" aria-label="关闭">✕</button></div><div class="dialog-body"><p>从本地 Git 仓库建立独立工作区，使用固定测试配方运行验证。</p><div class="field"><label for="repoPath">本地仓库路径</label><input id="repoPath" name="main_repo" required autocomplete="off" placeholder="/Users/you/projects/my-project"><div class="field-help">填写仓库的绝对路径。</div></div><div class="field-row"><div class="field"><label for="slotName">工作区名称</label><input id="slotName" name="slot" required maxlength="80" autocomplete="off" pattern="[A-Za-z0-9][A-Za-z0-9._-]*" placeholder="my-project"><div class="field-help">字母、数字、点、短横线或下划线</div></div><div class="field"><label for="branchName">分支</label><input id="branchName" name="branch" required autocomplete="off" placeholder="codex/my-project"></div></div><div class="field"><label for="recipeSelect">测试配方</label><select id="recipeSelect" name="verify_recipe"><option value="none">暂不配置测试</option><option value="unittest">Python · unittest</option><option value="pytest">Python · pytest</option><option value="npm">Node.js · npm test</option><option value="go">Go · go test</option><option value="cargo">Rust · cargo test</option></select><div class="field-help">选择「暂不配置测试」仅创建工作区，不代表测试通过。</div></div><div id="newSlotError" class="dialog-error" role="alert" hidden></div></div><div class="dialog-footer"><button type="button" data-close="newSlotDialog">取消</button><button id="createSlotButton" type="submit" class="primary">创建工作区</button></div></form></dialog>
<dialog id="commentDialog" aria-labelledby="commentTitle"><form id="commentForm"><div class="dialog-header"><h2 id="commentTitle">添加行级意见</h2><button type="button" class="ghost small" data-close="commentDialog" aria-label="关闭">✕</button></div><div class="dialog-body"><div id="commentTarget" class="composer-target"></div><pre id="commentCode" class="composer-code"></pre><div class="field"><label for="commentSeverity">意见类型</label><select id="commentSeverity"><option value="must_fix">必须修复 · 阻止检查点</option><option value="nit">建议改进 · 不阻止检查点</option><option value="question">待澄清问题</option></select></div><div class="field"><label for="commentBody">具体意见</label><textarea id="commentBody" required maxlength="4000" placeholder="描述问题、影响与期望的修改…"></textarea><div class="field-help">每条意见支持约 1,300 个中文字符或 4,000 个英文字符。</div></div><div id="commentError" class="dialog-error" role="alert" hidden></div></div><div class="dialog-footer"><button type="button" data-close="commentDialog">取消</button><button type="submit" class="primary">加入审阅草稿</button></div></form></dialog>
<script nonce="__CSP_NONCE__">
(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  let token = document.querySelector('meta[name="pg-token"]').content;
  const state = { overview: null, selected: null, detail: null, tab: 'overview', connected: false, loading: false, drafts: new Map(), pending: new Map(), seenJobs: new Map(), composer: null, pollTimer: null, detailSeq: 0, detailRequest: null, detailLoadedAt: 0, reviewSeq: 0 };
  const actionLabels = { verify: '完整验证', test_impact: '影响测试', render_review: '生成审阅', slot_open: '创建工作区', save_review_feedback: '保存审阅' };
  const jobLabels = { queued: '排队中', running: '执行中', succeeded: '已完成', failed: '失败' };
  const severityLabels = { must_fix: '必须修复', nit: '建议改进', question: '待澄清' };
  const clone = (value) => JSON.parse(JSON.stringify(value));
  const string = (value, fallback = '—') => value === null || value === undefined || value === '' ? fallback : typeof value === 'object' ? JSON.stringify(value) : String(value);
  const short = (value) => value ? String(value).slice(0, 12) : '—';
  const activeJob = (job) => job.status === 'queued' || job.status === 'running';
  const slotURL = (slot) => '/api/slots/' + encodeURIComponent(slot);
  const currentDraft = () => state.drafts.get(state.selected);
  function el(tag, className, value) { const node = document.createElement(tag); if (className) node.className = className; if (value !== undefined) node.textContent = string(value, ''); return node; }
  function badge(text, tone = '') { return el('span', 'badge ' + tone, text); }
  function setNotice(message, tone = '') { $('notice').textContent = message; $('notice').className = 'banner ' + tone; $('notice').hidden = !message; }
  function jobFailureSummary(action, output) {
    const prefix = (actionLabels[action] || action) + '失败。';
    const suffix = ' 完整输出见「最近任务」。';
    const firstLine = string(output, '执行未成功').split(/\r?\n/).find(line => line.trim()) || '执行未成功';
    const limit = Math.max(1, 180 - prefix.length - suffix.length);
    const summary = firstLine.trim();
    return prefix + (summary.length > limit ? summary.slice(0, limit - 1) + '…' : summary) + suffix;
  }
  function fmtDate(value) { if (!value) return '—'; const date = new Date(typeof value === 'number' && value < 1e12 ? value * 1000 : value); return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString('zh-CN', { hour12: false }); }
  function kv(target, entries) { const list = $(target); list.replaceChildren(); for (const [name, value, mono] of entries) { list.append(el('dt', '', name)); const dd = el('dd'); dd.append(el(mono ? 'code' : 'span', '', value)); list.append(dd); } }
  async function api(path, payload, refreshToken = true) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 20000);
    try {
      const response = await fetch(path, { method: payload === undefined ? 'GET' : 'POST', headers: { 'X-PG-Token': token, ...(payload === undefined ? {} : { 'Content-Type': 'application/json' }) }, body: payload === undefined ? undefined : JSON.stringify(payload), credentials: 'same-origin', cache: 'no-store', signal: controller.signal });
      const data = await response.json().catch(() => ({}));
      if (response.status === 403 && data.code === 'AUTH_REQUIRED' && refreshToken) {
        const page = await fetch('/', { credentials: 'same-origin', cache: 'no-store', signal: controller.signal });
        const documentCopy = new DOMParser().parseFromString(await page.text(), 'text/html');
        const meta = documentCopy.querySelector('meta[name="pg-token"]');
        if (page.ok && meta && meta.content && meta.content !== token) { token = meta.content; return await api(path, payload, false); }
      }
      if (!response.ok) throw new Error((data.code ? data.code + ' · ' : '') + (data.error || '请求失败（' + response.status + '）'));
      return data;
    } catch (error) { if (error.name === 'AbortError') throw new Error('请求超时；本地任务可能仍在执行，请先刷新状态。'); throw error; }
    finally { clearTimeout(timeout); }
  }
  function verificationState(verification, fullRecipe) {
    const v = verification || {};
    const rawStatus = String(v.status || '').trim();
    const status = rawStatus.toUpperCase();
    const parsedExit = /\bexit\s+(-?\d+)/i.exec(rawStatus);
    const exitCode = v.exit_code !== null && v.exit_code !== undefined && v.exit_code !== '' ? Number(v.exit_code) : parsedExit ? Number(parsedExit[1]) : null;
    const blocked = /^BLOCKED\b/.test(status) || [124, 126, 127].includes(exitCode);
    const failed = /^(FAIL(?:ED)?|ERROR)\b/.test(status) || exitCode !== null && Number.isFinite(exitCode) && exitCode !== 0;
    const exitReason = { 124: '执行超时', 126: '命令无法执行', 127: '未找到执行命令' }[exitCode];
    const reason = [rawStatus, exitCode !== null && !parsedExit ? '退出码 ' + exitCode : '', exitReason, v.reason || v.error || v.message].filter(Boolean).join(' · ');
    if (/^RUNNING\b/.test(status)) return { label: '验证中', tone: 'warn', note: '等待当前任务完成' };
    if (status === 'STALE') return { label: '证据已过期', tone: 'warn', note: reason + ' · 请对当前工作树重新验证' };
    if (blocked || failed) return { label: blocked ? '执行受阻' : '验证未通过', tone: blocked ? 'warn' : 'bad', note: reason + (v.current === false ? ' · 证据已过期，请重新验证' : ' · 查看执行证据') };
    const recipe = fullRecipe !== undefined ? fullRecipe : v.verify_cmd;
    const recipeKnown = recipe !== undefined && recipe !== null;
    const noRecipe = recipeKnown && ['none', 'skip', ''].includes(String(recipe).trim().toLowerCase());
    if (status === 'UNVERIFIED' || !status) return noRecipe
      ? { label: '未配置测试', tone: 'warn', note: '请配置测试配方后运行验证；当前不代表通过' }
      : { label: '尚未运行验证', tone: '', note: recipeKnown ? '测试配方已配置，等待首次验证' : '运行验证后生成当前工作树的证据' };
    if (status === 'SKIP' || status === 'SKIPPED' || status === 'NO_RECIPE') return { label: '未执行测试', tone: 'warn', note: noRecipe || status === 'NO_RECIPE' ? '未配置测试不代表测试通过' : '本次未执行测试，请查看执行证据' };
    if (v.current === false && (v.run_id || v.tree_hash || status === 'PASS' || status === 'STALE')) return { label: '证据已过期', tone: 'warn', note: '工作树已变化，请重新验证' };
    if (status === 'PASS' && v.current === true) return { label: '验证通过', tone: 'good', note: '证据与当前工作树匹配' };
    if (status === 'PASS') return { label: '待确认时效', tone: 'warn', note: '尚未确认与当前工作树匹配' };
    return { label: '待验证', tone: '', note: '尚无当前工作树的验证证据' };
  }
  function renderConnection() {
    $('connectionDot').className = 'dot ' + (state.connected ? 'good' : 'bad');
    $('connectionText').textContent = state.connected ? '本地面板已连接' : '本地面板离线';
    const supLabel = state.overview && state.overview.supervisor_running ? 'Supervisor 运行中' : 'Supervisor 未运行';
    const gh = state.overview && state.overview.gemini_health;
    const ghTag = gh && gh.state === 'wedged' ? ' · ⚠️ Gemini长连接僵死' : gh && gh.state === 'lagging' ? ' · 🟡 Gemini老对话较卡' : '';
    $('supervisorText').textContent = supLabel + ghTag;
    updateButtons();
  }
  function updateButtons() {
    const busy = Boolean(state.overview && (state.overview.jobs || []).some(activeJob));
    for (const id of ['verifyButton', 'impactButton', 'renderReviewButton']) $(id).disabled = !state.selected || !state.connected || busy;
    $('reloadReviewButton').disabled = !state.selected || !state.connected;
    $('createSlotButton').disabled = !state.connected || busy;
    const d = currentDraft();
    $('saveReviewButton').disabled = !state.connected || !d || !d.data.ready || d.data.current === false || !!d.saving || busy;
  }
  function renderSlots() {
    const slots = state.overview.slots || [];
    $('slotCount').textContent = slots.length;
    const list = $('slotList'); list.replaceChildren();
    if (!slots.length) list.append(el('p', 'fine muted', '还没有工作区'));
    for (const slot of slots) {
      const button = el('button', 'slot' + (slot.slot === state.selected ? ' active' : ''));
      button.setAttribute('aria-current', slot.slot === state.selected ? 'page' : 'false');
      button.title = slot.slot + ' · ' + string(slot.worktree);
      const title = el('div', 'slot-title');
      const status = String(slot.verify_status || '').toUpperCase();
      title.append(el('span', 'dot ' + (status === 'PASS' && slot.verify_current === true ? 'good' : status.includes('FAIL') ? 'bad' : status === 'STALE' ? 'warn' : '')), el('span', 'slot-name', (slot.plan_locked ? '🔒 ' : '') + slot.slot));
      const subParts = [slot.branch || '分支待确认'];
      if (slot.retry_loop_streak >= 3) subParts.push('⚠️ 空转 x' + slot.retry_loop_streak);
      if (slot.session_fatigue && slot.session_fatigue.recommended) subParts.push('🟡 建议换新窗(' + slot.session_fatigue.turn_count + '轮)');
      const runningTask = (slot.active_tasks || []).find(t => t.progress && t.progress.label);
      if (runningTask) subParts.push(runningTask.name + ' ' + runningTask.progress.label);
      else if (status === 'RECORDED_PASS') subParts.push('上次通过，待核对');
      button.append(title, el('div', 'slot-subtitle', subParts.join(' · ')));
      button.addEventListener('click', () => selectSlot(slot.slot)); list.append(button);
    }
  }
  function recipeLabel(recipes) {
    if (!recipes || (Array.isArray(recipes) && !recipes.length) || (typeof recipes === 'object' && !Object.keys(recipes).length)) return '未配置测试配方';
    if (Array.isArray(recipes)) return recipes.map(r => typeof r === 'string' ? r : string(r.name || r.id || r.recipe_id)).join(' · ');
    if (typeof recipes === 'object') {
      const configured = Object.entries(recipes).filter(([, recipe]) => recipe && !['none', 'skip'].includes(String(recipe).toLowerCase()));
      return configured.length ? configured.map(([name, recipe]) => (name === 'full' ? '完整' : name === 'quick' ? '快速' : name) + '：' + string(recipe)).join(' · ') : '未配置测试配方';
    }
    return string(recipes);
  }
  function renderDetail() {
    const d = state.detail;
    $('overviewEmpty').hidden = !!state.selected; $('overviewContent').hidden = !d;
    $('evidenceEmpty').hidden = !!d; $('evidenceContent').hidden = !d;
    $('pageTitle').textContent = state.selected || '本地工作台';
    $('breadcrumbSlot').textContent = state.selected || '概览';
    $('pageSubtitle').replaceChildren();
    if (!d) { $('pageSubtitle').append(el('span', '', state.selected ? '正在读取工作区…' : '验证有据，审阅可追溯。')); updateButtons(); return; }
    $('pageSubtitle').append(el('span', '', '⑂ ' + string(d.branch)), el('code', '', d.worktree));
    const v = d.verification || {}; const vs = verificationState(v, d.recipes && d.recipes.full);
    $('verifyStat').textContent = vs.label; $('verifyStat').className = 'stat-value ' + vs.tone; $('verifyNote').textContent = vs.note;
    const files = Array.isArray(d.dirty_files) ? d.dirty_files : [];
    $('changesStat').textContent = files.length + ' 个文件'; $('changesNote').textContent = files.length ? '有未提交变更' : '工作树干净'; $('dirtyCount').textContent = files.length + ' 个文件';
    const row = (state.overview.slots || []).find(s => s.slot === state.selected) || {};
    $('runnerStat').textContent = row.plan_locked ? '🔒 只读锁定' : (row.daemon_running ? '运行中' : '按需执行'); $('runnerStat').className = 'stat-value' + (row.retry_loop_streak >= 3 ? ' bad' : row.plan_locked ? ' warn' : row.daemon_running ? ' good' : '');
    const activeTask = (row.active_tasks || []).find(t => t.progress && t.progress.label);
    const delta = row.last_change_delta;
    const runnerNotes = [];
    if (row.retry_loop_streak >= 3) runnerNotes.push('⚠️ 无改动空转 x' + row.retry_loop_streak);
    if (row.session_fatigue && row.session_fatigue.recommended) runnerNotes.push('🟡 建议无损换窗（' + row.session_fatigue.label + '）');
    else if (row.session_fatigue && row.session_fatigue.turn_count > 0) runnerNotes.push('会话 ' + row.session_fatigue.turn_count + ' 轮');
    if (activeTask) runnerNotes.push(activeTask.name + ': ' + activeTask.progress.label);
    else if (delta && delta.has_baseline) runnerNotes.push(delta.zero_edits ? '上轮至今 0 文件改动' : ('上轮至今改动 ' + delta.changed_count + ' 个文件'));
    $('runnerNote').textContent = runnerNotes.length ? runnerNotes.join(' · ') : '客户端接入未验证';
    $('isolationBadge').textContent = string(d.isolation, '本地');
    kv('workspaceDetails', [['分支', d.branch, true], ['HEAD', short(d.head), true], ['工作区路径', d.worktree, true], ['测试配方', recipeLabel(d.recipes)], ['子工作区', Array.isArray(d.sub_worktrees) ? d.sub_worktrees.length + ' 个' : string(d.sub_worktrees, '0 个')]]);
    const dirty = $('dirtyFiles'); dirty.replaceChildren();
    if (!files.length) { const empty = el('div', 'empty compact'); empty.append(el('p', '', '工作树干净，暂无待审阅变更。')); dirty.append(empty); }
    for (const file of files.slice(0, 300)) { const row = el('div', 'file-item'); row.append(el('span', 'file-marker', typeof file === 'object' ? string(file.status, 'M') : '·'), el('code', '', typeof file === 'object' ? string(file.path || file.file) : file)); dirty.append(row); }
    if (files.length > 300) dirty.append(el('div', 'file-item muted', '仅展示前 300 个文件'));
    $('evidenceBadge').replaceWith(Object.assign(badge(vs.label, vs.tone), { id: 'evidenceBadge' }));
    $('evidenceBanner').className = 'banner ' + (vs.tone || 'warn');
    $('evidenceBanner').textContent = v.current === true ? '证据与当前工作树匹配。' : '这份证据未确认与当前工作树匹配，不能作为当前通过的依据。';
    kv('evidenceDetails', [['证据时效', v.current === true ? '当前有效' : '未确认 / 已过期'], ['原始状态', v.raw_status || v.status, true], ['运行编号', v.run_id, true], ['验证工作树', v.tree_hash, true], ['当前工作树', d.tree_hash || v.current_tree_hash, true], ['HEAD', d.head, true], ['执行时间', fmtDate(v.timestamp)], ['退出码', string(v.exit_code)], ['测试配方', v.recipe_id, true]]);
    $('evidenceText').textContent = string(v.evidence, '尚无执行证据。运行验证后会在这里显示原始结果。');
    const review = d.review || {};
    if (!currentDraft()) $('reviewCount').textContent = typeof review.open_comments === 'number' ? review.open_comments : '—';
    updateButtons();
  }
  function renderJobs() {
    const jobs = (state.overview.jobs || []).slice(0, 12);
    const running = jobs.filter(activeJob).length;
    $('jobsSummary').textContent = running ? running + ' 个任务进行中 · 串行执行' : '串行执行 · 最近 ' + jobs.length + ' 项';
    const list = $('jobsList'); list.replaceChildren();
    if (!jobs.length) { const empty = el('div', 'empty compact'); empty.append(el('p', '', '尚无任务。运行验证后，执行结果会显示在这里。')); list.append(empty); }
    for (const job of jobs) {
      const item = el('div', 'job'); const head = el('div', 'job-head');
      head.append(el('span', 'job-title', actionLabels[job.action] || job.action), el('span', 'job-slot', job.slot || '本地服务'), badge(jobLabels[job.status] || job.status, job.status === 'failed' ? 'bad' : job.status === 'succeeded' ? 'good' : 'warn'));
      item.append(head);
      if (job.output || job.rc !== null && job.rc !== undefined) { const details = el('details'); details.append(el('summary', '', '查看输出' + (job.rc !== null && job.rc !== undefined ? ' · 退出码 ' + job.rc : '')), el('pre', '', string(job.output, '暂无输出'))); item.append(details); }
      list.append(item);
    }
  }
  async function loadDetail(slot = state.selected, maxAge = 0) {
    if (!slot) return;
    if (state.detailRequest && state.detailRequest.slot === slot && state.detailRequest.seq === state.detailSeq) return state.detailRequest.promise;
    if (maxAge > 0 && state.detail && state.detail.slot === slot && Date.now() - state.detailLoadedAt < maxAge) return;
    const seq = ++state.detailSeq;
    const request = { slot, seq, promise: null };
    request.promise = (async () => {
      try {
        const data = await api(slotURL(slot));
        if (seq !== state.detailSeq || state.selected !== slot) return;
        state.detail = data; state.detailLoadedAt = Date.now(); renderDetail();
      } catch (error) {
        if (seq === state.detailSeq && state.selected === slot) {
          state.detailLoadedAt = 0;
          if (state.detail) { state.detail = { ...state.detail, verification: { ...state.detail.verification, current: null } }; renderDetail(); }
          $('pageSubtitle').replaceChildren(el('span', '', '工作区信息读取失败，无法确认当前证据时效'));
          setNotice('读取工作区失败：' + error.message, 'bad');
        }
      } finally { if (state.detailRequest === request) state.detailRequest = null; }
    })();
    state.detailRequest = request;
    return request.promise;
  }
  async function selectSlot(slot) {
    if (state.selected === slot) return;
    state.selected = slot; state.detail = null; state.detailLoadedAt = 0; state.detailSeq++; state.reviewSeq++;
    setNotice(''); renderSlots(); renderDetail(); renderReview();
    await loadDetail(slot);
    if (state.tab === 'review' && state.selected === slot && !currentDraft()) await loadReview(false);
  }
  async function refreshOverview(manual = false) {
    if (state.loading) return;
    state.loading = true;
    const startedAt = Date.now();
    try {
      const overview = await api('/api/overview'); state.overview = overview; state.connected = true;
      $('connectionBanner').hidden = true; $('version').textContent = overview.version ? '· ' + overview.version : '';
      $('lastUpdated').textContent = '最近同步 ' + new Date().toLocaleTimeString('zh-CN', { hour12: false });
      const slots = overview.slots || [];
      if (!state.selected && slots.length) await selectSlot(slots[0].slot);
      renderSlots(); renderConnection(); renderJobs();
      for (const job of overview.jobs || []) {
        const previous = state.seenJobs.get(job.id); state.seenJobs.set(job.id, job.status);
        if (state.pending.has(job.id) && !activeJob(job)) await finishJob(job);
        else if (previous && previous !== job.status && !activeJob(job) && job.slot === state.selected) await loadDetail();
      }
      const jobIDs = new Set((overview.jobs || []).map(job => job.id));
      for (const [id, pending] of state.pending) {
        if (pending.acceptedAt >= startedAt || jobIDs.has(id)) continue;
        state.pending.delete(id);
        const message = '服务已重启或任务记录已清除，结果尚未确认。请刷新查看验证记录。';
        if (pending.action === 'save_review_feedback') {
          const draft = state.drafts.get(pending.slot);
          if (draft) { draft.saving = false; draft.dirty = true; draft.message = message + '审阅草稿已保留。'; draft.messageTone = 'bad'; }
          if (pending.slot === state.selected) renderDraftStatus();
        } else setNotice(message, 'warn');
      }
      // Detail polling rechecks the current tree without reading or replacing review drafts.
      // During fast job polling, hash at most once per five seconds; manual/job refreshes are immediate.
      if (state.selected && (!document.hidden || manual)) await loadDetail(state.selected, manual ? 0 : 5000);
    } catch (error) {
      state.connected = false; state.detailLoadedAt = 0;
      if (state.detail) { state.detail = { ...state.detail, verification: { ...state.detail.verification, current: null } }; renderDetail(); }
      renderConnection();
      $('connectionBanner').textContent = '本地面板连接中断。已显示的数据可能过期，未保存的审阅草稿仍保留在本页。' + (error.message ? ' ' + error.message : ''); $('connectionBanner').hidden = false;
      $('lastUpdated').textContent = '离线 · 等待重新连接';
    } finally { state.loading = false; schedulePoll(); }
  }
  function schedulePoll() { clearTimeout(state.pollTimer); if (document.hidden) return; const busy = state.overview && (state.overview.jobs || []).some(activeJob); state.pollTimer = setTimeout(() => refreshOverview(), busy || state.pending.size ? 1400 : 6500); }
  async function enqueue(action, extra = {}) {
    try {
      const result = await api('/api/actions', { action, ...(action === 'slot_open' ? {} : { slot: state.selected }), ...extra });
      if (!result.job || !result.job.id) throw new Error('服务没有返回任务编号');
      state.pending.set(result.job.id, { action, slot: result.job.slot || extra.slot || state.selected, acceptedAt: Date.now() });
      setNotice((actionLabels[action] || action) + '已提交，正在等待执行。');
      if (state.overview) state.overview.jobs = [result.job, ...(state.overview.jobs || []).filter(j => j.id !== result.job.id)];
      renderJobs(); updateButtons();
      if (!activeJob(result.job)) await finishJob(result.job);
      await refreshOverview(); return true;
    } catch (error) { setNotice('操作未完成：' + error.message, 'bad'); return false; }
  }
  async function finishJob(job) {
    const pending = state.pending.get(job.id); if (!pending) return; state.pending.delete(job.id);
    if (pending.action === 'save_review_feedback') {
      const draft = state.drafts.get(pending.slot); if (draft) { draft.saving = false;
        if (job.status === 'succeeded') {
          draft.message = '审阅意见已成功保存。'; draft.messageTone = 'good';
          try {
            const receipt = JSON.parse(job.output);
            const savedRevision = receipt && receipt.feedback_revision;
            if (typeof savedRevision !== 'string' || !/^[0-9a-f]{64}$/.test(savedRevision)) throw new Error('本次保存回执缺少有效的审阅版本号。');
            const latest = await api(slotURL(pending.slot) + '/review');
            if (latest.feedback_revision !== savedRevision) { draft.dirty = true; draft.message = '提交的版本已保存，但审阅意见随后被其他进程更新，发生版本冲突。当前草稿和原版本号已保留；请刷新并核对后再保存。'; draft.messageTone = 'bad'; }
            else if (draft.version === pending.version) { draft.data = latest; draft.comments = clone(latest.comments || []); draft.decision = latest.decision || 'approved'; draft.dirty = false; }
            else if (latest.tree_hash === draft.data.tree_hash && latest.head_commit === draft.data.head_commit) { draft.data.feedback_revision = savedRevision; draft.message = '提交的版本已保存；你后续的修改仍在草稿中。'; }
            else { draft.message = '提交的版本已保存，但工作树已变化。后续修改保留为草稿，请检查后刷新审阅。'; draft.messageTone = 'bad'; }
          } catch (error) { draft.dirty = true; draft.message = '保存任务成功，但无法核对本次保存的版本；草稿和原版本号已保留。请刷新审阅。' + error.message; draft.messageTone = 'bad'; }
        } else { draft.message = '保存失败，草稿已保留。' + string(job.output, '请查看最近任务。').slice(0, 800); draft.messageTone = 'bad'; }
      }
      if (state.selected === pending.slot) renderReview();
    } else if (job.status === 'failed') setNotice(jobFailureSummary(pending.action, job.output), 'bad');
    else {
      setNotice((actionLabels[pending.action] || pending.action) + '已完成。');
      if (pending.action === 'slot_open') { await selectSlot(pending.slot); }
      if (pending.action === 'render_review' && state.selected === pending.slot) {
        const draft = currentDraft();
        if (draft && draft.dirty) setNotice('最新审阅已生成。当前草稿已保留；请先保存意见，或使用「刷新审阅」载入新版本。', 'warn');
        else await loadReview(false);
      }
    }
    if (state.selected === pending.slot) await loadDetail(); updateButtons();
  }
  async function loadReview(explicit) {
    const slot = state.selected; if (!slot) return;
    const existing = state.drafts.get(slot);
    if (explicit && existing && existing.dirty && !window.confirm('刷新会丢弃此工作区尚未保存的审阅修改。确定载入服务器版本吗？')) return;
    if (existing && existing.saving) { setNotice('审阅正在保存，请等待任务完成后再刷新。', 'warn'); return; }
    const initialVersion = existing ? existing.version : 0;
    const seq = ++state.reviewSeq;
    $('reviewEmptyTitle').textContent = '正在载入审阅…'; $('reviewEmptyText').textContent = '读取当前差异与已保存的意见。';
    try {
      const data = await api(slotURL(slot) + '/review');
      if (seq !== state.reviewSeq || state.selected !== slot) return;
      if (existing && existing.version !== initialVersion) { setNotice('读取期间有新的审阅修改，已保留草稿。请准备好后再次刷新审阅。', 'warn'); return; }
      state.drafts.set(slot, { data, comments: clone(data.comments || []), decision: data.decision || 'approved', dirty: false, version: 0, saving: false, message: '', messageTone: '' }); renderReview();
    } catch (error) { if (seq === state.reviewSeq && state.selected === slot) { $('reviewBanner').textContent = '读取审阅失败，已有草稿未被覆盖。' + error.message; $('reviewBanner').hidden = false; $('reviewBanner').className = 'banner bad'; $('reviewEmptyTitle').textContent = '暂时无法载入审阅'; $('reviewEmptyText').textContent = '请确认本地服务可用，再点击「刷新审阅」重试。'; } }
  }
  function markDirty(draft) { draft.dirty = true; draft.version++; draft.message = ''; draft.messageTone = ''; renderDraftStatus(); }
  function renderDraftStatus() {
    const d = currentDraft(); if (!d) return;
    $('draftBadge').textContent = d.saving ? '保存中' : d.dirty ? '有未保存修改' : '已载入'; $('draftBadge').className = 'badge ' + (d.saving || d.dirty ? 'warn' : '');
    $('draftStatus').textContent = d.saving ? '等待保存任务返回结果…' : d.dirty ? '草稿尚未保存 · 关闭页面会丢失' : '与已保存版本一致'; $('draftStatus').className = 'draft-label' + (d.dirty ? ' unsaved' : '');
    $('reviewSaveStatus').textContent = d.message || ''; $('reviewSaveStatus').className = 'review-status ' + (d.messageTone || '');
    const open = d.comments.filter(c => c.status !== 'resolved').length;
    $('commentCount').textContent = d.comments.length; $('reviewCount').textContent = open; updateButtons();
  }
  function renderReview() {
    const draft = currentDraft(); const ready = Boolean(draft && draft.data.ready);
    $('reviewContent').hidden = !ready; $('reviewEmpty').hidden = ready; $('reviewBanner').hidden = true;
    $('reviewMeta').replaceChildren();
    if (!ready) {
      $('reviewMeta').textContent = '行级审阅 · 意见保存到当前工作区';
      $('reviewEmptyTitle').textContent = '尚未生成审阅';
      $('reviewEmptyText').textContent = state.selected ? '点击「生成最新审阅」，查看当前差异并添加行级意见。' : '先选择工作区，再生成最新审阅。点击差异中的代码行，即可留下意见。';
      updateButtons(); return;
    }
    const data = draft.data;
    $('reviewMeta').append(el('span', '', 'HEAD ' + short(data.head_commit)), el('span', '', 'Tree ' + short(data.tree_hash)), el('span', '', (data.files || []).length + ' 个文件'));
    if (data.current === false) { $('reviewBanner').textContent = '审阅版本已过期，暂不能保存。草稿仍保留；请核对修改后生成最新审阅，再明确刷新载入。'; $('reviewBanner').className = 'banner warn'; $('reviewBanner').hidden = false; }
    $('reviewDecision').value = draft.decision;
    const container = $('diffFiles'); container.replaceChildren();
    const files = data.files || [];
    if (!files.length) { const empty = el('div', 'panel empty'); empty.append(el('div', 'empty-symbol', '✓'), el('h2', '', '没有代码差异'), el('p', '', '当前审阅没有可展示的差异。既有审阅意见仍可在右侧处理。')); container.append(empty); }
    for (const file of files) {
      const article = el('article', 'diff-file'); const header = el('div', 'diff-file-header');
      const lines = (file.hunks || []).flatMap(h => h.lines || []);
      header.append(el('code', '', file.path), el('span', 'diff-count', '+' + lines.filter(l => l.type === 'add').length + ' −' + lines.filter(l => l.type === 'del').length)); article.append(header);
      const scroll = el('div', 'diff-scroll'); const table = el('table', 'diff-table'); table.setAttribute('aria-label', file.path + ' 的代码差异'); const tbody = el('tbody');
      for (const hunk of file.hunks || []) {
        const hr = el('tr', 'hunk'); const hc = el('td', '', hunk.header || '差异片段'); hc.colSpan = 4; hr.append(hc); tbody.append(hr);
        for (const line of hunk.lines || []) {
          const type = ['add', 'del', 'ctx', 'meta'].includes(line.type) ? line.type : 'meta';
          const row = el('tr', 'diff-line ' + type); const lineNum = line.new_ln || line.old_ln; const side = line.new_ln ? 'NEW' : 'OLD';
          const matching = draft.comments.some(c => c.file === file.path && c.line === lineNum && c.side === side && c.status !== 'resolved');
          if (matching) row.classList.add('has-comment');
          row.append(el('td', 'line-no', line.old_ln || ''), el('td', 'line-no', line.new_ln || ''), el('td', 'line-sign', matching ? '●' : type === 'add' ? '+' : type === 'del' ? '−' : ' '), el('td', 'line-code', line.text || ''));
          if (Number.isInteger(lineNum) && lineNum > 0 && type !== 'meta') {
            row.dataset.commentable = 'true'; row.tabIndex = 0; row.setAttribute('role', 'button'); row.setAttribute('aria-label', '为 ' + file.path + ' 第 ' + lineNum + ' 行添加意见');
            const open = () => openComment(file.path, lineNum, side, line.text || ''); row.addEventListener('click', open); row.addEventListener('keydown', event => { if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); open(); } });
          }
          tbody.append(row);
        }
      }
      table.append(tbody); scroll.append(table); article.append(scroll); container.append(article);
    }
    renderComments(); renderDraftStatus();
  }
  function renderComments() {
    const draft = currentDraft(); const container = $('comments'); container.replaceChildren(); if (!draft) return;
    if (!draft.comments.length) { const empty = el('div', 'empty compact'); empty.append(el('p', '', '还没有意见。点击左侧任意代码行，开始审阅。')); container.append(empty); }
    draft.comments.forEach((comment, index) => {
      const item = el('div', 'comment' + (comment.status === 'resolved' ? ' resolved' : ''));
      item.append(el('div', 'comment-location', comment.file + ':' + comment.line + ' · ' + (comment.side === 'OLD' ? '原版本' : '新版本')));
      const severity = el('select'); severity.setAttribute('aria-label', '意见 ' + (index + 1) + ' 类型');
      for (const [value, label] of Object.entries(severityLabels)) { const option = el('option', '', label); option.value = value; severity.append(option); } severity.value = comment.severity || 'question';
      severity.addEventListener('change', () => { comment.severity = severity.value; markDirty(draft); });
      const body = el('textarea'); body.value = comment.body || ''; body.maxLength = 4000; body.setAttribute('aria-label', '意见 ' + (index + 1) + ' 内容');
      body.addEventListener('input', () => { comment.body = body.value; markDirty(draft); });
      const bottom = el('div', 'comment-bottom'); const label = el('label', 'check-label'); const checkbox = el('input'); checkbox.type = 'checkbox'; checkbox.checked = comment.status === 'resolved';
      checkbox.addEventListener('change', () => { comment.status = checkbox.checked ? 'resolved' : 'open'; item.classList.toggle('resolved', checkbox.checked); markDirty(draft); }); label.append(checkbox, document.createTextNode('已解决'));
      bottom.append(label, el('span', 'fine quiet', '#' + (index + 1))); item.append(severity, body, bottom); container.append(item);
    });
  }
  function openComment(file, line, side, code) {
    const draft = currentDraft();
    if (!draft || draft.comments.length >= 100) { setNotice('每份审阅最多保存 100 条意见。请先整理现有意见。', 'warn'); return; }
    state.composer = { slot: state.selected, file, line, side, code };
    $('commentTarget').textContent = file + ':' + line + ' · ' + (side === 'OLD' ? '原版本' : '新版本'); $('commentCode').textContent = code;
    $('commentBody').value = ''; $('commentSeverity').value = 'must_fix'; $('commentError').hidden = true; $('commentDialog').showModal(); $('commentBody').focus();
  }
  async function saveReview() {
    const draft = currentDraft(); const slot = state.selected; if (!draft || draft.saving) return;
    if (draft.comments.some(c => !String(c.body || '').trim())) { draft.message = '请补充空白意见的内容后再保存。'; draft.messageTone = 'bad'; renderDraftStatus(); return; }
    const longComment = draft.comments.findIndex(c => new TextEncoder().encode(c.body || '').length > 4000);
    if (longComment >= 0) { draft.message = '第 ' + (longComment + 1) + ' 条意见过长，请缩短至约 1,300 个中文字符或 4,000 个英文字符。'; draft.messageTone = 'bad'; renderDraftStatus(); return; }
    const version = draft.version;
    const payload = { tree_hash: draft.data.tree_hash, head_commit: draft.data.head_commit, feedback_revision: draft.data.feedback_revision, decision: draft.decision, comments: clone(draft.comments) };
    draft.saving = true; draft.message = ''; renderDraftStatus();
    try {
      const result = await api(slotURL(slot) + '/feedback', payload); if (!result.job || !result.job.id) throw new Error('服务没有返回保存任务编号');
      state.pending.set(result.job.id, { action: 'save_review_feedback', slot, version, acceptedAt: Date.now() });
      if (state.overview) state.overview.jobs = [result.job, ...(state.overview.jobs || []).filter(j => j.id !== result.job.id)];
      renderJobs(); updateButtons();
      if (!activeJob(result.job)) await finishJob(result.job);
      await refreshOverview();
    } catch (error) { draft.saving = false; draft.message = '保存未完成，草稿已保留。' + error.message; draft.messageTone = 'bad'; if (state.selected === slot) renderDraftStatus(); }
  }
  function setTab(name) {
    state.tab = name;
    for (const tab of document.querySelectorAll('[data-tab]')) { const selected = tab.dataset.tab === name; tab.setAttribute('aria-selected', String(selected)); tab.tabIndex = selected ? 0 : -1; $('view-' + tab.dataset.tab).hidden = !selected; }
    if (name === 'review') { if (!currentDraft()) loadReview(false); else renderDraftStatus(); }
  }
  $('refreshButton').addEventListener('click', () => refreshOverview(true));
  $('verifyButton').addEventListener('click', () => enqueue('verify'));
  $('impactButton').addEventListener('click', () => enqueue('test_impact'));
  $('renderReviewButton').addEventListener('click', () => enqueue('render_review'));
  $('reloadReviewButton').addEventListener('click', () => loadReview(true));
  $('saveReviewButton').addEventListener('click', saveReview);
  $('reviewDecision').addEventListener('change', () => { const d = currentDraft(); if (d) { d.decision = $('reviewDecision').value; markDirty(d); } });
  for (const button of document.querySelectorAll('[data-tab]')) {
    button.addEventListener('click', () => setTab(button.dataset.tab));
    button.addEventListener('keydown', event => { if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return; event.preventDefault(); const tabs = [...document.querySelectorAll('[data-tab]')]; const next = tabs[(tabs.indexOf(button) + (event.key === 'ArrowRight' ? 1 : tabs.length - 1)) % tabs.length]; next.focus(); setTab(next.dataset.tab); });
  }
  function newSlot() { $('newSlotError').hidden = true; $('newSlotDialog').showModal(); $('repoPath').focus(); }
  $('newSlotButton').addEventListener('click', newSlot); $('emptyNewSlotButton').addEventListener('click', newSlot);
  for (const button of document.querySelectorAll('[data-close]')) button.addEventListener('click', () => $(button.dataset.close).close());
  $('slotName').addEventListener('input', () => { if (!$('branchName').dataset.edited) $('branchName').value = 'codex/' + $('slotName').value; });
  $('branchName').addEventListener('input', () => { $('branchName').dataset.edited = 'true'; });
  $('newSlotForm').addEventListener('submit', async event => {
    event.preventDefault(); $('createSlotButton').disabled = true; $('newSlotError').hidden = true;
    const extra = { main_repo: $('repoPath').value.trim(), slot: $('slotName').value.trim(), branch: $('branchName').value.trim(), verify_recipe: $('recipeSelect').value };
    const ok = await enqueue('slot_open', extra);
    if (ok) $('newSlotDialog').close(); else { $('newSlotError').textContent = $('notice').textContent; $('newSlotError').hidden = false; }
    updateButtons();
  });
  $('commentForm').addEventListener('submit', event => {
    event.preventDefault(); const target = state.composer; const body = $('commentBody').value.trim(); if (!target || !body) return;
    if (new TextEncoder().encode(body).length > 4000) { $('commentError').textContent = '意见过长，请缩短至约 1,300 个中文字符或 4,000 个英文字符。'; $('commentError').hidden = false; return; }
    const draft = state.drafts.get(target.slot); if (!draft) return;
    const random = typeof crypto.randomUUID === 'function' ? crypto.randomUUID() : Date.now().toString(36) + '_' + Math.random().toString(36).slice(2);
    draft.comments.push({ id: 'c_' + random, file: target.file, line: target.line, side: target.side, severity: $('commentSeverity').value, body, status: 'open', code_excerpt: target.code.slice(0, 160), created_at: new Date().toISOString() });
    markDirty(draft); $('commentDialog').close(); state.composer = null; renderComments(); renderDraftStatus();
  });
  window.addEventListener('beforeunload', event => { if ([...state.drafts.values()].some(d => d.dirty || d.saving) || $('commentDialog').open && $('commentBody').value.trim()) { event.preventDefault(); event.returnValue = ''; } });
  document.addEventListener('visibilitychange', () => { clearTimeout(state.pollTimer); if (!document.hidden) refreshOverview(); });
  refreshOverview();
})();
</script>
</body>
</html>'''
