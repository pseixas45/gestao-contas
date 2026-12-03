'use client';

import { useState, useEffect, useCallback } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import MainLayout from '@/components/layout/MainLayout';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/Card';
import Button from '@/components/ui/Button';
import Select from '@/components/ui/Select';
import Input from '@/components/ui/Input';
import Badge from '@/components/ui/Badge';
import { syncApi, accountsApi, type ConnectionKind } from '@/lib/api';
import { formatCurrency, formatDateTime } from '@/lib/utils';
import {
  RefreshCw, Plus, CheckCircle, AlertTriangle, Link2, Power, Trash2, Clock, Banknote,
} from 'lucide-react';

const KIND_LABEL: Record<ConnectionKind, string> = {
  checking: 'Conta corrente',
  credit_card: 'Cartão de crédito',
  investment: 'Investimentos',
};

const PLUGGY_CONNECT_SRC = 'https://cdn.pluggy.ai/pluggy-connect/latest/pluggy-connect.js';

function statusColor(status: string | null): string {
  switch (status) {
    case 'ok': return '#10b981';
    case 'divergence': return '#f59e0b';
    case 'login_error': return '#ef4444';
    case 'error': return '#ef4444';
    default: return '#94a3b8';
  }
}

function runStatusColor(status: string): string {
  switch (status) {
    case 'ok': return '#10b981';
    case 'divergence': return '#f59e0b';
    case 'partial': return '#f59e0b';
    case 'failed': return '#ef4444';
    case 'running': return '#6366f1';
    default: return '#94a3b8';
  }
}

export default function SincronizacaoPage() {
  const qc = useQueryClient();
  const [widgetError, setWidgetError] = useState<string | null>(null);
  const [lastItemId, setLastItemId] = useState<string | null>(null);
  const [showManual, setShowManual] = useState(false);

  const { data: connections = [] } = useQuery({ queryKey: ['sync-connections'], queryFn: syncApi.listConnections });
  const { data: runs = [] } = useQuery({ queryKey: ['sync-runs'], queryFn: () => syncApi.listRuns(10) });
  const { data: held = [] } = useQuery({ queryKey: ['sync-held'], queryFn: syncApi.listHeldBatches });
  const { data: accounts = [] } = useQuery({ queryKey: ['accounts'], queryFn: () => accountsApi.list(false) });

  const invalidateAll = () => {
    qc.invalidateQueries({ queryKey: ['sync-connections'] });
    qc.invalidateQueries({ queryKey: ['sync-runs'] });
    qc.invalidateQueries({ queryKey: ['sync-held'] });
    qc.invalidateQueries({ queryKey: ['accounts'] });
  };

  const runMutation = useMutation({
    mutationFn: () => syncApi.run(),
    onSuccess: invalidateAll,
  });
  const approveMutation = useMutation({
    mutationFn: (batchId: number) => syncApi.approveBatch(batchId),
    onSuccess: invalidateAll,
  });
  const revertMutation = useMutation({
    mutationFn: (batchId: number) => syncApi.revertBatch(batchId),
    onSuccess: invalidateAll,
  });
  const toggleMutation = useMutation({
    mutationFn: ({ id, is_active }: { id: number; is_active: boolean }) => syncApi.updateConnection(id, { is_active }),
    onSuccess: invalidateAll,
  });

  // Carrega o script do Pluggy Connect uma vez
  useEffect(() => {
    if (document.querySelector(`script[src="${PLUGGY_CONNECT_SRC}"]`)) return;
    const s = document.createElement('script');
    s.src = PLUGGY_CONNECT_SRC;
    s.async = true;
    s.onerror = () => setWidgetError('Não foi possível carregar o widget do Pluggy. Use o cadastro manual abaixo.');
    document.body.appendChild(s);
  }, []);

  const openPluggyConnect = useCallback(async () => {
    setWidgetError(null);
    try {
      const token = await syncApi.connectToken();
      const PluggyConnect = (window as any).PluggyConnect;
      if (!PluggyConnect) {
        setWidgetError('Widget do Pluggy ainda não carregou. Aguarde alguns segundos e tente de novo, ou use o cadastro manual.');
        return;
      }
      const connect = new PluggyConnect({
        connectToken: token,
        includeSandbox: true,
        onSuccess: (data: any) => {
          const itemId = data?.item?.id;
          if (itemId) {
            setLastItemId(itemId);
            setShowManual(true);
          }
        },
        onError: (err: any) => setWidgetError(`Erro no Pluggy Connect: ${err?.message || 'desconhecido'}`),
      });
      connect.init();
    } catch (e: any) {
      setWidgetError(`Falha ao gerar token: ${e?.response?.data?.detail || e?.message || e}`);
    }
  }, []);

  const lastSummary = runs[0]?.summary;

  return (
    <MainLayout>
      <div className="space-y-6 max-w-5xl">
        {/* Header */}
        <div className="flex items-center justify-between">
          <div>
            <h1 className="text-2xl font-bold text-slate-900">Sincronização Open Finance</h1>
            <p className="text-sm text-slate-500 mt-1">
              Puxa automaticamente contas, cartões e investimentos via Pluggy. Os lançamentos entram
              para revisão — o saldo só é confirmado quando você aprova.
            </p>
          </div>
          <Button onClick={() => runMutation.mutate()} isLoading={runMutation.isPending}>
            <RefreshCw size={16} /> Sincronizar agora
          </Button>
        </div>

        {runMutation.isSuccess && (
          <div className="rounded-xl bg-emerald-50 border border-emerald-200 px-4 py-3 text-sm text-emerald-800">
            Sincronização concluída — status: <b>{runMutation.data?.status}</b>. Revise os lotes abaixo.
          </div>
        )}
        {runMutation.isError && (
          <div className="rounded-xl bg-rose-50 border border-rose-200 px-4 py-3 text-sm text-rose-800">
            Falha na sincronização: {(runMutation.error as any)?.response?.data?.detail || 'erro'}
          </div>
        )}

        {/* Conectar banco */}
        <Card>
          <CardHeader>
            <CardTitle>Conectar banco</CardTitle>
          </CardHeader>
          <CardContent className="space-y-3">
            <div className="flex flex-wrap gap-2">
              <Button variant="secondary" onClick={openPluggyConnect}>
                <Link2 size={16} /> Abrir Pluggy Connect
              </Button>
              <Button variant="ghost" onClick={() => setShowManual((v) => !v)}>
                <Plus size={16} /> Cadastrar conexão manual
              </Button>
            </div>
            {widgetError && (
              <div className="text-sm text-amber-700 flex items-center gap-2">
                <AlertTriangle size={14} /> {widgetError}
              </div>
            )}
            {lastItemId && (
              <div className="text-sm text-slate-600">
                Item conectado: <code className="bg-slate-100 px-1.5 py-0.5 rounded">{lastItemId}</code> —
                cadastre abaixo quais contas internas ele alimenta.
              </div>
            )}
            {showManual && (
              <ManualConnectionForm
                accounts={accounts}
                defaultItemId={lastItemId ?? ''}
                onCreated={invalidateAll}
              />
            )}
          </CardContent>
        </Card>

        {/* Conexões */}
        <Card>
          <CardHeader><CardTitle>Conexões ({connections.length})</CardTitle></CardHeader>
          <CardContent>
            {connections.length === 0 ? (
              <p className="text-sm text-slate-500">Nenhuma conexão cadastrada ainda.</p>
            ) : (
              <div className="divide-y divide-slate-100">
                {connections.map((c) => {
                  const acc = accounts.find((a) => a.id === c.account_id);
                  return (
                    <div key={c.id} className="flex items-center justify-between py-3">
                      <div className="flex items-center gap-3">
                        <Banknote size={18} className="text-slate-400" />
                        <div>
                          <div className="font-medium text-slate-800">{acc?.name || `Conta #${c.account_id}`}</div>
                          <div className="text-xs text-slate-500">
                            {KIND_LABEL[c.kind]} · item {c.pluggy_item_id.slice(0, 8)}…
                            {c.last_synced_at && <> · último sync {formatDateTime(c.last_synced_at)}</>}
                          </div>
                        </div>
                      </div>
                      <div className="flex items-center gap-2">
                        {c.last_status && (
                          <Badge color={statusColor(c.last_status)} variant="soft">{c.last_status}</Badge>
                        )}
                        <Badge color={c.is_active ? '#10b981' : '#94a3b8'} variant="soft">
                          {c.is_active ? 'ativa' : 'inativa'}
                        </Badge>
                        <Button size="sm" variant="ghost"
                          onClick={() => toggleMutation.mutate({ id: c.id, is_active: !c.is_active })}>
                          <Power size={14} /> {c.is_active ? 'Desativar' : 'Ativar'}
                        </Button>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </CardContent>
        </Card>

        {/* Lotes em revisão */}
        <Card>
          <CardHeader><CardTitle>Lotes aguardando revisão ({held.length})</CardTitle></CardHeader>
          <CardContent>
            {held.length === 0 ? (
              <p className="text-sm text-slate-500">Nenhum lote pendente de aprovação.</p>
            ) : (
              <div className="divide-y divide-slate-100">
                {held.map((b) => {
                  const acc = accounts.find((a) => a.id === b.account_id);
                  return (
                    <div key={b.id} className="flex items-center justify-between py-3">
                      <div>
                        <div className="font-medium text-slate-800">{acc?.name || `Conta #${b.account_id}`}</div>
                        <div className="text-xs text-slate-500">
                          {b.imported_records} novas · {b.duplicate_records} duplicatas · {formatDateTime(b.imported_at)}
                        </div>
                        <div className="text-xs text-slate-400">{b.filename}</div>
                      </div>
                      <div className="flex items-center gap-2">
                        <Button size="sm" variant="success" isLoading={approveMutation.isPending}
                          onClick={() => approveMutation.mutate(b.id)}>
                          <CheckCircle size={14} /> Aprovar
                        </Button>
                        <Button size="sm" variant="danger" isLoading={revertMutation.isPending}
                          onClick={() => { if (confirm('Reverter apaga os lançamentos deste lote. Confirmar?')) revertMutation.mutate(b.id); }}>
                          <Trash2 size={14} /> Reverter
                        </Button>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </CardContent>
        </Card>

        {/* Histórico de execuções */}
        <Card>
          <CardHeader><CardTitle>Execuções recentes</CardTitle></CardHeader>
          <CardContent>
            {runs.length === 0 ? (
              <p className="text-sm text-slate-500">Nenhuma sincronização executada ainda.</p>
            ) : (
              <div className="divide-y divide-slate-100">
                {runs.map((r) => (
                  <div key={r.id} className="flex items-center justify-between py-3">
                    <div className="flex items-center gap-3">
                      <Clock size={16} className="text-slate-400" />
                      <div>
                        <div className="text-sm font-medium text-slate-800">
                          #{r.id} · {r.trigger}
                        </div>
                        <div className="text-xs text-slate-500">{formatDateTime(r.started_at)}</div>
                      </div>
                    </div>
                    <div className="flex items-center gap-2">
                      {r.email_sent && <Badge color="#6366f1" variant="soft">e-mail enviado</Badge>}
                      <Badge color={runStatusColor(r.status)} variant="soft">{r.status}</Badge>
                    </div>
                  </div>
                ))}
              </div>
            )}
            {lastSummary?.results?.length > 0 && (
              <div className="mt-4 text-xs text-slate-500">
                Último resumo:{' '}
                {lastSummary.results.map((x: any, i: number) => (
                  <span key={i}>
                    {x.account_name || x.account_id}: {x.kind === 'investment'
                      ? `${x.positions} posições`
                      : `${x.new} novas${x.divergence ? ' ⚠️ divergência' : ''}`}
                    {i < lastSummary.results.length - 1 ? ' · ' : ''}
                  </span>
                ))}
              </div>
            )}
          </CardContent>
        </Card>
      </div>
    </MainLayout>
  );
}

function ManualConnectionForm({
  accounts, defaultItemId, onCreated,
}: {
  accounts: any[];
  defaultItemId: string;
  onCreated: () => void;
}) {
  const [accountId, setAccountId] = useState<number | ''>('');
  const [itemId, setItemId] = useState(defaultItemId);
  const [pluggyAccountId, setPluggyAccountId] = useState('');
  const [kind, setKind] = useState<ConnectionKind>('checking');
  const [error, setError] = useState<string | null>(null);

  useEffect(() => { if (defaultItemId) setItemId(defaultItemId); }, [defaultItemId]);

  const createMutation = useMutation({
    mutationFn: () => syncApi.createConnection({
      account_id: Number(accountId),
      pluggy_item_id: itemId.trim(),
      pluggy_account_id: pluggyAccountId.trim() || null,
      kind,
    }),
    onSuccess: () => { setError(null); setPluggyAccountId(''); onCreated(); },
    onError: (e: any) => setError(e?.response?.data?.detail || 'Erro ao cadastrar'),
  });

  const canSubmit = accountId !== '' && itemId.trim().length > 0;

  return (
    <div className="rounded-xl border border-slate-200 p-4 space-y-3 bg-slate-50">
      <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
        <Select
          label="Conta interna"
          placeholder="Selecione a conta"
          value={accountId}
          onChange={(e) => setAccountId(e.target.value ? Number(e.target.value) : '')}
          options={accounts.map((a) => ({ value: a.id, label: a.name }))}
        />
        <Select
          label="Tipo"
          value={kind}
          onChange={(e) => setKind(e.target.value as ConnectionKind)}
          options={[
            { value: 'checking', label: 'Conta corrente' },
            { value: 'credit_card', label: 'Cartão de crédito' },
            { value: 'investment', label: 'Investimentos' },
          ]}
        />
        <Input label="Pluggy item id" value={itemId} onChange={(e) => setItemId(e.target.value)}
          placeholder="uuid do item (Pluggy Connect / dashboard)" />
        <Input label="Pluggy account id (opcional p/ investimentos)" value={pluggyAccountId}
          onChange={(e) => setPluggyAccountId(e.target.value)} placeholder="uuid da conta/cartão" />
      </div>
      {error && <div className="text-sm text-rose-600">{error}</div>}
      <Button size="sm" disabled={!canSubmit} isLoading={createMutation.isPending}
        onClick={() => createMutation.mutate()}>
        <Plus size={14} /> Cadastrar conexão
      </Button>
    </div>
  );
}
