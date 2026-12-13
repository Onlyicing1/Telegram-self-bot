import { useState, useEffect, useCallback } from 'react';
import type { SavedItem, BioState, BotLog } from './lib/api';
import { api } from './lib/api';
import SavedItems from './components/SavedItems';
import BioStatus from './components/BioStatus';
import LogViewer from './components/LogViewer';
import AIConfigPanel from './components/AIConfigPanel';

type Tab = 'saves' | 'bio' | 'ai' | 'logs';

// Every key must be a key of the backend allow-list (backend/helper/font_style.py):
// the settings endpoint rejects anything else, so an off-registry key could never
// persist. Labels name the CSS family this selector applies, not the registry style.
const DASHBOARD_FONT_OPTIONS: { key: string; label: string; stack: string }[] = [
  { key: 'default', label: 'Default', stack: "'Inter', 'SF Pro Display', -apple-system, system-ui, sans-serif" },
  { key: 'sans', label: 'Sans', stack: "system-ui, -apple-system, 'Segoe UI', Roboto, 'Helvetica Neue', sans-serif" },
  { key: 'mono', label: 'Monospace', stack: "ui-monospace, 'SF Mono', 'Cascadia Code', Menlo, Consolas, monospace" },
  { key: 'serif_bold', label: 'Serif', stack: "Georgia, 'Times New Roman', serif" },
];

function applyFont(key: string) {
  const stack = DASHBOARD_FONT_OPTIONS.find((o) => o.key === key)?.stack ?? DASHBOARD_FONT_OPTIONS[0].stack;
  document.documentElement.style.setProperty('--app-font', stack);
}

export default function App() {
  const [tab, setTab] = useState<Tab>('saves');
  const [saves, setSaves] = useState<SavedItem[]>([]);
  const [savesTotal, setSavesTotal] = useState(0);
  const [bio, setBio] = useState<BioState | null>(null);
  const [logs, setLogs] = useState<BotLog[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [fontKey, setFontKey] = useState('default');

  useEffect(() => {
    api.settings()
      .then((settings) => {
        const raw = settings.dashboard_font;
        const key = typeof raw === 'string' && DASHBOARD_FONT_OPTIONS.some((o) => o.key === raw) ? raw : 'default';
        setFontKey(key);
        applyFont(key);
      })
      .catch(() => {
        applyFont('default');
      });
  }, []);

  const handleFontChange = async (key: string) => {
    const previous = fontKey;
    setFontKey(key);
    applyFont(key);
    try {
      await api.updateSetting('dashboard_font', key);
    } catch (e) {
      setFontKey(previous);
      applyFont(previous);
      setError(e instanceof Error ? e.message : 'Failed to save font');
    }
  };

  const loadOverview = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [savesRes, bioRes] = await Promise.all([
        api.saves(),
        api.bio(),
      ]);
      setSaves(savesRes.items);
      setSavesTotal(savesRes.total);
      setBio(bioRes);
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Failed to load data');
    } finally {
      setLoading(false);
    }
  }, []);

  const loadLogs = useCallback(async () => {
    try {
      const logsRes = await api.logs();
      setLogs(logsRes.logs);
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Failed to load logs');
    }
  }, []);

  useEffect(() => {
    loadOverview();
    const interval = setInterval(loadOverview, 30_000);
    return () => clearInterval(interval);
  }, [loadOverview]);

  // /api/logs returns the recent rows on every poll. Fetch it only while the
  // Logs view is open, and keep the same 30-second cadence there.
  useEffect(() => {
    if (tab !== 'logs') return;
    loadLogs();
    const interval = setInterval(loadLogs, 30_000);
    return () => clearInterval(interval);
  }, [tab, loadLogs]);

  const refresh = useCallback(() => {
    loadOverview();
    if (tab === 'logs') loadLogs();
  }, [loadOverview, loadLogs, tab]);

  const tabs: { id: Tab; label: string; count?: number }[] = [
    { id: 'saves', label: 'Saves', count: savesTotal },
    { id: 'bio', label: 'Bio Engine' },
    { id: 'ai', label: 'AI' },
    { id: 'logs', label: 'Logs', count: logs.length },
  ];

  return (
    <div className="min-h-screen bg-surface text-on-surface">
      <header className="border-b border-outline-variant bg-surface-container sticky top-0 z-10">
        <div className="max-w-5xl mx-auto px-4 sm:px-6 py-4 flex items-center justify-between">
          <div className="flex items-center gap-3">
            <div className="w-8 h-8 rounded-full bg-primary flex items-center justify-center text-on-primary text-sm font-bold">
              L
            </div>
            <div>
              <h1 className="text-base font-semibold tracking-tight text-on-surface">LifeOS</h1>
              <p className="text-xs text-on-surface-variant">Telegram Self-Bot Dashboard</p>
            </div>
          </div>
          <div className="flex items-center gap-2">
            <select
              value={fontKey}
              onChange={(e) => handleFontChange(e.target.value)}
              aria-label="Dashboard font"
              className="text-xs text-on-surface-variant bg-surface-variant border border-outline-variant rounded-full px-3 py-1.5 outline-none focus:border-primary"
            >
              {DASHBOARD_FONT_OPTIONS.map((o) => (
                <option key={o.key} value={o.key}>{o.label}</option>
              ))}
            </select>
            <button
              onClick={refresh}
              className="text-xs text-primary hover:text-primary/80 transition-colors px-3 py-1.5 rounded-full border border-primary/30 hover:bg-primary/10"
            >
              {loading ? 'Syncing…' : 'Refresh'}
            </button>
          </div>
        </div>

        <div className="max-w-5xl mx-auto px-4 sm:px-6 flex gap-1 pb-0">
          {tabs.map(t => (
            <button
              key={t.id}
              onClick={() => setTab(t.id)}
              className={`px-4 py-2.5 text-sm font-medium border-b-2 transition-colors ${
                tab === t.id
                  ? 'border-primary text-primary'
                  : 'border-transparent text-on-surface-variant hover:text-on-surface'
              }`}
            >
              {t.label}
              {t.count !== undefined && (
                <span className={`ml-1.5 text-xs px-1.5 py-0.5 rounded-full ${
                  tab === t.id ? 'bg-primary/20 text-primary' : 'bg-surface-variant text-on-surface-variant'
                }`}>
                  {t.count}
                </span>
              )}
            </button>
          ))}
        </div>
      </header>

      <main className="max-w-5xl mx-auto px-4 sm:px-6 py-6">
        {error && (
          <div className="mb-4 px-4 py-3 rounded-xl bg-error/10 border border-error/30 text-error text-sm">
            {error}
          </div>
        )}

        {loading && !saves.length && !bio && !logs.length ? (
          <div className="flex items-center justify-center h-64 text-on-surface-variant text-sm">
            Loading…
          </div>
        ) : (
          <>
            {tab === 'saves' && <SavedItems items={saves} total={savesTotal} />}
            {tab === 'bio' && <BioStatus state={bio} />}
            {tab === 'ai' && <AIConfigPanel />}
            {tab === 'logs' && <LogViewer logs={logs} />}
          </>
        )}
      </main>
    </div>
  );
}
