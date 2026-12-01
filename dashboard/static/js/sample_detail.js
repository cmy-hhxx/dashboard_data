/* 样本详情：具体数据页与版本对比页共用的 pane-out 面板。

   全部状态都在 createSampleDetail 的闭包里，所以同一页可以挂多份详情（compare 的左右两栏）。
   samples 用 prefix=""，保持 #shead/#sbody 等原 id；compare 用 "b"/"a" 前缀，避免重复 id。
   面板内容、事件、证据跳转、三列对齐全部沿用 samples.js 原来的实现。 */
import { $, $$, esc, fmt, compact, SEV, sevColor, KIND, getJSON, REDUCED, uiScale } from "./core.js";
import { renderContent, segment } from "./render.js";
import { patternOf } from "./taxonomy.js";
import { threadFlow } from "./particles.js";

const params = () => new URLSearchParams(location.search);
const FOLD_OPEN = new Set(["user", "answer"]);
const TABS_PER_PAGE = 20;
// 单轮独立评测且轮次超过该阈值时启用按轮懒加载：避免 400+ 轮会话首屏并发拉几百个 JSON。
const LAZY_ROUND_THRESHOLD = 12;
const DETAIL_CACHE_LIMIT = 128;

/* 长消息块分页：后端保留完整文本，前端按字符窗口（就近贴合换行）分页，不再省略中间内容。 */
const BLOCK_PAGE_LIMIT = {
  user: 4000,
  context: 4000,
  answer: 14000,
  system: 2400,
  llm: 3200,
  think: 3200,
  call: 3200,
  result: 3200,
  other: 3200,
};

const CTX_SECTION_LABEL = {
  "context:attachments": "附件与 URL",
  "context:attachments_empty": "附件与 URL（本轮无附件）",
  "context:internal": "内部上下文",
  "context:planning": "多轮规划提示",
  context: "注入上下文",
};

export function isContextBlock(b) {
  const lab = typeof b === "string" ? b : b?.l;
  return typeof lab === "string" && (lab === "context" || lab.startsWith("context:"));
}

export function splitUserBlocks(blocks = []) {
  const main = [];
  const context = [];
  (blocks || []).forEach((b, bi) => {
    if (isContextBlock(b)) context.push({ b, bi });
    else main.push({ b, bi });
  });
  return { main, context };
}

export function contextMeta(ctxEntries = []) {
  let totalChars = 0;
  let hasAttachments = false;
  const sections = (ctxEntries || []).map(({ b, bi }) => {
    const text = (b.x || []).map((x) => (typeof x === "string" ? x : "")).join("");
    const chars = b.n || text.length;
    totalChars += chars;
    if (b.l === "context:attachments") hasAttachments = true;
    return {
      b,
      bi,
      label: CTX_SECTION_LABEL[b.l] || "注入上下文",
      empty: b.l === "context:attachments_empty",
      chars,
    };
  });
  return { totalChars, hasAttachments, sections };
}

export function blockPageLimit(kind, label = "") {
  if (label === "think") return BLOCK_PAGE_LIMIT.think;
  if (isContextBlock(label)) return BLOCK_PAGE_LIMIT.context;
  return BLOCK_PAGE_LIMIT[kind] || 3200;
}

export function splitBlockPages(text, pageSize = 3200) {
  const s = String(text ?? "");
  const n = s.length;
  if (!n) return [];
  const size = Math.max(200, Number(pageSize) || 3200);
  const absorb = Math.round(size * 1.2);
  if (n <= absorb) return [{ start: 0, end: n, text: s }];
  const pages = [];
  let start = 0;
  const backWindow = Math.min(320, Math.floor(size * 0.2));
  const minCut = Math.floor(size * 0.5);
  while (start < n) {
    if (n - start <= absorb) {
      pages.push({ start, end: n, text: s.slice(start) });
      break;
    }
    let end = start + size;
    const nlBack = s.lastIndexOf("\n", end);
    if (nlBack >= start + minCut && end - nlBack <= backWindow) {
      end = nlBack + 1;
    } else {
      const nlFwd = s.indexOf("\n", end);
      if (nlFwd >= 0 && nlFwd - end <= 180) {
        end = nlFwd + 1;
      } else if (end < n) {
        const code = s.charCodeAt(end - 1);
        if (code >= 0xd800 && code <= 0xdbff) end += 1;
      }
    }
    if (end <= start) end = Math.min(n, start + size);
    pages.push({ start, end, text: s.slice(start, end) });
    start = end;
  }
  return pages;
}

export function pageIndexForOffset(pages, offset) {
  if (!Array.isArray(pages) || !pages.length) return 0;
  const pos = Number(offset) || 0;
  for (let i = 0; i < pages.length; i += 1) {
    if (pos < pages[i].end) return i;
  }
  return pages.length - 1;
}

export function pageWindow(current, total) {
  const n = Math.max(1, Number(total) || 1);
  const cur = Math.max(0, Math.min(n - 1, Number(current) || 0));
  if (n <= 7) return Array.from({ length: n }, (_, i) => i);
  const keep = new Set([0, n - 1, cur]);
  if (cur > 0) keep.add(cur - 1);
  if (cur < n - 1) keep.add(cur + 1);
  if (cur <= 2) { keep.add(1); keep.add(2); keep.add(3); }
  if (cur >= n - 3) { keep.add(n - 2); keep.add(n - 3); keep.add(n - 4); }
  const sorted = [...keep].filter((p) => p >= 0 && p < n).sort((a, b) => a - b);
  const out = [];
  for (let i = 0; i < sorted.length; i += 1) {
    if (i > 0 && sorted[i] - sorted[i - 1] > 1) out.push("…");
    out.push(sorted[i]);
  }
  return out;
}

/* 用户类型：构建时按 dashboard/user_rules.py 的规则写进样本行的 ut（real / test / internal / unknown），
   流失是独立标记 ul（流失目录或流失 uid 名单）。 */
export const USER_TYPES = [["real", "真实用户"], ["test", "测试用户"], ["internal", "内部用户"], ["unknown", "未知"]];
export const USER_TYPE_NAME = Object.fromEntries(USER_TYPES);
export const USER_TYPE_SHORT = { real: "真实", test: "测试", internal: "内部", unknown: "未知" };
export const utOf = (r) => (r && USER_TYPE_SHORT[r.ut] ? r.ut : "unknown");
export const isLostRow = (r) => !!(r && (r.ul || r.sp === "lost"));

/* section.pane.pane-out.pane-sticky 的内容；prefix 只影响 id，不影响样式。 */
export function detailPaneHTML(prefix = "", withThreads = true) {
  return `<div class="pane-scroll" id="${prefix}sbody" tabindex="0" aria-label="样本详情">
        <div id="${prefix}shead"></div>
        <div class="anatomy" id="${prefix}sanatomy">
          <div class="traj" id="${prefix}sout"></div>
          <div class="timeline" id="${prefix}stl"></div>
          ${withThreads ? `<div class="threads"><svg aria-hidden="true"></svg></div>` : ""}
          <div class="aprobs" id="${prefix}sattr"></div>
        </div>
      </div>`;
}

export function flash(el, scroll) {
  if (!el) return;
  if (scroll) el.scrollIntoView({ block: "nearest", behavior: REDUCED ? "auto" : "smooth" });
  el.classList.remove("flash");
  void el.offsetWidth;
  el.classList.add("flash");
}

function wireCmapPan(host) {
  let drag = null;
  let suppress = false;
  host.addEventListener("pointerdown", (e) => {
    if (e.pointerType !== "mouse" || e.button !== 0) return;
    const c = e.target.closest(".cmap");
    if (!c || c.scrollWidth <= c.clientWidth + 1) return;
    drag = { c, x: e.clientX, left: c.scrollLeft, moved: false, id: e.pointerId };
    c.setPointerCapture(e.pointerId);
    c.classList.add("is-dragging");
  });
  host.addEventListener("pointermove", (e) => {
    if (!drag) return;
    const dx = e.clientX - drag.x;
    if (Math.abs(dx) > 3) drag.moved = true;
    drag.c.scrollLeft = drag.left - dx;
  });
  const end = () => {
    if (!drag) return;
    const d = drag;
    drag = null;
    d.c.classList.remove("is-dragging");
    try { d.c.releasePointerCapture(d.id); } catch (e) {}
    if (d.moved) {
      suppress = true;
      setTimeout(() => { suppress = false; }, 0);
    }
  };
  host.addEventListener("pointerup", end);
  host.addEventListener("pointercancel", end);
  host.addEventListener("click", (e) => {
    if (!suppress) return;
    e.stopPropagation();
    e.preventDefault();
  }, true);
}

const FLIP_ICON = `<svg class="hr-flip-svg" viewBox="0 0 16 16" width="12" height="12" fill="none" aria-hidden="true"><path d="M3 5.5h8.5M9.5 3.5 11.5 5.5 9.5 7.5M13 10.5H4.5M6.5 8.5 4.5 10.5 6.5 12.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>`;

export function isLongFoldText(text, maxChars = 240, maxLines = 4) {
  const s = String(text ?? "").trim();
  if (!s) return false;
  if (s.length > maxChars) return true;
  if (s.split(/\r?\n/).length > maxLines) return true;
  return false;
}

export function canFlipHumanRead(D, roundIdx = 0, sessionView = false) {
  const ro = D?.raw_overlay;
  if (!ro || typeof ro !== "object") return false;
  const hasPayload = Boolean(
    ro.summary
    || (ro.turns && Object.keys(ro.turns).length)
    || (ro.problems && Object.keys(ro.problems).length)
    || (ro.compact && Object.keys(ro.compact).length),
  );
  if (!hasPayload) return false;
  if (sessionView) return Boolean(D.human_read);
  const r = D.rounds?.[roundIdx];
  return r ? Boolean(r.hr) : Boolean(D.human_read);
}

export function effectiveDetail(D, showRaw = false) {
  if (!showRaw || !D || !D.raw_overlay || typeof D.raw_overlay !== "object") return D;
  if (D._rawView) return D._rawView;
  const ro = D.raw_overlay;
  const attr = D.attribution || { turns: [], problems: [] };
  const rawTurnsMap = ro.turns || {};
  const rawProbsMap = ro.problems || {};
  const nextAttr = {
    ...attr,
    summary: ro.summary != null ? ro.summary : attr.summary,
    turns: (attr.turns || []).map((t, idx) => (
      rawTurnsMap[String(idx)] != null ? { ...t, summary: rawTurnsMap[String(idx)] } : t
    )),
    problems: (attr.problems || []).map((p, idx) => {
      const patch = rawProbsMap[String(p?.id ?? idx)] || rawProbsMap[String(idx)];
      return patch ? { ...p, ...patch } : p;
    }),
  };
  let nextCompact = D.compact;
  const rawCompMap = ro.compact || {};
  if (D.compact?.turns?.length && Object.keys(rawCompMap).length) {
    nextCompact = {
      ...D.compact,
      turns: D.compact.turns.map((ct, tidx) => {
        const tPatch = rawCompMap[String(tidx)];
        if (!tPatch) return ct;
        const copy = { ...ct };
        for (const [k, idxMap] of Object.entries(tPatch)) {
          if (!Array.isArray(ct[k]) || !idxMap) continue;
          copy[k] = ct[k].map((it, idx) => (
            idxMap[String(idx)] != null ? { ...it, c: idxMap[String(idx)] } : it
          ));
        }
        return copy;
      }),
    };
  }
  const view = { ...D, attribution: nextAttr, compact: nextCompact };
  D._rawView = view;
  return view;
}

export function humanReadPillHTML({ humanRead = false, canFlip = false, showRaw = false, showTag = true } = {}) {
  if (!showTag) return "";
  if (canFlip) {
    const mode = showRaw ? "raw" : "human_read";
    const cls = showRaw ? "is-raw" : "is-hr";
    const tip = showRaw
      ? "当前显示 raw 原文，点击切换回 human_read"
      : "当前显示 human_read 译文，点击翻转为 raw 原文";
    return `<button type="button" class="hr-flip-btn ${cls}" data-act="toggle-hr" aria-pressed="${showRaw}" title="${esc(tip)}"><span class="hr-flip-ico" aria-hidden="true">${FLIP_ICON}</span><span class="hr-flip-lab">${mode}</span></button>`;
  }
  const cls = humanRead ? "is-hr" : "is-raw";
  const label = humanRead ? "human_read" : "raw";
  return `<span class="hr-flip-btn is-static ${cls}"><span class="hr-flip-lab">${label}</span></span>`;
}

export async function copyText(text) {
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch (e) {}
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.top = "0";
    ta.style.left = "-9999px";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    ta.setSelectionRange(0, text.length);
    const ok = document.execCommand("copy");
    ta.remove();
    return ok;
  } catch (e) {
    return false;
  }
}

const clone = (value) => JSON.parse(JSON.stringify(value));
/* 头部只放能唯一标识这条记录的 ID：case 含义不清已移除；一轮会话只有一个
   trace id，取当前轮；它和 session id 相同时（问财 b_* 等源数据如此）不再重复显示。 */
export function detailIds(D, traceIndex = 0) {
  const session = String(D?.ids?.session || "");
  const round = (D?.rounds || []).find((r) => r.trace === traceIndex);
  const trace = String(D?.input?.traces?.[traceIndex]?.trace_id || round?.tid || D?.ids?.trace || "");
  return [["会话 ID", session], ["Trace ID", trace]]
    .filter(([k, v]) => v && !(k === "Trace ID" && v === session));
}

const traceSet = (d) => new Set((d.attribution?.turns || []).map((t) => t.trace_id).filter(Boolean));
const roundCount = (d) => Math.max(d.input?.traces?.length || 0, d.attribution?.turns?.length || 0, d.compact?.turns?.length || 0, 1);

/* If a full-session detail and a per-trace detail overlap, keep the one that contains
   the other's trace ids. Disjoint per-trace evaluations are all kept. */
export function dropSubsetParts(parts) {
  const meta = parts.map((part) => ({ part, ids: traceSet(part.detail) }));
  return meta
    .filter((a, i) =>
      !meta.some((b, j) => {
        if (i === j || !a.ids.size || !b.ids.size) return false;
        if (![...a.ids].every((id) => b.ids.has(id))) return false;
        if (b.ids.size > a.ids.size) return true;
        if (b.ids.size === a.ids.size) {
          if (b.part.detail.evidence.length > a.part.detail.evidence.length) return true;
          if (b.part.detail.evidence.length === a.part.detail.evidence.length && j < i) return true;
        }
        return false;
      }),
    )
    .map((x) => x.part);
}

function withRounds(part) {
  const d = part.detail;
  const n = roundCount(d);
  const lastTrace = Math.max(0, (d.input?.traces?.length || 1) - 1);
  d.rounds = Array.from({ length: n }, (_, i) => ({
    slug: part.slug,
    trace: Math.min(i, lastTrace),
    turn: i,
    compact: i,
    tid: d.attribution?.turns?.[i]?.trace_id || "",
    hr: Boolean(d.human_read),
  }));
  return d;
}

export function mergeSessionDetails(parts, session, product) {
  const D = {
    session: true,
    product,
    split: session.sp,
    model: session.m,
    date: session.d,
    question: session.q,
    question_zh: parts[0].detail.question_zh,
    lang: parts[0].detail.lang,
    human_read: parts.some((p) => Boolean(p.detail?.human_read)),
    ids: { session: session.sid, trace: "" },
    session_meta: { ...(parts[parts.length - 1].detail.session_meta || {}) },
    meta: { ...(parts[parts.length - 1].detail.meta || {}) },
    input: { traces: [], missing: false },
    attribution: { summary: "", turns: [], problems: [], session_problems: [] },
    compact: { overview: [], turns: [] },
    evidence: [],
    rounds: [],
  };
  const mergedRaw = { turns: {}, problems: {}, compact: {} };
  let mergedRawSummary = null;
  for (const part of parts) {
    const d = part.detail;
    const traces = d.input?.traces || [];
    const turns = d.attribution?.turns || [];
    const compacts = d.compact?.turns || [];
    const baseEv = D.evidence.length;
    const baseProb = D.attribution.problems.length;
    const startTrace = D.input.traces.length;
    const startTurn = D.attribution.turns.length;
    const startCompact = D.compact.turns.length;
    const n = Math.max(traces.length, turns.length, compacts.length);
    for (let i = 0; i < n; i++) {
      const round = D.rounds.length;
      const trace = traces[i] ? clone(traces[i]) : { messages: [] };
      (trace.messages || []).forEach((m) => {
        if (m.ev) m.ev = m.ev.map((id) => id + baseEv);
      });
      D.input.traces.push(trace);

      const turn = turns[i];
      if (turn) {
        const copy = clone(turn);
        copy.problems = (copy.problems || []).map((id) => id + baseProb);
        D.attribution.turns.push(copy);
      }

      const compactTurn = compacts[i];
      if (compactTurn) {
        const copy = clone(compactTurn);
        ["plans", "reasoning", "execution", "reflections", "tool_errors", "key_data", "artifacts"].forEach((key) => {
          (copy[key] || []).forEach((step) => {
            if (step.ev) step.ev = step.ev.map((id) => id + baseEv);
          });
        });
        (copy.components || []).forEach((step) => {
          if (step.ev) step.ev = step.ev.map((id) => id + baseEv);
        });
        copy.turn = round;
        D.compact.turns.push(copy);
      }

      D.rounds.push({
        slug: part.slug, trace: startTrace + i,
        turn: D.attribution.turns.length - 1,
        compact: D.compact.turns.length - 1,
        tid: turn?.trace_id || "",
        hr: Boolean(d.human_read),
      });
    }

    (d.attribution?.problems || []).forEach((problem, localId) => {
      const copy = clone(problem);
      copy.origin = { slug: part.slug, id: problem.id ?? localId };
      copy.id = D.attribution.problems.length;
      copy.ev = (copy.ev || []).map((id) => id + baseEv);
      D.attribution.problems.push(copy);
    });
    (d.evidence || []).forEach((ev) => {
      const copy = clone(ev);
      if (typeof copy.t === "number") copy.t += startTrace;
      D.evidence.push(copy);
    });
    (d.attribution?.session_problems || []).forEach((id) => D.attribution.session_problems.push(id + baseProb));
    (d.compact?.overview || []).forEach((line) => {
      if (!D.compact.overview.includes(line)) D.compact.overview.push(line);
    });
    if (!D.attribution.summary && d.attribution?.summary) {
      D.attribution.summary = d.attribution.summary;
      if (d.raw_overlay?.summary != null) mergedRawSummary = d.raw_overlay.summary;
    }
    if (d.raw_overlay && typeof d.raw_overlay === "object") {
      for (const [k, v] of Object.entries(d.raw_overlay.turns || {})) {
        const idx = Number(k);
        if (Number.isFinite(idx)) mergedRaw.turns[String(startTurn + idx)] = v;
      }
      for (const [k, v] of Object.entries(d.raw_overlay.problems || {})) {
        const pid = Number(k);
        if (Number.isFinite(pid)) mergedRaw.problems[String(baseProb + pid)] = { ...v };
      }
      for (const [k, v] of Object.entries(d.raw_overlay.compact || {})) {
        const cidx = Number(k);
        if (Number.isFinite(cidx)) mergedRaw.compact[String(startCompact + cidx)] = clone(v);
      }
    }
  }
  const hasRaw = mergedRawSummary != null
    || Object.keys(mergedRaw.turns).length > 0
    || Object.keys(mergedRaw.problems).length > 0
    || Object.keys(mergedRaw.compact).length > 0;
  if (hasRaw) {
    const ro = {};
    if (mergedRawSummary != null) ro.summary = mergedRawSummary;
    if (Object.keys(mergedRaw.turns).length) ro.turns = mergedRaw.turns;
    if (Object.keys(mergedRaw.problems).length) ro.problems = mergedRaw.problems;
    if (Object.keys(mergedRaw.compact).length) ro.compact = mergedRaw.compact;
    D.raw_overlay = ro;
  }
  D.attribution.problems.forEach((p, i) => { p.id = i; });
  const firstTurn = D.attribution.turns.find((t) => t.trace_id);
  D.ids.trace = firstTurn?.trace_id || parts[0].detail.ids?.trace || "";
  return D;
}

/* 后端的会话点评只看字段有没有。新版本单 trace 输出不带 session_summary，
   这时不渲染 Session 点评入口；旧数据 / 后处理聚合数据照旧展示。 */
export const hasSessionComment = (D) => !!(D && D.attribution && D.attribution.summary);

const USER_STAMP_RE = /^(?:\[client_id=[^\]]+\][ \t]+)?\[(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))\][ \t]+/;
const NAIVE_DT_RE = /^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?$/;
const DATE_ONLY_RE = /^\d{4}-\d{2}-\d{2}$/;
const TIME_FMT = {};

function timeFormatter(product) {
  const tz = product === "wencai" ? "Asia/Shanghai" : "America/New_York";
  if (!TIME_FMT[tz]) {
    TIME_FMT[tz] = new Intl.DateTimeFormat("sv-SE", {
      timeZone: tz,
      year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", second: "2-digit",
      hour12: false,
    });
  }
  return { fmt: TIME_FMT[tz], zoneLabel: product === "wencai" ? "北京时间" : "美东时间" };
}

export function extractUserStamp(m) {
  for (const b of m?.blocks || []) {
    if (isContextBlock(b)) continue;
    const text = (b.x || []).filter((x) => typeof x === "string").join("");
    const match = USER_STAMP_RE.exec(text);
    if (match && text.slice(match[0].length).trim()) {
      return { iso: match[1], stripLen: match[0].length };
    }
    if (text.trim()) break;
  }
  return null;
}

export function formatMessageTime(raw, product = "aime") {
  const text = String(raw || "").trim();
  if (!text) return null;
  if (DATE_ONLY_RE.test(text)) return { label: text, title: text };
  const normalized = NAIVE_DT_RE.test(text) ? `${text.replace(" ", "T")}Z` : text;
  const ms = Date.parse(normalized);
  if (!Number.isFinite(ms)) return null;
  const { fmt: formatter, zoneLabel } = timeFormatter(product);
  const label = formatter.format(new Date(ms));
  return { label, title: `${text}（${zoneLabel}）` };
}

export function userMessageTime(D, t, m) {
  const stamp = extractUserStamp(m);
  const trMeta = D?.input?.traces?.[t]?.meta || {};
  const raw = stamp?.iso
    || m?.ts || m?.timestamp || m?.start
    || trMeta.request_time || trMeta.lf_start_time || trMeta.timestamp || trMeta.start_time
    || D?.meta?.request_time || D?.session_meta?.request_time || D?.session_meta?.lf_start_time
    || D?.date;
  return formatMessageTime(raw, D?.product);
}

/* 当前轮次的提问文本：与消息流里的用户气泡（k === "user"）取同一来源；
   在 session 总评视图或该轮无用户消息时回退到会话级 D.question。 */
export function roundQuestionOf(D, traceIndex = 0, sessionView = false) {
  if (!sessionView) {
    const turn = D?.input?.traces?.[traceIndex];
    const user = (turn?.messages || []).find((m) => m.k === "user");
    const rawText = (user?.blocks || [])
      .filter((b) => !isContextBlock(b))
      .map((b) => (b.x || []).filter((x) => typeof x === "string").join(""))
      .join(" ")
      .replace(USER_STAMP_RE, "")
      .replace(/\s+/g, " ")
      .trim();
    if (rawText) return rawText;
  }
  return String(D?.question || "").replace(USER_STAMP_RE, "").trim();
}

const isHistoryContentBlock = (b) => {
  if (!b || isContextBlock(b)) return false;
  if (b.l === "think" || b.l === "thinking" || (b.l && b.l.startsWith("call:"))) return false;
  if (b.f === "call") return false;
  const text = (b.x || []).filter((x) => typeof x === "string").join("").trim();
  const bare = text.replace(/^```(?:json)?\s*/i, "").replace(/```$/, "").trim();
  return !!(bare && !["[]", "{}", "null"].includes(bare));
};

export function extractTurnHistory(D, t = 0, messages = []) {
  const msgs = Array.isArray(messages) ? messages : [];
  const normQ = (s) => String(s || "").replace(USER_STAMP_RE, "").replace(/\s+/g, " ").trim();
  const extAll = (Array.isArray(D?.history) ? D.history : [])
    .map((h, k) => ({
      turnNo: k + 1,
      q: String(h?.q || "").replace(USER_STAMP_RE, "").trim(),
      ts: h?.ts ? formatMessageTime(h.ts, D?.product) : null,
      a: String(h?.a || "").trim(),
      qIdx: null,
      aIdx: null,
      aMsg: null,
      startIdx: -1,
      endIdx: -1,
    }))
    .filter((h) => h.q || h.a);

  const uIdxs = [];
  msgs.forEach((m, i) => { if (m?.k === "user") uIdxs.push(i); });
  if (uIdxs.length > 1) {
    const lastUserIdx = uIdxs[uIdxs.length - 1];
    const traceTurns = [];
    for (let k = 0; k < uIdxs.length - 1; k += 1) {
      const start = uIdxs[k];
      const end = uIdxs[k + 1];
      const um = msgs[start];
      const q = (um?.blocks || [])
        .filter((b) => !isContextBlock(b))
        .map((b) => (b.x || []).filter((x) => typeof x === "string").join(""))
        .join("\n")
        .replace(USER_STAMP_RE, "")
        .trim();
      const ts = userMessageTime(D, t, um);
      let aIdx = null;
      let aMsg = null;
      for (let i = end - 1; i > start; i -= 1) {
        const cand = msgs[i];
        if (!cand || cand.k !== "answer") continue;
        if ((cand.blocks || []).some(isHistoryContentBlock)) {
          aIdx = i;
          aMsg = cand;
          break;
        }
      }
      if (aMsg == null) {
        for (let i = end - 1; i > start; i -= 1) {
          const cand = msgs[i];
          if (!cand || cand.k !== "llm") continue;
          if ((cand.blocks || []).some(isHistoryContentBlock)) {
            aIdx = i;
            aMsg = cand;
            break;
          }
        }
      }
      const a = aMsg
        ? (aMsg.blocks || [])
          .filter(isHistoryContentBlock)
          .map((b) => (b.x || []).filter((x) => typeof x === "string").join("").trim())
          .filter(Boolean)
          .join("\n\n")
        : "";
      traceTurns.push({
        turnNo: k + 1,
        q,
        ts,
        a,
        qIdx: start,
        aIdx,
        aMsg,
        startIdx: start,
        endIdx: end,
      });
    }
    let historyTurns = traceTurns;
    if (extAll.length > traceTurns.length && normQ(extAll[extAll.length - 1]?.q) === normQ(traceTurns[traceTurns.length - 1]?.q)) {
      const prefixTurns = extAll.slice(0, extAll.length - traceTurns.length);
      historyTurns = prefixTurns.concat(traceTurns).map((item, idx) => ({ ...item, turnNo: idx + 1 }));
    }
    return { historyTurns, activeStartIdx: lastUserIdx, source: "trace" };
  }
  if (extAll.length) {
    return {
      historyTurns: extAll.map((item, idx) => ({ ...item, turnNo: idx + 1 })),
      activeStartIdx: 0,
      source: "external",
    };
  }
  return { historyTurns: [], activeStartIdx: 0, source: "none" };
}

export function sortSessionRows(rows) {
  return (rows || []).slice().sort((a, b) =>
    String(a.d || "").localeCompare(String(b.d || "")) ||
    String(a.tid || "").localeCompare(String(b.tid || "")) ||
    String(a.s || "").localeCompare(String(b.s || "")));
}

export function canLazyLoadSession(rows, focusTrace = "") {
  if (!Array.isArray(rows) || rows.length <= LAZY_ROUND_THRESHOLD) return false;
  if (rows.some((r) => Number(r.tr || 1) > 1)) return false;
  if (focusTrace && !rows.some((r) => r.tid)) return false;
  return true;
}

export function pickLazyRound(rows, { focusSlug = "", focusTrace = "", sev = "" } = {}) {
  let round = Math.max(0, rows.length - 1);
  let traceMiss = null;
  if (focusSlug) {
    const at = rows.findIndex((r) => r.s === focusSlug);
    if (at >= 0) round = at;
  } else if (sev) {
    const sevIdx = SEV.indexOf(sev);
    const at = rows.findIndex((r) => {
      if (Array.isArray(r.sv) && sevIdx >= 0 && Number(r.sv[sevIdx] || 0) > 0) return true;
      return r.w === sev;
    });
    if (at >= 0) round = at;
  }
  if (focusTrace) {
    const at = rows.findIndex((r) => r.tid && r.tid === focusTrace);
    if (at >= 0) round = at;
    else traceMiss = focusTrace;
  }
  return { round, traceMiss };
}

export function buildLazyRoundDetail(detail, rows, roundIndex, session, product) {
  const D = clone(detail);
  const activeTid = D.input?.traces?.[0]?.trace_id || D.attribution?.turns?.[0]?.trace_id || D.ids?.trace || "";
  D.product = D.product || product;
  D.ids = { ...(D.ids || {}), session: session?.sid || D.ids?.session || "", trace: activeTid };
  D._lazyRows = rows;
  D.rounds = rows.map((row, idx) => ({
    slug: row.s,
    tid: row.tid || (idx === roundIndex ? activeTid : ""),
    trace: idx === roundIndex ? 0 : -1,
    turn: idx === roundIndex ? 0 : -1,
    compact: idx === roundIndex ? 0 : -1,
    hr: idx === roundIndex ? Boolean(D.human_read) : Boolean(row.hr),
    loaded: idx === roundIndex,
  }));
  return D;
}

export function createSampleDetail(host, ctxArg, opts = {}) {
  const prefix = opts.prefix || "";
  const loadDetail = opts.loadDetail || ((slug) => getJSON(`samples/${slug}.json`));
  // 对比页会在会话聚合前先读一次当前详情（判断是不是单 trace），把这份数据带进来，
  // 避免同一个 slug 拉两遍。
  const seedDetails = opts.seedDetails || {};
  // 版本对比的一个 case 是一整段会话里的某一轮：标题要显示这一轮的提问，
  // 而不是会话第一句（否则左右两栏看起来像不同的问题）。
  const roundQuestion = opts.roundQuestion === true;
  // 版本对比页：轨道、中间链路、最终答案各自可折叠；具体数据页保持原样。
  const compareFolds = opts.compareFolds === true;
  // 版本对比：标题、chip 组、轮次标签已经在左栏列表里；头部只留调用方给的事实核验区。
  const compareHead = opts.compareHead === true;
  const headExtra = opts.headExtra || "";
  const ctx = ctxArg;
  const root = host;
  const S = {
    product: opts.product, prod: opts.prod, all: opts.sessions || [],
    cache: new Map(), loadSeq: 0, roundSeq: 0, D: null, sessionKey: null, session: null,
    round: 0, trace: 0, turn: 0, cturn: 0, sessionView: false, tabPage: 0, open: new Set(), openCtx: new Set(), openCtxSub: new Set(), openHistory: false, openHistTurns: new Set(), histClosedQ: new Set(), histClosedA: new Set(), blockPages: new Map(),
    folds: { traj: true, chain: false, ...(opts.folds || {}) }, closedAnswers: new Set(),
    active: null, bandOpen: false, traceMiss: null, showRaw: false,
  };
  const viewDetail = () => effectiveDetail(S.D, S.showRaw && canFlipHumanRead(S.D, S.round, S.sessionView));
  const hrState = () => {
    const D = S.D;
    const isHr = S.sessionView ? Boolean(D?.human_read) : Boolean(D?.rounds?.[S.round]?.hr ?? D?.human_read);
    const canFlip = canFlipHumanRead(D, S.round, S.sessionView);
    const showTag = !ctx.forecast && (((D?.product || S.product) !== "wencai") || isHr);
    return { humanRead: isHr, canFlip, showRaw: canFlip && S.showRaw, showTag };
  };
  let threadsBound = false;
  const onThreadResize = () => scheduleThreads();
  const onThreadLoad = () => scheduleThreads();
  // 归因卡 id 是 `${prefix}pc-<id>`；compare 的 prefix 是 "b"/"a"，只剥 "pc-" 会留下 "a0"
  // 变成 NaN，连线和悬停聚焦都会整列失效。
  const cardPid = (card) => Number(card.id.slice(prefix.length + 3));

  function questionOf(D) {
    return roundQuestion ? roundQuestionOf(D, S.trace, S.sessionView) : (D?.question || "");
  }

  /* 轮次切换、session 总评切换只改内容列，标题行也要跟着换。 */
  function setHeadQuestion() {
    if (!S.D) return;
    const fullQ = questionOf(S.D) || "（无提问）";
    const shortQ = fullQ.length > 80 ? `${fullQ.slice(0, 80)}…` : fullQ;
    const h = $(`#${prefix}shead h2`, root);
    if (!h) return;
    h.textContent = shortQ;
    h.title = fullQ;
  }

  /* 选中的是哪一轮，URL 的 trace 就是那一轮的 trace id；刷新 / 分享仍落回同一轮。 */
  function syncTraceParam() {
    const trace = S.sessionView ? "" : (S.D?.input?.traces?.[S.trace]?.trace_id || "");
    if ((params().get("trace") || "") !== trace) ctx.navigate({ trace: trace || null }, { replace: true });
  }

  function idlineHTML() {
    const D = S.D;
    if (!D) return "";
    const session = S.all.find((x) => x.key === S.sessionKey) || S.session || {};
    const uid = String(session.uid || "");
    const ut = utOf(session);
    const userItem = uid
      ? `<button type="button" class="copy" data-copy="${esc(uid)}" title="用户类型：${esc(USER_TYPE_NAME[ut] || "未知")}">用户 ID <span class="num">${esc(uid.length > 18 ? `${uid.slice(0, 8)}…${uid.slice(-6)}` : uid)}</span><span class="utag is-${ut}">${USER_TYPE_SHORT[ut] || "未知"}</span></button>`
      : `<span class="id-miss" title="这条记录没有用户 ID">用户 ID <span class="num">—</span><span class="utag is-unknown">未知</span></span>`;
    return `<div class="idline">${userItem}${detailIds(D, S.trace).map(([k, v]) => `<button type="button" class="copy" data-copy="${esc(v)}">${k} <span class="num">${esc(v.length > 18 ? `${v.slice(0, 8)}…${v.slice(-6)}` : v)}</span></button>`).join("")}</div>`;
  }

  /* 当前轮的 trace id 会随标签切换，头部那枚按钮要跟着换。 */
  function renderIdline() {
    const el = $(`#${prefix}shead .idline`, root);
    if (el) el.outerHTML = idlineHTML();
  }

  function markCmapScroll() {
    $$(".cmap", root).forEach((c) => {
      const overflow = c.scrollWidth > c.clientWidth + 1;
      c.classList.toggle("is-scrollable", overflow);
      c.title = overflow ? "拖动查看完整链路" : "";
      let label = c.querySelector(":scope > .cmap-k");
      if (overflow && !label) {
        label = document.createElement("div");
        label.className = "cmap-k";
        label.textContent = "链路概览";
        c.prepend(label);
      } else if (!overflow && label) {
        label.remove();
      }
    });
  }

/* ---------------------------------------------------------------- detail */
async function fetchDetail(slug) {
  let D = S.cache.get(slug);
  if (!D) {
    D = seedDetails[slug] || await loadDetail(slug);
    S.cache.set(slug, D);
    if (S.cache.size > DETAIL_CACHE_LIMIT) S.cache.delete(S.cache.keys().next().value);
  }
  return D;
}

async function loadSession(session, focusSlug, focusTrace, sev) {
  // 连点样本时详情是异步拉的：先发起的旧请求可能后到，晚到的旧数据会把新样本的界面盖掉。
  // 每次进入都领一个序号，await 回来后发现已经不是最新一次就整段丢掉。
  const token = ++S.loadSeq;
  S.roundSeq += 1;
  S.slug = session.key;
  S.sessionKey = session.key;
  S.session = session;
  $(`#${prefix}shead`, root).innerHTML = `<div class="empty">正在读取会话…</div>`;
  $(`#${prefix}stl`, root).innerHTML = "";
  $(`#${prefix}sout`, root).innerHTML = "";
  $(`#${prefix}sattr`, root).innerHTML = "";
  scheduleThreadsCompensate();

  const sortedRows = sortSessionRows(session.rows || []);
  if (canLazyLoadSession(sortedRows, focusTrace)) {
    const picked = pickLazyRound(sortedRows, { focusSlug, focusTrace, sev });
    const targetRow = sortedRows[picked.round];
    let rawDetail;
    try {
      rawDetail = await fetchDetail(targetRow.s);
    } catch (e) {
      if (token !== S.loadSeq) return;
      $(`#${prefix}shead`, root).innerHTML = `<div class="empty">会话详情读取失败（${esc(e.message)}）</div>`;
      scheduleThreadsCompensate();
      return;
    }
    if (token !== S.loadSeq) return;
    const D = buildLazyRoundDetail(rawDetail, sortedRows, picked.round, session, S.product);
    index(D);
    S.D = D;
    S.round = picked.round;
    S.sessionView = false;
    S.traceMiss = picked.traceMiss;
    S.tabPage = Math.floor(S.round / TABS_PER_PAGE);
    S.trace = 0;
    S.turn = 0;
    S.cturn = 0;
    S.open = new Set();
    S.openCtx = new Set();
    S.openCtxSub = new Set();
    S.openHistory = false;
    S.openHistTurns = new Set();
    S.histClosedQ = new Set();
    S.histClosedA = new Set();
    S.blockPages = new Map();
    S.active = null;
    renderIn();
    renderOut();
    return;
  }

  let parts;
  try {
    parts = await Promise.all(session.rows.map(async (row) => ({ slug: row.s, detail: await fetchDetail(row.s) })));
  } catch (e) {
    if (token !== S.loadSeq) return;   // 失败的旧请求不该覆盖新样本
    $(`#${prefix}shead`, root).innerHTML = `<div class="empty">会话详情读取失败（${esc(e.message)}）</div>`;
    $(`#${prefix}stl`, root).innerHTML = "";
    $(`#${prefix}sout`, root).innerHTML = "";
    $(`#${prefix}sattr`, root).innerHTML = "";
    scheduleThreadsCompensate();
    return;
  }
  if (token !== S.loadSeq) return;   // 期间用户又点了别的样本：这一份晚到的数据不要写进界面
  parts.sort((a, b) => String(a.detail.meta?.request_time || a.detail.date || "").localeCompare(String(b.detail.meta?.request_time || b.detail.date || "")));
  const kept = dropSubsetParts(parts);
  const D = kept.length === 1 ? withRounds(kept[0]) : mergeSessionDetails(kept, session, S.product);
  // An evaluated forecast answer has its attribution detail; the 预测核验 box comes from the generated one.
  const fslug = ctx.forecast && !D.forecast && session.rows[0] && session.rows[0].f;
  if (fslug) {
    try {
      D.forecast = (await fetchDetail(fslug)).forecast;
    } catch (e) { /* the pane still works without the box */ }
    if (token !== S.loadSeq) return;
  }
  index(D);
  S.D = D;
  S.round = D.rounds.length - 1;
  S.sessionView = false;
  // A single part's rounds share the same slug, so a case deep link must not
  // pin the first round; only merged parts have round-specific slugs.
  if (focusSlug && kept.length > 1) {
    const at = D.rounds.findIndex((r) => r.slug === focusSlug);
    if (at >= 0) S.round = at;
  } else {
    // 从「P0」这类严重度筛选里点进样本时，落在有该等级问题的那一轮：
    // 用户想看的是自己点的那类问题，而不是整段会话最后一轮碰巧出现的问题。
    const at = sev ? roundWithSev(D, sev) : -1;
    if (at >= 0) S.round = at;
  }
  S.traceMiss = null;
  if (focusTrace) {
    const at = D.rounds.findIndex((r) => r.tid === focusTrace);
    if (at >= 0) S.round = at;
    else S.traceMiss = focusTrace;
  }
  S.tabPage = Math.floor(S.round / TABS_PER_PAGE);
  const init = D.rounds[S.round];
  S.trace = init?.trace ?? 0;
  S.turn = init?.turn ?? S.round;
  S.cturn = init?.compact ?? S.round;
  S.open = new Set();
  S.openCtx = new Set();
  S.openCtxSub = new Set();
  S.openHistory = false;
  S.openHistTurns = new Set();
  S.histClosedQ = new Set();
  S.histClosedA = new Set();
  S.blockPages = new Map();
  S.active = null;
  S.showRaw = false;
  renderIn();
  renderOut();
}

/* 某一严重度的问题落在第几轮：取第一条该等级问题的轮次，找不到返回 -1。 */
function roundWithSev(D, sev) {
  const turns = D.attribution?.turns || [];
  const problems = D.attribution?.problems || [];
  const hit = (turn) => (turn?.problems || []).some((idx) => problems[idx]?.sev === sev);
  const turnAt = turns.findIndex(hit);
  if (turnAt < 0) return -1;
  const at = (D.rounds || []).findIndex((r) => (r.turn ?? -1) === turnAt);
  return at >= 0 ? at : Math.min(turnAt, (D.rounds || []).length - 1);
}

/* 切轮次只保证「看的还是这一轮的开头」：以前会去 scrollIntoView 归因卡片，
   而那一步发生在三列重排之前——卡片那时还是自然高度，点第 4 轮能被甩到几百上千像素外，
   标签栏直接滚出视口。现在只在整条带已经滚到视口上方时才把它拉回来。 */
function revealRound() {
  const sbody = $(`#${prefix}sbody`, root);
  const band = $(`#${prefix}sanatomy`, root);
  if (!sbody || !band) return;
  if (band.getBoundingClientRect().top >= sbody.getBoundingClientRect().top) return;
  requestAnimationFrame(() => requestAnimationFrame(() => {
    if (!band.isConnected) return;
    sbody.scrollTop += band.getBoundingClientRect().top - sbody.getBoundingClientRect().top;
  }));
}

function selectRound(i, { scroll = true } = {}) {
  const D = S.D;
  if (!D) return;
  if (i === "session") {
    if (!hasSessionComment(D)) return;
    S.sessionView = true;
    setHeadQuestion();
    syncTraceParam();
    renderTrace();
    renderOut();
    return;
  }
  S.sessionView = false;
  const n = D.rounds?.length || 1;
  const round = Math.max(0, Math.min(n - 1, Number(i) || 0));
  const r = D.rounds?.[round];
  if (D._lazyRows && !r?.loaded) {
    const seq = ++S.roundSeq;
    const sessionKey = S.sessionKey;
    const rows = D._lazyRows;
    const row = rows[round];
    S.round = round;
    const tabPage = Math.floor(round / TABS_PER_PAGE);
    if (S.tabPage !== tabPage) {
      S.tabPage = tabPage;
      renderTraceTabs();
    } else {
      syncTraceTabs();
    }
    $(`#${prefix}stl`, root).innerHTML = `<div class="empty">正在读取第 ${round + 1} 轮…</div>`;
    $(`#${prefix}sout`, root).innerHTML = "";
    $(`#${prefix}sattr`, root).innerHTML = "";
    scheduleThreadsCompensate();
    fetchDetail(row.s).then((rawDetail) => {
      if (seq !== S.roundSeq || sessionKey !== S.sessionKey) return;
      const nextD = buildLazyRoundDetail(rawDetail, rows, round, S.session, S.product);
      index(nextD);
      S.D = nextD;
      S.round = round;
      S.tabPage = Math.floor(round / TABS_PER_PAGE);
      S.trace = 0;
      S.turn = 0;
      S.cturn = 0;
      S.open = new Set();
      S.openCtx = new Set();
      S.openCtxSub = new Set();
      S.openHistory = false;
      S.openHistTurns = new Set();
      S.histClosedQ = new Set();
      S.histClosedA = new Set();
      S.blockPages = new Map();
      S.active = null;
      S.showRaw = false;
      syncTraceParam();
      renderIn();
      renderOut();
      if (scroll) revealRound();
    }).catch((e) => {
      if (seq !== S.roundSeq || sessionKey !== S.sessionKey) return;
      $(`#${prefix}stl`, root).innerHTML = `<div class="empty">第 ${round + 1} 轮读取失败（${esc(e.message)}）</div>`;
      scheduleThreadsCompensate();
    });
    return;
  }
  S.round = round;
  S.showRaw = false;
  S.tabPage = Math.floor(round / TABS_PER_PAGE);
  S.trace = r?.trace ?? round;
  S.turn = r?.turn ?? round;
  S.cturn = r?.compact ?? round;
  setHeadQuestion();
  syncTraceParam();
  renderTrace();
  renderOut();
  if (scroll) revealRound();
}

function selectTraceRound(trace) {
  const at = (S.D?.rounds || []).findIndex((r) => r.tid && r.tid === trace);
  if (at >= 0) selectRound(at, { scroll: false });
  return at;
}

function selectSlugRound(slug) {
  const rounds = S.D?.rounds || [];
  const hits = rounds.filter((r) => r.slug === slug);
  if (hits.length === 1) selectRound(rounds.indexOf(hits[0]), { scroll: false });
}

function index(D) {
  if (D._ix) return;
  const byBlock = new Map();
  const sev = new Map();
  const owner = new Map();
  D.attribution.problems.forEach((p) => p.ev.forEach((e) => { sev.set(e, p.sev); owner.set(e, p.id); }));
  D.evidence.forEach((ev, i) => {
    if (ev.b == null) return;
    const k = `${ev.t}:${ev.m}:${ev.b}`;
    (byBlock.get(k) || byBlock.set(k, []).get(k)).push(i);
  });
  D._ix = { byBlock, sev, owner };
}

const VERDICT = { hit: "命中", miss: "未命中", partial: "部分命中" };

function forecastBox(D) {
  const f = D.forecast;
  if (!f) return "";
  const chips = [f.cls, f.type, f.result, f.cause].filter(Boolean).map((v) => `<span class="pill">${esc(v)}</span>`).join("");
  const targets = (f.targets || []).map((t) => `<div class="fc-t">
      <b>${esc(t.inst || t.desc || "")}</b>${t.from ? ` <small class="faint">${esc(t.from)}${t.to && t.to !== t.from ? ` ~ ${esc(t.to)}` : ""}</small>` : ""}
      ${t.verdict ? `<span class="pill">${esc(VERDICT[t.verdict] || t.verdict)}</span>` : ""}
      ${t.pred ? `<p class="summary"><span class="sp-k">预测</span> ${esc(t.pred)}</p>` : ""}
      ${t.truth ? `<p class="summary"><span class="sp-k">实际</span> ${esc(t.truth)}</p>` : ""}
      ${t.note ? `<p class="summary faint">${esc(t.note)}</p>` : ""}
    </div>`).join("");
  return `<div class="sum-box fc-box"><span class="sp-k">预测核验</span><div class="cg">${chips}</div>${
    f.note ? `<p class="summary">${esc(f.note)}</p>` : ""}${targets}</div>`;
}

function summaryInner(D) {
  if (D.forecast && !(D.attribution.turns || []).length) return forecastBox(D);
  return forecastBox(D) + attributionSummary(D);
}

function attributionSummary(D) {
  const turns = D.attribution.turns || [];
  const turn = turns[Math.max(0, Math.min(S.turn, turns.length - 1))];
  const text = S.sessionView ? D.attribution.summary : (turn?.summary || "");
  if (S.sessionView && !text) return "";
  return `<div class="sum-box"><span class="sp-k">${S.sessionView ? "Session 点评" : "Trace 点评"}</span>${
    text ? `<p class="summary">${esc(text)}</p>` : `<p class="summary faint">暂无点评</p>`
  }</div>`;
}

function renderSummary() {
  const box = $(`#${prefix}sumBox`, root);
  if (box && S.D) box.innerHTML = summaryInner(viewDetail());
}

function overviewItems(D) {
  const C = D.compact;
  if (!C?.turns?.length) return [];
  const t = C.turns[Math.max(0, Math.min(S.cturn || 0, C.turns.length - 1))];
  const comps = (t.components || []).filter((c) => c.kind === "model" && c.c).map((c) => c.c);
  if (comps.length) return comps;
  const answer = (t.components || []).find((c) => /答案|answer|合成|final/i.test(c.name || ""));
  return [...(t.plans || []).slice(0, 2).map((x) => x.c), answer?.c].filter(Boolean);
}

function renderOverviewItems() {
  const box = $(`#${prefix}ovBox`, root);
  if (!box || !S.D) return;
  const items = overviewItems(viewDetail());
  box.innerHTML = items.length
    ? `<span class="sp-k">概览</span><div class="ov-list">${items
        .map((x, i) => `<div class="ov-item"><p><span class="ov-n" aria-hidden="true">${String(i + 1).padStart(2, "0")}</span><span class="ov-t">${esc(x)}</span></p></div>`)
        .join("")}</div>`
    : "";
}

function syncHrSlot() {
  const slot = $(`#${prefix}hrSlot`, root);
  if (!slot || !S.D) return;
  const pill = humanReadPillHTML(hrState());
  slot.innerHTML = pill ? `<span class="cg-k">解读版本</span>${pill}` : "";
  slot.hidden = !pill;
}

function playHrFlipAnim() {
  if (REDUCED) return;
  const targets = [
    $(`#${prefix}sumBox`, root),
    $(`#${prefix}ovBox`, root),
    $(`#${prefix}sout`, root),
    $(`#${prefix}sattr`, root),
    $(`#${prefix}hrSlot .hr-flip-btn`, root),
  ].filter(Boolean);
  targets.forEach((el) => {
    el.classList.remove("is-hr-flip");
    void el.offsetWidth;
    el.classList.add("is-hr-flip");
  });
}

function toggleHumanRead() {
  if (!S.D || !canFlipHumanRead(S.D, S.round, S.sessionView)) return false;
  S.showRaw = !S.showRaw;
  syncHrSlot();
  renderTraceTabs();
  renderSummary();
  renderOverviewItems();
  renderOverview();
  renderOut();
  playHrFlipAnim();
  return true;
}

/* Forecast mode: the other versions' answers to the same question, one pill each. */
function versionTabs() {
  if (!ctx.forecast || !S.session || S.session.qi == null) return "";
  const order = new Map((S.prod?.models || []).map((m, i) => [m.id, i]));
  const vs = S.all.filter((g) => g.qi === S.session.qi).sort((a, b) => (order.get(a.m) ?? 99) - (order.get(b.m) ?? 99));
  if (vs.length < 2) return "";
  const name = (id) => ((S.prod?.models || []).find((m) => m.id === id) || { label: id }).label;
  return `<div class="trace-tabs" id="${prefix}vtabs"><span class="fk">同一题的各版本回答</span>${vs.map((g) =>
    `<button type="button" class="pill" data-k="${esc(g.key)}" aria-pressed="${g.key === S.session.key}">${esc(name(g.m))} · ${esc(ctx.forecast.result[g.res] || g.res || "")}</button>`).join("")}</div>`;
}

function renderIn() {
  const D = S.D;
  $(`#${prefix}sanatomy`, root)?.classList.remove("is-session");
  $(`#${prefix}shead`, root)?.classList.remove("is-session");
  const m = D.meta || {};
  const models = S.prod?.models || [];
  // A/B retest details carry the bare model name (expert / fast); the board ids are prefixed.
  const modelLabel = (id) => (models.find((x) => x.id === id) || models.find((x) => x.id.endsWith(`_${id}`)) || { label: id }).label;
  const traceLabel = modelLabel(D.model);
  const scene = [m.task, m.subtask, m.difficulty, m.skill, m.mode].filter(Boolean);
  const scale = [m.tokens_in ? `${compact((m.tokens_in || 0) + (m.tokens_out || 0))} tokens` : null,
    m.finish_ms ? `${fmt(m.finish_ms / 1000, 1)} s` : null].filter(Boolean);
  const session = S.all.find((x) => x.key === S.sessionKey) || S.session || {};
  // One session can mix models across its traces; the list keeps one row per model, so read
  // the sibling groups sharing this session id, not only the current group's rows.
  const sessionPeers = S.all.filter((x) => x.sid && session.sid && String(x.sid) === String(session.sid));
  const sessionModels = Array.isArray(session.pm) && session.pm.length
    ? session.pm
    : [...new Set((sessionPeers.length ? sessionPeers : [session]).map((x) => x.m).filter(Boolean))];
  const sessionLabel = sessionModels.length > 1 ? "混合" : modelLabel(sessionModels[0] || D.model);
  const rounds = D.rounds || [];
  const group = (k, cls, vals) => {
    const shown = vals.filter((v) => v != null && v !== "");
    return shown.length
      ? `<span class="cg${cls ? ` ${cls}` : ""}"><span class="cg-k">${k}</span>${shown.map((v) => `<span class="pill">${esc(v)}</span>`).join("")}</span>`
      : "";
  };
  const fullQ = questionOf(D) || "（无提问）";
  const shortQ = fullQ.length > 80 ? `${fullQ.slice(0, 80)}…` : fullQ;
  const hrPill = humanReadPillHTML(hrState());
  const VD = viewDetail();
  $(`#${prefix}shead`, root).innerHTML = `<div class="sample-head${compareHead ? " is-compare" : ""}">
      ${compareHead ? headExtra : `<div class="headline">
        <h2 title="${esc(fullQ)}">${esc(shortQ)}</h2>
        ${idlineHTML()}
      </div>
      <div class="chip-groups">
        ${isLostRow(session) ? `<span class="cg"><span class="pill lost">流失用户</span></span>` : ""}
        ${group("会话模型", "is-model", [sessionLabel])}
        ${group("当前 trace", "is-model", [traceLabel])}
        <span class="cg is-hr-toggle" id="${prefix}hrSlot"${hrPill ? "" : " hidden"}>${hrPill ? `<span class="cg-k">解读版本</span>${hrPill}` : ""}</span>
        ${group("日期", "is-plain", [D.date])}
        ${group("App", "is-plain", [m.app])}
        ${group("来源", "is-plain", [m.comefrom])}
        ${group("场景", "is-scene", scene)}
        ${group("规模", "is-scale", scale)}
      </div>
      ${hasChat(D) || rounds.length > 1 ? `<div class="trace-tabs" id="${prefix}ttabs">${traceTabsInner(rounds, D)}</div>` : ""}`}
      ${versionTabs()}
      ${compareFolds ? "" : `<div id="${prefix}ovBox" class="ov-box"></div>`}
      <div id="${prefix}sumBox">${summaryInner(VD)}</div>
      ${compareFolds ? "" : `<div id="${prefix}ov" class="ov-grid"></div>`}
    </div>`;
  $$(`#${prefix}vtabs .pill`, root).forEach((b) => b.addEventListener("click", () => ctx.navigate({ case: b.dataset.k, p: null })));
  if (D.input.missing) {
    renderMissingState();
    return;
  }
  renderTrace();
}

/* 中间列没有链路盒子时（空输入 / 该轮没有消息 / 这一轮没有中间步骤），
   「展开全部」要落在中间列末尾：轨迹列或归因列被收起时，它是唯一的展开入口。 */
const bandToggleHTML = () => `<button type="button" class="band-more band-toggle" data-band hidden>展开全部</button>`;

/* 没有评测输入（这一组只评测过、输入没落盘）时中间列的空态。
   换轮 / 从 session 总评切回来都要回到它，不能把上一屏的内容留在那儿。 */
function renderMissingState() {
  const { historyTurns } = extractTurnHistory(S.D, 0, []);
  const hist = historyTurns.length ? historyBoxHTML(0, historyTurns) : "";
  const stl = $(`#${prefix}stl`, root);
  stl.classList.toggle("is-multi-turn", historyTurns.length > 0);
  stl.innerHTML = `${hist}<div class="empty">无评测输入</div>${bandToggleHTML()}`;
  markProse(stl);
  const ovEl = $(`#${prefix}ov`, root);
  if (ovEl) ovEl.innerHTML = "";
  const ovBoxEl = $(`#${prefix}ovBox`, root);
  if (ovBoxEl) ovBoxEl.innerHTML = "";
  enter();
  scheduleThreadsCompensate();
}

/* 这一组有没有可以铺成「问 → 答」的对话：没有的话 session 总评只会是空页，不该给入口。 */
function hasChat(D) {
  return (D.input?.traces || []).some((tr) => (tr.messages || []).some((m) => m.k === "user" || m.k === "answer"));
}

function roundTabHTML(D, i) {
  const r = D.rounds[i];
  const t = D.input.traces?.[r.trace];
  const isHr = Boolean(r?.hr);
  const active = !S.sessionView && i === S.round;
  const flipReady = active && canFlipHumanRead(D, i, false);
  const showingRaw = flipReady && S.showRaw;
  const showHr = !ctx.forecast && ((D.product || S.product) !== "wencai" || isHr);
  const tagText = isHr ? (showingRaw ? "raw" : "human_read") : "raw";
  const tagCls = isHr && !showingRaw ? "is-hr" : "is-raw";
  const tag = showHr
    ? `<span class="rt-hr ${tagCls}${flipReady ? " is-flippable" : ""}"${flipReady ? ` data-act="toggle-hr" title="${showingRaw ? "点击切回 human_read" : "点击翻转为 raw"}"` : ""}>${tagText}</span>`
    : "";
  return `<button type="button" class="pill" data-t="${i}" aria-pressed="${active}"${t?.agent ? ` title="${esc(t.agent)}"` : ""}><span>第 ${i + 1} 轮</span>${tag}</button>`;
}

function traceTabsInner(rounds, D) {
  const total = rounds.length;
  const paged = total > TABS_PER_PAGE;
  const pages = Math.max(1, Math.ceil(total / TABS_PER_PAGE));
  const page = Math.max(0, Math.min(pages - 1, S.tabPage || 0));
  const start = paged ? page * TABS_PER_PAGE : 0;
  const end = Math.min(total, start + TABS_PER_PAGE);
  const tabs = rounds.slice(start, end).map((_, j) => roundTabHTML(D, start + j)).join("");
  const pager = paged
    ? `<span class="trace-tabs-pager"><button type="button" data-tpage="-1" aria-label="上一页轮次"${page === 0 ? " disabled" : ""}>‹</button><span class="num">${page + 1}/${pages}</span><button type="button" data-tpage="1" aria-label="下一页轮次"${page === pages - 1 ? " disabled" : ""}>›</button></span>`
    : "";
  const session = hasChat(D) && hasSessionComment(D) ? `<button type="button" class="pill" data-t="session" aria-pressed="${S.sessionView}">session 总评</button>` : "";
  return `${tabs}${pager}${session}`;
}

function syncTraceTabs() {
  const session = S.sessionView;
  $$(`#${prefix}ttabs [data-t]`, root).forEach((b) => {
    const tab = b.dataset.t === "session";
    b.setAttribute("aria-pressed", String(tab ? session : (!session && Number(b.dataset.t) === S.round)));
  });
}

function renderTraceTabs() {
  const el = $(`#${prefix}ttabs`, root);
  if (!el || !S.D) return;
  el.innerHTML = traceTabsInner(S.D.rounds || [], S.D);
  syncTraceTabs();
}

function renderTrace() {
  syncHrSlot();
  renderSummary();
  const D = S.D;
  const session = S.sessionView;
  renderOverviewItems();
  // 重画会把卡片和连线换成新的，旧的聚焦状态要一起清掉，不然新内容一上来就是淡的。
  hoverPid = null;
  S.active = null;
  S.bandOpen = false;   // 换轮 / 换样本：长内容重新收起来
  $(`#${prefix}sanatomy`, root)?.classList.remove("is-focus");
  $(`#${prefix}sanatomy`, root)?.classList.toggle("is-session", session);
  $(`#${prefix}shead`, root)?.classList.toggle("is-session", session);
  renderIdline();
  const tabPage = Math.floor(S.round / TABS_PER_PAGE);
  if (S.tabPage !== tabPage) {
    S.tabPage = tabPage;
    renderTraceTabs();
  } else {
    renderTraceTabs();
  }
  if (session) {
    $(`#${prefix}sout`, root).innerHTML = "";
    const stl = $(`#${prefix}stl`, root);
    const totalUsers = (D.input.traces || []).reduce(
      (n, tr) => n + (tr.messages || []).filter((m) => m.k === "user").length,
      0,
    );
    stl.classList.toggle("is-multi-turn", totalUsers > 1);
    stl.innerHTML = qaHTML(D);
    markProse(stl);
    enter();
    scheduleThreadsCompensate();
    return;
  }
  const tr = D.input.traces?.[S.trace];
  if (!tr) return renderMissingState();   // 切回这一轮时恢复空态，别把上一屏留在中间列
  renderOverview();
  const stl = $(`#${prefix}stl`, root);
  const msgs = tr.messages || [];
  const { historyTurns } = extractTurnHistory(D, S.trace, msgs);
  stl.classList.toggle("is-multi-turn", historyTurns.length > 0);
  stl.innerHTML = timelineHTML(S.trace, msgs, {
    chainFold: compareFolds, chainCollapsed: !S.folds.chain,
  }) || `<div class="empty">该轮没有消息</div>`;
  if (!$(".chain-box", stl)) stl.insertAdjacentHTML("beforeend", bandToggleHTML());
  markProse(stl);
  enter();
  scheduleThreadsCompensate();
}

/* Round / sample switch: replay the settle-in motion and start the columns at the top. */
function enter() {
  const box = $(`#${prefix}sanatomy`, root);
  if (!box) return;
  $$(".traj, .aprobs", box).forEach((c) => { c.scrollTop = 0; });
  box.classList.remove("is-enter");
  void box.offsetWidth;
  box.classList.add("is-enter");
}

/* 用户与回答之间的那一串思考 / 调用 / 返回（中间链路）单独收进一个固定高度的盒子：
   一条 trace 动辄上百步，平铺会把整页拉成上万像素，回答被顶到屏幕外。
   链路在自己的盒子里滚，用户问句和最终回答始终留在盒子的上下。 */
const CHAIN_KINDS = new Set(["user", "answer"]);

const turnSepHTML = (turnIdx, label = "") => `<div class="turn-sep${turnIdx === 0 ? " is-first" : ""}" role="separator" aria-label="${esc(label || `第 ${turnIdx + 1} 轮`)}">
  <span class="turn-sep-tag num">${esc(label || `第 ${turnIdx + 1} 轮`)}</span>
  <span class="turn-sep-line" aria-hidden="true"></span>
</div>`;

function historyTurnQHTML(t, turn) {
  const D = S.D;
  const m = turn.qIdx != null ? D?.input?.traces?.[t]?.messages?.[turn.qIdx] : null;
  const ts = turn.ts;
  const tsHTML = ts ? `<span class="msg-ts num">${esc(ts.label)}</span>` : "";
  const idAttr = turn.qIdx != null ? ` id="${prefix}m-${t}-${turn.qIdx}" data-key="${t}:${turn.qIdx}"` : "";
  const evIds = m ? (m.ev || []).filter((e) => !isCtxEvidence(D?.evidence?.[e])) : [];
  const sevs = evSevs(evIds);
  const partKey = `${t}:${turn.turnNo}`;
  const folded = S.histClosedQ.has(partKey);
  const showToggle = folded || isLongFoldText(turn.q, 240, 4);
  const preview = String(turn.q || "").replace(/\s+/g, " ").trim();
  let body = "";
  if (m && turn.qIdx != null) {
    const blocks = (m.blocks || [])
      .map((b, bi) => ({ b, bi }))
      .filter(({ b }) => !isContextBlock(b) && isHistoryContentBlock(b));
    body = blocks.map(({ b, bi }) => `<div class="blk" data-blk="${t}:${turn.qIdx}:${bi}">${pieceHTML(t, turn.qIdx, bi, b, "user")}</div>`).join("");
  }
  if (!body && turn.q) {
    body = `<div class="blk">${renderContent(turn.q, "text")}</div>`;
  }
  return `<div class="hist-q msg k-user${showToggle ? " is-foldable" : ""}${folded ? " is-folded" : ""}"${idAttr}>
    <div class="msg-body">
      <div class="msg-top">
        <span class="who">用户</span>
        ${tsHTML}
        ${showToggle ? `<button type="button" class="toggle" data-hist-part="q:${partKey}">${folded ? "展开" : "收起"}</button>` : ""}
        ${sevs.length ? `<span class="evs">${sevs.map((s) => `<i style="--c:${sevColor(s)}"></i>`).join("")}</span>` : ""}
      </div>
      ${folded ? `<div class="hist-part-preview">${esc(preview || "（空提问）")}</div>` : ""}
      ${body || `<div class="blk faint">（空提问）</div>`}
    </div>
  </div>`;
}

function historyTurnAHTML(t, turn) {
  const m = turn.aMsg;
  const idAttr = turn.aIdx != null ? ` id="${prefix}m-${t}-${turn.aIdx}" data-key="${t}:${turn.aIdx}"` : "";
  const sevs = m ? evSevs(m.ev || []) : [];
  const partKey = `${t}:${turn.turnNo}`;
  const folded = S.histClosedA.has(partKey);
  const showToggle = folded || isLongFoldText(turn.a, 280, 4);
  const preview = String(turn.a || "").replace(/[#*`>\-\s]+/g, " ").trim();
  let body = "";
  if (m && turn.aIdx != null) {
    const blocks = (m.blocks || []).map((b, bi) => ({ b, bi })).filter(({ b }) => isHistoryContentBlock(b));
    body = blocks.map(({ b, bi }) => `<div class="blk" data-blk="${t}:${turn.aIdx}:${bi}">${pieceHTML(t, turn.aIdx, bi, b, "answer")}</div>`).join("");
  }
  if (!body && turn.a) {
    body = `<div class="blk">${renderContent(turn.a, "md")}</div>`;
  }
  return `<div class="hist-a msg k-answer${showToggle ? " is-foldable" : ""}${folded ? " is-folded" : ""}"${idAttr}>
    <div class="msg-body">
      <div class="msg-top">
        <span class="who">回答</span>
        ${turn.aIdx != null ? `<span class="num idx faint">#${turn.aIdx}</span>` : "<span></span>"}
        <span></span><span></span>
        ${showToggle ? `<button type="button" class="toggle" data-hist-part="a:${partKey}">${folded ? "展开" : "收起"}</button>` : "<span></span>"}
        <span class="evs">${sevs.map((s) => `<i style="--c:${sevColor(s)}"></i>`).join("")}</span>
      </div>
      ${folded ? `<div class="hist-part-preview">${esc(preview || "（该轮无助手回答）")}</div>` : ""}
      ${body || `<div class="blk faint">（该轮无助手回答）</div>`}
    </div>
  </div>`;
}

function historyBoxHTML(t, historyTurns) {
  if (!historyTurns || !historyTurns.length) return "";
  const open = !!S.openHistory;
  const evIds = [];
  const indexedTurns = historyTurns.filter((turn) => turn.startIdx >= 0 && turn.endIdx > turn.startIdx);
  if (indexedTurns.length) {
    const minTurnStart = indexedTurns[0].startIdx;
    const maxTurnEnd = indexedTurns[indexedTurns.length - 1].endIdx;
    (S.D?.evidence || []).forEach((ev, eid) => {
      if (ev && ev.t === t && ev.m != null && ev.m >= minTurnStart && ev.m < maxTurnEnd) {
        evIds.push(eid);
      }
    });
  }
  const sevs = evSevs(evIds);
  const allTurnsOpen = historyTurns.every((turn) => S.openHistTurns.has(`${t}:${turn.turnNo}`));
  const allQClosed = historyTurns.length > 0 && historyTurns.every((turn) => S.histClosedQ.has(`${t}:${turn.turnNo}`));
  const allAClosed = historyTurns.length > 0 && historyTurns.every((turn) => S.histClosedA.has(`${t}:${turn.turnNo}`));
  const itemsHTML = historyTurns.map((turn) => {
    const key = `${t}:${turn.turnNo}`;
    const turnOpen = S.openHistTurns.has(key);
    const turnEvIds = turn.startIdx >= 0 && turn.endIdx > turn.startIdx
      ? (S.D?.evidence || []).reduce((acc, ev, eid) => {
        if (ev && ev.t === t && ev.m != null && ev.m >= turn.startIdx && ev.m < turn.endIdx) acc.push(eid);
        return acc;
      }, [])
      : [];
    const turnSevs = evSevs(turnEvIds);
    const preview = String(turn.q || "").replace(/\s+/g, " ").trim();
    const tsHTML = turn.ts ? `<span class="hist-turn-ts num">${esc(turn.ts.label)}</span>` : "";
    return `<div class="hist-turn${turnOpen ? " is-open" : ""}" data-hist-turn="${turn.turnNo}">
      <button type="button" class="hist-turn-head" data-hist-turn-toggle="${key}" aria-expanded="${turnOpen}">
        <span class="fold-caret" aria-hidden="true"></span>
        <span class="hist-turn-tag num">第 ${turn.turnNo} 轮</span>
        ${tsHTML}
        <span class="hist-turn-preview">${esc(preview || "（空提问）")}</span>
        <span class="evs">${turnSevs.map((s) => `<i style="--c:${sevColor(s)}"></i>`).join("")}</span>
        <span class="hist-turn-act">${turnOpen ? "收起" : "展开"}</span>
      </button>
      <div class="hist-turn-qa">
        ${historyTurnQHTML(t, turn)}
        ${historyTurnAHTML(t, turn)}
      </div>
    </div>`;
  }).join("");
  return `<div class="hist-box${open ? " is-open" : ""}" id="${prefix}hist-${t}">
    <div class="hist-card fold-card">
      <div class="hist-head-row">
        <button type="button" class="hist-head fold-bar" data-hist-toggle="${t}" aria-expanded="${open}">
          <span class="fold-caret" aria-hidden="true"></span>
          <span class="fold-bar-title hist-title">前 ${historyTurns.length} 轮对话上下文</span>
          <span class="fold-bar-badge hist-badge num">${historyTurns.length} 轮 QA</span>
          <span class="evs">${sevs.map((s) => `<i style="--c:${sevColor(s)}"></i>`).join("")}</span>
          <span class="fold-bar-act hist-act">${open ? "收起" : "展开"}</span>
        </button>
        <div class="hist-actions"${open ? "" : " hidden"}>
          <button type="button" class="hist-all-btn" data-hist-all-q="${t}">${allQClosed ? "展开Q" : "折叠Q"}</button>
          <button type="button" class="hist-all-btn" data-hist-all-a="${t}">${allAClosed ? "展开A" : "折叠A"}</button>
          <button type="button" class="hist-all-btn" data-hist-all="${t}">${allTurnsOpen ? "全部折叠" : "全部展开"}</button>
        </div>
      </div>
      <div class="hist-body"><div class="hist-list">${itemsHTML}</div></div>
    </div>
  </div>`;
}

function timelineHTML(t, messages, ui = {}) {
  const out = [];
  let run = [];
  let pending = [];   // 出现在第一条对话消息之前的 system 之类：挂起来，等问句出来后并入它下面的链路
  const { historyTurns, activeStartIdx } = S.sessionView
    ? { historyTurns: [], activeStartIdx: 0 }
    : extractTurnHistory(S.D, t, messages);
  if (historyTurns.length) {
    out.push(historyBoxHTML(t, historyTurns));
    out.push(turnSepHTML(0, `当前第 ${historyTurns.length + 1} 轮`));
  }
  let sawActiveChain = false;
  const flush = () => {
    if (!run.length) return;
    const chainSevs = ui.chainFold
      ? evSevs(run.flatMap((idx) => (messages[idx]?.ev || [])))
      : [];
    const head = ui.chainFold
      ? `<div class="fold-card">
          <button type="button" class="fold-bar chain-fold" data-chain-fold aria-expanded="${!ui.chainCollapsed}">
            <span class="fold-caret" aria-hidden="true"></span>
            <span class="fold-bar-title chain-k">中间链路</span>
            <span class="fold-bar-badge num">${run.length} 步</span>
            <span class="evs">${chainSevs.map((s) => `<i style="--c:${sevColor(s)}" title="${s} 证据"></i>`).join("")}</span>
            <span class="fold-bar-act">${ui.chainCollapsed ? "展开" : "收起"}</span>
          </button>
        </div>`
      : `<span class="chain-k">中间链路</span><span class="num faint">${run.length} 步</span>`;
    out.push(`<div class="chain-box${ui.chainFold ? " is-collapsible" : ""}${ui.chainFold && ui.chainCollapsed ? " is-collapsed" : ""}">
      <div class="chain-head">${head}
        <span class="chain-acts">
          <button type="button" class="band-more band-toggle" data-band hidden>展开全部</button>
          <button type="button" class="band-more fold-all" data-fold-all hidden>全部收起</button>
        </span></div>
      <div class="chain-body">${run.map((i) => msgHTML(t, i, messages[i])).join("")}</div>
      <button type="button" class="band-more band-toggle" data-band hidden>展开全部</button>
    </div>`);
    run = [];
  };
  for (let i = activeStartIdx; i < messages.length; i += 1) {
    const m = messages[i];
    if (CHAIN_KINDS.has(m.k)) {
      flush();
      out.push(msgHTML(t, i, m));
      sawActiveChain = true;
      if (m.k === "user" && !S.sessionView) {
        const uctx = userCtxHTML(t, i, m);
        if (uctx) out.push(uctx);
      }
      // 系统提示原本在问句之前：挪到问句下面，作为这条链路的第一段
      if (pending.length) {
        run = pending;
        pending = [];
      }
    } else if (!sawActiveChain) {
      pending.push(i);
    } else {
      run.push(i);
    }
  }
  if (pending.length) run = pending.concat(run);
  flush();
  return out.join("");
}

/* Session 总评: only the chat turns, so the page reads Q → A → Q → A instead of
   the full tool/LLM trace. */
function qaHTML(D) {
  const rows = [];
  const traces = D.input.traces || [];
  const multiTurn = traces.reduce(
    (n, tr) => n + (tr.messages || []).filter((m) => m.k === "user").length,
    0,
  ) > 1;
  let turnIdx = 0;
  traces.forEach((tr, t) => {
    (tr.messages || []).forEach((m, i) => {
      if (m.k === "user" || m.k === "answer") {
        if (multiTurn && m.k === "user") {
          rows.push(turnSepHTML(turnIdx));
          turnIdx += 1;
        }
        rows.push(msgHTML(t, i, m));
      }
    });
  });
  return rows.join("") || `<div class="empty">这一组没有 QA 消息</div>`;
}

function isCtxEvidence(ev) {
  if (!ev || ev.m == null || ev.b == null) return false;
  const blk = S.D?.input?.traces?.[ev.t]?.messages?.[ev.m]?.blocks?.[ev.b];
  return isContextBlock(blk);
}

const evSevs = (eids) => [...new Set((eids || []).map((e) => S.D._ix.sev.get(e)).filter(Boolean))]
  .sort((a, b) => SEV.indexOf(b) - SEV.indexOf(a));

/* Chat scene: the user speaks on the right, the answer answers on the left,
   everything the agent did in between is a compact step row. */
function msgHTML(t, i, m) {
  const D = S.D;
  const key = `${t}:${i}`;
  // 单轮视图里只有问句是气泡：回答和链路步骤共用一条轨道，读作「链路 → 回答」；
  // session 总评本来就是 Q→A 对话，回答继续按对话气泡排。
  const chat = m.k === "user" || (m.k === "answer" && S.sessionView);
  const hasCtx = m.k === "user" && (m.blocks || []).some(isContextBlock);
  const evIds = hasCtx && !S.sessionView
    ? (m.ev || []).filter((e) => !isCtxEvidence(D.evidence[e]))
    : (m.ev || []);
  const sevs = evSevs(evIds);
  const answerText = compareFolds && m.k === "answer"
    ? (m.blocks || []).map((b) => (b.x || []).filter((x) => typeof x === "string").join("")).join("\n")
    : "";
  const answerFold = compareFolds && m.k === "answer" && (S.closedAnswers.has(key) || isLongFoldText(answerText, 280, 4));
  const foldable = answerFold || !FOLD_OPEN.has(m.k);
  const folded = answerFold ? S.closedAnswers.has(key) : (!FOLD_OPEN.has(m.k) && !S.open.has(key));
  const time = m.dur != null ? `<span class="num dur">${m.dur >= 1000 ? fmt(m.dur / 1000, 1) + " s" : m.dur + " ms"}</span>` : "";
  const userTs = m.k === "user" ? userMessageTime(D, t, m) : null;
  const tsHTML = userTs ? `<span class="msg-ts num">${esc(userTs.label)}</span>` : "";
  const who = KIND[m.k] || m.k;
  const firstUser = t === 0 ? (S.D?.input?.traces?.[0]?.messages?.findIndex((x) => x.k === "user") ?? -1) : -1;
  const trans = t === 0 && i === firstUser && S.D.question_zh && S.D.question_zh !== S.D.question ? S.D.question_zh : "";
  const body = blockHTML(t, i, m, hasCtx);
  const hasBody = body || trans;
  const topInner = m.k === "user"
    ? `<span class="who">${who}</span>${tsHTML}<span class="evs">${sevs.map((s) => `<i style="--c:${sevColor(s)}" title="${s} 证据"></i>`).join("")}</span>`
    : `<span class="who">${who}</span>
      <span class="num idx faint">#${i}</span>
      ${tsHTML || (m.name ? `<span class="mname">${esc(m.name)}</span>` : m.model ? `<span class="faint">${esc(m.model)}</span>` : '<span></span>')}
      ${time}
      ${!foldable || !hasBody ? '<span></span>' : `<button type="button" class="toggle" data-fold="${key}"${answerFold ? ' data-fold-kind="answer"' : ""}>${folded ? "展开" : "收起"}</button>`}
      <span class="evs">${sevs.map((s) => `<i style="--c:${sevColor(s)}" title="${s} 证据"></i>`).join("")}</span>`;
  return `<div class="msg k-${m.k}${chat ? " is-chat" : ""}${answerFold ? " is-foldable" : ""}${folded ? " is-folded" : ""}" id="${prefix}m-${t}-${i}" data-key="${key}">
    ${chat ? "" : '<span class="msg-dot" aria-hidden="true"></span>'}
    <div class="msg-body"><div class="msg-top">${topInner}</div>
      ${body}${trans ? `<div class="msg-zh">${esc(trans)}</div>` : ""}</div></div>`;
}

function userCtxHTML(t, i, m) {
  const { context } = splitUserBlocks(m.blocks);
  if (!context.length) return "";
  const D = S.D;
  const key = `${t}:${i}`;
  const open = S.openCtx.has(key);
  const meta = contextMeta(context);
  const ctxEvIds = (m.ev || []).filter((e) => isCtxEvidence(D.evidence[e]));
  const sevs = evSevs(ctxEvIds);
  const body = open
    ? `<div class="uctx-body">${meta.sections.map((sec) => {
        const blkKey = `${t}:${i}:${sec.bi}`;
        const secEvs = (D._ix.byBlock.get(blkKey) || []).filter((e) => D.evidence[e].src === "attr");
        const secSevs = evSevs(secEvs);
        const sevHTML = secSevs.length
          ? `<span class="evs">${secSevs.map((s) => `<i style="--c:${sevColor(s)}" title="${s} 证据"></i>`).join("")}</span>`
          : "";
        if (sec.empty) {
          const subOpen = S.openCtxSub.has(blkKey);
          return `<div class="uctx-sec is-empty${subOpen ? " is-open" : ""}">
            <button type="button" class="uctx-sub-head" data-uctx-sub="${blkKey}" aria-expanded="${subOpen}">
              <span class="fold-caret" aria-hidden="true"></span>
              <span class="uctx-sec-title">${esc(sec.label)}</span>
              <span class="num faint">${fmt(sec.chars)} 字</span>
              ${sevHTML}
              <span class="uctx-act">${subOpen ? "收起模板" : "查看模板"}</span>
            </button>
            ${subOpen ? `<div class="blk" data-blk="${blkKey}">${pieceHTML(t, i, sec.bi, sec.b, "context")}</div>` : ""}
          </div>`;
        }
        return `<div class="uctx-sec${sec.b.l === "context:attachments" ? " is-att" : ""}">
          <div class="uctx-sec-head">
            <span class="uctx-sec-title">${esc(sec.label)}</span>
            <span class="num faint">${fmt(sec.chars)} 字</span>
            ${sevHTML}
          </div>
          <div class="blk" data-blk="${blkKey}">${pieceHTML(t, i, sec.bi, sec.b, "context")}</div>
        </div>`;
      }).join("")}</div>`
    : "";
  return `<div class="user-ctx${open ? " is-open" : ""}" id="${prefix}uctx-${t}-${i}" data-key="${key}">
    <div class="uctx-card">
      <button type="button" class="uctx-head" data-uctx-toggle="${key}" aria-expanded="${open}">
        <span class="fold-caret" aria-hidden="true"></span>
        <span class="uctx-title">注入上下文</span>
        ${meta.hasAttachments ? `<span class="uctx-badge is-att">含附件/URL</span>` : ""}
        <span class="uctx-meta num">共 ${fmt(meta.totalChars)} 字</span>
        <span class="evs">${sevs.map((s) => `<i style="--c:${sevColor(s)}" title="${s} 证据"></i>`).join("")}</span>
        <span class="uctx-act">${open ? "收起" : "展开"}</span>
      </button>
      ${body}
    </div>
  </div>`;
}

function blockHTML(t, mi, m, excludeCtx = false) {
  const blocks = (m.blocks || [])
    .map((b, bi) => ({ b, bi }))
    .filter(({ b }) => {
      if (excludeCtx && isContextBlock(b)) return false;
      const text = b.x.map((x) => (typeof x === "string" ? x : "")).join("").trim();
      const bare = text.replace(/^```(?:json)?\s*/i, "").replace(/```$/, "").trim();
      return bare && !["[]", "{}", "null"].includes(bare);
    });
  if (!blocks.length) return "";
  return blocks
    .map(({ b, bi }) => {
      const lab = b.l === "think" ? "思考" : b.l && b.l.startsWith("call:") ? `→ ${b.l.slice(5)}` : "";
      const body = pieceHTML(t, mi, bi, b, m.k);
      return `${lab ? `<span class="blk-label">${esc(lab)}</span>` : ""}<div class="blk${b.f === "json" ? " is-json" : ""}" data-blk="${t}:${mi}:${bi}">${body}</div>`;
    })
    .join("");
}

function markHTML(cover, body) {
  const cx = cover.find((k) => k.src === "compact");
  if (cx) return `<mark class="cx" data-e="${cx.e[0]}">${body}</mark>`;
  const attr = cover.filter((k) => k.src === "attr");
  const e = attr.flatMap((k) => k.e);
  return `<mark class="ev" data-e="${e.join(" ")}" style="--c:${sevColor(S.D._ix.sev.get(e[0]))}">${body}</mark>`;
}

function blockPagerHTML(blkKey, pageIdx, totalPages, totalChars, evPages, pos) {
  const nav = pageWindow(pageIdx, totalPages)
    .map((item) => {
      if (item === "…") return `<span class="blk-pager-gap" aria-hidden="true">…</span>`;
      const cur = item === pageIdx;
      const hasEv = evPages.has(item);
      return `<button type="button" class="${cur ? "is-current" : ""}${hasEv ? " has-ev" : ""}" data-blk="${blkKey}" data-blk-page="${item}"${cur ? ' aria-current="page"' : ""}${hasEv ? ' title="此页含归因证据"' : ""}>${item + 1}</button>`;
    })
    .join("");
  return `<div class="blk-pager is-${pos}">
    <span class="blk-pager-info">共 ${fmt(totalChars)} 字 · 第 ${pageIdx + 1}/${totalPages} 页</span>
    <span class="blk-pager-nav">
      <button type="button" data-blk="${blkKey}" data-blk-page="${Math.max(0, pageIdx - 1)}" aria-label="上一页"${pageIdx === 0 ? " disabled" : ""}>‹</button>
      ${nav}
      <button type="button" data-blk="${blkKey}" data-blk-page="${Math.min(totalPages - 1, pageIdx + 1)}" aria-label="下一页"${pageIdx >= totalPages - 1 ? " disabled" : ""}>›</button>
    </span>
  </div>`;
}

function pieceHTML(t, mi, bi, b, kind = "") {
  const D = S.D;
  const plain = kind === "answer";
  const gaps = b.x.some((x) => typeof x !== "string");
  // The final answer is prose we want to read: give Markdown precedence over
  // per-character evidence highlighting, which would otherwise leave raw
  // tables/lists on screen. Evidence dots stay in the message header.
  const ids = (D._ix.byBlock.get(`${t}:${mi}:${bi}`) || []).filter((e) => D.evidence[e].src === "attr" || e === S.active);
  const marks = ids
    .filter((e) => D.evidence[e].o)
    .map((e) => ({ e: [e], src: D.evidence[e].src, s: D.evidence[e].o[0], z: D.evidence[e].o[1] }));

  if (!gaps) {
    let fullText = b.x.join("");
    let localMarks = marks;
    if (kind === "user") {
      const match = USER_STAMP_RE.exec(fullText);
      if (match && fullText.slice(match[0].length).trim()) {
        const shift = match[0].length;
        fullText = fullText.slice(shift);
        localMarks = marks
          .map((k) => ({ ...k, s: Math.max(0, k.s - shift), z: Math.max(0, k.z - shift) }))
          .filter((k) => k.z > k.s);
      }
    }
    const pages = splitBlockPages(fullText, blockPageLimit(kind, b.l));
    if (pages.length <= 1) {
      if (plain) {
        const html = renderContent(fullText, b.f);
        const attr = localMarks.filter((k) => k.src === "attr");
        return attr.length ? `<div class="md-find" data-src="${t}:${mi}:${bi}" data-ev="${attr.map((k) => k.e[0]).join(" ")}">${html}</div>` : html;
      }
      if (!localMarks.length) return renderContent(fullText, b.f);
      return segment(fullText, localMarks, markHTML, b.f === "json" ? "plain" : "inline");
    }
    const blkKey = `${t}:${mi}:${bi}`;
    const pageIdx = Math.max(0, Math.min(pages.length - 1, S.blockPages.get(blkKey) ?? 0));
    const pg = pages[pageIdx];
    const local = localMarks
      .filter((k) => k.s < pg.end && k.z > pg.start)
      .map((k) => ({
        s: Math.max(0, k.s - pg.start),
        z: Math.min(pg.text.length, k.z - pg.start),
        e: k.e,
        src: k.src,
      }));
    const evPages = new Set();
    localMarks.forEach((k) => {
      if (k.src !== "attr") return;
      const p0 = pageIndexForOffset(pages, k.s);
      const p1 = pageIndexForOffset(pages, Math.max(k.s, k.z - 1));
      for (let p = p0; p <= p1; p += 1) evPages.add(p);
    });
    let pageBody;
    if (plain) {
      const html = renderContent(pg.text, b.f);
      const attr = local.filter((k) => k.src === "attr");
      pageBody = attr.length
        ? `<div class="md-find" data-src="${blkKey}" data-page-start="${pg.start}" data-page-end="${pg.end}" data-ev="${attr.map((k) => k.e[0]).join(" ")}">${html}</div>`
        : html;
    } else if (local.length) {
      pageBody = segment(pg.text, local, markHTML, b.f === "json" ? "plain" : "inline");
    } else {
      pageBody = renderContent(pg.text, b.f);
    }
    const topPager = blockPagerHTML(blkKey, pageIdx, pages.length, fullText.length, evPages, "top");
    const bottomPager = blockPagerHTML(blkKey, pageIdx, pages.length, fullText.length, evPages, "bottom");
    return `${topPager}${pageBody}${bottomPager}`;
  }

  // Legacy fallback for pre-pagination cached detail payloads that still contain `{g}` gaps.
  if (!marks.length) {
    return b.x
      .map((x) => (typeof x === "string" ? `<span class="piece">${esc(x)}</span>` : `<span class="gap">··· 省略 ${fmt(x.g)} 字 ···</span>`))
      .join("");
  }
  let pos = 0;
  return b.x
    .map((x) => {
      if (typeof x !== "string") {
        pos += x.g;
        return `<span class="gap">··· 省略 ${fmt(x.g)} 字 ···</span>`;
      }
      const local = marks
        .filter((k) => k.s < pos + x.length && k.z > pos)
        .map((k) => ({ s: Math.max(0, k.s - pos), z: Math.min(x.length, k.z - pos), e: k.e, src: k.src }));
      pos += x.length;
      return segment(x, local, markHTML, b.f === "json" ? "plain" : "inline");
    })
    .join("");
}

/* Evidence inside a Markdown-rendered answer: find each quote in the rendered text (ignoring
   whitespace and Markdown syntax, which rendering drops) and wrap the covered runs in marks.
   A quote that cannot be found still shows as its thread plus the header swatches. */
const MD_NOISE = /[\s*_`#>|~\\-]/;
function markProse(scope) {
  $$(".md-find:not([data-done])", scope).forEach((host) => {
    host.dataset.done = "1";
    const [t, mi, bi] = host.dataset.src.split(":").map(Number);
    const block = S.D.input.traces[t]?.messages[mi]?.blocks[bi];
    if (!block) return;
    const text = block.x.join("");
    const pStart = host.dataset.pageStart != null ? Number(host.dataset.pageStart) : 0;
    const pEnd = host.dataset.pageEnd != null ? Number(host.dataset.pageEnd) : text.length;
    const nodes = [];
    const walk = document.createTreeWalker(host, NodeFilter.SHOW_TEXT);
    let flat = "";
    const at = [];   // flat index → [node index, offset]
    for (let n = walk.nextNode(); n; n = walk.nextNode()) {
      const v = n.nodeValue;
      for (let k = 0; k < v.length; k += 1) {
        if (MD_NOISE.test(v[k])) continue;
        flat += v[k];
        at.push([nodes.length, k]);
      }
      nodes.push(n);
    }
    const spans = new Map();   // "node:start:end" → [node index, start, end, [eid…]]
    host.dataset.ev.split(" ").map(Number).forEach((e) => {
      const ev = S.D.evidence[e];
      const s0 = Math.max(pStart, ev.o[0]);
      const s1 = Math.min(pEnd, ev.o[1]);
      if (s1 <= s0) return;
      const want = text.slice(s0, s1).replace(/^\s*\d+\.\s/gm, "").split("").filter((c) => !MD_NOISE.test(c)).join("");
      if (want.length < 2) return;
      let p = flat.indexOf(want);
      let len = want.length;
      if (p < 0 && want.length > 24) {
        p = flat.indexOf(want.slice(0, 24));
        len = 24;
      }
      if (p < 0) return;
      const [n0, o0] = at[p];
      const [n1, o1] = at[p + len - 1];
      for (let n = n0; n <= n1; n += 1) {
        const a = n === n0 ? o0 : 0;
        const z = n === n1 ? o1 + 1 : nodes[n].nodeValue.length;
        const k = `${n}:${a}:${z}`;
        if (spans.has(k)) spans.get(k)[3].push(e);
        else spans.set(k, [n, a, z, [e]]);
      }
    });
    // Wrap from the end so earlier offsets stay valid while text nodes split; two problems that
    // cite the same sentence share one mark (jump highlights it whichever side was clicked).
    [...spans.values()].sort((a, b) => b[0] - a[0] || b[1] - a[1]).forEach(([n, a, z, ids]) => {
      const node = nodes[n];
      if (z <= a || z > node.nodeValue.length) return;
      const range = document.createRange();
      range.setStart(node, a);
      range.setEnd(node, z);
      const mark = document.createElement("mark");
      mark.className = "ev";
      mark.dataset.e = ids.join(" ");
      mark.style.setProperty("--c", sevColor(S.D._ix.sev.get(ids[0])));
      range.surroundContents(mark);
    });
  });
}

function rerenderMsg(t, i) {
  const msg = S.D?.input?.traces?.[t]?.messages?.[i];
  if (!msg) return;
  const el = $(`#${prefix}m-${t}-${i}`, root);
  if (el) {
    const inHist = el.closest(".hist-box");
    if (inHist) {
      const { historyTurns } = extractTurnHistory(S.D, t, S.D?.input?.traces?.[t]?.messages || []);
      if (historyTurns.length) {
        inHist.outerHTML = historyBoxHTML(t, historyTurns);
        markProse($(`#${prefix}hist-${t}`, root));
      }
    } else {
      el.outerHTML = msgHTML(t, i, msg);
      markProse($(`#${prefix}m-${t}-${i}`, root));
    }
  }
  const uctx = $(`#${prefix}uctx-${t}-${i}`, root);
  if (uctx) {
    uctx.outerHTML = userCtxHTML(t, i, msg);
  }
  // 中间链路盒子高度封顶后，展开/收起某一步不会改变盒子高度（也就不会触发 ResizeObserver），
  // 里面步骤的位置变了，连线得手动重画一次。
  scheduleThreadsCompensate();
}

/* 记录整条带在屏幕上的位置，重排（展开 / 收起）后把它还原，不把人甩到别处。 */
function keepBand() {
  const sbody = $(`#${prefix}sbody`, root);
  const band = $(`#${prefix}sanatomy`, root);
  if (!sbody || !band) return () => {};
  const offset = band.getBoundingClientRect().top - sbody.getBoundingClientRect().top;
  const y = sbody.scrollTop + offset;
  return () => requestAnimationFrame(() => requestAnimationFrame(() => { sbody.scrollTop = y - offset; }));
}

function onInputClick(e) {
  const hrToggle = e.target.closest('[data-act="toggle-hr"]');
  if (hrToggle) {
    e.stopPropagation();
    toggleHumanRead();
    return;
  }
  const histAllQ = e.target.closest("[data-hist-all-q]");
  if (histAllQ) {
    const t = Number(histAllQ.dataset.histAllQ);
    const msgs = S.D?.input?.traces?.[t]?.messages || [];
    const { historyTurns } = extractTurnHistory(S.D, t, msgs);
    const allQClosed = historyTurns.length > 0 && historyTurns.every((turn) => S.histClosedQ.has(`${t}:${turn.turnNo}`));
    historyTurns.forEach((turn) => {
      const k = `${t}:${turn.turnNo}`;
      S.openHistTurns.add(k);
      if (allQClosed) S.histClosedQ.delete(k);
      else S.histClosedQ.add(k);
    });
    S.openHistory = true;
    const box = $(`#${prefix}hist-${t}`, root);
    if (box) {
      box.outerHTML = historyBoxHTML(t, historyTurns);
      markProse($(`#${prefix}hist-${t}`, root));
    }
    scheduleThreadsCompensate();
    return;
  }
  const histAllA = e.target.closest("[data-hist-all-a]");
  if (histAllA) {
    const t = Number(histAllA.dataset.histAllA);
    const msgs = S.D?.input?.traces?.[t]?.messages || [];
    const { historyTurns } = extractTurnHistory(S.D, t, msgs);
    const allAClosed = historyTurns.length > 0 && historyTurns.every((turn) => S.histClosedA.has(`${t}:${turn.turnNo}`));
    historyTurns.forEach((turn) => {
      const k = `${t}:${turn.turnNo}`;
      S.openHistTurns.add(k);
      if (allAClosed) S.histClosedA.delete(k);
      else S.histClosedA.add(k);
    });
    S.openHistory = true;
    const box = $(`#${prefix}hist-${t}`, root);
    if (box) {
      box.outerHTML = historyBoxHTML(t, historyTurns);
      markProse($(`#${prefix}hist-${t}`, root));
    }
    scheduleThreadsCompensate();
    return;
  }
  const histPart = e.target.closest("[data-hist-part]");
  if (histPart) {
    const raw = histPart.dataset.histPart || "";
    const [kind, ts, turnStr] = raw.split(":");
    const t = Number(ts);
    const key = `${ts}:${turnStr}`;
    const targetSet = kind === "q" ? S.histClosedQ : S.histClosedA;
    if (targetSet.has(key)) targetSet.delete(key);
    else targetSet.add(key);
    const msgs = S.D?.input?.traces?.[t]?.messages || [];
    const { historyTurns } = extractTurnHistory(S.D, t, msgs);
    const box = $(`#${prefix}hist-${t}`, root);
    if (box) {
      box.outerHTML = historyBoxHTML(t, historyTurns);
      markProse($(`#${prefix}hist-${t}`, root));
    }
    scheduleThreadsCompensate();
    return;
  }
  const histAll = e.target.closest("[data-hist-all]");
  if (histAll) {
    const t = Number(histAll.dataset.histAll);
    const msgs = S.D?.input?.traces?.[t]?.messages || [];
    const { historyTurns } = extractTurnHistory(S.D, t, msgs);
    const allOpen = historyTurns.length > 0 && historyTurns.every((turn) => S.openHistTurns.has(`${t}:${turn.turnNo}`));
    historyTurns.forEach((turn) => {
      const k = `${t}:${turn.turnNo}`;
      if (allOpen) S.openHistTurns.delete(k);
      else S.openHistTurns.add(k);
    });
    const box = $(`#${prefix}hist-${t}`, root);
    if (box) {
      box.outerHTML = historyBoxHTML(t, historyTurns);
      markProse($(`#${prefix}hist-${t}`, root));
    }
    scheduleThreadsCompensate();
    return;
  }
  const histTurnBtn = e.target.closest("[data-hist-turn-toggle]");
  if (histTurnBtn) {
    const key = histTurnBtn.dataset.histTurnToggle;
    const t = Number(key.split(":")[0]);
    if (S.openHistTurns.has(key)) S.openHistTurns.delete(key);
    else S.openHistTurns.add(key);
    const msgs = S.D?.input?.traces?.[t]?.messages || [];
    const { historyTurns } = extractTurnHistory(S.D, t, msgs);
    const box = $(`#${prefix}hist-${t}`, root);
    if (box) {
      box.outerHTML = historyBoxHTML(t, historyTurns);
      markProse($(`#${prefix}hist-${t}`, root));
    }
    scheduleThreadsCompensate();
    return;
  }
  const histToggle = e.target.closest("[data-hist-toggle]");
  if (histToggle) {
    const t = Number(histToggle.dataset.histToggle || S.trace || 0);
    S.openHistory = !S.openHistory;
    if (S.openHistory) {
      const msgs = S.D?.input?.traces?.[t]?.messages || [];
      const { historyTurns } = extractTurnHistory(S.D, t, msgs);
      const hasAnyTurnOpen = historyTurns.some((turn) => S.openHistTurns.has(`${t}:${turn.turnNo}`));
      if (!hasAnyTurnOpen && historyTurns.length <= 3) {
        historyTurns.forEach((turn) => S.openHistTurns.add(`${t}:${turn.turnNo}`));
      }
      const box = histToggle.closest(".hist-box");
      if (box) {
        box.outerHTML = historyBoxHTML(t, historyTurns);
        markProse($(`#${prefix}hist-${t}`, root));
      }
    } else {
      const box = histToggle.closest(".hist-box");
      box?.classList.remove("is-open");
      histToggle.setAttribute("aria-expanded", "false");
      const act = $(".hist-act", histToggle);
      if (act) act.textContent = "展开";
      const acts = box ? $(".hist-actions", box) : null;
      if (acts) acts.hidden = true;
    }
    scheduleThreadsCompensate();
    return;
  }
  const chainFold = e.target.closest("[data-chain-fold]");
  if (chainFold) {
    S.folds.chain = !S.folds.chain;
    const box = chainFold.closest(".chain-box");
    box?.classList.toggle("is-collapsed", !S.folds.chain);
    chainFold.setAttribute("aria-expanded", String(S.folds.chain));
    const act = $(".fold-bar-act", chainFold);
    if (act) act.textContent = S.folds.chain ? "收起" : "展开";
    scheduleThreadsCompensate();
    return;
  }
  const more = e.target.closest("[data-band]");
  if (more) {
    const sbody = $(`#${prefix}sbody`, root);
    const band = $(`#${prefix}sanatomy`, root);
    // 收起时如果人已经在链路中段（标题行在视口上方），收完要把带子拉回视口顶，
    // 否则会停在链路尾巴 / 回答那一屏，看不到收起来的样子。
    const deep = !!(sbody && band && band.getBoundingClientRect().top < sbody.getBoundingClientRect().top + 4);
    const restore = keepBand();
    S.bandOpen = !S.bandOpen;
    scheduleThreadsCompensate();
    if (deep && !S.bandOpen && sbody && band) {
      requestAnimationFrame(() => requestAnimationFrame(() => {
        sbody.scrollTop += band.getBoundingClientRect().top - sbody.getBoundingClientRect().top;
      }));
    } else {
      restore();
    }
    return;
  }
  // 点证据会逐个展开链路步骤，展开散了一地时一键收回：不用一条一条点「收起」。
  const foldAll = e.target.closest("[data-fold-all]");
  if (foldAll) {
    const keys = $$(`#${prefix}stl .toggle`, root).filter((b) => b.textContent === "收起").map((b) => b.dataset.fold);
    if (!keys.length) return;
    const restore = keepBand();
    keys.forEach((k) => S.open.delete(k));
    keys.forEach((k) => {
      const [t, i] = k.split(":").map(Number);
      rerenderMsg(t, i);
    });
    scheduleThreadsCompensate();
    restore();
    return;
  }
  const uctxToggle = e.target.closest("[data-uctx-toggle]");
  if (uctxToggle) {
    const key = uctxToggle.dataset.uctxToggle;
    const [t, i] = key.split(":").map(Number);
    S.openCtx.has(key) ? S.openCtx.delete(key) : S.openCtx.add(key);
    rerenderMsg(t, i);
    return;
  }
  const uctxSub = e.target.closest("[data-uctx-sub]");
  if (uctxSub) {
    const blkKey = uctxSub.dataset.uctxSub;
    const [t, i] = blkKey.split(":").map(Number);
    S.openCtxSub.has(blkKey) ? S.openCtxSub.delete(blkKey) : S.openCtxSub.add(blkKey);
    rerenderMsg(t, i);
    return;
  }
  const blkPage = e.target.closest("[data-blk-page]");
  if (blkPage && !blkPage.disabled) {
    const blkKey = blkPage.dataset.blk || "";
    const [t, mi] = blkKey.split(":").map(Number);
    const nextPage = Number(blkPage.dataset.blkPage);
    if (!Number.isFinite(t) || !Number.isFinite(mi) || !Number.isFinite(nextPage)) return;
    const fromBottom = !!blkPage.closest(".blk-pager.is-bottom");
    S.blockPages.set(blkKey, nextPage);
    rerenderMsg(t, mi);
    if (fromBottom) {
      const blkEl = $(`#${prefix}m-${t}-${mi} .blk[data-blk="${blkKey}"], #${prefix}uctx-${t}-${mi} .blk[data-blk="${blkKey}"]`, root);
      blkEl?.scrollIntoView({ block: "nearest", behavior: REDUCED ? "auto" : "smooth" });
    }
    return;
  }
  const fold = e.target.closest("[data-fold]");
  if (fold) {
    const [t, i] = fold.dataset.fold.split(":").map(Number);
    const key = fold.dataset.fold;
    if (fold.dataset.foldKind === "answer") {
      S.closedAnswers.has(key) ? S.closedAnswers.delete(key) : S.closedAnswers.add(key);
    } else {
      S.open.has(key) ? S.open.delete(key) : S.open.add(key);
    }
    rerenderMsg(t, i);
    return;
  }
  const tabStep = e.target.closest(`#${prefix}ttabs [data-tpage]`);
  if (tabStep) {
    const pages = Math.max(1, Math.ceil((S.D?.rounds?.length || 0) / TABS_PER_PAGE));
    S.tabPage = Math.max(0, Math.min(pages - 1, (S.tabPage || 0) + Number(tabStep.dataset.tpage)));
    renderTraceTabs();
    return;
  }
  const tab = e.target.closest(`#${prefix}ttabs [data-t]`);
  if (tab) {
    selectRound(tab.dataset.t === "session" ? "session" : Number(tab.dataset.t));
    return;
  }
  const copy = e.target.closest("[data-copy]");
  if (copy) {
    const old = copy.textContent;
    copyText(copy.dataset.copy).then((ok) => {
      copy.textContent = ok ? "已复制" : "复制失败";
      copy.classList.add("done");
      setTimeout(() => {
        copy.textContent = old;
        copy.classList.remove("done");
      }, 1200);
    });
    return;
  }
  const mark = e.target.closest("mark.ev");
  if (mark) {
    const p = S.D._ix.owner.get(Number(mark.dataset.e.split(" ")[0]));
    flash($(`#${prefix}pc-${p}`, root), true);
  }
}

function focusEvidencePage(ev) {
  if (!ev || ev.b == null || !ev.o) return false;
  const msg = S.D?.input?.traces?.[ev.t]?.messages?.[ev.m];
  const blk = msg?.blocks?.[ev.b];
  if (!blk || blk.x.some((x) => typeof x !== "string")) return false;
  const pages = splitBlockPages(blk.x.join(""), blockPageLimit(msg.k, blk.l));
  if (pages.length <= 1) return false;
  const target = pageIndexForOffset(pages, ev.o[0]);
  const key = `${ev.t}:${ev.m}:${ev.b}`;
  const prev = S.blockPages.get(key) ?? 0;
  S.blockPages.set(key, target);
  return prev !== target;
}

function jump(eid) {
  const ev = S.D.evidence[eid];
  if (!ev || ev.m == null) return;
  // session 总评本来就是「问 → 答」的全景，点证据不该把人踢回某一轮：
  // 留在这一页，能定位到那条消息就滚过去。
  if (S.sessionView) return jumpInSession(eid, ev);
  if (ev.t !== S.trace) {
    const at = S.D.rounds?.findIndex((r) => r.trace === ev.t) ?? -1;
    const rr = at >= 0 ? S.D.rounds[at] : null;
    S.trace = ev.t;
    if (rr) {
      S.round = at;
      S.turn = rr.turn;
      S.cturn = rr.compact;
    }
    syncTraceParam();
    renderTrace();
    renderOut();
  }
  const prev = S.active;
  S.active = eid;
  if (prev != null && S.D.evidence[prev]) rerenderMsg(S.D.evidence[prev].t, S.D.evidence[prev].m);
  const ctxEv = isCtxEvidence(ev);
  if (ctxEv) {
    S.openCtx.add(`${ev.t}:${ev.m}`);
    const blk = S.D.input?.traces?.[ev.t]?.messages?.[ev.m]?.blocks?.[ev.b];
    if (blk?.l === "context:attachments_empty") S.openCtxSub.add(`${ev.t}:${ev.m}:${ev.b}`);
  } else {
    S.open.add(`${ev.t}:${ev.m}`);
  }
  if (compareFolds && S.D.input?.traces?.[ev.t]?.messages?.[ev.m]?.k === "answer") {
    S.closedAnswers.delete(`${ev.t}:${ev.m}`);
  }
  focusEvidencePage(ev);
  rerenderMsg(ev.t, ev.m);
  const { historyTurns } = extractTurnHistory(S.D, ev.t, S.D.input?.traces?.[ev.t]?.messages || []);
  const histHit = historyTurns.find((turn) => turn.startIdx >= 0 && ev.m >= turn.startIdx && ev.m < turn.endIdx);
  if (histHit) {
    const turnKey = `${ev.t}:${histHit.turnNo}`;
    S.openHistory = true;
    S.openHistTurns.add(turnKey);
    S.histClosedQ.delete(turnKey);
    S.histClosedA.delete(turnKey);
    const box = $(`#${prefix}hist-${ev.t}`, root);
    if (box) {
      box.outerHTML = historyBoxHTML(ev.t, historyTurns);
      markProse($(`#${prefix}hist-${ev.t}`, root));
    }
  }
  let el = $(ctxEv ? `#${prefix}uctx-${ev.t}-${ev.m}` : `#${prefix}m-${ev.t}-${ev.m}`, root);
  if (!el && histHit) {
    el = $(`#${prefix}hist-${ev.t} [data-hist-turn="${histHit.turnNo}"] .hist-a`, root)
      || $(`#${prefix}hist-${ev.t} [data-hist-turn="${histHit.turnNo}"]`, root);
  }
  if (!el) { threadFocus?.(hoverPid); return; }   // 数据里点到一条这一轮没渲染出来的消息
  // 证据落在被「收起」的渐隐里时，先展开整条带：否则跳过去看到的是被遮住的步骤。
  if (underClip(el)) S.bandOpen = true;
  $$("mark.on", root).forEach((m) => m.classList.remove("on"));
  $$(`mark[data-e~="${eid}"]`, el).forEach((m) => m.classList.add("on"));
  threadFocus?.(hoverPid);
  // 展开会让三列重排，等重排落地再滚，落点才是最终的。
  requestAnimationFrame(() => requestAnimationFrame(() => {
    const target = $(`mark[data-e~="${eid}"]`, el) || el;
    if (!target || !target.isConnected) return;
    target.scrollIntoView({ block: "center", behavior: REDUCED ? "auto" : "smooth" });
    flash(el);
  }));
}

/* 元素是否被某个「收起」容器的渐隐线挡在下面（看不见）。 */
function underClip(el) {
  if (!el) return false;
  const box = $(`#${prefix}sanatomy`, root);
  for (let p = el.parentElement; p && p !== box; p = p.parentElement) {
    if (p.classList.contains("is-clip") && el.getBoundingClientRect().top >= p.getBoundingClientRect().bottom - 0.5) return true;
  }
  return false;
}

/* session 总评里点证据：只在这一页里定位。总评只铺了问答消息，证据落在中间步骤时
   退到同一轮最近的那条问答，至少让人知道是哪一轮。 */
function jumpInSession(eid, ev) {
  if (focusEvidencePage(ev)) rerenderMsg(ev.t, ev.m);
  const msgs = S.D.input.traces?.[ev.t]?.messages || [];
  const pick = (i) => {
    const m = msgs[i];
    return m && (m.k === "user" || m.k === "answer") ? $(`#${prefix}m-${ev.t}-${i}`, root) : null;
  };
  let el = pick(ev.m);
  for (let i = ev.m - 1; i >= 0 && !el; i -= 1) el = pick(i);
  for (let i = ev.m + 1; i < msgs.length && !el; i += 1) el = pick(i);
  S.active = eid;
  $$("mark.on", root).forEach((m) => m.classList.remove("on"));
  if (el) {
    $$(`mark[data-e~="${eid}"]`, el).forEach((m) => m.classList.add("on"));
    flash(el);
    // 回答动辄几千像素，按整条消息居中会落到它的中段；直接滚到被引用的那句话。
    const target = $(`mark[data-e~="${eid}"]`, el) || el;
    target.scrollIntoView({ block: "center", behavior: REDUCED ? "auto" : "smooth" });
  }
  threadFocus?.(hoverPid);
  scheduleThreadsCompensate();
}

/* ---------------------------------------------------------------- evidence threads */
let threadFrame = 0;
let threadRealign = false;
let threadTimers = [];
let threadObs = null;
let hoverPid = null;   // 当前指针压在哪个问题卡上
let threadFocus = null;   // 高亮某张卡对应的连线 / 消息；跳到证据后要重新点一次

function wireThreads() {
  const box = $(`#${prefix}sanatomy`, root);
  if (!box) return;
  const focus = (pid) => {
    const svg = $(".threads svg", box);
    if (!svg) return;
    const prob = pid == null || !S.D ? null : S.D.attribution.problems.find((p) => p.id === pid);
    // 证据按「轮次:消息」定位，session 总评里同一张卡可能落在多轮上。
    const msgs = new Set();
    const uctxs = new Set();
    const addTarget = (ev) => {
      if (!ev || ev.m == null) return;
      if (isCtxEvidence(ev)) uctxs.add(`${ev.t}:${ev.m}`);
      else msgs.add(`${ev.t}:${ev.m}`);
    };
    if (prob) (prob.ev || []).forEach((e) => addTarget(S.D.evidence?.[e]));
    const evs = new Set((prob?.ev || []).map(String));
    // 跳转过来的那条证据一直保持高亮：跳转后的滚动会触发 pointerleave / scroll，把悬停焦点清掉，
    // 不能因此把用户刚点开的那句话一起弄丢。
    const pin = S.active != null ? S.D && S.D.evidence[S.active] : null;
    addTarget(pin);
    if (S.active != null) evs.add(String(S.active));
    box.classList.toggle("is-focus", !!prob);
    $$(".msg", box).forEach((m) => m.classList.toggle("on", msgs.has(m.dataset.key)));
    $$(".user-ctx", box).forEach((c) => c.classList.toggle("on", uctxs.has(c.dataset.key)));
    $$("mark.ev", box).forEach((m) => m.classList.toggle("on", m.dataset.e.split(" ").some((e) => evs.has(e))));
    $$("path", svg).forEach((p) => p.classList.toggle("on", p.dataset.p === String(pid)));
  };
  threadFocus = focus;
  const trackHover = (e) => {
    const c = e.target.closest(".pcard");
    const pid = c ? cardPid(c) : null;
    if (pid === hoverPid) return;
    hoverPid = pid;
    focus(pid);
  };
  // 用 pointermove 而不是 pointerover：从卡片挪到对话上也要立刻复位，
  // 否则整页停在「聚焦」的淡化样式里出不来。
  box.addEventListener("pointermove", trackHover);
  box.addEventListener("pointerleave", () => {
    hoverPid = null;
    focus(null);
  });
  // 滚动时卡片从指针下面走开，pointermove 不会再触发：同样主动清掉。
  // 只有一个滚动面（#sbody），滚动只是整体位移，连线坐标相对容器不变，不用重画。
  $(`#${prefix}sbody`, root)?.addEventListener("scroll", () => {
    if (hoverPid == null) return;
    hoverPid = null;
    focus(null);
  }, { passive: true });
  threadFlow($(".threads svg", box));
  if (threadObs) threadObs.disconnect();
  threadObs = new ResizeObserver(scheduleThreads);
  threadObs.observe(box);
  // 只有一个滚动面（#sbody），滚动的只是整体位移，连线坐标相对容器不变，不用重画；
  // 折叠、换轮、字号变化仍由 ResizeObserver 与补偿重画覆盖。
  const stl = $(`#${prefix}stl`, root);
  if (stl) threadObs.observe(stl);
  if (!threadsBound) {
    threadsBound = true;
    window.addEventListener("resize", onThreadResize, { passive: true });
    window.addEventListener("load", onThreadLoad, { once: true });
  }
}

/* 整块重绘（换轮 / 换 session / 折叠 / 切筛选）后字号与高度要下一拍才稳定，
   这时才需要那一串补偿重画；单纯的滚动位移不需要。 */
function scheduleThreadsCompensate() {
  scheduleThreads.compensate = true;
  scheduleThreads();
}

function scheduleThreads(realign = true) {
  // 盒内滚动（长链封顶后）只挪了消息半径内，重画连线就够；重排才需要重新量列。
  if (realign !== false) threadRealign = true;
  if (threadFrame) return;
  threadFrame = requestAnimationFrame(() => {
    threadFrame = 0;
    const align = threadRealign;
    threadRealign = false;
    drawThreads(align);
    syncFoldAll();
    // 首屏的字号、折叠状态、上方概览/点评的高度都会在下一拍才稳定；
    // 位置一变连线就得重画，否则出入点会落在旧位置上。
    // 首屏与后续重排（滚动条出现、折叠态、字体）都会让消息位置变；跑一串补偿重画，
    // 每次都很便宜（几十条 path），比监听所有祖先元素稳。
    if (!scheduleThreads.compensate) return;
    scheduleThreads.compensate = false;
    threadTimers.forEach(clearTimeout);
    threadTimers = [220, 600, 1200, 2400].map((ms) => setTimeout(() => drawThreads(), ms));
  });
}

/* 轨迹 / 中间链路 / 归因卡片合成一个矩形：三列上沿都落在链路第一步
   （这一轮没有链路时退回到对话第一条），下沿落在同一条线上。
   三列内容量天生不同，所以定高时给每列留一点拉伸余量（自然高度的 20%，上限 160px），
   谁比这条线高就谁自己滚动：既不会用大片留白换对齐，也不会让某一列拖出几千像素的长条。 */
function alignColumns() {
  const box = $(`#${prefix}sanatomy`, root);
  const stl = $(`#${prefix}stl`, root);
  const outT = $(`#${prefix}sout > .out`, root);
  const trajFold = compareFolds ? $(`#${prefix}sout > .out.traj-fold`, root) : null;
  const flow = trajFold?.classList.contains("is-collapsed") ? null : $(`#${prefix}sout .cflow`, root);
  const outP = $(`#${prefix}sattr > .out`, root);
  const group = $(`#${prefix}sattr .tgroup`, root);
  const chainBox = stl ? $(".chain-box", stl) : null;
  const chainFolded = !!(chainBox && chainBox.classList.contains("is-collapsed"));
  const body = stl && !chainFolded ? $(".chain-body", stl) : null;
  // Attribution cards stay fully addressable: only the trace/chain columns use
  // the shared collapsed band and its "展开全部" control.
  const lists = [flow, body].filter(Boolean);
  const bands = $$(".band-toggle", root);
  // 先回到自然高度再量，否则上一轮撑出来的高度会被当成内容高度。
  for (const el of lists) {
    el.style.height = "";
    el.classList.remove("is-band", "is-clip", "is-dense");
  }
  bands.forEach((b) => { b.hidden = true; });
  if (flow) {
    flow.style.marginTop = "";
    flow.classList.remove("is-tight");
    flow.style.removeProperty("--cf-lines");
  }
  if (group) group.style.marginTop = "";
  if (outT) outT.style.paddingTop = "";
  if (outP) outP.style.paddingTop = "";
  if (!box || !stl) return;
  // 展开后链路可能几千像素：标题行吸顶，滚到中段也点得到「收起 / 全部收起」。
  $$(".chain-box", root).forEach((b) => b.classList.toggle("is-open", S.bandOpen));
  const zoom = stl.offsetHeight ? stl.getBoundingClientRect().height / stl.offsetHeight : 1;   // 整页 zoom 时 rect 是放大后的像素
  const s = uiScale();
  // 窄屏是单栏堆叠，对齐关闭。
  if (!matchMedia(`(min-width: ${Math.round(1181 * s)}px)`).matches || root.clientWidth < Math.round(900 * s)) return;
  // Session 总评：左列是「问 → 答」的全景，没有链路也没有轨迹列。右列归因卡片仍然要对齐
  // 到第一段模型回答的顶部（和单轮视图里对齐链路第一步是一个意思），而不是跟着用户问句走。
  if (box.classList.contains("is-session")) {
    const answer = $(".msg.k-answer", stl);
    if (answer && group) group.style.marginTop = `${(answer.getBoundingClientRect().top - group.getBoundingClientRect().top) / zoom}px`;
    return;
  }
  if (!group) return;
  // 上沿的锚点：链路第一步 → 对话第一条 → 该轮没有输入时的空态。
  const anchorEl = (body && $(".msg", body)) || (chainFolded && chainBox ? $(".chain-head", chainBox) : $(".msg", stl)) || stl.firstElementChild;
  if (!anchorEl) return;
  const anchor = anchorEl.getBoundingClientRect().top;
  const pane = $(`#${prefix}sbody`, root);
  // 版本对比的半屏详情按自己那一屏的一半高度收内容；具体数据页仍保留 720 的舒适下限。
  const cap = Math.max(root.closest(".bench-compare") ? 240 : 720, pane ? pane.clientHeight : 900);
  // 自然高度：cflow / tgroup 都是 grid，scrollHeight 就是内容高度。
  const nat = { flow: flow ? flow.scrollHeight : 0, group: group.scrollHeight, body: body ? body.scrollHeight : 0 };
  const tallest = Math.max(nat.flow, nat.body);
  // 每列最多比自然高度多 stretch 这么多（20%，上限 160px）：矮的一列靠行距补，不能靠留白。
  const stretch = (n) => Math.min(160, Math.round(n * 0.2));
  // 只有一项的列没法靠行距补高，不参与定高，否则一张卡就能把整条带压扁。
  const room = (el, n) => (n && el && el.children.length > 1 ? n + stretch(n) : Infinity);
  const folded = Math.min(tallest, cap, room(flow, nat.flow), body ? room(body, nat.body) : Infinity);
  // 一条滚轴：默认把整条带收在一屏内，超出部分先藏进渐隐里；点「展开全部」再把带放开。
  const H = S.bandOpen ? tallest : folded;
  // 链路比这一列高时先收紧行距，收得进去就都不裁。
  const dense = !!(body && nat.body > H + 2);
  if (dense) body.classList.add("is-dense");
  // 轨迹行数多于这一列能分到的高度时逐级压行（3 → 2 → 1 行），能收进去就不用藏。
  if (nat.flow > H) {
    for (const n of [3, 2, 1]) {
      flow.style.setProperty("--cf-lines", String(n));
      flow.classList.toggle("is-tight", n < 3);
      if (flow.scrollHeight <= H) break;
    }
  }
  const toBand = (el, out) => {
    out.style.paddingTop = "0px";
    el.style.marginTop = `${(anchor - el.getBoundingClientRect().top) / zoom}px`;
  };
  if (flow) toBand(flow, outT);
  toBand(group, outP);
  let clipped = 0;
  const fit = (el, natural) => {
    if (natural > H + 2) {
      el.style.height = `${H}px`;
      el.classList.add("is-clip");
      clipped += 1;
      return;
    }
    // 展开后不再把矮的列摊成一片空白：保持自然高度，顶边照旧对齐。
    if (S.bandOpen) {
      if (natural) el.style.height = `${natural}px`;
      return;
    }
    el.style.height = `${H}px`;
    el.classList.add("is-band");
  };
  if (flow) fit(flow, flow.scrollHeight);
  if (body) fit(body, body.scrollHeight);
  // 只有当「收起来」真的藏了内容时才出现；展开后变成「收起」。顶部和底部各一个，长链路不用滚到底才点得到。
  const canFold = clipped > 0 || (S.bandOpen && folded < tallest);
  bands.forEach((b) => {
    b.hidden = !canFold;
    b.textContent = S.bandOpen ? "收起" : "展开全部";
    b.setAttribute("aria-expanded", String(S.bandOpen));
  });
}

/* 「全部收起」只在链路上有步骤被展开时才出现。 */
function syncFoldAll() {
  const on = $$(`#${prefix}stl .toggle`, root).some((b) => b.textContent === "收起");
  $$("[data-fold-all]", root).forEach((b) => { b.hidden = !on; });
}

function drawThreads(realign = true) {
  if (realign) alignColumns();
  const box = $(`#${prefix}sanatomy`, root);
  const svg = box && $(".threads svg", box);
  if (!svg) return;
  if (!S.D) {
    svg.innerHTML = "";
    return;
  }
  const host = svg.getBoundingClientRect();
  if (!host.width) return;
  // 连线坐标统一走 SVG 自己的坐标系：外部分享页整页用 zoom 放大了，
  // getBoundingClientRect 给的是放大后的像素，直接相减会让连线的出入点整体偏移。
  const ctm = svg.getScreenCTM();
  if (!ctm) return;
  const scale = ctm.a || 1;            // zoom 后的实际缩放（外部分享页 >1，内部页 1）
  const inv = ctm.inverse();
  const probe = svg.createSVGPoint();
  const toLocal = (x, y) => {
    probe.x = x;
    probe.y = y;
    return probe.matrixTransform(inv);
  };
  const byId = new Map(S.D.attribution.problems.map((p) => [p.id, p]));
  // 内容被「收起」时，裁掉的部分看不见，连线也不要再画过去。但「裁到哪儿」是每个容器自己的事：
  // 链路盒子和两列各有一条渐隐线，以前统一用链路盒子的下沿，结果链路盒子外面的最终回答
  // （以及比链路盒子更高的那列的卡片）全被顺手裁掉，连线就时有时无。
  const clippedBottom = (el) => {
    let limit = Infinity;
    for (let p = el.parentElement; p && p !== box; p = p.parentElement) {
      if (p.classList.contains("is-clip")) limit = Math.min(limit, p.getBoundingClientRect().bottom);
    }
    return limit;
  };
  let paths = "";
  $$(`#${prefix}sattr .pcard`, root).forEach((card) => {
    const pid = cardPid(card);
    const prob = byId.get(pid);
    if (!prob) return;
    const pr = card.getBoundingClientRect();
    if (pr.top >= clippedBottom(card)) return;   // 被收进渐隐里的卡片
    const end = toLocal(pr.left, pr.top + 22 * scale);
    const x2 = end.x;
    const y2 = end.y;
    const seen = new Set();
    prob.ev.forEach((e) => {
      const ev = S.D.evidence[e];
      const ctxEv = isCtxEvidence(ev);
      const key = ev && `${ev.t}:${ev.m}:${ctxEv ? "ctx" : "msg"}`;
      // 消息 id 自带轮次（m-<trace>-<index>），session 总评把多轮消息铺在同一条时间线上，
      // 所以按证据自己的轮次找，而不是当前选中轮；找不到（该轮这类消息没进总评）就跳过。
      if (!ev || ev.m == null || seen.has(key)) return;
      const msg = $(ctxEv ? `#${prefix}uctx-${ev.t}-${ev.m}` : `#${prefix}m-${ev.t}-${ev.m}`, root);
      if (!msg || msg.closest(".is-collapsed")) return;
      seen.add(key);
      const body = $(".msg-body, .uctx-card", msg) || msg;
      const r = body.getBoundingClientRect();
      const clip = clippedBottom(msg);
      if (r.top >= clip) return;   // 被收进渐隐里的步骤
      // 长回答里证据挂在很靠下的句子：线端跟着被引用的那句话走，不再永远钉在消息顶部。
      const mark = $$("mark.ev", msg).find((m) => m.dataset.e.split(" ").includes(String(e)));
      const mr = mark ? mark.getBoundingClientRect() : null;
      // 折叠着的步骤里 mark 是 display:none，rect 全 0：这种退回消息顶部，别把线画到页面顶上。
      const onMark = !!(mr && mr.width > 1 && mr.height > 1);
      const y = onMark ? mr.top + Math.min(mr.height / 2, 10 * scale) : r.top + Math.min(26 * scale, r.height / 2);
      if (y >= clip) return;   // 指向的那句话被收起来了
      const start = toLocal(r.right, y);
      const x1 = start.x;
      const y1 = start.y;
      const span = Math.max(24, x2 - x1);
      const cls = pid === hoverPid ? "on" : "";
      paths += `<path${cls ? ` class="${cls}"` : ""} data-p="${pid}" data-m="${ev.m}" style="--c:${sevColor(prob.sev)}" d="M${x1} ${y1} C ${x1 + span * 0.55} ${y1}, ${x2 - span * 0.45} ${y2}, ${x2} ${y2}"/>`;
    });
  });
  svg.innerHTML = paths;
}

/* ---------------------------------------------------------------- output */
function renderOut() {
  const D = viewDetail();
  if (!D) return;
  const hasCompact = Boolean(D.compact?.turns?.length);
  const flow = compactHTML(D);
  $(`#${prefix}sout`, root).innerHTML = !hasCompact
    ? (compareFolds
      ? `<div class="out traj-empty-note">
          <div class="fold-card is-empty">
            <div class="fold-bar is-static">
              <span class="fold-caret is-disabled" aria-hidden="true"></span>
              <span class="fold-bar-title fold-k">轨迹</span>
              <span class="fold-bar-badge">暂无 compact 输出</span>
              <span class="fold-bar-act">暂无</span>
            </div>
          </div>
        </div>`
      : `<div class="out">${flow}</div>`)
    : compareFolds
      ? `<div class="out traj-fold${S.folds.traj ? "" : " is-collapsed"}">
          <div class="fold-card">
            <button type="button" class="fold-bar traj-fold-head" data-traj-fold aria-expanded="${S.folds.traj}">
              <span class="fold-caret" aria-hidden="true"></span>
              <span class="fold-bar-title fold-k">轨迹</span>
              <span class="fold-bar-badge">概览与链路</span>
              <span class="fold-bar-act">${S.folds.traj ? "收起" : "展开"}</span>
            </button>
            <div class="traj-fold-body">
              <div id="${prefix}ovBox" class="ov-box"></div>
              <div id="${prefix}ov" class="ov-grid"></div>
              ${flow}
            </div>
          </div>
        </div>`
      : `<div class="out">${flow}</div>`;
  if (compareFolds && hasCompact) {
    renderOverviewItems();
    renderOverview();
  }
  $(`#${prefix}sattr`, root).innerHTML = `<div class="out">${attrHTML(D)}</div>`;
  const anatomy = $(`#${prefix}sanatomy`, root);
  anatomy?.classList.toggle("is-traj-collapsed", compareFolds && hasCompact && !S.folds.traj);
  anatomy?.classList.toggle("is-no-traj", !compareFolds && !hasCompact);
  const hr = hrState();
  opts.onRender?.(D, { round: S.round, turn: S.turn, sessionView: S.sessionView, ...hr });
  requestAnimationFrame(markCmapScroll);
  scheduleThreadsCompensate();
}

const evAt = (ev, multi) => (ev?.m == null ? "未定位" : `${multi ? `${ev.t + 1}·` : ""}#${ev.m}`);

function attrHTML(D) {
  const A = D.attribution || { turns: [], problems: [] };
  const multi = (D.input?.traces?.length || 0) > 1;
  const tax = ctx.data.taxonomy;

  const card = (p, i) => {
    const pat = p.cl && patternOf(tax, p.cl.path);
    const evOne = (e) => {
      const ev = (D.evidence || [])[e];
      if (!ev) return "";
      return `<button type="button" class="evbtn" data-e="${e}"${ev.m == null ? " disabled" : ""}><span class="at">${evAt(ev, multi)}</span><span class="qt">${esc(ev.q)}</span></button>`;
    };
    const evList = p.ev || [];
    const evs = evList.map(evOne).join("");
    const more = [p.ph && ["现象", p.ph], p.why && ["原因", p.why], p.sevr && ["定级理由", p.sevr], p.calc && p.calc.length && ["核算", p.calc.join("\n")]].filter(Boolean);
    const comp = p.fam && p.comp && p.fam !== p.comp ? `${p.fam} › ${p.comp}` : (p.comp || p.fam || "");
    return `<article class="pcard" id="${prefix}pc-${p.id}" data-sev="${esc(p.sev || "")}" style="--c:${sevColor(p.sev)};--i:${i}">
      <div class="pcard-head"><span class="sev-badge">${p.sev || "—"}</span><h3>${esc(p.label)}</h3></div>
      <div class="pcard-meta">${comp ? `<span class="faint">${esc(comp)}</span>` : ""}
        ${p.cl ? `<button type="button" class="path" data-pattern="${p.cl.path}" title="${esc((pat && pat.plain) || "")}"><span class="mono">${p.cl.path}</span><span>${esc(pat ? pat.name : "")}</span></button>` : `<span class="faint">未聚类</span>`}</div>
      ${more.length ? `<details class="pcard-more"><summary>${more.map(([k]) => k).join(" · ")}</summary><dl>${
        more.map(([k, v]) => `<dt>${k}</dt><dd${k === "核算" ? ' class="mono"' : ""}>${esc(v)}</dd>`).join("")
      }</dl></details>` : ""}
      ${evList.length ? `<details class="pcard-more pcard-evidence"><summary>证据 ${evList.length}</summary><div class="evlist">${evs}</div></details>` : ""}</article>`;
  };
  const order = (ids) => (ids || []).map((i) => (A.problems || [])[i]).filter(Boolean).sort((a, b) => SEV.indexOf(a.sev) - SEV.indexOf(b.sev));
  const group = (ids, round = null) => {
    const cards = order(ids);
    if (!cards.length) return "";
    return `<section class="tgroup"${round != null ? ` id="${prefix}round-${round}" data-round="${round}"` : ""}>${cards.map(card).join("")}</section>`;
  };
  const turns = A.turns || [];
  const turn = D.rounds?.[S.round]?.turn ?? S.turn ?? S.round;
  const current = turns.length ? turns[Math.max(0, Math.min(turn, turns.length - 1))] : null;
  let body = S.sessionView ? group(A.session_problems || []) : (current ? group(current.problems, S.round) : "");
  return body || `<div class="empty">${S.sessionView ? "未发现跨 trace 问题" : "本轮未发现问题"}</div>`;
}

function renderOverview() {
  const ov = $(`#${prefix}ov`, root);
  if (!ov) return;
  requestAnimationFrame(() => {
    if (!ov.isConnected) return;
    const VD = viewDetail();
    const C = VD && VD.compact;
    const t = C && C.turns && C.turns[S.cturn];
    const multi = (VD?.rounds?.length || C?.turns?.length || 0) > 1;
    ov.innerHTML = t ? compactMapHTML(VD, t, multi) : "";
    requestAnimationFrame(markCmapScroll);
  });
}

function compactHTML(D) {
  const C = D.compact;
  if (!C || !C.turns || !C.turns.length) return `<div class="empty">这一组没有 compact 输出</div>`;
  const turns = C.turns;
  const multi = (D.rounds?.length || turns.length) > 1;
  S.cturn = Math.max(0, Math.min(S.cturn || 0, turns.length - 1));
  const t = turns[S.cturn];
  return t ? compactFlowHTML(D, t, multi) : "";
}

function compactParts(D, t, multi) {
  const nodes = [];
  const trace = D.rounds?.find((r) => r.compact === t.turn)?.trace ?? t.turn;
  CX.forEach(([key, name, cls], ci) => {
    let prev = cls === "plan" ? -1 : null;
    (t[key] || []).forEach((x, i) => {
      const evIds = x?.ev || [];
      const ms = evIds.map((e) => (D.evidence || [])[e]).filter((ev) => ev && ev.m != null).map((ev) => ev.m);
      const pos = ms.length ? Math.min(...ms) : prev ?? (cls === "data" || cls === "art" ? Infinity : -1);
      prev = pos;
      nodes.push({ x, name, cls, ci, i, pos, ev: evIds.filter((e) => (D.evidence || [])[e] && (D.evidence || [])[e].m != null) });
    });
  });
  const answer = (t.components || []).find((c) => /答案|answer|合成|final/i.test(c.name || ""));
  const msgs = D.input.traces?.[trace]?.messages || [];
  let lastAnswer = -1;
  msgs.forEach((m, i) => { if (m.k === "answer") lastAnswer = i; });
  if (answer || lastAnswer >= 0) {
    let ev = (answer?.ev || []).filter((e) => D.evidence[e] && D.evidence[e].m != null);
    if (!ev.length && lastAnswer >= 0) {
      const anchor = D.evidence.findIndex((e) => e.t === trace && e.m === lastAnswer && e.src === "attr");
      if (anchor >= 0) ev = [anchor];
    }
    const ms = ev.map((e) => D.evidence[e].m);
    const pos = ms.length ? Math.max(...ms) : (lastAnswer >= 0 ? lastAnswer : Infinity);
    nodes.push({
      x: { c: answer?.c || "生成最终答案并交付" }, name: "答案生成", cls: "answer",
      ci: CX.length + 1, i: 0, pos, ev,
    });
  }
  nodes.sort((a, b) => a.pos - b.pos || a.ci - b.ci || a.i - b.i);
  const displayRound = D._lazyRows ? S.round + 1 : trace + 1;
  const at = (pos) => (Number.isFinite(pos) && pos >= 0 ? `${multi ? `${displayRound}·` : ""}#${pos}` : "");
  return { nodes, at };
}

function compactMapHTML(D, t, multi) {
  const { nodes, at } = compactParts(D, t, multi);
  const sp = skillPoints(t.components || [], D, at);
  const ov = $(`#${prefix}ov`, root);
  const avail = Math.max(300, ov ? ov.clientWidth : 900);
  return `${flowMap(nodes, t.turn, at, avail)}${sp}`;
}

function compactFlowHTML(D, t, multi) {
  const { nodes, at } = compactParts(D, t, multi);
  const flow = nodes
    .map((n, k) => {
      const tag = !k || nodes[k - 1].cls !== n.cls ? n.name : "";
      const refs = n.ev.length > 1 ? `<span class="refs">${n.ev.map((e) => `<button type="button" data-e="${e}">${evAt(D.evidence[e], multi)}</button>`).join("")}</span>` : "";
      return `<div class="cf ${n.cls}" id="${prefix}cf-${t.turn}-${k}" tabindex="0"${n.ev.length ? ` data-e="${n.ev[0]}"` : ""}><span class="cf-dot"></span>
        <span class="cf-tag">${tag}</span><div class="cf-body"><span class="cf-at num">${at(n.pos)}</span><span class="cf-text" title="${esc(n.x.c)}">${esc(n.x.c)}</span>${refs}</div></div>`;
    })
    .join("");
  return `<div class="cflow">${flow}</div>`;
}

const CX = [
  ["plans", "规划", "plan"], ["reasoning", "推理", "think"], ["execution", "执行", "exec"], ["tool_errors", "报错", "err"],
  ["reflections", "反思", "refl"], ["artifacts", "产物", "art"],
];

/* Swimlane map of one turn: lanes are step types, x is the order in the trace, one path threads the steps. */
const LANES = ["plan", "think", "exec", "err", "refl"];
const LANE_NAME = Object.fromEntries(CX.map(([, name, cls]) => [cls, name]));
function flowMap(nodes, turn, at, avail) {
  const steps = nodes.map((n, k) => ({ n, k })).filter((s) => LANES.includes(s.n.cls));
  if (steps.length < 2) return "";
  const lanes = LANES.filter((c) => steps.some((s) => s.n.cls === c));
  const L = 40;
  const H = 26;
  const P = 12;
  const dx = Math.max(8, (avail - L - 2 * P) / Math.max(1, steps.length - 1));
  const W = L + 2 * P + dx * (steps.length - 1);
  const h = 2 * P + (lanes.length - 1) * H;
  const xy = steps.map((s, i) => [L + P + i * dx, P + lanes.indexOf(s.n.cls) * H]);
  let d = `M${xy[0][0]} ${xy[0][1]}`;
  for (let i = 1; i < xy.length; i++) {
    const [x0, y0] = xy[i - 1];
    const [x1, y1] = xy[i];
    const xm = (x0 + x1) / 2;
    d += y0 === y1 ? `L${x1} ${y1}` : `C${xm} ${y0} ${xm} ${y1} ${x1} ${y1}`;
  }
  const grid = lanes
    .map((c, i) => `<text x="0" y="${P + i * H}" class="cm-l">${LANE_NAME[c]}</text><line class="cm-g" x1="${L}" x2="${W}" y1="${P + i * H}" y2="${P + i * H}"/>`)
    .join("");
  const marks = steps
    .map((s, i) => {
      const shape = s.n.cls === "plan" ? `<rect x="-4.5" y="-4.5" width="9" height="9" rx="1.5" transform="rotate(45)"/>` : `<circle r="${s.n.cls === "think" || s.n.cls === "refl" ? 3.5 : 5}"/>`;
      const where = at(s.n.pos);
      return `<g transform="translate(${xy[i][0]} ${xy[i][1]})"><g class="cm-n ${s.n.cls}" data-cf="cf-${turn}-${s.k}"><circle r="11" class="cm-hit"/>${shape}</g></g>`;
    })
    .join("");
  return `<div class="cmap"><svg width="${W}" height="${h}" viewBox="0 0 ${W} ${h}">${grid}<path class="cm-p" d="${d}"/>${marks}</svg></div>`;
}

/* Components as skill points: one chip per tool / script / model, click to jump. */
const COMP_KIND = { model: ["模型", "var(--t1)"], tool: ["工具", "var(--accent)"], script: ["脚本", "var(--t2)"], skill: ["技能", "var(--t3)"] };
function skillPoints(list, D, at) {
  const items = list
    .map((x) => {
      const ev = (x.ev || []).filter((e) => D.evidence[e] && D.evidence[e].m != null);
      const ms = ev.map((e) => D.evidence[e].m);
      return { x, ev, first: ms.length ? Math.min(...ms) : null, kind: COMP_KIND[x.kind] ? x.kind : null };
    })
    .filter((x) => x.first != null);
  if (!items.length) return "";
  const chips = items
    .sort((a, b) => a.first - b.first)
    .map((x) => {
      const c = (COMP_KIND[x.kind] || [x.x.kind || "组件", "var(--t3)"])[1];
      const base = String(x.x.name).split("/").filter(Boolean).pop() || x.x.name;
      return `<button type="button" class="sp" style="--c:${c}" data-e="${x.ev[0]}">
        <i class="sp-dot"></i><span class="sp-name">${esc(base)}</span><span class="sp-n num">${x.ev.length} 次调用</span></button>`;
    })
    .join("");
  return `<div class="sp-box"><span class="sp-k">组件</span><div class="sp-list">${chips}</div></div>`;
}

function onOutClick(e) {
  const trajFold = e.target.closest("[data-traj-fold]");
  if (trajFold) {
    S.folds.traj = !S.folds.traj;
    trajFold.closest(".traj-fold")?.classList.toggle("is-collapsed", !S.folds.traj);
    trajFold.setAttribute("aria-expanded", String(S.folds.traj));
    const act = $(".fold-bar-act", trajFold);
    if (act) act.textContent = S.folds.traj ? "收起" : "展开";
    $(`#${prefix}sanatomy`, root)?.classList.toggle("is-traj-collapsed", !S.folds.traj);
    scheduleThreadsCompensate();
    return;
  }
  const cm = e.target.closest("[data-cf]");
  if (cm) {
    const row = document.getElementById(cm.dataset.cf);
    if (!row) return;
    row.classList.add("open");
    flash(row, true);
    if (row.dataset.e) jump(Number(row.dataset.e));
    return;
  }
  const cf = e.target.closest(".cf");
  if (cf && !e.target.closest(".refs")) cf.classList.toggle("open");
  const ev = e.target.closest("[data-e]");
  if (ev && !ev.disabled) return jump(Number(ev.dataset.e));
  const pat = e.target.closest("[data-pattern]");
  if (pat) opts.onPattern?.(pat.dataset.pattern);
}

  /* ---------------------------------------------------------------- wiring */
  $(`#${prefix}sbody`, root).addEventListener("click", onInputClick);
  $(`#${prefix}shead`, root).addEventListener("click", onOutClick);
  $(`#${prefix}sout`, root).addEventListener("click", onOutClick);
  // 轨迹行本身可点，键盘也要能用：Enter / 空格和鼠标点击走同一条路径
  $(`#${prefix}sout`, root).addEventListener("keydown", (e) => {
    if (e.key !== "Enter" && e.key !== " ") return;
    const cf = e.target.closest(".cf");
    if (!cf || e.target !== cf) return;
    e.preventDefault();
    cf.click();
  });
  $(`#${prefix}sattr`, root).addEventListener("click", onOutClick);
  // 归因卡片的「现象 / 证据」展开会改这一列的内容高度，三列矩形要重新量一次。
  $(`#${prefix}sattr`, root).addEventListener("toggle", () => scheduleThreadsCompensate(), true);
  wireCmapPan($(`#${prefix}shead`, root));
  if (compareFolds) {
    wireCmapPan($(`#${prefix}sout`, root));
  }
  wireThreads();

  return {
    load: (session, o = {}) => {
      // 同一会话的就地刷新 / 改筛选：保留已经选中的轮次与滚动位置，只处理深链的轮次定位。
      if (session.key === S.sessionKey && S.D) {
        if (o.focusSlug) selectSlugRound(o.focusSlug);
        else if (o.focusTrace) selectTraceRound(o.focusTrace);
        return;
      }
      return loadSession(session, o.focusSlug, o.focusTrace, o.sev);
    },
    // 分组重算后（增量刷新）模型标签和用户 ID 可能变，详情不用重建。
    update: (next = {}) => {
      if (next.prod !== undefined) S.prod = next.prod;
      if (next.sessions) S.all = next.sessions;
    },
    data: () => S.D,
    toggleHumanRead,
    // Re-run the evidence-thread geometry after a host relayout (compare's single-model pane
    // switches from a narrow column to the full workbench).
    refreshThreads: () => scheduleThreads(),
    destroy: () => {
      threadObs?.disconnect();
      threadTimers.forEach(clearTimeout);
      if (threadFrame) cancelAnimationFrame(threadFrame);
      window.removeEventListener("resize", onThreadResize);
      window.removeEventListener("load", onThreadLoad);
    },
    get miss() { return S.traceMiss; },
  };
}
