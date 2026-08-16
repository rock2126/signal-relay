const { createApp } = Vue;

createApp({
  delimiters: ['${', '}'],
  data() {
    return {
      mode: "worker",
      connected: false,
      gatewayConnected: false,
      gatewayUrl: "",
      server: "",
      equity: 0,
      collectors: [],
      sources: [],
      positions: [],
      trades: [],
      signals: [],
      activeTab: "all",
    };
  },
  computed: {
    sourceCards() {
      const cards = [];
      if (this.mode === 'worker') {
        cards.push({
          key: 'gateway',
          display: '🌐 Gateway ' + (this.gatewayUrl || ''),
          emoji: this.gatewayConnected ? '📡' : '🔴',
          status: this.gatewayConnected ? '已连接' : '未连接',
          mode: 'live',
          isGateway: true,
        });
        for (const s of this.sources) {
          const emojiMap = { disabled: '⏸️', test: '🧪', live: '📡' };
          const labelMap = { disabled: '已停用', test: '测试', live: '实盘' };
          cards.push({
            key: s.name,
            display: s.name,
            emoji: emojiMap[s.status] || '🧪',
            status: labelMap[s.status] || '测试',
            mode: s.status,
            isWorkerSource: true,
          });
        }
        return cards;
      }
      const cc = this.collectors.map(c => ({
        key: c.name,
        display: (c.source === 'telegram' ? 'TG:' : 'Lark:') + c.name,
        emoji: c.trading_mode === 'live' ? '📡' : '🧪',
        status: c.trading_mode === 'live' ? '实盘' : '测试',
        mode: c.trading_mode,
        isCollector: true,
      }));
      cc.push({
        key: '本地测试',
        display: '💻 本地测试',
        emoji: '🧪',
        status: '测试',
        mode: 'test',
        isVirtual: true,
      });
      return cc;
    },
    tabs() {
      const counts = { all: this.signals.length };
      const sources = {};  // canonical_key → { src, cname, sname }
      for (const s of this.signals) {
        const key = this.sourceKey(s);
        if (!key) continue;
        counts[key] = (counts[key] || 0) + 1;
        if (!sources[key]) {
          sources[key] = {
            src: s.source || '',
            cname: s.collector_name || '',
            sname: s.source_name || '',
          };
        }
      }
      const result = [{ key: 'all', label: '全部', count: counts.all }];
      for (const key of Object.keys(sources)) {
        const src = sources[key];
        let label;
        if (key === 'web::本地测试' || key === '本地测试') {
          label = '💻 本地测试';
        } else {
          label = this.sourceTabLabel(src, key);
        }
        result.push({ key, label, count: counts[key] || 0 });
      }
      return result;
    },
    filteredTimeline() {
      if (this.activeTab === 'all') return this.timeline;
      return this.timeline.filter(item => {
        const key = this.sourceKey(item);
        if (!key) return false;
        return key === this.activeTab;
      });
    },
    navRatio() {
      if (!this.initialBalance || this.initialBalance <= 0) return "--";
      return ((this.equity / this.initialBalance) * 100).toFixed(1);
    },
    timeline() {
      const items = [];
      const tradeById = {};
      const matchedTradeKeys = new Set();
      for (const t of this.trades) {
        if (t.trace_id) tradeById[t.trace_id] = t;
        else {
          const key = 'ts_' + t.ts;
          if (!tradeById[key]) tradeById[key] = t;
        }
      }
      for (const s of this.signals) {
        let trade = null;
        if (s.trace_id) {
          trade = tradeById[s.trace_id];
          if (trade) matchedTradeKeys.add(s.trace_id);
        }
        if (!trade) {
          trade = tradeById['ts_' + s.ts];
          if (trade) {
            matchedTradeKeys.add('ts_' + s.ts);
            if (trade.trace_id) matchedTradeKeys.add(trade.trace_id);
          }
        }
        items.push({
          key: (s.trace_id || 's') + s.ts,
          ts: s.ts, source: s.source, source_name: s.source_name, collector_name: s.collector_name, raw: s.raw,
          signal_type: s.signal_type, success: s.success, error: s.error,
          trade: trade || null,
        });
      }
      for (const t of this.trades) {
        const key = t.trace_id || ('ts_' + t.ts);
        if (!matchedTradeKeys.has(key)) {
          items.push({
            key: 'ot_' + key,
            ts: t.ts, source: t.source || '', source_name: t.source_name || '', collector_name: t.collector_name || '', raw: '',
            signal_type: t.signal_type || '', success: t.success !== false, error: t.error || '',
            trade: t,
          });
        }
      }
      items.sort((a, b) => b.ts - a.ts);
      return items;
    },
  },
  created() {
    const el = document.getElementById("app");
    this.initialBalance = parseFloat(el?.dataset?.initialBalance || "0") || 0;
    this.mode = el?.dataset?.mode || "worker";
  },
  mounted() {
    this.loadState();
    this.loadCollectors();
    this.loadSources();
    this.connectSSE();
  },
  methods: {
    async loadState() {
      try {
        const r = await fetch("/admin/api/state");
        const d = await r.json();
        this.connected = d.connected;
        this.mode = d.mode || "worker";
        this.gatewayUrl = d.gateway_url || "";
        this.gatewayConnected = d.gateway_connected || false;
        this.applyHb(d.heartbeat || {});
      } catch (e) {
        console.error("load state:", e);
      }
    },
    connectSSE() {
      const es = new EventSource("/admin/api/stream");
      es.addEventListener("heartbeat", (e) => {
        this.connected = true;
        const d = JSON.parse(e.data);
        this.applyHb(d);
        if (d.gateway_connected !== undefined) this.gatewayConnected = d.gateway_connected;
      });
      es.addEventListener("signal", (e) => {
        const d = JSON.parse(e.data);
        this.signals.unshift(d);
        if (this.signals.length > 300) this.signals.pop();
      });
      es.addEventListener("trade", (e) => {
        const d = JSON.parse(e.data);
        this.trades.unshift(d);
        if (this.trades.length > 100) this.trades.pop();
      });
      es.onerror = () => {
        this.connected = false;
      };
    },
    applyHb(hb) {
      const a = (hb && hb.account) ? hb.account : {};
      this.server = a.server || "";
      this.equity = a.equity || 0;
      this.positions = Array.isArray(hb && hb.positions) ? hb.positions : [];
    },
    formatMoney(v) {
      if (v == null) return "--";
      return (v >= 0 ? "+" : "") + Number(v).toFixed(2);
    },
    formatTime(ts) {
      const d = new Date(ts * 1000);
      return d.toTimeString().slice(0, 8);
    },
    tradeLabel(t) {
      const m = { open_long: '做多', open_short: '做空', close_long: '平多', close_short: '平空', close_all: '全平' };
      return 'Relay ' + (m[t.signal_type || t.type] || (t.signal_type || t.type || '')) + '通知';
    },
    sourceLabel(src) {
      return ({ tg: '[TG]', telegram: '[TG]', lark: '[Lark]', web: '[本地测试]' })[src] || ('[' + (src || '未知') + ']');
    },
    /** Tab key = source + collector，避免 TG/Lark 配置名撞车导致串台 */
    sourceKey(item) {
      if (!item) return '';
      if (item.source === 'web' && !item.collector_name && !item.source_name) {
        return 'web::本地测试';
      }
      const src = item.source || 'unknown';
      const name = item.collector_name || item.source_name || '';
      if (!name) return '';
      return `${src}::${name}`;
    },
    sourceTabLabel(src, key) {
      const parts = String(key).split('::');
      const source = parts.length > 1 ? parts[0] : (src.src || '');
      const name = parts.length > 1 ? parts.slice(1).join('::') : key;
      const prefix = source === 'telegram' ? 'TG:' : source === 'lark' ? 'Lark:' : '';
      const display = src.cname || src.sname || name;
      return prefix + display;
    },
    sourceDisplay(item) {
      if (!item) return '';
      const src = item.source || '';
      const base = ({ tg: 'TG', telegram: 'TG', lark: 'Lark', web: '本地测试' })[src] || src;
      const cname = item.collector_name || '';
      const sname = item.source_name || '';
      if (cname && sname && cname !== sname) {
        return `[${base}:${sname}] (${cname})`;
      }
      const name = sname || cname;
      return name ? `[${base}:${name}]` : `[${base}]`;
    },
    async loadCollectors() {
      try {
        const r = await fetch("/admin/api/collectors");
        const d = await r.json();
        if (d.collectors) this.collectors = d.collectors;
      } catch (e) { console.error(e); }
    },
    async toggleCollector(name) {
      const col = this.collectors.find(c => c.name === name);
      if (!col) return;
      const prev = col.trading_mode;
      const next = prev === 'live' ? 'test' : 'live';
      col.trading_mode = next;
      try {
        await fetch("/admin/api/collectors/toggle", {
          method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({name: name, mode: next}),
        });
      } catch (e) {
        col.trading_mode = prev;
        console.error(e);
      }
    },
    async loadSources() {
      try {
        const r = await fetch("/admin/api/state");
        const d = await r.json();
        if (d.sources) this.sources = d.sources;
      } catch (e) { console.error("loadSources:", e); }
    },
    async toggleSource(name) {
      const src = this.sources.find(s => s.name === name);
      if (!src) return;
      const prevStatus = src.status;
      const statusMap = { disabled: 'test', test: 'live', live: 'disabled' };
      src.status = statusMap[prevStatus] || 'test';
      try {
        await fetch("/admin/api/sources/toggle", {
          method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({ name, action: 'next' }),
        });
      } catch (e) {
        src.status = prevStatus;
        console.error(e);
      }
    },
  },
}).mount("#app");
