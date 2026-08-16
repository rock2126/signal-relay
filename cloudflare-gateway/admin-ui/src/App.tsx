import { useCallback, useEffect, useRef, useState } from "react";
import {
  AuthError, addWorker, clearToken, deleteWorker, extractRule, getConfig,
  getControlResult, getPrompt, getRules, getSignals, getSources, getState,
  getToken, getWorkerTelemetry, getWorkers, parseTest, savePrompt, saveRules,
  sendWorkerControl, setToken, testRules, toggleSource, toggleWorker,
} from "./api";
import type {
  ConfigResp, RuleKind, RuleSet, RulesResp, SignalDict, SignalEntry,
  SignalType, SourceRow, StateResp, Telemetry, WorkerRow,
} from "./types";

// ── 通用 ────────────────────────────────────────────────────────────

const SIGNAL_LABELS: Record<SignalType, [string, string]> = {
  open_long: ["开多", "long"], open_short: ["开空", "short"],
  close_long: ["平多", "close"], close_short: ["平空", "close"],
  close_all: ["全平", "close"], set_stop_loss: ["改止损", "modify"],
  set_take_profit: ["改止盈", "modify"], none: ["非信号", "none"],
};

const RULE_KINDS: [RuleKind, string][] = [
  ["open_long", "开多"], ["open_short", "开空"], ["close", "平仓"], ["close_all", "全平"],
];

const fmtTime = (ts?: number | null) =>
  ts ? new Date(ts * 1000).toLocaleString("zh-CN", { hour12: false }) : "—";

const ago = (ts?: number | null) => {
  if (!ts) return "—";
  const s = Math.floor(Date.now() / 1000 - ts);
  if (s < 60) return `${s}s 前`;
  if (s < 3600) return `${Math.floor(s / 60)}m 前`;
  return `${Math.floor(s / 3600)}h 前`;
};

function SignalBadge({ type }: { type: SignalType }) {
  const [label, cls] = SIGNAL_LABELS[type] ?? [type, "none"];
  return <span className={`badge badge-${cls}`}>{label}</span>;
}

function signalPrices(s: SignalDict): string[] {
  return [
    s.entry_price != null && `入场 ${s.entry_price}`,
    s.entry_low != null && s.entry_high != null && `区间 ${s.entry_low}~${s.entry_high}`,
    s.stop_loss != null && `SL ${s.stop_loss}`,
    s.take_profit != null && `TP ${s.take_profit}`,
    s.amount != null && `手数 ${s.amount}`,
  ].filter((x): x is string => Boolean(x));
}

function SignalCard({ entry }: { entry: SignalEntry }) {
  const s = entry.signal;
  const prices = signalPrices(s);
  return (
    <div className={`signal-card ${s.is_valid ? "" : "invalid"}`}>
      <div className="signal-head">
        <span className="seq">#{entry.seq}</span>
        <SignalBadge type={s.signal_type} />
        <span className="sym">{s.symbol}</span>
        <span className="src">{s.source_name || s.source_type}</span>
        <span className="time">{fmtTime(entry.ts)}</span>
      </div>
      {prices.length > 0 && <div className="prices">{prices.join(" · ")}</div>}
      <div className="raw">{s.raw_message}</div>
      {!s.is_valid && s.reason && <div className="reason">{s.reason}</div>}
    </div>
  );
}

function SignalInline({ s }: { s: SignalDict }) {
  return (
    <>
      <SignalBadge type={s.signal_type} />
      <span> {s.symbol}</span>
      {signalPrices(s).map((p) => <span key={p}> · {p}</span>)}
      {!s.is_valid && <div className="reason">{s.reason}</div>}
    </>
  );
}

// ── 概览 ────────────────────────────────────────────────────────────

function Dashboard() {
  const [state, setState] = useState<StateResp | null>(null);
  const [signals, setSignals] = useState<SignalEntry[]>([]);
  const [err, setErr] = useState("");

  const refresh = useCallback(async () => {
    try {
      const [st, sig] = await Promise.all([getState(), getSignals(50)]);
      setState(st);
      setSignals(sig.entries.slice().reverse());
      setErr("");
    } catch (e) {
      if (e instanceof AuthError) throw e;
      setErr(String(e));
    }
  }, []);

  useEffect(() => {
    void refresh();
    const t = setInterval(() => void refresh(), 5000);
    return () => clearInterval(t);
  }, [refresh]);

  return (
    <div>
      <div className="stats">
        <div className="stat"><div className="stat-num">{state?.signal_count ?? "—"}</div><div className="stat-label">累计信号</div></div>
        <div className="stat"><div className="stat-num">{state?.workers.length ?? "—"}</div><div className="stat-label">在线 Worker</div></div>
      </div>
      {state && state.workers.length > 0 && (
        <table className="tbl">
          <thead><tr><th>Worker</th><th>连接于</th><th>last_seq</th></tr></thead>
          <tbody>
            {state.workers.map((w) => (
              <tr key={w.worker_id}>
                <td><span className="dot online" />{w.worker_id}</td>
                <td>{fmtTime(w.connected_at)}</td>
                <td>{w.last_seq}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <h3>信号流（每 5 秒刷新）</h3>
      {err && <div className="error">{err}</div>}
      <div className="signals">
        {signals.length === 0 && <div className="empty">暂无信号</div>}
        {signals.map((e) => <SignalCard key={e.seq} entry={e} />)}
      </div>
    </div>
  );
}

// ── 源管理（对等 VM 版 collectors 卡片） ─────────────────────────────

function Sources() {
  const [sources, setSources] = useState<SourceRow[]>([]);
  const [err, setErr] = useState("");

  const refresh = useCallback(async () => {
    try {
      setSources((await getSources()).sources);
      setErr("");
    } catch (e) {
      if (e instanceof AuthError) throw e;
      setErr(String(e));
    }
  }, []);

  useEffect(() => {
    void refresh();
    const t = setInterval(() => void refresh(), 10000);
    return () => clearInterval(t);
  }, [refresh]);

  return (
    <div>
      <div className="warn-box">
        信号源在首条消息到达时自动登记；<b>停用后该源消息直接丢弃</b>（运行时生效，无需部署）。
        群/人白名单在 wrangler vars（TELEGRAM_CHAT_IDS 等），见「配置」页。
      </div>
      {err && <div className="error">{err}</div>}
      <div className="source-grid">
        {sources.length === 0 && <div className="empty">尚无信号源（等待首条消息）</div>}
        {sources.map((s) => (
          <div key={s.name} className={`source-card ${s.status}`}>
            <div className="source-head">
              <span className="source-name">{s.name}</span>
              <span className={`pill ${s.status}`}>{s.status === "active" ? "启用" : "停用"}</span>
            </div>
            <div className="source-meta">
              <span>{s.source_type || "?"}</span>
              <span>{s.msg_count} 条消息</span>
              <span>最近 {ago(s.last_seen)}</span>
            </div>
            <button onClick={async () => { await toggleSource(s.name); void refresh(); }}>
              {s.status === "active" ? "停用此源" : "启用此源"}
            </button>
          </div>
        ))}
      </div>
    </div>
  );
}

// ── 规则管理（对等 VM 版 rules 页：查看/编辑/测试/LLM 提取） ─────────

function Rules() {
  const [data, setData] = useState<RulesResp | null>(null);
  const [draft, setDraft] = useState<Record<RuleKind, string>>({
    open_long: "", open_short: "", close: "", close_all: "",
  });
  const [dirty, setDirty] = useState(false);
  const [msg, setMsg] = useState("");
  const [testText, setTestText] = useState("做多黄金 4500");
  const [testResult, setTestResult] = useState<SignalDict | null>(null);
  const [extractText, setExtractText] = useState("");
  const [extractResult, setExtractResult] = useState<string>("");
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    const r = await getRules();
    setData(r);
    const d = {} as Record<RuleKind, string>;
    for (const [kind] of RULE_KINDS) {
      d[kind] = (r.custom[kind] ?? []).join("\n");
    }
    setDraft(d);
    setDirty(false);
  }, []);

  useEffect(() => { void load(); }, [load]);

  const onSave = async () => {
    const rules: RuleSet = {};
    for (const [kind] of RULE_KINDS) {
      const lines = draft[kind].split("\n").map((l) => l.trim()).filter(Boolean);
      if (lines.length) rules[kind] = lines;
    }
    try {
      await saveRules(rules);
      setMsg("已保存，解析器热生效 ✅");
      void load();
    } catch (e) {
      setMsg(String(e));
    }
  };

  const onTest = async () => {
    setTestResult((await testRules(testText)).signal);
  };

  const onExtract = async () => {
    setBusy(true);
    setExtractResult("");
    try {
      const r = await extractRule(extractText);
      if (r.error) {
        setExtractResult(`❌ ${r.error}`);
      } else {
        setExtractResult(`✅ [${r.kind}] ${r.pattern} — ${r.explanation}`);
        if (r.kind && r.pattern) {
          const kind = r.kind as RuleKind;
          setDraft((d) => ({ ...d, [kind]: (d[kind] ? d[kind] + "\n" : "") + r.pattern }));
          setDirty(true);
        }
      }
    } finally {
      setBusy(false);
    }
  };

  if (!data) return <div className="empty">加载中…</div>;

  return (
    <div>
      <div className="warn-box">
        每行一条正则（Python re，忽略大小写）。<b>留空 = 使用内置默认规则</b>（右侧灰字为默认值预览）。
        保存后立即热生效，LLM 解析失败时的规则降级也使用这套规则。
      </div>
      <div className="rules-grid">
        {RULE_KINDS.map(([kind, label]) => (
          <div key={kind} className="rule-block">
            <h4>{label} <span className="muted">({kind})</span></h4>
            <textarea
              rows={4}
              value={draft[kind]}
              placeholder={data.defaults[kind].slice(0, 3).join("\n") + (data.defaults[kind].length > 3 ? "\n…" : "")}
              onChange={(e) => { setDraft({ ...draft, [kind]: e.target.value }); setDirty(true); }}
            />
          </div>
        ))}
      </div>
      <div className="rule-actions">
        <button onClick={onSave} disabled={!dirty}>保存规则</button>
        <button className="link" onClick={() => void load()}>还原</button>
        {msg && <span className="muted">{msg}</span>}
      </div>

      <h3>规则测试（只跑正则，不含 LLM）</h3>
      <div className="add-row">
        <input value={testText} onChange={(e) => setTestText(e.target.value)}
               onKeyDown={(e) => e.key === "Enter" && void onTest()} placeholder="做多黄金 4500" />
        <button onClick={() => void onTest()}>测试</button>
      </div>
      {testResult && <div className="msg result inline-result"><SignalInline s={testResult} /></div>}

      <h3>LLM 智能提取（从喊单示例生成正则）</h3>
      <div className="add-row">
        <input value={extractText} onChange={(e) => setExtractText(e.target.value)}
               placeholder="输入一条喊单示例，如：梭哈黄金 4500" />
        <button onClick={() => void onExtract()} disabled={busy || !extractText.trim()}>
          {busy ? "提取中…" : "提取"}
        </button>
      </div>
      {extractResult && <div className="msg result inline-result mono">{extractResult}</div>}

      <PromptEditor />
    </div>
  );
}

// ── 意图 Prompt 在线编辑（对等 VM 版 /prompt，热生效） ───────────────

function PromptEditor() {
  const [custom, setCustom] = useState("");
  const [def, setDef] = useState("");
  const [dirty, setDirty] = useState(false);
  const [msg, setMsg] = useState("");

  const load = useCallback(async () => {
    const r = await getPrompt();
    setCustom(r.custom);
    setDef(r.default);
    setDirty(false);
  }, []);

  useEffect(() => { void load(); }, [load]);

  const onSave = async (value: string) => {
    try {
      const r = await savePrompt(value);
      setMsg(r.error ? `❌ ${r.error}` : "已保存，热生效 ✅");
      if (!r.error) void load();
    } catch (e) {
      setMsg(String(e));
    }
  };

  return (
    <>
      <h3>意图识别 Prompt（留空 = 内置默认；必须保留 {"{history_section} {learning_section} {skills_section} {message}"} 占位符）</h3>
      <textarea
        className="prompt-editor"
        rows={14}
        value={custom}
        placeholder={def}
        onChange={(e) => { setCustom(e.target.value); setDirty(true); }}
      />
      <div className="rule-actions">
        <button onClick={() => void onSave(custom)} disabled={!dirty}>保存 Prompt</button>
        <button className="link" onClick={() => { setCustom(""); void onSave(""); }}>还原内置默认</button>
        {msg && <span className="muted">{msg}</span>}
      </div>
    </>
  );
}

// ── 解析测试（LLM + 规则完整链路） ───────────────────────────────────

interface ChatMsg {
  role: "user" | "result" | "error";
  content?: string;
  signal?: SignalDict;
}

function ParseTest() {
  const [text, setText] = useState("现在多 4500 止损4480 止盈看4560");
  const [history, setHistory] = useState<ChatMsg[]>([]);
  const [busy, setBusy] = useState(false);
  const endRef = useRef<HTMLDivElement>(null);

  useEffect(() => { endRef.current?.scrollIntoView({ behavior: "smooth" }); }, [history]);

  const onSend = async () => {
    const content = text.trim();
    if (!content || busy) return;
    setBusy(true);
    setHistory((h) => [...h, { role: "user", content }]);
    try {
      const r = await parseTest(content);
      setHistory((h) => [...h, { role: "result", signal: r.signal }]);
    } catch (e) {
      setHistory((h) => [...h, { role: "error", content: String(e) }]);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="chat">
      <div className="chat-log">
        {history.length === 0 && (
          <div className="empty">输入一条喊单，测试 LLM + 规则完整解析链路（只解析，不广播不执行）</div>
        )}
        {history.map((m, i) => {
          if (m.role === "user") return <div key={i} className="msg user">{m.content}</div>;
          if (m.role === "error") return <div key={i} className="msg error">{m.content}</div>;
          return <div key={i} className="msg result"><SignalInline s={m.signal!} /></div>;
        })}
        {busy && <div className="msg result">解析中…</div>}
        <div ref={endRef} />
      </div>
      <div className="chat-input">
        <input value={text} onChange={(e) => setText(e.target.value)}
               onKeyDown={(e) => e.key === "Enter" && void onSend()} placeholder="输入喊单文本…" />
        <button onClick={() => void onSend()} disabled={busy || !text.trim()}>解析</button>
      </div>
    </div>
  );
}

// ── Worker 管理 ─────────────────────────────────────────────────────

function Workers() {
  const [workers, setWorkers] = useState<WorkerRow[]>([]);
  const [expanded, setExpanded] = useState<string>("");
  const [newId, setNewId] = useState("");
  const [created, setCreated] = useState<{ worker_id: string; api_key: string } | null>(null);
  const [err, setErr] = useState("");

  const refresh = useCallback(async () => {
    try {
      setWorkers((await getWorkers()).workers);
      setErr("");
    } catch (e) {
      if (e instanceof AuthError) throw e;
      setErr(String(e));
    }
  }, []);

  useEffect(() => { void refresh(); }, [refresh]);

  const genKey = () =>
    "gwk_" + Array.from(crypto.getRandomValues(new Uint8Array(18)), (b) => b.toString(16).padStart(2, "0")).join("");

  const onAdd = async () => {
    if (!newId.trim()) return;
    const key = genKey();
    await addWorker(newId.trim(), key);
    setCreated({ worker_id: newId.trim(), api_key: key });
    setNewId("");
    void refresh();
  };

  return (
    <div>
      <div className="warn-box">
        注册表为空时所有 Worker 共用 BROADCAST_SECRET；<b>添加第一条注册记录后，只有注册的 api_key 能连接</b>（BROADCAST_SECRET 即失效）。
      </div>
      <div className="add-row">
        <input placeholder="worker_id（如：客户A）" value={newId} onChange={(e) => setNewId(e.target.value)} />
        <button onClick={() => void onAdd()} disabled={!newId.trim()}>生成 Key 并添加</button>
      </div>
      {created && (
        <div className="created-box">
          <b>{created.worker_id}</b> 的 api_key（仅此一次展示，发给客户后关闭）：
          <code>{created.api_key}</code>
          <button className="link" onClick={() => void navigator.clipboard.writeText(created.api_key)}>复制</button>
          <button className="link" onClick={() => setCreated(null)}>关闭</button>
        </div>
      )}
      {err && <div className="error">{err}</div>}
      <table className="tbl">
        <thead><tr><th>Worker</th><th>api_key</th><th>状态</th><th>最近在线</th><th></th></tr></thead>
        <tbody>
          {workers.map((w) => ([
            <tr key={w.worker_id} className={w.status === "disabled" ? "disabled-row" : ""}>
              <td className="clickable" onClick={() => setExpanded(expanded === w.worker_id ? "" : w.worker_id)}>
                {expanded === w.worker_id ? "▼ " : "▶ "}{w.worker_id}</td>
              <td><code>{w.api_key}</code></td>
              <td><span className={`pill ${w.status}`}>{w.status === "active" ? "启用" : "停用"}</span></td>
              <td>{ago(w.last_seen)}</td>
              <td className="ops">
                <button className="link" onClick={async () => { await toggleWorker(w.worker_id); void refresh(); }}>
                  {w.status === "active" ? "停用" : "启用"}
                </button>
                <button className="link danger" onClick={async () => {
                  if (confirm(`删除 ${w.worker_id}？其连接将立即断开`)) {
                    await deleteWorker(w.worker_id);
                    void refresh();
                  }
                }}>删除</button>
              </td>
            </tr>,
            expanded === w.worker_id && (
              <tr key={w.worker_id + "-detail"}>
                <td colSpan={5}><WorkerDetail workerId={w.worker_id} /></td>
              </tr>
            ),
          ]))}
          {workers.length === 0 && <tr><td colSpan={5} className="empty">未配置注册表（共享密钥模式）</td></tr>}
        </tbody>
      </table>
    </div>
  );
}


// ── Worker 详情（遥测 + 远程控制，对等原本地 dashboard） ─────────────

function WorkerDetail({ workerId }: { workerId: string }) {
  const [tel, setTel] = useState<Telemetry | null>(null);
  const [updatedAt, setUpdatedAt] = useState(0);
  const [err, setErr] = useState("");
  const [ctrlMsg, setCtrlMsg] = useState("");

  const refresh = useCallback(async () => {
    try {
      const r = await getWorkerTelemetry(workerId);
      setTel(r.data);
      setUpdatedAt(r.updated_at);
      setErr("");
    } catch (e) {
      if (e instanceof AuthError) throw e;
      setErr("暂无遥测（worker 需 wss:// 连接且版本支持上报）");
    }
  }, [workerId]);

  useEffect(() => {
    void refresh();
    const t = setInterval(() => void refresh(), 10000);
    return () => clearInterval(t);
  }, [refresh]);

  const control = async (action: string, params: Record<string, string> = {}) => {
    setCtrlMsg("下发中…");
    try {
      const r = await sendWorkerControl(workerId, action, params);
      if (!r.sent) {
        setCtrlMsg("❌ worker 不在线（WS 未连接）");
        return;
      }
      for (let i = 0; i < 10; i++) {
        await new Promise((res) => setTimeout(res, 800));
        const cr = await getControlResult(r.control_id);
        if (!cr.pending) {
          setCtrlMsg(cr.ok ? `✅ ${cr.detail}` : `❌ ${cr.detail}`);
          void refresh();
          return;
        }
      }
      setCtrlMsg("⏳ 未收到回执（worker 可能离线）");
    } catch (e) {
      setCtrlMsg(String(e));
    }
  };

  if (err) return <div className="worker-detail"><div className="empty">{err}</div></div>;
  if (!tel) return <div className="worker-detail"><div className="empty">加载中…</div></div>;

  return (
    <div className="worker-detail">
      <div className="tel-row">
        <span className={`dot ${tel.mt5_connected ? "online" : "offline"}`} />
        <b>{tel.executor || "无执行器"}</b>
        <span className="muted">{tel.symbol}</span>
        <span>净值 <b>{tel.equity.toFixed(2)}</b></span>
        <span className={`pill ${tel.status === "running" ? "active" : "disabled"}`}>{tel.status}</span>
        <span className="muted">更新于 {ago(updatedAt)}</span>
        <span className="tel-ops">
          <button className="link" onClick={() => void control(tel.status === "paused" ? "resume" : "pause")}>
            {tel.status === "paused" ? "恢复" : "暂停"}
          </button>
        </span>
      </div>

      {tel.positions.length > 0 ? (
        <table className="tbl sub">
          <thead><tr><th>ticket</th><th>品种</th><th>方向</th><th>手数</th><th>开仓价</th><th>浮盈</th></tr></thead>
          <tbody>
            {tel.positions.map((p) => (
              <tr key={p.ticket}>
                <td>{p.ticket}</td><td>{p.symbol}</td>
                <td><SignalBadge type={p.direction === "long" ? "open_long" : "open_short"} /></td>
                <td>{p.size}</td><td>{p.entry_price}</td>
                <td className={p.pnl >= 0 ? "pnl-pos" : "pnl-neg"}>{p.pnl.toFixed(2)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : <div className="muted" style={{ padding: "6px 0" }}>无持仓</div>}

      <div className="rules-ctrl">
        {Object.entries(tel.source_rules).map(([source, status]) => (
          <span key={source} className="rule-chip">
            {source}
            {(["disabled", "test", "live"] as const).map((s) => (
              <button key={s}
                className={`chip-btn ${status === s ? `on-${s}` : ""}`}
                onClick={() => void control("set_source_rule", { source, status: s })}>
                {s === "disabled" ? "停" : s === "test" ? "测" : "实"}
              </button>
            ))}
          </span>
        ))}
      </div>
      {ctrlMsg && <div className="muted">{ctrlMsg}</div>}
    </div>
  );
}

// ── 配置（只读视图，对等 VM 版 config 页） ───────────────────────────

function Config() {
  const [cfg, setCfg] = useState<ConfigResp | null>(null);
  const [err, setErr] = useState("");

  useEffect(() => {
    getConfig().then(setCfg).catch((e) => {
      if (e instanceof AuthError) throw e;
      setErr(String(e));
    });
  }, []);

  if (err) return <div className="error">{err}</div>;
  if (!cfg) return <div className="empty">加载中…</div>;

  return (
    <div>
      <div className="warn-box">
        vars 修改：编辑 <code>wrangler.jsonc</code> 后 <code>pywrangler deploy</code>；
        secrets 修改：<code>pywrangler secret put &lt;NAME&gt;</code>。运行时可变项（源开关、解析规则）在对应页面。
      </div>
      <h3>环境变量（vars）</h3>
      <table className="tbl">
        <tbody>
          {Object.entries(cfg.vars).map(([k, v]) => (
            <tr key={k}><td className="mono">{k}</td><td className="mono">{v || <span className="muted">（空）</span>}</td></tr>
          ))}
        </tbody>
      </table>
      <h3>密钥（secrets）</h3>
      <table className="tbl">
        <tbody>
          {Object.entries(cfg.secrets).map(([k, set]) => (
            <tr key={k}>
              <td className="mono">{k}</td>
              <td>{set ? <span className="pill active">已配置</span> : <span className="pill disabled">未配置</span>}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

// ── 登录门与外壳 ────────────────────────────────────────────────────

function TokenGate({ onOk }: { onOk: () => void }) {
  const [val, setVal] = useState("");
  const [err, setErr] = useState("");
  const submit = async () => {
    setToken(val.trim());
    try {
      await getState();
      onOk();
    } catch {
      clearToken();
      setErr("Token 无效");
    }
  };
  return (
    <div className="gate">
      <h2>Relay Gateway</h2>
      <p>输入管理 Token（ADMIN_TOKEN）</p>
      <input type="password" value={val} onChange={(e) => setVal(e.target.value)}
             onKeyDown={(e) => e.key === "Enter" && void submit()} autoFocus />
      <button onClick={() => void submit()} disabled={!val.trim()}>进入</button>
      {err && <div className="error">{err}</div>}
    </div>
  );
}

const TABS: [string, string, () => React.JSX.Element][] = [
  ["dashboard", "概览", Dashboard],
  ["sources", "源管理", Sources],
  ["rules", "规则", Rules],
  ["parse", "解析测试", ParseTest],
  ["workers", "Worker 管理", Workers],
  ["config", "配置", Config],
];

export default function App() {
  const [authed, setAuthed] = useState(false);
  const [checking, setChecking] = useState(true);
  const [tab, setTab] = useState("dashboard");

  useEffect(() => {
    void (async () => {
      if (getToken()) {
        try {
          await getState();
          setAuthed(true);
        } catch {
          clearToken();
        }
      }
      setChecking(false);
    })();
  }, []);

  // 子组件抛出 AuthError（token 失效/被轮换）时回到登录门
  useEffect(() => {
    const handler = (e: PromiseRejectionEvent) => {
      if (e.reason instanceof AuthError) {
        clearToken();
        setAuthed(false);
      }
    };
    window.addEventListener("unhandledrejection", handler);
    return () => window.removeEventListener("unhandledrejection", handler);
  }, []);

  if (checking) return null;
  if (!authed) return <TokenGate onOk={() => setAuthed(true)} />;

  const Active = TABS.find(([k]) => k === tab)![2];
  return (
    <div className="app">
      <header>
        <div className="brand">⚡ Relay Gateway</div>
        <nav>
          {TABS.map(([k, label]) => (
            <button key={k} className={tab === k ? "active" : ""} onClick={() => setTab(k)}>{label}</button>
          ))}
        </nav>
        <button className="link" onClick={() => { clearToken(); setAuthed(false); }}>退出</button>
      </header>
      <main><Active /></main>
    </div>
  );
}
