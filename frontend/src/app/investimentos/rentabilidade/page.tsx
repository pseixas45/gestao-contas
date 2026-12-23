'use client';

import { useState, useMemo } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import Link from 'next/link';
import MainLayout from '@/components/layout/MainLayout';
import InvestmentNav from '@/components/investments/InvestmentNav';
import BasisSelector from '@/components/investments/BasisSelector';
import { useBasis } from '@/lib/basis';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/Card';
import { investmentsApi, type AssetYieldSeries } from '@/lib/api';
import { formatCurrency } from '@/lib/utils';
import { ArrowLeft, ChevronDown, ChevronRight, AlertTriangle, Link2 } from 'lucide-react';

const fmtPct = (v: number | null) => (v == null ? '—' : `${v > 0 ? '+' : ''}${v.toFixed(2)}%`);
const fmtMonth = (ym: string) => {
  const [y, m] = ym.split('-');
  const meses = ['jan', 'fev', 'mar', 'abr', 'mai', 'jun', 'jul', 'ago', 'set', 'out', 'nov', 'dez'];
  return `${meses[parseInt(m) - 1]}/${y.slice(2)}`;
};
const pctColor = (v: number | null) => (v == null ? 'text-slate-400' : v > 0 ? 'text-emerald-600' : v < 0 ? 'text-rose-600' : 'text-slate-500');

interface Metrics {
  value: number;
  lastRs: number;
  lastPct: number;
  acc12Pct: number | null;    // null se não há 12 meses completos
  acc12NetPct: number | null;
  ytdPct: number;
  ytdNetPct: number;
  accTotalPct: number;
  totalRs: number;
}

type SortKey = 'name' | 'value' | 'lastPct' | 'acc12Pct' | 'acc12NetPct' | 'ytdPct' | 'ytdNetPct' | 'accTotalPct';

type Basis = 'market' | 'mixed';

/** Um ativo usa a curva quando a marcação é "mista" E ele tem valor na curva
 * (RF com taxa contratada). Caso contrário fica a mercado. */
function assetUsesCurve(asset: AssetYieldSeries, basis: Basis): boolean {
  return basis === 'mixed' && asset.curve_current != null;
}

/** Métricas do ativo até o mês de referência (base: mercado ou mista=curva). */
function computeMetrics(asset: AssetYieldSeries, refYm: string, basis: Basis): Metrics | null {
  const idx = asset.months.findIndex((m) => m.date === refYm);
  if (idx < 0) return null; // ativo não presente nesse mês
  // Mista: curva p/ quem tem taxa contratada, mercado p/ o resto (não filtra).
  const curve = assetUsesCurve(asset, basis) && asset.months[idx].curve_value != null;
  const last = asset.months[idx];
  const rows = asset.months.slice(0, idx + 1);
  const year = refYm.slice(0, 4);
  const val = (m: typeof last) => (curve ? (m.curve_value ?? 0) : m.value);
  const ratio = (m: typeof last) => (curve ? (m.curve_yield_ratio ?? 0) : m.yield_ratio);
  const chain = (arr: typeof rows) => arr.reduce((acc, m) => acc * (1 + ratio(m)), 1) - 1;
  // Só há "12 meses" se existirem 12 meses ANTERIORES de base (13 linhas, pois a
  // 1ª é baseline com rendimento 0). Senão a coluna mostraria um retorno parcial.
  const has12 = rows.length >= 13;
  const acc12 = has12 ? chain(rows.slice(-12)) : null;
  const lastRs = curve ? (idx > 0 ? val(last) - val(asset.months[idx - 1]) : 0) : last.yield_value;
  const totalRs = curve
    ? val(last) - val(rows[0])
    : rows.reduce((s, m) => s + m.yield_value, 0);
  const ytd = chain(rows.filter((m) => m.date.slice(0, 4) === year));
  return {
    value: val(last),
    lastRs,
    lastPct: ratio(last) * 100,
    acc12Pct: acc12 == null ? null : acc12 * 100,
    // Líquido: IR só incide sobre GANHO. Retorno <= 0 (prejuízo/zero) → líq = bruto
    // (não se desconta imposto de quem não teve lucro). Isentos têm ir_rate=0.
    acc12NetPct: acc12 == null ? null : (acc12 > 0 ? acc12 * (1 - asset.ir_rate) : acc12) * 100,
    ytdPct: ytd * 100,
    ytdNetPct: (ytd > 0 ? ytd * (1 - asset.ir_rate) : ytd) * 100,
    accTotalPct: chain(rows) * 100,
    totalRs,
  };
}

function AssetRow({ a, refYm, metrics, basis, showNet }: { a: AssetYieldSeries; refYm: string; metrics: Metrics; basis: Basis; showNet: boolean }) {
  const [open, setOpen] = useState(false);
  const refIdx = a.months.findIndex((m) => m.date === refYm);
  const visibleMonths = refIdx >= 0 ? a.months.slice(0, refIdx + 1) : a.months;
  const curve = assetUsesCurve(a, basis);
  return (
    <>
      <tr className="border-b border-slate-100 hover:bg-slate-50 cursor-pointer" onClick={() => setOpen((o) => !o)}>
        <td className="px-3 py-3">
          <div className="flex items-center gap-2">
            {open ? <ChevronDown className="h-4 w-4 text-slate-400" /> : <ChevronRight className="h-4 w-4 text-slate-400" />}
            <div>
              <div className="font-medium text-slate-800 flex items-center gap-2">
                {a.asset_name}
                {a.ir_exempt && (
                  <span className="text-[10px] px-1.5 py-0.5 rounded bg-emerald-50 text-emerald-700 font-semibold">isento IR</span>
                )}
                {a.is_outlier && (
                  <span className="text-[10px] px-1.5 py-0.5 rounded bg-amber-50 text-amber-700 font-semibold" title="Base inicial minúscula ou % absurda — rentabilidade não confiável">outlier</span>
                )}
              </div>
              <div className="text-xs text-slate-400">
                {[a.ticker, a.asset_class, a.contracted_rate].filter(Boolean).join(' · ')}
              </div>
            </div>
          </div>
        </td>
        <td className="px-3 py-3 text-right tabular-nums text-slate-700">{formatCurrency(metrics.value)}</td>
        <td className={`px-3 py-3 text-right tabular-nums font-medium ${pctColor(metrics.lastPct)}`}>{fmtPct(metrics.lastPct)}</td>
        <td className={`px-3 py-3 text-right tabular-nums font-medium ${pctColor(metrics.acc12Pct)}`}>{fmtPct(metrics.acc12Pct)}</td>
        {showNet && <td className={`px-3 py-3 text-right tabular-nums ${pctColor(metrics.acc12NetPct)}`}>{fmtPct(metrics.acc12NetPct)}</td>}
        <td className={`px-3 py-3 text-right tabular-nums font-medium ${pctColor(metrics.ytdPct)}`}>{fmtPct(metrics.ytdPct)}</td>
        {showNet && <td className={`px-3 py-3 text-right tabular-nums ${pctColor(metrics.ytdNetPct)}`}>{fmtPct(metrics.ytdNetPct)}</td>}
        <td className={`px-3 py-3 text-right tabular-nums font-semibold ${pctColor(metrics.accTotalPct)}`}>{fmtPct(metrics.accTotalPct)}</td>
      </tr>
      {open && (
        <tr className="bg-slate-50/60">
          <td colSpan={showNet ? 8 : 6} className="px-3 py-2">
            <div className="overflow-x-auto">
              <table className="w-full text-xs">
                <thead>
                  <tr className="text-slate-400">
                    <th className="text-left py-1 px-2 font-medium">Mês</th>
                    <th className="text-right py-1 px-2 font-medium">{curve ? 'Valor na curva' : 'Valor'}</th>
                    {curve ? (
                      <th className="text-right py-1 px-2 font-medium">Mercado</th>
                    ) : (
                      <>
                        <th className="text-right py-1 px-2 font-medium">Aporte</th>
                        <th className="text-right py-1 px-2 font-medium">Cupom</th>
                      </>
                    )}
                    <th className="text-right py-1 px-2 font-medium">Rendimento</th>
                    <th className="text-right py-1 px-2 font-medium">Rentab.</th>
                  </tr>
                </thead>
                <tbody>
                  {visibleMonths.map((m, i) => {
                    const prev = i > 0 ? visibleMonths[i - 1] : null;
                    const cv = m.curve_value ?? null;
                    const rendRs = curve
                      ? (prev && cv != null && prev.curve_value != null ? cv - prev.curve_value : 0)
                      : m.yield_value;
                    const rendPct = curve ? (m.curve_yield_ratio ?? 0) * 100 : m.yield_pct;
                    return (
                      <tr key={m.date} className="border-t border-slate-100">
                        <td className="py-1 px-2 text-slate-600">{fmtMonth(m.date)}</td>
                        <td className="py-1 px-2 text-right tabular-nums text-slate-600">{curve ? (cv != null ? formatCurrency(cv) : '—') : formatCurrency(m.value)}</td>
                        {curve ? (
                          <td className="py-1 px-2 text-right tabular-nums text-slate-400">{formatCurrency(m.value)}</td>
                        ) : (
                          <>
                            <td className="py-1 px-2 text-right tabular-nums text-slate-500">{m.aporte ? formatCurrency(m.aporte) : '—'}</td>
                            <td className="py-1 px-2 text-right tabular-nums text-slate-500">{m.cupom ? formatCurrency(m.cupom) : '—'}</td>
                          </>
                        )}
                        <td className={`py-1 px-2 text-right tabular-nums ${pctColor(rendRs)}`}>{formatCurrency(rendRs)}</td>
                        <td className={`py-1 px-2 text-right tabular-nums ${pctColor(rendPct)}`}>{fmtPct(rendPct)}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </td>
        </tr>
      )}
    </>
  );
}

function AjustarVinculos() {
  const qc = useQueryClient();
  const { data: unmatched, isLoading } = useQuery({
    queryKey: ['asset-links-unmatched'],
    queryFn: () => investmentsApi.unmatchedAssetLinks(),
  });
  const { data: options = [] } = useQuery({
    queryKey: ['asset-link-options'],
    queryFn: () => investmentsApi.assetLinkOptions(),
  });
  const mutation = useMutation({
    mutationFn: ({ tid, aid }: { tid: number; aid: number | null }) => investmentsApi.setTransactionAsset(tid, aid),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['asset-links-unmatched'] });
      qc.invalidateQueries({ queryKey: ['asset-yield'] });
    },
  });
  const [picks, setPicks] = useState<Record<number, number | ''>>({});

  if (isLoading) return <div className="py-12 text-center text-slate-400">Carregando…</div>;
  if (!unmatched || unmatched.count === 0)
    return <div className="py-12 text-center text-slate-400">Nenhum lançamento pendente de vínculo. 🎉</div>;

  return (
    <div className="overflow-x-auto">
      <p className="text-sm text-slate-500 mb-3">
        {unmatched.count} lançamento(s) de Aplicação/Rendimento/Resgate ainda sem ativo. Confirme a sugestão ou escolha manualmente.
      </p>
      <table className="w-full text-sm">
        <thead className="bg-slate-50 border-b border-slate-200">
          <tr>
            <th className="text-left px-3 py-2 text-xs font-semibold text-slate-500 uppercase">Data</th>
            <th className="text-left px-3 py-2 text-xs font-semibold text-slate-500 uppercase">Lançamento</th>
            <th className="text-right px-3 py-2 text-xs font-semibold text-slate-500 uppercase">Valor</th>
            <th className="text-left px-3 py-2 text-xs font-semibold text-slate-500 uppercase">Vincular a</th>
            <th className="px-3 py-2"></th>
          </tr>
        </thead>
        <tbody>
          {unmatched.items.map((it) => {
            const pick = picks[it.transaction_id] ?? (it.suggestion ? it.suggestion.asset_id : '');
            return (
              <tr key={it.transaction_id} className="border-b border-slate-100">
                <td className="px-3 py-2 text-slate-500 whitespace-nowrap">{it.date}</td>
                <td className="px-3 py-2">
                  <div className="text-slate-700">{it.description}</div>
                  <div className="text-xs text-slate-400">
                    {it.category_name}
                    {it.suggestion && (
                      <span className="ml-2 text-amber-600">sugestão: {it.suggestion.asset_name} ({it.suggestion.confidence})</span>
                    )}
                  </div>
                </td>
                <td className="px-3 py-2 text-right tabular-nums text-slate-600 whitespace-nowrap">{formatCurrency(it.amount)}</td>
                <td className="px-3 py-2">
                  <select
                    value={pick}
                    onChange={(e) => setPicks((p) => ({ ...p, [it.transaction_id]: e.target.value ? parseInt(e.target.value) : '' }))}
                    className="px-2 py-1.5 text-xs rounded-lg border border-slate-200 bg-white min-w-[220px]"
                  >
                    <option value="">— escolher ativo —</option>
                    {options.map((o) => (
                      <option key={o.asset_id} value={o.asset_id}>{o.name}</option>
                    ))}
                  </select>
                </td>
                <td className="px-3 py-2">
                  <button
                    disabled={!pick || mutation.isPending}
                    onClick={() => pick && mutation.mutate({ tid: it.transaction_id, aid: pick as number })}
                    className="px-3 py-1.5 text-xs rounded-lg bg-primary-600 text-white hover:bg-primary-700 disabled:opacity-40 flex items-center gap-1"
                  >
                    <Link2 className="h-3 w-3" /> Vincular
                  </button>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

export default function RentabilidadePage() {
  const [tab, setTab] = useState<'rentab' | 'ajustar'>('rentab');
  const [refYm, setRefYm] = useState<string>('');
  const [classFilter, setClassFilter] = useState('');
  const [bankFilter, setBankFilter] = useState('');
  const [rateOp, setRateOp] = useState<'' | 'gt' | 'lt'>('');
  const [rateVal, setRateVal] = useState('');
  const { marking } = useBasis();
  const basis: Basis = marking === 'mixed' ? 'mixed' : 'market';
  // A tela SEMPRE mostra bruto e líquido lado a lado (não depende do toggle global
  // de imposto) — assim o líquido fica sempre visível junto do bruto.
  const showNet = true;
  const [hideOutliers, setHideOutliers] = useState(true);
  const [showClosed, setShowClosed] = useState(false);  // esconde vencidas por padrão
  const [sortKey, setSortKey] = useState<SortKey>('value');
  const [sortDir, setSortDir] = useState<'asc' | 'desc'>('desc');
  const toggleSort = (k: SortKey) => {
    if (k === sortKey) setSortDir((d) => (d === 'asc' ? 'desc' : 'asc'));
    else { setSortKey(k); setSortDir(k === 'name' ? 'asc' : 'desc'); }
  };
  // Sempre busca bruto: o líquido é derivado no front (colunas via ir_rate; Total
  // via portfolio.yield_ratio_net). A tela mostra bruto e líquido lado a lado.
  const { data, isLoading } = useQuery({
    queryKey: ['asset-yield', marking],
    queryFn: () => investmentsApi.assetYield(undefined, marking, 'gross'),
  });

  // mês de referência = último disponível (default)
  const months = data?.months || [];
  const effectiveYm = refYm || (months.length ? months[months.length - 1] : '');

  const classes = useMemo(
    () => Array.from(new Set((data?.assets || []).map((a) => a.asset_class).filter(Boolean))) as string[],
    [data],
  );

  // ativos com métricas no mês selecionado, filtrados por banco/classe/taxa-ano
  const rows = useMemo(() => {
    if (!data) return [];
    const rv = parseFloat(rateVal);
    const rateActive = rateOp && !Number.isNaN(rv);
    const filtered = data.assets
      .filter((a) => showClosed || !a.is_closed)
      .filter((a) => !hideOutliers || !a.is_outlier)
      .filter((a) => !bankFilter || a.bank === bankFilter)
      .filter((a) => !classFilter || a.asset_class === classFilter)
      .map((a) => ({ a, metrics: computeMetrics(a, effectiveYm, basis) }))
      .filter((r): r is { a: AssetYieldSeries; metrics: Metrics } => r.metrics !== null)
      .filter((r) => !rateActive || (rateOp === 'gt' ? r.metrics.ytdPct > rv : r.metrics.ytdPct < rv));
    const dir = sortDir === 'asc' ? 1 : -1;
    const num = (v: number | null) => (v == null ? -Infinity : v); // nulos ao fim
    return filtered.sort((x, y) => {
      const cmp = sortKey === 'name'
        ? x.a.asset_name.localeCompare(y.a.asset_name, 'pt')
        : (num(x.metrics[sortKey]) - num(y.metrics[sortKey]));
      return cmp * dir;
    });
  }, [data, effectiveYm, classFilter, bankFilter, rateOp, rateVal, sortKey, sortDir, basis, hideOutliers, showClosed]);

  const closedCount = useMemo(
    () => (data?.assets || []).filter((a) => a.is_closed).length,
    [data],
  );

  const outlierCount = useMemo(
    () => (data?.assets || []).filter((a) => a.is_outlier).length,
    [data],
  );

  // Total da carteira: valor somado + rentabilidade TWR (MESMO motor do dashboard).
  // O % vem da série `portfolio` do backend (ratio mensal = rendimento/patrimônio
  // anterior), encadeada — bate IDÊNTICO ao dashboard. 'all' ou o banco filtrado.
  // (net segue aproximado por ponderação enquanto o motor não estima IR por ativo.)
  const totals = useMemo(() => {
    if (!rows.length) return null;
    const value = rows.reduce((s, r) => s + r.metrics.value, 0);
    const wavg = (pick: (m: Metrics) => number | null) => {
      let num = 0, den = 0;
      for (const r of rows) {
        const p = pick(r.metrics);
        if (p != null) { num += r.metrics.value * p; den += r.metrics.value; }
      }
      return den ? num / den : null;
    };
    // TWR da carteira / banco selecionado, encadeando os ratios do portfolio.
    const bankId = bankFilter ? data?.banks.find((b) => b.bank === bankFilter)?.bank_id : null;
    const key = bankId != null ? String(bankId) : 'all';
    const pmonths = (data?.portfolio?.[key]?.months || []).filter((m) => m.date <= effectiveYm);
    const ratio = (m: typeof pmonths[number], net: boolean) => (net ? (m.yield_ratio_net ?? m.yield_ratio) : m.yield_ratio);
    const chain = (arr: typeof pmonths, net = false) => arr.reduce((acc, m) => acc * (1 + ratio(m, net)), 1) - 1;
    const year = effectiveYm.slice(0, 4);
    const hasTwr = pmonths.length > 0;
    const yr = pmonths.filter((m) => m.date.slice(0, 4) === year);
    const has12 = pmonths.length >= 13;
    const twrTotal = hasTwr ? chain(pmonths) * 100 : wavg((m) => m.accTotalPct);
    const twrYtd = hasTwr ? chain(yr) * 100 : wavg((m) => m.ytdPct);
    const twr12 = has12 ? chain(pmonths.slice(-12)) * 100 : (hasTwr ? null : wavg((m) => m.acc12Pct));
    const lastPct = hasTwr ? ratio(pmonths[pmonths.length - 1], false) * 100 : wavg((m) => m.lastPct);
    return {
      value,
      lastPct,
      acc12Pct: twr12,
      acc12NetPct: has12 ? chain(pmonths.slice(-12), true) * 100 : (hasTwr ? null : wavg((m) => m.acc12NetPct)),
      ytdPct: twrYtd,
      ytdNetPct: hasTwr ? chain(yr, true) * 100 : wavg((m) => m.ytdNetPct),
      accTotalPct: twrTotal,
    };
  }, [rows, data, bankFilter, effectiveYm]);

  const alertMonths = (data?.reconciliation || []).filter((r) => r.unlinked_flow > 1000);

  return (
    <MainLayout>
      <div className="space-y-6">
        <InvestmentNav className="mb-1" />

        <div className="flex items-center gap-3">
          <Link href="/investimentos" className="p-2 rounded-lg hover:bg-slate-100">
            <ArrowLeft className="h-4 w-4 text-slate-500" />
          </Link>
          <div>
            <h1 className="text-2xl font-bold text-slate-900">Rentabilidade por Ativo</h1>
            <p className="text-slate-500 text-sm">
              {basis === 'mixed'
                ? 'Visão mista: renda fixa com taxa na curva, o resto a mercado (mês a mês e acumulado)'
                : 'Marcação a mercado + cupons pagos, mês a mês e acumulado (todas as carteiras)'}
            </p>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            onClick={() => setTab('rentab')}
            className={`text-sm px-4 py-2 rounded-lg font-medium border ${tab === 'rentab' ? 'bg-primary-600 text-white border-primary-600' : 'bg-white border-slate-200 text-slate-700'}`}
          >
            Rentabilidade
          </button>
          <button
            onClick={() => setTab('ajustar')}
            className={`text-sm px-4 py-2 rounded-lg font-medium border ${tab === 'ajustar' ? 'bg-primary-600 text-white border-primary-600' : 'bg-white border-slate-200 text-slate-700'}`}
          >
            Ajustar vínculos
          </button>

          {tab === 'rentab' && (
            <div className="flex items-center gap-2 ml-auto">
              <BasisSelector />
              {outlierCount > 0 && (
                <label className="flex items-center gap-1.5 text-xs text-slate-500 cursor-pointer select-none" title="Ativos com base inicial minúscula distorcem a rentabilidade">
                  <input type="checkbox" checked={hideOutliers} onChange={(e) => setHideOutliers(e.target.checked)} className="rounded border-slate-300" />
                  ocultar outliers ({outlierCount})
                </label>
              )}
              {closedCount > 0 && (
                <label className="flex items-center gap-1.5 text-xs text-slate-500 cursor-pointer select-none" title="Posições vencidas/encerradas que sumiram dos extratos (valor é o último visto)">
                  <input type="checkbox" checked={showClosed} onChange={(e) => setShowClosed(e.target.checked)} className="rounded border-slate-300" />
                  mostrar vencidas ({closedCount})
                </label>
              )}
              <div>
                <label className="text-xs text-slate-500 mr-1">Mês</label>
                <select
                  value={effectiveYm}
                  onChange={(e) => setRefYm(e.target.value)}
                  className="px-2 py-1.5 text-sm rounded-lg border border-slate-200 bg-white"
                >
                  {[...months].reverse().map((m) => (
                    <option key={m} value={m}>{fmtMonth(m)}</option>
                  ))}
                </select>
              </div>
              <div>
                <label className="text-xs text-slate-500 mr-1">Banco</label>
                <select
                  value={bankFilter}
                  onChange={(e) => setBankFilter(e.target.value)}
                  className="px-2 py-1.5 text-sm rounded-lg border border-slate-200 bg-white"
                >
                  <option value="">Todos</option>
                  {(data?.banks || []).map((b) => (
                    <option key={b.bank_id} value={b.bank}>{b.bank}</option>
                  ))}
                </select>
              </div>
              <div>
                <label className="text-xs text-slate-500 mr-1">Tipo</label>
                <select
                  value={classFilter}
                  onChange={(e) => setClassFilter(e.target.value)}
                  className="px-2 py-1.5 text-sm rounded-lg border border-slate-200 bg-white"
                >
                  <option value="">Todos</option>
                  {classes.map((c) => (
                    <option key={c} value={c}>{c}</option>
                  ))}
                </select>
              </div>
              <div className="flex items-center gap-1">
                <label className="text-xs text-slate-500 mr-1">Taxa ano</label>
                <select
                  value={rateOp}
                  onChange={(e) => setRateOp(e.target.value as '' | 'gt' | 'lt')}
                  className="px-2 py-1.5 text-sm rounded-lg border border-slate-200 bg-white"
                >
                  <option value="">—</option>
                  <option value="gt">maior que</option>
                  <option value="lt">menor que</option>
                </select>
                <input
                  type="number"
                  step="0.1"
                  value={rateVal}
                  onChange={(e) => setRateVal(e.target.value)}
                  placeholder="%"
                  disabled={!rateOp}
                  className="w-16 px-2 py-1.5 text-sm rounded-lg border border-slate-200 bg-white disabled:bg-slate-50"
                />
              </div>
            </div>
          )}
        </div>

        {tab === 'rentab' && alertMonths.length > 0 && (
          <Card>
            <CardContent>
              <div className="flex items-start gap-2 text-sm text-amber-700">
                <AlertTriangle className="h-4 w-4 mt-0.5 shrink-0" />
                <div>
                  <span className="font-medium">Atenção:</span> há fluxos não atribuídos a um ativo em{' '}
                  {alertMonths.map((m) => fmtMonth(m.date)).join(', ')}. A rentabilidade desses ativos pode estar distorcida —
                  resolva na aba <button className="underline" onClick={() => setTab('ajustar')}>Ajustar vínculos</button>.
                </div>
              </div>
            </CardContent>
          </Card>
        )}

        <Card>
          {tab === 'ajustar' && (
            <CardHeader>
              <CardTitle>Vínculo de lançamentos a ativos</CardTitle>
            </CardHeader>
          )}
          <CardContent className={tab === 'rentab' ? '!p-0' : ''}>
            {tab === 'ajustar' ? (
              <AjustarVinculos />
            ) : isLoading ? (
              <div className="py-12 text-center text-slate-400">Carregando…</div>
            ) : rows.length === 0 ? (
              <div className="py-12 text-center text-slate-400">Sem dados para o mês selecionado</div>
            ) : (
              <table className="w-full text-sm">
                <thead className="bg-slate-50 border-b border-slate-200">
                  <tr>
                    {(([
                      ['name', 'Ativo', 'left'],
                      ['value', 'Valor', 'right'],
                      ['lastPct', 'Rend. mês', 'right'],
                      ['acc12Pct', 'Acum. 12m', 'right'],
                      showNet ? ['acc12NetPct', 'Líq. 12m', 'right'] : null,
                      ['ytdPct', 'Ano', 'right'],
                      showNet ? ['ytdNetPct', 'Ano líq', 'right'] : null,
                      ['accTotalPct', 'Total', 'right'],
                    ] as ([SortKey, string, 'left' | 'right'] | null)[]).filter(Boolean) as [SortKey, string, 'left' | 'right'][]).map(([key, label, align]) => (
                      <th
                        key={key}
                        onClick={() => toggleSort(key)}
                        title={key === 'acc12NetPct' ? 'Líquida de IR (aprox.)' : 'Clique para ordenar'}
                        className={`px-3 py-3 text-xs font-semibold text-slate-500 uppercase cursor-pointer select-none hover:text-slate-700 ${align === 'left' ? 'text-left' : 'text-right'}`}
                      >
                        <span className={`inline-flex items-center gap-1 ${align === 'right' ? 'flex-row-reverse' : ''}`}>
                          {label}
                          <span className="text-[10px] text-primary-600 w-2">{sortKey === key ? (sortDir === 'asc' ? '▲' : '▼') : ''}</span>
                        </span>
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {rows.map(({ a, metrics }) => (
                    <AssetRow key={a.asset_id} a={a} refYm={effectiveYm} metrics={metrics} basis={basis} showNet={showNet} />
                  ))}
                </tbody>
                {totals && (
                  <tfoot className="bg-slate-50 border-t-2 border-slate-200 font-semibold text-slate-700">
                    <tr>
                      <td className="px-3 py-3">Total ({rows.length}) · rentab. TWR da carteira{bankFilter ? ` (${bankFilter})` : ''}</td>
                      <td className="px-3 py-3 text-right tabular-nums">{formatCurrency(totals.value)}</td>
                      <td className={`px-3 py-3 text-right tabular-nums ${pctColor(totals.lastPct)}`}>{fmtPct(totals.lastPct)}</td>
                      <td className={`px-3 py-3 text-right tabular-nums ${pctColor(totals.acc12Pct)}`}>{fmtPct(totals.acc12Pct)}</td>
                      {showNet && <td className={`px-3 py-3 text-right tabular-nums ${pctColor(totals.acc12NetPct)}`}>{fmtPct(totals.acc12NetPct)}</td>}
                      <td className={`px-3 py-3 text-right tabular-nums ${pctColor(totals.ytdPct)}`}>{fmtPct(totals.ytdPct)}</td>
                      {showNet && <td className={`px-3 py-3 text-right tabular-nums ${pctColor(totals.ytdNetPct)}`}>{fmtPct(totals.ytdNetPct)}</td>}
                      <td className={`px-3 py-3 text-right tabular-nums ${pctColor(totals.accTotalPct)}`}>{fmtPct(totals.accTotalPct)}</td>
                    </tr>
                  </tfoot>
                )}
              </table>
            )}
          </CardContent>
        </Card>
      </div>
    </MainLayout>
  );
}
