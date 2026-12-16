<script>
 import { onMount, tick } from 'svelte';
 import {
  Library,
  Layers3,
  GitPullRequest,
  SlidersHorizontal,
  FolderOpen,
  Search,
  ChevronDown,
  ChevronRight,
  Check,
  RefreshCw,
  FileText,
  Sparkles,
  GitCommitHorizontal,
  CalendarDays,
  Quote,
  X,
  CheckCheck,
  Plug,
  KeyRound,
  Eye,
  EyeOff,
  Pencil,
  ArrowLeft,
  ArrowRight,
  Plus,
  Archive,
  AlertCircle,
  BookOpen,
  ListFilter,
  ExternalLink,
  Tag,
  Languages,
  Info,
  ScanSearch,
  LoaderCircle,
  Clock,
 } from 'lucide-svelte';
 import { DICT } from './i18n.js';
 import { renderMarkdown } from './markdown.js';

 function readWebMeta() {
  const el = document.querySelector('meta[name="memorys-web"]');
  if (!el) return null;
  try {
   return JSON.parse(el.getAttribute('content') || '');
  } catch {
   return null;
  }
 }

 const nativeBridge = window.webkit?.messageHandlers?.memorys;
 const webMeta = readWebMeta();
 const isNative = !!nativeBridge;
 const route = location.hash.slice(1);
 const todayIso = () => {
  const d = new Date();
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, '0');
  const day = String(d.getDate()).padStart(2, '0');
  return `${y}-${m}-${day}`;
 };

 function initialLang() {
  try {
   const saved = localStorage.getItem('memorys.lang');
   if (saved === 'en' || saved === 'zh') return saved;
  } catch {}
  return navigator.language?.toLowerCase().startsWith('zh') ? 'zh' : 'en';
 }

 let lang = $state(initialLang());
 const t = $derived(DICT[lang] || DICT.en);

 const pageIcons = {
  library: Library,
  review: GitPullRequest,
  settings: SlidersHorizontal,
 };
 const pageIds = ['library', 'review', 'settings'];

 const CAPTURE_WINDOWS = [
  { hours: 24, maxSessions: 30 },
  { hours: 168, maxSessions: 100 },
  { hours: 720, maxSessions: 200 },
 ];

 let page = $state(pageIds.includes(route) ? route : 'library');
 let data = $state({
  vault_path: '',
  cards: [],
  projects: [],
  proposals: [],
  stats: { total: 0, active: 0, history: 0, projects: 0 },
  integrations: {
   claude: { mcp: false, hook: false },
   codex: { mcp: false, hook: false },
   antigravity: { mcp: false, hook: false },
   cursor: { mcp: false, hook: false },
  },
  captureStatus: {
   last_run_at: null,
   last_summary: null,
   tracked_sessions: 0,
   auto_created_pending: 0,
  },
  config: {
   provider: 'OpenAI Compatible',
   url: 'https://api.openai.com/v1',
   model: 'gpt-4o-mini',
   autoCaptureOnOpen: false,
  },
  hasKey: false,
  runtime_mode: isNative ? 'native' : 'web',
 });
 let ready = $state(false);
 let search = $state('');
 let scopeFilter = $state('');
 let includeHistory = $state(false);
 let reviewSearch = $state('');
 let cardId = $state('');
 let proposalId = $state('');
 let selected = $state([]);
 let publishTargets = $state([]);
 let modal = $state('');
 let busy = $state('');
 let notice = $state('');
 let error = $state('');
 let mobileDetail = $state(false);

 // Settings model form
 let provider = $state('');
 let url = $state('');
 let model = $state('');
 let key = $state('');
 let showKey = $state(false);
 let modelFeedback = $state('');
 let modelError = $state('');
 let savedUrl = $state('');
 let dirty = $state(false);

 // Auto-capture state
 let captureWindowHours = $state(168);
 let capturing = $state(''); // '' | 'background' | 'review' | 'settings' | 'dry_run'
 let autoCaptureSaving = $state(false);
 let autoCaptureFeedback = $state('');
 let autoCaptureError = $state('');
 let reviewCaptureBanner = $state(null);
 let settingsCaptureBanner = $state(null);
 let dryRunPreview = $state(null);

 // Project aliases editor (Advanced)
 let activeProjId = $state('');
 let projAliases = $state([]);
 let newAliasInput = $state('');
 let projectDirty = $state(false);
 let pendingSwitchProjId = $state('');
 let projectFeedback = $state('');
 let projectError = $state('');
 let aliasInputEl = $state();

 // Create / Edit proposal form
 let formMode = $state('create');
 let formProposalId = $state('');
 let formScopeType = $state('shared/preferences');
 let formExistingProject = $state('');
 let formNewProject = $state('');
 let formTitle = $state('');
 let formBody = $state('');
 let formEffectiveFrom = $state(todayIso());
 let formTarget = $state('');
 let formUseWhen = $state('');
 let formQuote = $state('');

 let searchInput = $state();
 let dialog = $state();
 let libraryScroll = $state();
 let reviewScroll = $state();
 let returnFocus;
 let lock = false;

 const cards = $derived(
  data.cards.filter((c) => {
   if (!includeHistory && c.status !== 'active') return false;
   if (scopeFilter && c.scope !== scopeFilter) return false;
   if (!search.trim()) return true;
   const q = search.trim().toLowerCase();
   return [c.title, c.body, c.project, c.scope_label, c.source, ...(c.use_when || [])]
    .join(' ')
    .toLowerCase()
    .includes(q);
  })
 );
 const card = $derived(cards.find((c) => c.id === cardId) || cards[0]);

 const proposals = $derived(
  data.proposals.filter((p) => {
   if (!reviewSearch.trim()) return true;
   const q = reviewSearch.trim().toLowerCase();
   return [p.title, p.body, p.scope_label, p.client, p.quote, ...(p.use_when || [])]
    .join(' ')
    .toLowerCase()
    .includes(q);
  })
 );
 const proposal = $derived(proposals.find((p) => p.id === proposalId) || proposals[0]);
 const chosen = $derived(data.proposals.filter((p) => selected.includes(p.id)));

 const resolvedFormScope = $derived.by(() => {
  if (formScopeType === 'existing_project') {
   return formExistingProject || (data.projects[0]?.scope || '');
  }
  if (formScopeType === 'new_project') {
   return formNewProject.trim() ? `project/new:${formNewProject.trim()}` : '';
  }
  return formScopeType;
 });

 const targetCandidates = $derived(
  data.cards.filter((c) => c.status === 'active' && c.scope === resolvedFormScope)
 );

 const clientRows = $derived.by(() => {
  const ints = data.integrations || {};
  const specs = [
   { id: 'claude', name: 'Claude Code', supportsHook: true, status: ints.claude || { mcp: false, hook: false } },
   { id: 'codex', name: 'Codex', supportsHook: true, status: ints.codex || { mcp: false, hook: false } },
   { id: 'antigravity', name: 'Antigravity', supportsHook: true, status: ints.antigravity || { mcp: false, hook: false } },
   { id: 'cursor', name: 'Cursor', supportsHook: false, status: ints.cursor || { mcp: false, hook: false } },
  ];
  return specs.map((item) => {
   const mcp = !!item.status.mcp;
   const hook = !!item.status.hook;
   let state = 'missing';
   if (item.supportsHook) {
    if (mcp && hook) state = 'ready';
    else if (mcp || hook) state = 'partial';
   } else if (mcp) {
    state = 'ready';
   }
   return { ...item, mcp, hook, state };
  });
 });

 const connectedClientCount = $derived(clientRows.filter((c) => c.state === 'ready').length);
 const partialClientCount = $derived(clientRows.filter((c) => c.state === 'partial').length);
 const overallClientState = $derived.by(() => {
  if (connectedClientCount === clientRows.length) return 'ready';
  if (connectedClientCount > 0 || partialClientCount > 0) return 'partial';
  return 'missing';
 });

 function isLocalHttpUrl(raw) {
  try {
   const u = new URL((raw || '').trim());
   return u.protocol === 'http:' && ['localhost', '127.0.0.1', '[::1]', '::1'].includes(u.hostname);
  } catch {
   return false;
  }
 }

 const savedModelReady = $derived(
  !!data.config?.url && !!data.config?.model && (!!data.hasKey || isLocalHttpUrl(data.config.url))
 );
 const autoCaptureOnOpen = $derived(!!data.config?.autoCaptureOnOpen);
 const activeProjectObj = $derived(
  (data.projects || []).find((item) => item.project_id === activeProjId) || null
 );
 const hasUnsavedProject = $derived(projectDirty || !!newAliasInput.trim());

 $effect(() => {
  const _cid = card?.id;
  if (_cid && libraryScroll) libraryScroll.scrollTop = 0;
 });

 $effect(() => {
  const _pid = proposal?.id;
  if (_pid && reviewScroll) reviewScroll.scrollTop = 0;
 });

 $effect(() => {
  if (!hasUnsavedProject && pendingSwitchProjId) {
   pendingSwitchProjId = '';
  }
 });

 function kindText(k) {
  return t.kind[k] || k;
 }

 function statusText(s) {
  return t.status[s] || s;
 }

 function scopeText(scope, fallback) {
  if (scope === 'shared/preferences') return t.scopePreferences;
  if (scope === 'shared/methods') return t.scopeMethods;
  if (scope === 'shared/domain') return t.scopeDomain;
  return fallback || scope;
 }

 function clientDisplayName(c) {
  const map = { codex: 'Codex', claude: 'Claude Code', antigravity: 'Antigravity' };
  return map[c] || c || 'AI';
 }

 function formatCaptureTime(iso) {
  if (!iso) return '';
  try {
   const d = new Date(iso);
   if (Number.isNaN(d.getTime())) return iso;
   const m = String(d.getMonth() + 1).padStart(2, '0');
   const day = String(d.getDate()).padStart(2, '0');
   const h = String(d.getHours()).padStart(2, '0');
   const min = String(d.getMinutes()).padStart(2, '0');
   return `${m}-${day} ${h}:${min}`;
  } catch {
   return iso;
  }
 }

 function isMissingKeyMessage(msg) {
  const text = String(msg || '').toLowerCase();
  return text.includes('api key') || text.includes('密钥');
 }

 function toggleLang() {
  lang = lang === 'en' ? 'zh' : 'en';
  try {
   localStorage.setItem('memorys.lang', lang);
  } catch {}
 }

 async function rpc(action, args = {}) {
  if (nativeBridge) {
   return await nativeBridge.postMessage({ action, args });
  }
  if (webMeta?.token) {
   const res = await fetch('/api/rpc', {
    method: 'POST',
    headers: {
     'Content-Type': 'application/json',
     'X-MemoryS-Token': webMeta.token,
    },
    body: JSON.stringify({ action, args }),
   });
   const payload = await res.json();
   if (!payload.ok) throw Error(payload.error || 'Local RPC error');
   return payload.data;
  }
  throw Error(t.errors.noBridge);
 }

 function configForm() {
  provider = data.config.provider;
  url = data.config.url;
  model = data.config.model;
  savedUrl = url;
  key = '';
  showKey = false;
  dirty = false;
 }

 function syncProjectEditor(pid = activeProjId) {
  const list = data.projects || [];
  const p = list.find((item) => item.project_id === pid) || list[0];
  if (!p) {
   activeProjId = '';
   projAliases = [];
   newAliasInput = '';
   projectDirty = false;
   pendingSwitchProjId = '';
   return;
  }
  activeProjId = p.project_id;
  projAliases = [...(p.aliases || [])];
  newAliasInput = '';
  projectDirty = false;
  pendingSwitchProjId = '';
 }

 async function refresh(initial = false) {
  data = await rpc('snapshot');
  selected = selected.filter((id) => data.proposals.some((p) => p.id === id));
  if (initial || !dirty) configForm();
  if (initial || !hasUnsavedProject) {
   syncProjectEditor(initial ? '' : activeProjId);
  }
  ready = true;
 }

 async function run(action, fn) {
  if (lock) return;
  lock = true;
  busy = action;
  notice = '';
  error = '';
  try {
   await fn();
  } catch (e) {
   error = e.message || String(e);
  } finally {
   busy = '';
   lock = false;
  }
 }

 function go(id) {
  page = id;
  location.hash = id;
  mobileDetail = false;
  notice = '';
  error = '';
 }

 function toggle(id) {
  selected = selected.includes(id)
   ? selected.filter((x) => x !== id)
   : [...selected, id];
 }

 function initProposalForm(opts = {}) {
  const scope = opts.scope || 'shared/preferences';
  if (scope.startsWith('project/new:')) {
   formScopeType = 'new_project';
   formNewProject = scope.slice('project/new:'.length);
   formExistingProject = data.projects[0]?.scope || '';
  } else if (scope.startsWith('project/')) {
   formScopeType = 'existing_project';
   formExistingProject = scope;
   formNewProject = '';
  } else {
   formScopeType = scope;
   formExistingProject = data.projects[0]?.scope || '';
   formNewProject = '';
  }
  formTitle = opts.title || '';
  formBody = opts.body || '';
  formEffectiveFrom = opts.effective_from || todayIso();
  formTarget = opts.target || '';
  formUseWhen = Array.isArray(opts.use_when) ? opts.use_when.join(', ') : (opts.use_when || '');
  formQuote = opts.quote || '';
 }

 async function openModal(name, opts = {}) {
  returnFocus = document.activeElement;
  if (name === 'create') {
   formMode = 'create';
   formProposalId = '';
   initProposalForm(opts);
   modal = 'proposalForm';
  } else if (name === 'revise' && card) {
   formMode = 'create';
   formProposalId = '';
   initProposalForm({
    scope: card.scope,
    title: card.title,
    body: card.body,
    effective_from: todayIso(),
    target: card.id,
    use_when: card.use_when || [],
    quote: '',
   });
   modal = 'proposalForm';
  } else if (name === 'edit' && proposal) {
   formMode = 'edit';
   formProposalId = proposal.id;
   initProposalForm({
    scope: proposal.scope,
    title: proposal.title,
    body: proposal.body,
    effective_from: proposal.effective_from,
    target: proposal.target,
    use_when: proposal.use_when || [],
    quote: proposal.quote || '',
   });
   modal = 'proposalForm';
  } else if (name === 'publish') {
   publishTargets = opts.items || chosen;
   modal = 'publish';
  } else {
   modal = name;
  }
  await tick();
  dialog?.showModal();
  dialog?.querySelector('input, textarea, select, button')?.focus();
 }

 function close() {
  dialog?.close();
  modal = '';
  tick().then(() => returnFocus?.focus());
 }

 function changed() {
  dirty = true;
  modelFeedback = '';
  modelError = '';
 }

 async function settings(action) {
  if (lock) return;
  lock = true;
  busy = action;
  modelFeedback = '';
  modelError = '';
  try {
   await rpc(action, {
    provider,
    url,
    model,
    key,
    autoCaptureOnOpen: !!data.config?.autoCaptureOnOpen,
   });
   if (action === 'saveConfig') {
    dirty = false;
    await refresh();
    modelFeedback = t.settingsSaved;
   } else {
    modelFeedback = t.connectionOk;
   }
  } catch (e) {
   modelError = e?.message || String(e);
  } finally {
   busy = '';
   lock = false;
  }
 }

 async function toggleAutoCaptureOnOpen() {
  if (autoCaptureSaving || lock) return;
  const nextVal = !autoCaptureOnOpen;
  autoCaptureSaving = true;
  autoCaptureError = '';
  autoCaptureFeedback = '';
  try {
   const saved = await rpc('saveConfig', {
    provider: data.config.provider,
    url: data.config.url,
    model: data.config.model,
    autoCaptureOnOpen: nextVal,
   });
   data = { ...data, config: { ...data.config, ...saved } };
   autoCaptureFeedback = nextVal
    ? savedModelReady
      ? t.autoCaptureEnabledReady
      : t.autoCaptureEnabledPending
    : t.autoCaptureDisabled;
  } catch (e) {
   autoCaptureError = e?.message || String(e);
  } finally {
   autoCaptureSaving = false;
  }
 }

 async function runCaptureScan(source, { dryRun = false } = {}) {
  if (capturing) return;
  if (source === 'review') {
   notice = '';
   error = '';
   reviewCaptureBanner = null;
   if (!dryRun && !savedModelReady) {
    reviewCaptureBanner = {
     tone: 'info',
     text: t.captureMissingKeyReview,
     showSettingsJump: true,
    };
    return;
   }
  } else if (source === 'settings') {
   settingsCaptureBanner = null;
   dryRunPreview = null;
   if (!dryRun && !savedModelReady) {
    settingsCaptureBanner = {
     tone: 'error',
     text: t.captureMissingKeySettings,
    };
    return;
   }
  }

  const l1Only = dryRun && !savedModelReady;
  const selectedWin =
   CAPTURE_WINDOWS.find((w) => w.hours === Number(captureWindowHours)) || CAPTURE_WINDOWS[1];
  const sinceHours = source === 'background' ? 72 : selectedWin.hours;
  const maxSessions = source === 'background' ? 50 : selectedWin.maxSessions;

  capturing = dryRun ? 'dry_run' : source;
  try {
   const res = await rpc('capture', {
    dry_run: dryRun,
    since_hours: sinceHours,
    max_sessions: maxSessions,
    l1_only: l1Only,
   });
   if (!res?.ok) {
    const errMsg = (res?.errors && res.errors[0]) || t.captureFailedDefault;
    if (source === 'review') {
     reviewCaptureBanner = {
      tone: 'error',
      text: errMsg,
      showSettingsJump: isMissingKeyMessage(errMsg),
     };
    } else if (source === 'settings') {
     settingsCaptureBanner = { tone: 'error', text: errMsg };
    }
    return;
   }

   if (dryRun) {
    dryRunPreview = { ...res, l1_only: l1Only };
    const candCount = (res.candidates || []).length;
    settingsCaptureBanner = {
     tone: 'ok',
     text: l1Only
      ? t.captureDryRunL1(res.scanned_sessions || 0, candCount)
      : t.captureDryRunL2(res.scanned_sessions || 0, candCount),
    };
    return;
   }

   await refresh();
   const summaryText =
    source === 'background'
     ? t.captureSummaryBg(res.scanned_sessions || 0, res.created_count || 0, res.deduped_count || 0)
     : t.captureSummaryManual(
        res.scanned_sessions || 0,
        res.created_count || 0,
        res.deduped_count || 0,
        res.skipped_active_sessions || 0
       );

   if (source === 'review') {
    reviewCaptureBanner = { tone: 'ok', text: summaryText };
    if (res.created_count > 0 && data.proposals.length) {
     proposalId = data.proposals[0].id;
    }
   } else if (source === 'settings') {
    settingsCaptureBanner = {
     tone: 'ok',
     text: summaryText,
     showReviewJump: res.created_count > 0,
    };
   } else if (source === 'background' && res.created_count > 0) {
    reviewCaptureBanner = { tone: 'ok', text: summaryText };
   }
  } catch (e) {
   const msg = e?.message || String(e);
   if (source === 'review') {
    reviewCaptureBanner = {
     tone: 'error',
     text: msg,
     showSettingsJump: isMissingKeyMessage(msg),
    };
   } else if (source === 'settings') {
    settingsCaptureBanner = { tone: 'error', text: msg };
   }
  } finally {
   capturing = '';
  }
 }

 async function saveProposalForm() {
  reviewCaptureBanner = null;
  await run('saveProposal', async () => {
   const scope = resolvedFormScope;
   if (!scope) throw Error(t.errors.needScope);
   const payload = {
    scope,
    title: formTitle,
    body: formBody,
    effective_from: formEffectiveFrom,
    target: formTarget,
    use_when: formUseWhen,
    quote: formQuote,
   };
   if (formMode === 'edit') {
    await rpc('editProposal', { id: formProposalId, ...payload });
    notice = t.notices.updated;
   } else {
    const created = await rpc('createProposal', {
     ...payload,
     client: isNative ? 'MemoryS.app' : 'MemoryS Web',
    });
    proposalId = created.id;
    page = 'review';
    location.hash = 'review';
    notice = t.notices.queued;
   }
   close();
   await refresh();
  });
 }

 async function execute(name) {
  await run(name, async () => {
   if (name === 'review') {
    await rpc('reviewProposal', { id: proposal.id, lang });
    notice = t.notices.aiDone;
   }
   if (name === 'ignore') {
    await rpc('ignoreProposal', { id: proposal.id });
    notice = t.notices.ignored;
   }
   if (name === 'publish') {
    const ids = publishTargets.map((x) => x.id);
    const r = await rpc('publish', { ids });
    notice = r.cancelled ? t.notices.cancelled : t.notices.published(r.count, r.revision);
    if (!r.cancelled) {
     selected = selected.filter((id) => !ids.includes(id));
     publishTargets = [];
    }
   }
   if (name === 'archive' && card) {
    const r = await rpc('archiveCard', { id: card.id });
    notice = t.notices.archived(card.title, r.revision);
   }
   close();
   await refresh();
  });
 }

 async function openCardExternal(mode) {
  if (!card?.abs_path) return;
  await run('open', async () => {
   await rpc('openExternal', { path: card.abs_path, mode });
  });
 }

 async function openVaultInFinder() {
  if (!data.vault_path) return;
  await run('openVault', async () => {
   await rpc('openExternal', { path: data.vault_path, mode: 'finder' });
  });
 }

 async function switchVaultViaPicker() {
  await run('switchVault', async () => {
   const res = await rpc('pickDirectory', { prompt: 'Select MemoryS Vault' });
   if (!res?.cancelled && res?.path) {
    const r = await rpc('setVaultPath', { path: res.path });
    await refresh(true);
    notice = t.notices.vaultSwitched(r.vault_path);
   }
  });
 }

 function commitAliasInput() {
  const raw = newAliasInput.trim();
  if (!raw) return false;
  const items = raw
   .split(/[,，\n]+/)
   .map((s) => s.trim())
   .filter(Boolean);
  let added = false;
  let next = [...projAliases];
  for (const item of items) {
   if (!next.includes(item)) {
    next.push(item);
    added = true;
   }
  }
  newAliasInput = '';
  if (added) {
   projAliases = next;
   projectDirty = true;
   projectFeedback = '';
   projectError = '';
  }
  return added;
 }

 function handleAliasKeydown(e) {
  if (e.isComposing || e.keyCode === 229) return;
  if (e.key === 'Enter' || e.key === ',' || e.key === '，') {
   e.preventDefault();
   commitAliasInput();
  } else if (e.key === 'Backspace' && !newAliasInput && projAliases.length) {
   projAliases = projAliases.slice(0, -1);
   projectDirty = true;
   projectFeedback = '';
   projectError = '';
  }
 }

 function removeAlias(target) {
  projAliases = projAliases.filter((x) => x !== target);
  projectDirty = true;
  projectFeedback = '';
  projectError = '';
 }

 function requestProjectSwitch(e) {
  const nextId = e.currentTarget.value;
  if (nextId === activeProjId) return;
  if (hasUnsavedProject) {
   pendingSwitchProjId = nextId;
   e.currentTarget.value = activeProjId;
   return;
  }
  projectFeedback = '';
  projectError = '';
  syncProjectEditor(nextId);
 }

 async function saveProjectConfig(nextProjId = '') {
  if (!activeProjId || lock) return;
  commitAliasInput();
  lock = true;
  busy = 'saveProject';
  projectFeedback = '';
  projectError = '';
  try {
   const r = await rpc('saveProjectMeta', {
    project_id: activeProjId,
    aliases: projAliases,
   });
   projectDirty = false;
   pendingSwitchProjId = '';
   await refresh();
   if (nextProjId) {
    syncProjectEditor(nextProjId);
   }
   projectFeedback = t.aliasesSaved(r.title, r.revision);
  } catch (e) {
   projectError = e?.message || String(e);
  } finally {
   busy = '';
   lock = false;
  }
 }

 function discardAndSwitchProject() {
  const target = pendingSwitchProjId;
  pendingSwitchProjId = '';
  projectFeedback = '';
  projectError = '';
  syncProjectEditor(target);
 }

 function jumpToCard(id) {
  includeHistory = true;
  scopeFilter = '';
  search = '';
  cardId = id;
  mobileDetail = true;
 }

 function shortcuts(e) {
  if ((e.metaKey || e.ctrlKey) && e.key === 'k') {
   e.preventDefault();
   go('library');
   tick().then(() => searchInput?.focus());
  }
 }

 onMount(() => {
  run('load', async () => {
   await refresh(true);
  }).then(() => {
   if (ready && data.config?.autoCaptureOnOpen && savedModelReady && !capturing) {
    runCaptureScan('background', { dryRun: false });
   }
  });
 });
</script>

<svelte:window onkeydown={shortcuts} />

<div class="shell">
 <aside class="rail">
  <div class="brand">
   <svg viewBox="0 0 36 36" width="32" height="32" aria-hidden="true">
    <path fill="#29584b" d="M3 9 14 5v23L3 32zm13-4 8 4v22l-8-4zm10 3 7-3v23l-7 4z" />
   </svg>
   <strong>MemoryS</strong>
  </div>
  <nav aria-label="Main Navigation">
   {#each pageIds as pid}
    {@const Icon = pageIcons[pid]}
    <button
     class:active={page === pid}
     aria-current={page === pid ? 'page' : undefined}
     onclick={() => go(pid)}
    >
     <Icon size={19} />
     <span>{t.nav[pid]}</span>
     {#if pid === 'review' && data.proposals.length}
      <small>{data.proposals.length}</small>
     {/if}
    </button>
   {/each}
  </nav>
  <div class="vault-badge">
   <small>{t.brandSubtitle}</small>
   <span>{t.activeSummary(data.stats.active, data.stats.projects)}</span>
  </div>
 </aside>

 <main>
  <header class="top">
   <span class="crumb">
    <Layers3 size={16} />{t.workspaceCrumb} <ChevronRight size={14} />
    <b>{t.nav[page]}</b>
   </span>
   <div class="top-actions">
    <button class="subtle" onclick={toggleLang} title="Switch Language / 切换语言">
     <Languages size={15} />{lang === 'en' ? '中文' : 'EN'}
    </button>
    <button
     class="subtle"
     disabled={!!busy}
     onclick={() => run('refresh', async () => {
      await refresh();
      notice = t.refreshed;
     })}
    >
     <RefreshCw size={15} class={busy === 'refresh' ? 'spin' : ''} />{t.refresh}
    </button>
   </div>
  </header>

  <section class="surface" class:settings-surface={page === 'settings'}>
   {#if page !== 'settings'}
    <div class="heading">
     <div>
      <h1>{t.nav[page]}</h1>
      <p>{t.desc[page]}</p>
     </div>
     {#if page === 'library'}
      <div class="heading-actions">
       <span class="count"><BookOpen size={15} />{t.countBadge(data.stats.active, data.stats.total)}</span>
       <button class="primary" disabled={!!busy} onclick={() => openModal('create')}>
        <Plus size={16} />{t.newMemory}
       </button>
      </div>
     {:else if page === 'review'}
      <div class="heading-actions">
       <div class="capture-action-group">
        <div class="select-wrap capture-window-wrap">
         <select
          class="capture-window-select"
          aria-label={t.windowSelectAria}
          disabled={!!busy || !!capturing}
          bind:value={captureWindowHours}
         >
          {#each CAPTURE_WINDOWS as win}
           <option value={win.hours}>{t.windows[win.hours]}</option>
          {/each}
         </select>
         <ChevronDown size={13} class="select-arrow" />
        </div>
        <button
         class="outline"
         disabled={!!busy || !!capturing}
         onclick={() => runCaptureScan('review', { dryRun: false })}
        >
         {#if capturing === 'review' || capturing === 'background'}
          <LoaderCircle size={15} class="spin" />{t.scanningBtn}
         {:else}
          <ScanSearch size={15} />{t.scanRecentBtn}
         {/if}
        </button>
       </div>
       <button class="outline" disabled={!!busy} onclick={() => openModal('create')}>
        <Plus size={16} />{t.newDraft}
       </button>
      </div>
     {/if}
    </div>

    {#if error}
     <div class="feedback error" role="alert">
      <AlertCircle size={16} />
      <span>{error}</span>
      <button aria-label="Close" onclick={() => (error = '')}><X size={14} /></button>
     </div>
    {:else if notice}
     <div class="feedback" role="status"><Check size={16} /><span>{notice}</span></div>
    {:else if page === 'review' && reviewCaptureBanner}
     <div
      class="feedback capture-banner"
      class:error={reviewCaptureBanner.tone === 'error'}
      class:info-banner={reviewCaptureBanner.tone === 'info'}
      role={reviewCaptureBanner.tone === 'error' ? 'alert' : 'status'}
     >
      {#if reviewCaptureBanner.tone === 'error'}
       <AlertCircle size={16} />
      {:else if reviewCaptureBanner.tone === 'info'}
       <Info size={16} />
      {:else}
       <Check size={16} />
      {/if}
      <span class="banner-text">{reviewCaptureBanner.text}</span>
      {#if reviewCaptureBanner.showSettingsJump}
       <button type="button" class="link-btn banner-link" onclick={() => go('settings')}>
        {t.jumpSettingsBtn}
        <ArrowRight size={13} />
       </button>
      {/if}
      <button
       type="button"
       class="banner-close"
       aria-label={t.collapseResultBtn}
       onclick={() => (reviewCaptureBanner = null)}
      >
       <X size={14} />
      </button>
     </div>
    {/if}
   {/if}

   {#if page === 'library'}
    <div class="toolbar">
     <label class="search">
      <Search size={17} />
      <input
       aria-label={t.searchPlaceholder}
       placeholder={t.searchPlaceholder}
       bind:this={searchInput}
       bind:value={search}
      />
      <kbd>⌘ K</kbd>
     </label>
     <label class="filter">
      <ListFilter size={15} />
      <select aria-label={t.allScopes} bind:value={scopeFilter}>
       <option value="">{t.allScopes}</option>
       <option value="shared/preferences">{t.scopePreferences}</option>
       <option value="shared/methods">{t.scopeMethods}</option>
       <option value="shared/domain">{t.scopeDomain}</option>
       {#each data.projects as p}
        <option value={p.scope}>{t.scopeProjectPrefix}{p.title}</option>
       {/each}
      </select>
      <ChevronDown size={14} />
     </label>
     <label class="history-toggle">
      <input type="checkbox" bind:checked={includeHistory} />
      <span>{t.includeHistory}</span>
     </label>
    </div>

    <div class="workspace" class:detailOpen={mobileDetail}>
     <div class="index">
      <div class="list-heading">{t.entriesHeading} <span>{cards.length}</span></div>
      <div class="index-list">
       {#each cards as c}
        <button
         class="entry"
         class:current={card?.id === c.id}
         class:muted-entry={c.status !== 'active'}
         onclick={() => {
          cardId = c.id;
          mobileDetail = true;
         }}
        >
         <span class="entry-meta">
          <FileText size={14} />{scopeText(c.scope, c.project)}
          {#if c.status !== 'active'}
           <span class="pill status-{c.status}">{statusText(c.status)}</span>
          {/if}
         </span>
         <b>{c.title}</b>
         <small>{kindText(c.kind)} <i></i> {c.effective_from || '—'}</small>
        </button>
       {:else}
        <p class="inline-empty">
         {ready ? t.noMatchingCards : t.loadingVault}
        </p>
       {/each}
      </div>
     </div>

     <article class="reading">
      <div class="reading-scroll" bind:this={libraryScroll}>
       <button class="back" onclick={() => (mobileDetail = false)}>
        <ArrowLeft size={16} />{t.backToList}
       </button>
       {#if card}
        <div class="doc-meta">
         <span class="type"><FileText size={14} />{kindText(card.kind)}</span>
         <span>{scopeText(card.scope, card.scope_label)}</span>
         <span class="pill status-{card.status}">{statusText(card.status)}</span>
        </div>
        <h2>{card.title}</h2>
        <div class="properties">
         <span>
          <CalendarDays size={15} />
          {t.effectiveRange(card.effective_from, card.effective_until)}
         </span>
         <span><GitCommitHorizontal size={15} />{card.version}</span>
        </div>

        {#if card.use_when?.length}
         <div class="tags-row">
          <Tag size={14} />
          {#each card.use_when as kw}
           <span class="tag-chip">{kw}</span>
          {/each}
         </div>
        {/if}

        <div class="md-body">{@html renderMarkdown(card.body)}</div>

        {#if card.supersedes?.length || card.superseded_by}
         <div class="chain-note">
          {#if card.supersedes?.length}
           <div>
            <b>{t.supersedes}</b>
            {#each card.supersedes as prev}
             <button class="link-btn" onclick={() => jumpToCard(prev)}>{prev}</button>
            {/each}
           </div>
          {/if}
          {#if card.superseded_by}
           <div>
            <b>{t.supersededBy}</b>
            <button class="link-btn" onclick={() => jumpToCard(card.superseded_by)}>
             {card.superseded_by}
            </button>
           </div>
          {/if}
         </div>
        {/if}

        <div class="source-note">
         <div><Quote size={16} /><b>{card.quote ? t.sourceQuote : t.cardLocation}</b></div>
         {#if card.quote}<p>{card.quote}</p>{/if}
         <small>{card.source} · ID: {card.id}</small>
        </div>
       {:else}
        <div class="empty">
         <Search size={26} />
         <h3>{ready ? t.emptyLibraryTitle : t.emptyLibraryLoading}</h3>
         {#if search || scopeFilter || !includeHistory}
          <button
           class="outline"
           onclick={() => {
            search = '';
            scopeFilter = '';
            includeHistory = true;
           }}
          >
           {t.resetFilters}
          </button>
         {/if}
        </div>
       {/if}
      </div>

      {#if card}
       <div class="reading-footer">
        <button class="primary" disabled={!!busy} onclick={() => openModal('revise')}>
         <Pencil size={15} />{t.revise}
        </button>
        {#if card.status === 'active'}
         <button class="outline danger-outline" disabled={!!busy} onclick={() => openModal('archive')}>
          <Archive size={15} />{t.archive}
         </button>
        {/if}
        <button class="outline" disabled={!!busy} onclick={() => openCardExternal('obsidian')}>
         <ExternalLink size={15} />{t.openObsidian}
        </button>
        <button class="subtle" disabled={!!busy} onclick={() => openCardExternal('finder')}>
         <FolderOpen size={15} />{t.revealFile}
        </button>
       </div>
      {/if}
     </article>
    </div>

   {:else if page === 'review'}
    <div class="toolbar review-tools">
     <label class="search">
      <Search size={17} />
      <input
       aria-label={t.reviewSearchPlaceholder}
       placeholder={t.reviewSearchPlaceholder}
       bind:value={reviewSearch}
      />
     </label>
     <div class="review-actions-top">
      <span class="queue-hint">{t.reviewCount(proposals.length, data.proposals.length)}</span>
      <button
       class="primary"
       disabled={!chosen.length || !!busy}
       onclick={() => openModal('publish', { items: chosen })}
      >
       <CheckCheck size={16} />{t.batchPublishBtn(chosen.length)}
      </button>
     </div>
    </div>

    <div class="workspace" class:detailOpen={mobileDetail}>
     <div class="index">
      <div class="list-heading">
       <label>
        <input
         type="checkbox"
         aria-label={t.pendingList}
         disabled={!proposals.length}
         checked={proposals.length > 0 && proposals.every((p) => selected.includes(p.id))}
         onchange={(e) => {
          const visibleIds = proposals.map((p) => p.id);
          selected = e.currentTarget.checked
           ? [...new Set([...selected, ...visibleIds])]
           : selected.filter((id) => !visibleIds.includes(id));
         }}
        />
        {t.pendingList}
       </label>
       <span>{proposals.length}</span>
      </div>
      <div class="index-list">
       {#each proposals as p}
        <div class="check-row" class:current={proposal?.id === p.id}>
         <input
          aria-label={'Select ' + p.title}
          type="checkbox"
          checked={selected.includes(p.id)}
          onchange={() => toggle(p.id)}
         />
         <button
          class="entry"
          onclick={() => {
           proposalId = p.id;
           mobileDetail = true;
          }}
         >
          <span class="entry-meta">{scopeText(p.scope, p.scope_label)} · {p.client || 'Manual'}</span>
          <b>{p.title}</b>
          <small>
           {statusText(p.state)} · {p.effective_from}
           {#if p.target}<i></i>{t.revisionTag}{/if}
           {#if p.opinion}<i></i>{t.checkedTag}{/if}
          </small>
         </button>
        </div>
       {:else}
        <p class="inline-empty">
         {data.proposals.length ? t.noMatchingDraftsInline : t.noPendingInline}
        </p>
       {/each}
      </div>
     </div>

     <article class="reading">
      <div class="reading-scroll" bind:this={reviewScroll}>
       <button class="back" onclick={() => (mobileDetail = false)}>
        <ArrowLeft size={16} />{t.backToList}
       </button>
       {#if proposal}
        <div class="doc-meta">
         <span class="type">{statusText(proposal.state)}</span>
         <span>{scopeText(proposal.scope, proposal.scope_label)}</span>
         <span>{t.effectiveDate} {proposal.effective_from}</span>
         <span class="pill">{proposal.target ? t.revisionPill(proposal.target) : t.newEntryTag}</span>
        </div>
        <h2>{proposal.title}</h2>

        {#if proposal.target || proposal.before}
         <div class="review-section">
          <h3>{t.beforeCardHeading(proposal.target)}</h3>
          <div class="md-body">{@html renderMarkdown(proposal.before || t.beforeBodyEmpty)}</div>
         </div>
        {/if}

        <div class="review-section after">
         <h3>{proposal.target ? t.afterHeading : t.afterBodyOnly}</h3>
         <div class="md-body">{@html renderMarkdown(proposal.body)}</div>
        </div>

        {#if proposal.use_when?.length}
         <div class="review-section">
          <h3>{t.triggersHeading}</h3>
          <div class="tags-row">
           {#each proposal.use_when as kw}
            <span class="tag-chip">{kw}</span>
           {/each}
          </div>
         </div>
        {/if}

        <div class="review-section">
         <h3>{t.aiCheckHeading}</h3>
         {#if proposal.opinion}
          <div class="md-body">{@html renderMarkdown(proposal.opinion)}</div>
         {:else}
          <p class="inline-empty" style="padding:4px 0 0">{t.aiCheckEmpty}</p>
         {/if}
         {#if proposal.reviewer}<small>{t.aiReviewer(proposal.reviewer)}</small>{/if}
        </div>

        <div class="source-note">
         <div><Quote size={15} /><b>{t.sourceNoteHeading}</b></div>
         <p>{proposal.quote || t.noQuote}</p>
         <small>{t.submittedMeta(proposal.client, proposal.date)}</small>
        </div>
       {:else}
        <div class="empty">
         <GitPullRequest size={28} />
         <h3>{data.proposals.length ? t.noMatchingDraftsTitle : t.noPendingTitle}</h3>
         <p>{data.proposals.length ? t.noMatchingDraftsDesc : t.noPendingDesc}</p>
         {#if data.proposals.length}
          <button class="outline" onclick={() => (reviewSearch = '')}>{t.clearFilterBtn}</button>
         {:else}
          <div class="empty-actions">
           <button
            class="primary"
            disabled={!!busy || !!capturing}
            onclick={() => runCaptureScan('review', { dryRun: false })}
           >
            {#if capturing === 'review' || capturing === 'background'}
             <LoaderCircle size={15} class="spin" />{t.scanningBtn}
            {:else}
             <ScanSearch size={15} />{t.scanRecentBtn}
            {/if}
           </button>
           <button class="outline" onclick={() => openModal('create')}>
            <Plus size={16} />{t.createDraftBtn}
           </button>
          </div>
         {/if}
        </div>
       {/if}
      </div>

      {#if proposal}
       <div class="reading-footer">
        <button
         class="primary"
         disabled={!!busy}
         onclick={() => openModal('publish', { items: [proposal] })}
        >
         <Check size={15} />{t.publishSingleBtn}
        </button>
        <button class="outline" disabled={!!busy} onclick={() => openModal('edit')}>
         <Pencil size={15} />{t.editBtn}
        </button>
        <button class="outline" disabled={!!busy} onclick={() => openModal('review')}>
         <Sparkles size={15} />{t.aiCheckBtn}
        </button>
        <button class="subtle" disabled={!!busy} onclick={() => openModal('ignore')}>
         {t.ignoreBtn}
        </button>
       </div>
      {/if}
     </article>
    </div>

   {:else}
    <div class="settings-inner">
     <div class="heading settings-heading">
      <div>
       <h1>{t.nav.settings}</h1>
       <p>{t.desc.settings}</p>
      </div>
      <span class="status-pill {overallClientState}">
       <span class="status-dot" aria-hidden="true"></span>
       {#if overallClientState === 'ready'}
        {t.settingsSummary.allConnected(clientRows.length)}
       {:else if connectedClientCount > 0}
        {t.settingsSummary.partial(connectedClientCount, clientRows.length)}
       {:else if partialClientCount > 0}
        {t.settingsSummary.somePartial}
       {:else}
        {t.settingsSummary.none}
       {/if}
      </span>
     </div>

     {#if error}
      <div class="feedback error" role="alert">
       <AlertCircle size={16} />
       <span>{error}</span>
       <button aria-label="Close" onclick={() => (error = '')}><X size={14} /></button>
      </div>
     {:else if notice}
      <div class="feedback" role="status"><Check size={16} /><span>{notice}</span></div>
     {/if}

     <!-- Section 1: AI Tool Connections -->
     <section class="settings-section" aria-labelledby="clients-heading">
      <div class="section-head">
       <div>
        <h2 id="clients-heading">{t.clientsHeading}</h2>
        <p class="section-sub">{t.clientsDesc}</p>
       </div>
      </div>

      <div class="settings-panel">
       <div class="panel-list">
        {#each clientRows as item}
         <div class="client-row">
          <div class="client-main">
           <span class="client-name">{item.name}</span>
           <div class="cap-list">
            {#if item.supportsHook}
             <span class="cap-chip" class:cap-on={item.hook}>
              {#if item.hook}<Check size={12} />{:else}<X size={12} />{/if}
              {t.capAutoRecall}
             </span>
            {/if}
            <span class="cap-chip" class:cap-on={item.mcp}>
             {#if item.mcp}<Check size={12} />{:else}<X size={12} />{/if}
             {t.capReadWrite}
            </span>
           </div>
          </div>
          <span class="status-pill {item.state}">
           <span class="status-dot" aria-hidden="true"></span>
           {item.state === 'ready'
            ? t.statusConnected
            : item.state === 'partial'
              ? t.statusPartial
              : t.statusNotConnected}
          </span>
         </div>
        {/each}
       </div>

       <div class="panel-footer-strip">
        <details class="tech-details">
         <summary class="tech-summary">
          <span class="summary-left">
           <ChevronRight size={14} class="disclosure-chevron" />
           <span>{t.techDetailsSummary}</span>
          </span>
          <span class="sync-source-text">{t.techDetailsFooter}</span>
         </summary>
         <div class="tech-details-body">
          <dl class="diag-grid">
           {#each clientRows as item}
            <div class="diag-item">
             <dt>{item.name}</dt>
             <dd>
              {t.diagMcp}: {item.mcp ? t.diagReady : t.diagMissing} ·
              {t.diagHook}: {!item.supportsHook ? t.diagNA : item.hook ? t.diagReady : t.diagMissing}
             </dd>
            </div>
           {/each}
          </dl>
          <p class="diag-tip">
           {#each t.connectTip as part}
            {#if typeof part === 'string'}{part}{:else}<code>{part.code}</code>{/if}
           {/each}
          </p>
         </div>
        </details>
       </div>
      </div>
     </section>

     <!-- Section 2: Local Vault -->
     <section class="settings-section" aria-labelledby="vault-heading">
      <div class="section-head">
       <div>
        <h2 id="vault-heading">{t.vaultHeading}</h2>
        <p class="section-sub">{t.vaultDesc}</p>
       </div>
      </div>

      <div class="settings-panel">
       <div class="vault-row">
        <div class="vault-info">
         <div class="vault-stats">
          <strong>{t.vaultActiveCount(data.stats.active)}</strong>
          <span class="dot-sep" aria-hidden="true"></span>
          <span>{t.vaultHistoryCount(data.stats.history)}</span>
          <span class="dot-sep" aria-hidden="true"></span>
          <span>{t.vaultProjectsCount(data.stats.projects)}</span>
         </div>
         <code class="vault-path">{data.vault_path || '—'}</code>
        </div>
        <div class="vault-actions">
         {#if isNative}
          <button type="button" class="outline" disabled={!!busy} onclick={switchVaultViaPicker}>
           {t.switchVault}
          </button>
         {/if}
         <button
          type="button"
          class="outline"
          disabled={!!busy || !data.vault_path}
          onclick={openVaultInFinder}
         >
          <FolderOpen size={15} />{t.openInFinder}
         </button>
        </div>
       </div>
      </div>
     </section>

     <!-- Section 3: AI Assistant Model (Optional) -->
     <section class="settings-section" aria-labelledby="model-heading">
      <div class="section-head">
       <div>
        <div class="section-title-row">
         <h2 id="model-heading">{t.modelHeading}</h2>
         <span class="badge-optional">{t.optionalTag}</span>
        </div>
        <p class="section-sub">{t.modelDesc}</p>
       </div>
       <span class="status-pill {savedModelReady ? 'ready' : 'neutral'}">
        <span class="status-dot" aria-hidden="true"></span>
        {data.hasKey
         ? t.keyStatusSaved
         : isLocalHttpUrl(data.config?.url)
           ? t.keyStatusLocal
           : t.keyStatusMissing}
       </span>
      </div>

      <form
       class="settings-panel"
       onsubmit={(e) => {
        e.preventDefault();
        settings('saveConfig');
       }}
      >
       <div class="form-body">
        <div class="form-grid-2">
         <div class="field">
          <label for="model-provider">{t.providerLabel}</label>
          <input
           id="model-provider"
           required
           maxlength="100"
           autocorrect="off"
           spellcheck="false"
           bind:value={provider}
           oninput={changed}
          />
         </div>
         <div class="field">
          <label for="model-id">{t.modelIdLabel}</label>
          <input
           id="model-id"
           required
           autocorrect="off"
           autocapitalize="off"
           spellcheck="false"
           bind:value={model}
           oninput={changed}
          />
         </div>
        </div>

        <div class="field">
         <label for="model-url">{t.apiUrlLabel}</label>
         <input
          id="model-url"
          required
          type="url"
          placeholder={t.apiUrlPlaceholder}
          autocorrect="off"
          autocapitalize="off"
          spellcheck="false"
          bind:value={url}
          oninput={changed}
         />
         <small class="field-hint">{t.apiUrlHint}</small>
        </div>

        <div class="field">
         <label for="model-key">{t.apiKeyLabel}</label>
         <div class="secret">
          <input
           id="model-key"
           type={showKey ? 'text' : 'password'}
           placeholder={data.hasKey && url === savedUrl ? t.keySavedPlaceholder : t.keyInputPlaceholder}
           bind:value={key}
           oninput={changed}
           autocomplete="off"
           autocorrect="off"
           autocapitalize="off"
           spellcheck="false"
          />
          <button
           type="button"
           aria-label={showKey ? t.hideKeyAria : t.showKeyAria}
           aria-pressed={showKey}
           onclick={() => (showKey = !showKey)}
          >
           {#if showKey}<EyeOff size={16} />{:else}<Eye size={16} />{/if}
          </button>
         </div>
         <small class="field-hint">
          <KeyRound size={13} />
          {isNative ? t.keyStorageNative : t.keyStorageWeb}
         </small>
        </div>
       </div>

       <div class="panel-actions">
        <button class="primary" type="submit" disabled={!!busy}>
         {busy === 'saveConfig' ? t.saving : t.saveSettings}
        </button>
        <button class="outline" type="button" disabled={!!busy} onclick={() => settings('test')}>
         <Plug size={15} />{busy === 'test' ? t.testing : t.testConnection}
        </button>
        {#if modelError}
         <span class="inline-feedback is-error" role="alert">
          <AlertCircle size={15} /><span>{modelError}</span>
         </span>
        {:else if modelFeedback}
         <span class="inline-feedback is-ok" role="status">
          <Check size={15} /><span>{modelFeedback}</span>
         </span>
        {:else if dirty}
         <span class="dirty-hint">{t.unsavedHint}</span>
        {/if}
       </div>
      </form>
     </section>

     <!-- Section 4: Auto-Capture Pending Review -->
     <section class="settings-section" aria-labelledby="autocapture-heading">
      <div class="section-head">
       <div>
        <h2 id="autocapture-heading">{t.captureHeading}</h2>
        <p class="section-sub">{t.captureDesc}</p>
       </div>
      </div>

      <div class="settings-panel">
       <div class="capture-row capture-toggle-row">
        <div class="capture-row-copy">
         <span id="auto-capture-toggle-label" class="capture-row-title">{t.autoCaptureToggleTitle}</span>
         <small class="field-hint">{t.autoCaptureToggleHint}</small>
         {#if autoCaptureError}
          <span class="inline-feedback is-error capture-inline-note" role="alert">
           <AlertCircle size={14} /><span>{autoCaptureError}</span>
          </span>
         {:else if autoCaptureFeedback}
          <span class="inline-feedback is-ok capture-inline-note" role="status">
           <Check size={14} /><span>{autoCaptureFeedback}</span>
          </span>
         {/if}
        </div>
        <button
         type="button"
         role="switch"
         aria-checked={autoCaptureOnOpen}
         aria-labelledby="auto-capture-toggle-label"
         class="mac-switch"
         class:on={autoCaptureOnOpen}
         disabled={autoCaptureSaving || !!busy}
         onclick={toggleAutoCaptureOnOpen}
        >
         <span class="mac-switch-thumb" aria-hidden="true"></span>
        </button>
       </div>

       <div class="capture-row capture-status-row">
        <div class="capture-status-info">
         <div class="capture-status-primary">
          <Clock size={14} />
          {#if data.captureStatus?.last_run_at}
           <span>{t.lastScanLabel(formatCaptureTime(data.captureStatus.last_run_at))}</span>
           <span class="dot-sep" aria-hidden="true"></span>
           <span>{t.trackedSessionsLabel(data.captureStatus.tracked_sessions)}</span>
           {#if data.captureStatus.auto_created_pending > 0}
            <span class="dot-sep" aria-hidden="true"></span>
            <span>{t.autoPendingLabel(data.captureStatus.auto_created_pending)}</span>
           {/if}
          {:else}
           <span>{t.neverScanned}</span>
           {#if data.captureStatus?.tracked_sessions > 0}
            <span class="dot-sep" aria-hidden="true"></span>
            <span>{t.trackedSessionsLabel(data.captureStatus.tracked_sessions)}</span>
           {/if}
          {/if}
         </div>
         {#if data.captureStatus?.last_summary}
          <small class="capture-status-sub">
           {t.lastScanSub(
            data.captureStatus.last_summary.scanned_sessions || 0,
            data.captureStatus.last_summary.created_count || 0,
            data.captureStatus.last_summary.deduped_count || 0
           )}
          </small>
         {/if}
        </div>

        <div class="capture-status-actions">
         <div class="select-wrap capture-window-wrap">
          <select
           class="capture-window-select"
           aria-label={t.windowSelectAria}
           disabled={!!capturing}
           bind:value={captureWindowHours}
          >
           {#each CAPTURE_WINDOWS as win}
            <option value={win.hours}>{t.windows[win.hours]}</option>
           {/each}
          </select>
          <ChevronDown size={13} class="select-arrow" />
         </div>
         <button
          type="button"
          class="outline"
          disabled={!!capturing}
          onclick={() => runCaptureScan('settings', { dryRun: false })}
         >
          {#if capturing === 'settings' || capturing === 'background'}
           <LoaderCircle size={15} class="spin" />{t.scanningBtn}
          {:else}
           <ScanSearch size={15} />{t.scanNowBtn}
          {/if}
         </button>
         <button
          type="button"
          class="subtle"
          disabled={!!capturing}
          onclick={() => runCaptureScan('settings', { dryRun: true })}
         >
          {#if capturing === 'dry_run'}
           <LoaderCircle size={15} class="spin" />{t.previewingBtn}
          {:else}
           {t.dryRunBtn}
          {/if}
         </button>
        </div>
       </div>

       {#if settingsCaptureBanner || dryRunPreview}
        <div class="capture-result-strip">
         {#if settingsCaptureBanner}
          <div class="capture-result-head">
           <span
            class="inline-feedback"
            class:is-ok={settingsCaptureBanner.tone === 'ok'}
            class:is-error={settingsCaptureBanner.tone === 'error'}
            role={settingsCaptureBanner.tone === 'error' ? 'alert' : 'status'}
           >
            {#if settingsCaptureBanner.tone === 'error'}
             <AlertCircle size={15} />
            {:else}
             <Check size={15} />
            {/if}
            <span>{settingsCaptureBanner.text}</span>
           </span>
           <div class="capture-result-controls">
            {#if settingsCaptureBanner.showReviewJump}
             <button type="button" class="link-btn" onclick={() => go('review')}>
              {t.jumpReviewBtn}
              <ArrowRight size={13} />
             </button>
            {/if}
            <button
             type="button"
             class="subtle btn-sm"
             aria-label={t.collapseResultBtn}
             onclick={() => {
              settingsCaptureBanner = null;
              dryRunPreview = null;
             }}
            >
             <X size={14} />{t.collapseResultBtn}
            </button>
           </div>
          </div>
         {/if}

         {#if dryRunPreview}
          {#if dryRunPreview.candidates?.length}
           <div class="preview-list">
            {#each dryRunPreview.candidates as item}
             <div class="preview-item">
              <div class="preview-item-meta">
               <span class="preview-client">{clientDisplayName(item.client)}</span>
               <span class="preview-scope">{scopeText(item.scope, item.scope)}</span>
               {#if item.confidence > 0}
                <span class="preview-conf">{Math.round(item.confidence * 100)}%</span>
               {/if}
               <span class="pill preview-status">
                {t.previewStatus[item.status] || item.status}
               </span>
              </div>
              <div class="preview-item-title">{item.title}</div>
              {#if item.quote}
               <div class="preview-item-quote">“{item.quote}”</div>
              {/if}
             </div>
            {/each}
           </div>
          {:else}
           <p class="preview-empty">{t.capturePreviewEmpty}</p>
          {/if}
         {/if}
        </div>
       {/if}
      </div>
     </section>

     <!-- Section 5: Collapsed Advanced Settings (Project Aliases Only — Zero Local Dir Setup) -->
     <section class="settings-section">
      <details class="settings-panel advanced-panel">
       <summary class="advanced-summary">
        <span class="summary-title-group">
         <ChevronRight size={16} class="disclosure-chevron" />
         <strong>{t.advancedSummaryTitle}</strong>
        </span>
        <span class="summary-meta">{t.advancedSummaryMeta(data.projects.length)}</span>
       </summary>

       <div class="advanced-body">
        <div class="info-callout">
         <Info size={16} />
         <span>{t.advancedCallout}</span>
        </div>

        {#if data.projects.length}
         <div class="project-selector-row">
          <div class="field field-compact">
           <label for="project-select">{t.selectProject}</label>
           <div class="select-wrap">
            <select id="project-select" value={activeProjId} onchange={requestProjectSwitch}>
             {#each data.projects as p}
              <option value={p.project_id}>{p.title}</option>
             {/each}
            </select>
            <ChevronDown size={14} class="select-arrow" />
           </div>
          </div>
          <span class="project-meta-count">{t.aliasCountMeta(projAliases.length)}</span>
         </div>

         {#if pendingSwitchProjId}
          <div class="switch-guard" role="alert">
           <span class="switch-guard-text">{t.switchGuardMsg(activeProjectObj?.title || '')}</span>
           <div class="switch-guard-actions">
            <button
             type="button"
             class="primary btn-sm"
             disabled={!!busy}
             onclick={() => saveProjectConfig(pendingSwitchProjId)}
            >
             {t.switchSaveBtn}
            </button>
            <button
             type="button"
             class="outline btn-sm"
             disabled={!!busy}
             onclick={discardAndSwitchProject}
            >
             {t.switchDiscardBtn}
            </button>
            <button
             type="button"
             class="subtle btn-sm"
             disabled={!!busy}
             onclick={() => (pendingSwitchProjId = '')}
            >
             {t.cancel}
            </button>
           </div>
          </div>
         {/if}

         <div class="field">
          <label for="alias-input">{t.aliasesLabel}</label>
          <small class="field-hint">{t.aliasesHint(activeProjectObj?.title || '')}</small>
          <!-- svelte-ignore a11y_no_static_element_interactions -->
          <div
           class="chip-box"
           onmousedown={(e) => {
            if (e.target === e.currentTarget) {
             e.preventDefault();
             aliasInputEl?.focus();
            }
           }}
          >
           {#each projAliases as alias}
            <span class="alias-chip">
             <span>{alias}</span>
             <button
              type="button"
              class="chip-remove"
              aria-label={t.removeAliasAria(alias)}
              onclick={() => removeAlias(alias)}
             >
              <X size={12} />
             </button>
            </span>
           {/each}
           <input
            id="alias-input"
            bind:this={aliasInputEl}
            class="chip-input"
            placeholder={t.aliasesPlaceholder}
            bind:value={newAliasInput}
            oninput={() => {
             projectFeedback = '';
             projectError = '';
            }}
            onkeydown={handleAliasKeydown}
            autocorrect="off"
            spellcheck="false"
           />
          </div>
         </div>

         <div class="panel-actions">
          <button class="primary" type="button" disabled={!!busy} onclick={() => saveProjectConfig()}>
           {busy === 'saveProject' ? t.saving : t.saveAliasesBtn}
          </button>
          {#if projectError}
           <span class="inline-feedback is-error" role="alert">
            <AlertCircle size={15} /><span>{projectError}</span>
           </span>
          {:else if projectFeedback}
           <span class="inline-feedback is-ok" role="status">
            <Check size={15} /><span>{projectFeedback}</span>
           </span>
          {:else if hasUnsavedProject}
           <span class="dirty-hint">{t.unsavedHint}</span>
          {/if}
         </div>
        {:else}
         <p class="inline-empty" style="padding:0 0 18px">{t.noProjectsEmpty}</p>
        {/if}
       </div>
      </details>
     </section>
    </div>
   {/if}
  </section>
 </main>
</div>

{#if modal}
 <dialog
  class:wide={modal === 'proposalForm'}
  bind:this={dialog}
  oncancel={(e) => { if (busy) e.preventDefault(); else close(); }}
 >
  <div class="dialog-head">
   <h2>
    {modal === 'proposalForm'
     ? formMode === 'edit'
       ? t.modalTitle.edit
       : t.modalTitle.create
     : t.modalTitle[modal]}
   </h2>
   <button aria-label="Close" disabled={!!busy} onclick={close}><X size={18} /></button>
  </div>

  {#if modal === 'proposalForm'}
   <label>
    {t.formScope}
    <select bind:value={formScopeType} onchange={() => (formTarget = '')}>
     <option value="shared/preferences">{t.scopeOptPref}</option>
     <option value="existing_project">{t.scopeOptExisting}</option>
     <option value="new_project">{t.scopeOptNew}</option>
     <option value="shared/methods">{t.scopeOptMethod}</option>
     <option value="shared/domain">{t.scopeOptDomain}</option>
    </select>
   </label>

   {#if formScopeType === 'existing_project'}
    <label>
     {t.selectProject}
     <select bind:value={formExistingProject} onchange={() => (formTarget = '')}>
      {#each data.projects as p}
       <option value={p.scope}>{p.title}</option>
      {/each}
     </select>
    </label>
   {:else if formScopeType === 'new_project'}
    <label>
     {t.newProjectName}
     <input placeholder={t.newProjectPlaceholder} bind:value={formNewProject} />
    </label>
   {/if}

   <label>
    {t.titleLabel}
    <input placeholder={t.titlePlaceholder} maxlength="120" bind:value={formTitle} />
   </label>

   <label>
    {t.bodyLabel}
    <textarea rows="10" placeholder={t.bodyPlaceholder} maxlength="8000" bind:value={formBody}></textarea>
   </label>

   <div class="form-row-2">
    <label>
     {t.effectiveFromLabel}
     <input type="date" bind:value={formEffectiveFrom} />
    </label>
    <label>
     {t.supersedesSelectLabel}
     <select bind:value={formTarget}>
      <option value="">{t.noSupersede}</option>
      {#each targetCandidates as c}
       <option value={c.id}>{c.title} ({c.effective_from})</option>
      {/each}
     </select>
    </label>
   </div>

   <label>
    {t.triggersLabel}
    <input placeholder={t.triggersPlaceholder} bind:value={formUseWhen} />
   </label>

   <label>
    {t.quoteLabel}
    <textarea rows="2" placeholder={t.quotePlaceholder} bind:value={formQuote}></textarea>
   </label>

   <div class="actions">
    <button
     class="primary"
     disabled={!!busy || !formTitle.trim() || !formBody.trim() || !resolvedFormScope}
     onclick={saveProposalForm}
    >
     {formMode === 'edit' ? t.saveChanges : t.queueProposal}
    </button>
    <button class="subtle" disabled={!!busy} onclick={close}>{t.cancel}</button>
   </div>

  {:else if modal === 'review' && proposal}
   <p>{t.aiReviewConfirm(data.config.provider, data.config.model)}</p>
   <small>{data.config.url}</small>
   <blockquote>{proposal.body}</blockquote>
   <div class="actions">
    <button class="primary" disabled={!!busy} onclick={() => execute('review')}>
     {busy ? t.checking : t.runAiCheck}
    </button>
    <button class="subtle" disabled={!!busy} onclick={close}>{t.cancel}</button>
   </div>

  {:else if modal === 'publish'}
   <p>{t.publishConfirmText(publishTargets.length)}</p>
   <ul>
    {#each publishTargets as p}
     <li>{p.title} ({scopeText(p.scope, p.scope_label)})</li>
    {/each}
   </ul>
   <div class="actions">
    <button class="primary" disabled={!!busy || !publishTargets.length} onclick={() => execute('publish')}>
     {t.confirmPublish}
    </button>
    <button class="subtle" disabled={!!busy} onclick={close}>{t.cancel}</button>
   </div>

  {:else if modal === 'ignore'}
   <p>{t.ignoreConfirmText}</p>
   <div class="actions">
    <button class="outline" disabled={!!busy} onclick={() => execute('ignore')}>{t.confirmIgnore}</button>
    <button class="subtle" disabled={!!busy} onclick={close}>{t.cancel}</button>
   </div>

  {:else if modal === 'archive' && card}
   <p>{t.archiveConfirmText(card.title)}</p>
   <div class="actions">
    <button class="primary danger-btn" disabled={!!busy} onclick={() => execute('archive')}>
     {t.confirmArchive}
    </button>
    <button class="subtle" disabled={!!busy} onclick={close}>{t.cancel}</button>
   </div>
  {/if}

  {#if error}<p class="feedback error" role="alert">{error}</p>{/if}
 </dialog>
{/if}
