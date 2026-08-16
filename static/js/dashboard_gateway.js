const { createApp } = Vue;
createApp({
  delimiters: ['${', '}'],
  data() {
    return {
      collectors: [],
      workers: [],         // online connections (from /admin/api/state)
      registeredWorkers: [], // registered workers (from /admin/api/workers)
      signalCount: 0,
      signals: [],
      loaded: false,
      activeTab: 'all',
      showModal: false,
      newWorkerId: '',
      createdWorker: null,
    };
  },
  computed: {
    onlineWorkers() {
      return this.workers;
    },
    tabs() {
      const counts = { all: this.signals.length };
      for (const s of this.signals) {
        const key = s.collector_name || s.source_name || s.source || '?';
        counts[key] = (counts[key] || 0) + 1;
      }
      const result = [{ key: 'all', label: '全部', count: counts.all }];
      for (const key of Object.keys(counts)) {
        if (key === 'all') continue;
        const src = this.signals.find(s => (s.collector_name || s.source_name || s.source) === key);
        const prefix = src ? (src.source === 'telegram' ? 'TG:' : src.source === 'lark' ? 'Lark:' : '') : '';
        result.push({ key, label: prefix + key, count: counts[key] });
      }
      return result;
    },
    filteredSignals() {
      if (this.activeTab === 'all') return this.signals.slice(0, 50);
      return this.signals.filter(s => {
        const key = s.collector_name || s.source_name || s.source || '?';
        return key === this.activeTab;
      }).slice(0, 50);
    },
  },
  mounted() {
    this.poll();
    this.pollWorkers();
    setInterval(() => this.poll(), 5000);
    setInterval(() => this.pollWorkers(), 10000);
    this.connectSSE();
  },
  methods: {
    async poll() {
      try {
        const r = await fetch("/admin/api/state");
        if (!r.ok) return;
        const d = await r.json();
        this.collectors = Array.isArray(d.collectors) ? d.collectors : [];
        this.workers = Array.isArray(d.workers) ? d.workers : [];
        this.signalCount = d.signal_count || 0;
        this.loaded = true;
      } catch (e) { console.error("poll:", e); }
    },
    async pollWorkers() {
      try {
        const r = await fetch("/admin/api/workers");
        if (!r.ok) return;
        const d = await r.json();
        this.registeredWorkers = Array.isArray(d.workers) ? d.workers : [];
      } catch (e) { console.error("pollWorkers:", e); }
    },
    showCreateWorkerModal() {
      this.newWorkerId = '';
      this.createdWorker = null;
      this.showModal = true;
    },
    async createWorker() {
      try {
        const body = this.newWorkerId ? { worker_id: this.newWorkerId } : {};
        const r = await fetch("/admin/api/workers", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
        if (!r.ok) {
          const d = await r.json();
          alert(d.detail || "创建失败");
          return;
        }
        this.createdWorker = await r.json();
        this.pollWorkers();
      } catch (e) { alert("创建失败"); }
    },
    async toggleWorker(workerId) {
      try {
        const r = await fetch("/admin/api/workers/toggle", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ worker_id: workerId }),
        });
        if (!r.ok) {
          const d = await r.json();
          alert(d.detail || "操作失败");
          return;
        }
        this.pollWorkers();
      } catch (e) { alert("操作失败"); }
    },
    copyApiKey() {
      if (this.createdWorker) {
        navigator.clipboard.writeText(this.createdWorker.api_key);
      }
    },
    connectSSE() {
      const es = new EventSource("/admin/api/stream");
      es.addEventListener("signal", (e) => {
        try {
          const d = JSON.parse(e.data);
          if (d && d.ts) {
            this.signals.unshift(d);
            if (this.signals.length > 200) this.signals.pop();
          }
        } catch (err) {}
      });
      es.onerror = () => {};
    },
    formatTime(ts) {
      if (!ts) return '';
      if (typeof ts === 'number' && ts > 1e9) {
        return new Date(ts * 1000).toLocaleTimeString();
      }
      return new Date(ts).toLocaleTimeString();
    },
    sourceLabel(s) {
      if (!s) return '';
      const m = { telegram: 'TG', lark: 'Lark' };
      const prefix = m[s.source] || s.source || '';
      const name = s.collector_name || s.source_name || '';
      return name ? prefix + ':' + name : prefix;
    },
    signalBadge(st) {
      if (!st || st === 'none') return '📝';
      if (st.startsWith('open')) return '📈';
      if (st.startsWith('close')) return '📉';
      return '🔔';
    },
  },
}).mount("#app");
