import axios from 'axios';
import type {
  Bank,
  BankAccount,
  Category,
  Transaction,
  TransactionListResponse,
  CategorizationRule,
  ImportBatch,
  ImportPreview,
  ImportResult,
  ImportAnalysis,
  OverlapCheckResponse,
  ColumnMapping,
  TransactionSuggestion,
  Projection,
  User,
  LoginResponse,
  DashboardSummary,
} from '@/types';

const API_URL = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:8000';

const api = axios.create({
  baseURL: `${API_URL}/api/v1`,
  headers: {
    'Content-Type': 'application/json',
  },
});

// Interceptor para adicionar token de autenticação
api.interceptors.request.use((config) => {
  const token = localStorage.getItem('token');
  if (token) {
    config.headers.Authorization = `Bearer ${token}`;
  }
  return config;
});

// Interceptor para tratar erros de autenticação
api.interceptors.response.use(
  (response) => response,
  (error) => {
    if (error.response?.status === 401) {
      localStorage.removeItem('token');
      window.location.href = '/login';
    }
    return Promise.reject(error);
  }
);

// Auth
export const authApi = {
  login: async (username: string, password: string): Promise<LoginResponse> => {
    const formData = new URLSearchParams();
    formData.append('username', username);
    formData.append('password', password);
    const response = await api.post('/auth/login', formData, {
      headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    });
    return response.data;
  },

  register: async (data: { username: string; email: string; password: string; full_name?: string }): Promise<User> => {
    const response = await api.post('/auth/register', data);
    return response.data;
  },

  me: async (): Promise<User> => {
    const response = await api.get('/auth/me');
    return response.data;
  },
};

// Banks
export const banksApi = {
  list: async (): Promise<Bank[]> => {
    const response = await api.get('/banks');
    return response.data;
  },

  get: async (id: number): Promise<Bank> => {
    const response = await api.get(`/banks/${id}`);
    return response.data;
  },

  create: async (data: Partial<Bank>): Promise<Bank> => {
    const response = await api.post('/banks', data);
    return response.data;
  },

  update: async (id: number, data: Partial<Bank>): Promise<Bank> => {
    const response = await api.put(`/banks/${id}`, data);
    return response.data;
  },

  delete: async (id: number): Promise<void> => {
    await api.delete(`/banks/${id}`);
  },
};

// Accounts
export const accountsApi = {
  list: async (activeOnly = true): Promise<BankAccount[]> => {
    const response = await api.get('/accounts', { params: { active_only: activeOnly } });
    return response.data;
  },

  get: async (id: number): Promise<BankAccount> => {
    const response = await api.get(`/accounts/${id}`);
    return response.data;
  },

  getBalance: async (id: number): Promise<{ current_balance: number; calculated_balance: number; difference: number }> => {
    const response = await api.get(`/accounts/${id}/balance`);
    return response.data;
  },

  create: async (data: Partial<BankAccount>): Promise<BankAccount> => {
    const response = await api.post('/accounts', data);
    return response.data;
  },

  update: async (id: number, data: Partial<BankAccount>): Promise<BankAccount> => {
    const response = await api.put(`/accounts/${id}`, data);
    return response.data;
  },

  delete: async (id: number): Promise<void> => {
    await api.delete(`/accounts/${id}`);
  },

  recalculateBalance: async (id: number): Promise<void> => {
    await api.post(`/accounts/${id}/recalculate-balance`);
  },
};

// Categories
export const categoriesApi = {
  list: async (activeOnly = true, flat = false): Promise<Category[]> => {
    const response = await api.get('/categories', { params: { active_only: activeOnly, flat } });
    return response.data;
  },

  get: async (id: number): Promise<Category> => {
    const response = await api.get(`/categories/${id}`);
    return response.data;
  },

  create: async (data: Partial<Category>): Promise<Category> => {
    const response = await api.post('/categories', data);
    return response.data;
  },

  update: async (id: number, data: Partial<Category>): Promise<Category> => {
    const response = await api.put(`/categories/${id}`, data);
    return response.data;
  },

  delete: async (id: number): Promise<void> => {
    await api.delete(`/categories/${id}`);
  },
};

// Transactions
export const transactionsApi = {
  list: async (params?: {
    account_id?: number;
    category_id?: number;
    start_date?: string;
    end_date?: string;
    card_payment_start?: string;
    card_payment_end?: string;
    search?: string;
    is_validated?: boolean;
    page?: number;
    limit?: number;
  }): Promise<TransactionListResponse> => {
    const response = await api.get('/transactions', { params });
    return response.data;
  },

  getPending: async (accountId?: number, page = 1, limit = 50): Promise<Transaction[]> => {
    const response = await api.get('/transactions/pending', {
      params: { account_id: accountId, page, limit },
    });
    return response.data;
  },

  getPendingCount: async (): Promise<number> => {
    const response = await api.get('/transactions/pending/count');
    return response.data.count;
  },

  get: async (id: number): Promise<Transaction> => {
    const response = await api.get(`/transactions/${id}`);
    return response.data;
  },

  create: async (data: Partial<Transaction>): Promise<Transaction> => {
    const response = await api.post('/transactions', data);
    return response.data;
  },

  update: async (id: number, data: Partial<Transaction>): Promise<Transaction> => {
    const response = await api.put(`/transactions/${id}`, data);
    return response.data;
  },

  updateCategory: async (id: number, categoryId: number, createRule = false): Promise<void> => {
    await api.patch(`/transactions/${id}/category`, null, {
      params: { category_id: categoryId, create_rule: createRule },
    });
  },

  bulkCategorize: async (transactionIds: number[], categoryId: number): Promise<void> => {
    await api.patch('/transactions/bulk-categorize', {
      transaction_ids: transactionIds,
      category_id: categoryId,
    });
  },

  delete: async (id: number): Promise<void> => {
    await api.delete(`/transactions/${id}`);
  },

  getSuggestion: async (id: number): Promise<TransactionSuggestion> => {
    const response = await api.get(`/transactions/${id}/suggestion`);
    return response.data;
  },

  getSuggestionsBatch: async (ids: number[]): Promise<TransactionSuggestion[]> => {
    if (ids.length === 0) return [];
    const response = await api.post('/transactions/suggestions/batch', {
      transaction_ids: ids,
    });
    return response.data;
  },
};

// Rules
export const rulesApi = {
  list: async (activeOnly = true, categoryId?: number): Promise<CategorizationRule[]> => {
    const response = await api.get('/rules', { params: { active_only: activeOnly, category_id: categoryId } });
    return response.data;
  },

  get: async (id: number): Promise<CategorizationRule> => {
    const response = await api.get(`/rules/${id}`);
    return response.data;
  },

  create: async (data: Partial<CategorizationRule>): Promise<CategorizationRule> => {
    const response = await api.post('/rules', data);
    return response.data;
  },

  update: async (id: number, data: Partial<CategorizationRule>): Promise<CategorizationRule> => {
    const response = await api.put(`/rules/${id}`, data);
    return response.data;
  },

  delete: async (id: number): Promise<void> => {
    await api.delete(`/rules/${id}`);
  },

  test: async (pattern: string, matchType: string, testText: string): Promise<{ matches: boolean; matched_text?: string }> => {
    const response = await api.post('/rules/test', {
      pattern,
      match_type: matchType,
      test_text: testText,
    });
    return response.data;
  },

  applyAll: async (): Promise<{ categorized: number; total_pending: number }> => {
    const response = await api.post('/rules/apply-all');
    return response.data;
  },

  seed: async (): Promise<{ rules_created: number; skipped_no_category: number; skipped_existing: number; total_active_rules: number }> => {
    const response = await api.post('/rules/seed');
    return response.data;
  },

  backfillHistory: async (): Promise<{ new_records: number; updated_records: number; total_history_records: number }> => {
    const response = await api.post('/rules/backfill-history');
    return response.data;
  },

  autoGenerate: async (minOccurrences = 3, minAgreement = 0.9): Promise<{ rules_created: number; skipped_existing: number; total_active_rules: number }> => {
    const response = await api.post('/rules/auto-generate', null, {
      params: { min_occurrences: minOccurrences, min_agreement: minAgreement },
    });
    return response.data;
  },
};

// Imports
export const importsApi = {
  upload: async (file: File, accountId: number): Promise<ImportPreview> => {
    const formData = new FormData();
    formData.append('file', file);
    formData.append('account_id', accountId.toString());
    const response = await api.post('/imports/upload', formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
    });
    return response.data;
  },

  process: async (data: {
    batch_id: number;
    column_mapping: ColumnMapping;
    account_id: number;
    validate_balance?: boolean;
    expected_final_balance?: number;
    skip_duplicates?: boolean;
    card_payment_date?: string;
  }): Promise<ImportResult> => {
    const response = await api.post('/imports/process', data);
    return response.data;
  },

  listBatches: async (accountId?: number): Promise<ImportBatch[]> => {
    const response = await api.get('/imports/batches', { params: { account_id: accountId } });
    return response.data;
  },

  getBatch: async (id: number): Promise<ImportBatch> => {
    const response = await api.get(`/imports/batches/${id}`);
    return response.data;
  },

  revertBatch: async (id: number): Promise<{ deleted_count: number }> => {
    const response = await api.delete(`/imports/batches/${id}`);
    return response.data;
  },

  analyze: async (data: {
    batch_id: number;
    column_mapping: ColumnMapping;
    account_id: number;
    card_payment_date?: string;
  }): Promise<ImportAnalysis> => {
    const response = await api.post('/imports/analyze', data);
    return response.data;
  },

  getTemplate: async (accountId: number): Promise<{ column_mapping: ColumnMapping; success_count: number } | null> => {
    const response = await api.get(`/imports/templates/${accountId}`);
    return response.data;
  },

  deleteTemplate: async (accountId: number): Promise<void> => {
    await api.delete(`/imports/templates/${accountId}`);
  },

  overlapCheck: async (accountId: number, startDate: string, endDate: string): Promise<OverlapCheckResponse> => {
    const response = await api.get('/imports/overlap-check', {
      params: { account_id: accountId, start_date: startDate, end_date: endDate },
    });
    return response.data;
  },

  pendingCount: async (): Promise<{ pending_count: number }> => {
    const response = await api.get('/imports/pending-count');
    return response.data;
  },
};

// Projections
export interface UncertainMatch {
  projected_id: number;
  projected_description: string;
  projected_amount: number;
  projected_date: string;
  matched_transaction_id: number | null;
  matched_description: string | null;
  matched_amount: number | null;
  matched_date: string | null;
  confidence: number;
}

export interface MonthlyProjection {
  account_id: number;
  account_name: string;
  month: string;
  current_balance: number;
  balance_at_month_start: number;
  projected_final_balance: number;
  entries: Array<{
    date: string;
    description: string;
    amount: number;
    category_name: string | null;
    category_color: string | null;
    type: 'real' | 'projected' | 'uncertain';
    id: number;
    is_recurring?: boolean;
  }>;
  daily_balances: Array<{
    date: string;
    balance: number;
    is_past: boolean;
  }>;
  real_count: number;
  projected_count: number;
  realized_count: number;
  uncertain_matches: UncertainMatch[];
}

export interface RecurringDetection {
  description: string;
  normalized_description: string;
  avg_amount: number;
  avg_day: number;
  std_day: number;
  day_is_fixed: boolean;
  occurrences: number;
  cv: number;
  category_id: number | null;
  category_name: string | null;
}

export const projectionsApi = {
  getMonthly: async (accountId: number, month: string): Promise<MonthlyProjection> => {
    const response = await api.get(`/projections/${accountId}/monthly`, {
      params: { month },
    });
    return response.data;
  },

  detectRecurring: async (accountId: number, minOccurrences = 3): Promise<RecurringDetection[]> => {
    const response = await api.post('/projections/detect-recurring', null, {
      params: { account_id: accountId, min_occurrences: minOccurrences },
    });
    return response.data;
  },

  confirmRecurring: async (accountId: number, items: Array<{
    description: string;
    amount: number;
    recurring_day: number;
    category_id?: number | null;
  }>): Promise<{ created_count: number }> => {
    const response = await api.post('/projections/confirm-recurring', items, {
      params: { account_id: accountId },
    });
    return response.data;
  },

  get: async (accountId: number, monthsAhead = 3, method = 'average'): Promise<{
    account_id: number;
    account_name: string;
    current_balance: number;
    method: string;
    projections: Projection[];
  }> => {
    const response = await api.get(`/projections/${accountId}`, {
      params: { months_ahead: monthsAhead, method },
    });
    return response.data;
  },

  getRecurring: async (accountId: number, minOccurrences = 3): Promise<Array<{
    description: string;
    amount: number;
    typical_day: number;
    occurrences: number;
    category_name?: string;
  }>> => {
    const response = await api.get(`/projections/${accountId}/recurring`, {
      params: { min_occurrences: minOccurrences },
    });
    return response.data;
  },

  createItem: async (item: {
    account_id: number;
    date: string;
    description: string;
    amount_brl: number;
    category_id?: number | null;
    is_recurring?: boolean;
    recurring_day?: number | null;
  }): Promise<{ id: number }> => {
    const response = await api.post('/projections/cash/items', item);
    return response.data;
  },

  updateItem: async (id: number, updates: {
    date?: string;
    description?: string;
    amount_brl?: number;
    category_id?: number | null;
    is_recurring?: boolean;
    recurring_day?: number | null;
  }): Promise<{ id: number }> => {
    const response = await api.put(`/projections/cash/items/${id}`, updates);
    return response.data;
  },

  deleteItem: async (id: number): Promise<void> => {
    await api.delete(`/projections/cash/items/${id}`);
  },

  confirmMatch: async (projectedId: number, action: 'confirm' | 'reject'): Promise<{ message: string; id: number }> => {
    const response = await api.post('/projections/confirm-match', null, {
      params: { projected_id: projectedId, action },
    });
    return response.data;
  },
};

// Reports
interface PivotRow {
  category_id: number;
  category_name: string;
  category_type: string;
  category_color: string | null;
  values: Record<string, number>;
  total: number;
}

interface GroupTotals {
  values: Record<string, number>;
  total: number;
}

export interface PivotReport {
  start_month: string;
  end_month: string;
  currency: string;
  months: string[];
  expense_rows: PivotRow[];
  expense_totals: GroupTotals;
  income_rows: PivotRow[];
  income_totals: GroupTotals;
  transfer_rows: PivotRow[];
  transfer_totals: GroupTotals;
  column_totals: Record<string, number>;
  grand_total: number;
}

export interface SavedReportView {
  id?: number;
  name: string;
  filters_json: string;
}

export interface TransactionDetail {
  date: string;
  description: string;
  category_name: string | null;
  category_type: string | null;
  account_name: string | null;
  original_amount: number;
  original_currency: string;
  amount_brl: number;
  amount_usd: number;
  amount_eur: number;
}

export const reportsApi = {
  categoryMonthlyPivot: async (params: {
    start_month: string;
    end_month: string;
    currency?: string;
    account_ids?: string;
    category_ids?: string;
    source?: string;
  }): Promise<PivotReport> => {
    const response = await api.get('/reports/category-monthly-pivot', { params });
    return response.data;
  },

  transactionDetails: async (params: {
    start_month: string;
    end_month: string;
    currency?: string;
    account_ids?: string;
    category_ids?: string;
  }): Promise<TransactionDetail[]> => {
    const response = await api.get('/reports/transaction-details', { params });
    return response.data;
  },

  listSavedViews: async (): Promise<SavedReportView[]> => {
    const response = await api.get('/reports/saved-views');
    return response.data;
  },

  createSavedView: async (data: SavedReportView): Promise<SavedReportView> => {
    const response = await api.post('/reports/saved-views', data);
    return response.data;
  },

  updateSavedView: async (id: number, data: SavedReportView): Promise<SavedReportView> => {
    const response = await api.put(`/reports/saved-views/${id}`, data);
    return response.data;
  },

  deleteSavedView: async (id: number): Promise<void> => {
    await api.delete(`/reports/saved-views/${id}`);
  },

  dashboardSummary: async (month?: string): Promise<DashboardSummary> => {
    const response = await api.get('/reports/dashboard-summary', {
      params: month ? { month } : undefined,
    });
    return response.data;
  },
};

// Budget Grid
export interface BudgetGridRow {
  category_id: number;
  category_name: string;
  category_type: string;
  category_color: string | null;
  values: Record<string, number>;
  total: number;
  avg_3m: number | null;
}

export interface BudgetGridResponse {
  months: string[];
  currency: string;
  expense_rows: BudgetGridRow[];
  expense_total: number;
  income_rows: BudgetGridRow[];
  income_total: number;
  transfer_rows: BudgetGridRow[];
  transfer_total: number;
  grand_total: number;
}

export interface BudgetCellUpdateResult {
  ok: boolean;
  action: string;
  amount_brl?: number;
  amount_usd?: number;
  amount_eur?: number;
}

export interface InstallmentProjectionDetail {
  description: string;
  account_name: string | null;
  months: Record<string, number>;
  total: number;
  items: { month: string; amount_brl: number; installment_info: string; status: 'realized' | 'projected' }[];
}

export interface InstallmentProjectionRow {
  category_id: number | null;
  category_name: string;
  category_color: string | null;
  months: Record<string, number>;
  total: number;
  details: InstallmentProjectionDetail[];
}

export interface InstallmentProjectionsResponse {
  months: string[];
  rows: InstallmentProjectionRow[];
  month_totals: Record<string, number>;
  grand_total: number;
}

export const budgetsApi = {
  getGrid: async (params: {
    start_month: string;
    end_month: string;
    currency?: string;
  }): Promise<BudgetGridResponse> => {
    const response = await api.get('/budgets/grid', { params });
    return response.data;
  },

  updateCell: async (data: {
    month: string;
    category_id: number;
    amount: number;
    currency: string;
  }): Promise<BudgetCellUpdateResult> => {
    const response = await api.put('/budgets/cell', data);
    return response.data;
  },

  copyMonth: async (sourceMonth: string, targetMonth: string): Promise<{ success: boolean; copied_count: number }> => {
    const response = await api.post('/budgets/copy', {
      source_month: sourceMonth,
      target_month: targetMonth,
    });
    return response.data;
  },

  getInstallmentProjections: async (): Promise<InstallmentProjectionsResponse> => {
    const response = await api.get('/budgets/installment-projections');
    return response.data;
  },

  copyProjectionsToBudget: async (items: { month: string; category_id: number; amount_brl: number }[]): Promise<{ success: boolean; created: number; updated: number; total: number }> => {
    const response = await api.post('/budgets/from-installment-projections', { items });
    return response.data;
  },
};

// Investments
export interface AssetClass {
  id: number;
  code: string;
  name: string;
  color: string | null;
  typical_liquidity_days: number | null;
  risk_level: number | null;
  description: string | null;
}

export interface Asset {
  id: number;
  code: string | null;
  name: string;
  asset_class_id: number;
  asset_class_name: string | null;
  asset_class_code: string | null;
  issuer: string | null;
  sector: string | null;
  isin: string | null;
  liquidity_days: number | null;
  risk_level: number | null;
  is_active: boolean;
  rate_index: string | null;
  rate_spread: number | null;
  rate_type: string | null;
  application_date: string | null;
  maturity_date: string | null;
  ticker: string | null;
  ir_exempt: boolean | null;
}

export interface InvestmentSnapshot {
  id: number;
  account_id: number;
  account_name: string | null;
  bank_name: string | null;
  snapshot_date: string;
  total_value: number;
  total_invested: number | null;
  available_balance: number | null;
  total_gross: number | null;
  total_net: number | null;
  yield_month_pct: number | null;
  yield_ytd_pct: number | null;
  yield_total_pct: number | null;
  yield_month_value: number | null;
  notes: string | null;
  positions_count: number;
}

export interface InvestmentPosition {
  id: number;
  asset_id: number;
  asset_name: string | null;
  asset_class_code: string | null;
  account_id: number | null;
  account_name: string | null;
  snapshot_date: string | null;
  value: number;
  value_invested: number | null;
  value_gross: number | null;
  value_net: number | null;
  quantity: number | null;
  allocation_pct: number | null;
  yield_net_pct: number | null;
  yield_gross_pct: number | null;
  yield_value: number | null;
  yield_month_value: number | null;
  maturity_date: string | null;
  contracted_rate: string | null;
}

export interface ProfitabilityPoint {
  date: string;
  market_value: number;
  invested: number | null;
  cdi_benchmark: number | null;
}

export interface NetValuePosition {
  asset_name: string;
  asset_class: string | null;
  value_gross: number;
  value_invested: number | null;
  value_net: number;
  ir_estimated: number;
  days_held: number;
  tax_info: {
    ir_rate: number;
    iof_rate: number;
    exempt: boolean;
    description: string;
  };
}

export interface NetValueBreakdown {
  positions: NetValuePosition[];
  total_gross: number;
  total_net: number;
  total_ir: number;
}

export interface MonthlyYieldPoint {
  date: string;
  total_value: number;
  yield_value: number;
  yield_pct: number;
}

export interface InvestmentSnapshotDetail extends InvestmentSnapshot {
  positions: InvestmentPosition[];
}

export interface InvestmentGoal {
  id: number;
  type: string;
  name: string;
  description: string | null;
  target_value: number | null;
  target_class_id: number | null;
  target_class_name: string | null;
  period_start: string | null;
  period_end: string | null;
  is_active: boolean;
}

export interface InvestmentGoalProgress extends InvestmentGoal {
  current: number;
  progress_pct: number;
}

export interface AllocationItem {
  key: string | number;
  name: string;
  color: string | null;
  value: number;
  allocation_pct: number;
}

export interface PortfolioOverview {
  total_value: number;
  total_invested: number;
  yield_value: number;
  yield_pct: number;
  monthly_change: number | null;          // (1) Variação no mês (R$)
  monthly_change_pct?: number | null;
  monthly_contribution: number | null;    // (2) Aporte do mês (R$)
  monthly_yield_value?: number | null;    // (3) Rendimento do mês (R$)
  monthly_yield_cash?: number | null;     // (3a) rendimento em caixa (cupom/juros líq.)
  monthly_yield_market?: number | null;   // (3b) marcação a mercado (valorização)
  monthly_yield_pct?: number | null;      // (3) Rentabilidade do mês (%)
  ytd_change?: number | null;             // (1) Variação acumulada no ano (R$)
  ytd_contribution?: number | null;       // (2) Aporte acumulado no ano (R$)
  ytd_yield_value?: number | null;        // (3) Rendimento acumulado no ano (R$)
  ytd_yield_cash?: number | null;         // (3a) rendimento em caixa YTD
  ytd_yield_market?: number | null;       // (3b) marcação a mercado YTD
  ytd_yield_pct?: number | null;          // (5) Rentabilidade acumulada no ano (%)
  monthly_caixa_nao_atribuido?: number | null;  // resíduo não-ativo do mês (caixa/corretora)
  ytd_caixa_nao_atribuido?: number | null;       // resíduo não-ativo acumulado no ano
  reference_date: string | null;
  accounts: Array<{
    account_id: number;
    account_name: string;
    snapshot_date: string;
    total_value: number;
    total_invested?: number;
  }>;
}

export interface HistoryPoint {
  date: string;
  total_value: number;
  total_invested: number;   // "Aportado" = capital acumulado
  yield_value: number;      // (3) Rendimento do mês (R$)
  yield_pct?: number;       // (3) Rentabilidade do mês (%)
  variacao?: number;
  aporte?: number;          // (2) Aporte do mês (R$)
  caixa_nao_atribuido?: number;  // resíduo não explicado por ativo (caixa/corretora)
}

export interface ExposureData {
  inflation_pct: number;
  currency_pct: number;
  equity_pct: number;
  fixed_income_pct: number;
  crypto_pct: number;
  private_equity_pct: number;
}

export interface LiquidityBucket {
  bucket: string;
  value: number;
  pct: number;
}

export interface RiskSummary {
  weighted_avg: number;
  distribution: Record<string, number>;
}

export interface ContributionPoint {
  date: string;
  total_invested: number;
  contribution: number | null;
}

export interface InvestmentDashboard {
  overview: PortfolioOverview;
  allocation_by_class: AllocationItem[];
  allocation_by_bank: AllocationItem[];
  history: HistoryPoint[];
  monthly_yield: MonthlyYieldPoint[];
  net_summary: { total_gross: number; total_net: number; total_ir: number; positions_count: number } | null;
  exposure: ExposureData;
  risk: RiskSummary;
  liquidity: LiquidityBucket[];
  contributions: ContributionPoint[];
}

export interface PositionEvolutionAsset {
  key: string;
  asset_id: number;
  asset_name: string;
  asset_class: string | null;
  asset_class_id: number | null;
  asset_class_color: string | null;
  account_id: number;
  account_name: string;
  values: Record<string, number | null>;  // month -> value
}

export interface PositionEvolutionData {
  months: string[];
  assets: PositionEvolutionAsset[];
  accounts: Array<{ id: number; name: string }>;
  banks: Array<{ id: number; name: string }>;
  asset_classes: Array<{ id: number; name: string; color: string | null }>;
}

export interface AssetYieldMonth {
  date: string;
  value: number;
  aporte: number;
  cupom: number;
  yield_value: number;
  yield_pct: number;
  yield_ratio: number;
  curve_value?: number | null;
  curve_yield_ratio?: number;
}

export interface AssetYieldSeries {
  asset_id: number;
  asset_name: string;
  ticker: string | null;
  asset_class: string | null;
  color: string | null;
  bank_id: number | null;
  bank: string | null;
  contracted_rate: string | null;
  ir_exempt: boolean;
  ir_rate: number;
  current_value: number;
  yield_total_value: number;
  yield_accum_pct: number;
  is_outlier?: boolean;
  is_closed?: boolean;  // posição vencida/encerrada (sumiu dos snapshots) — valor é o último visto
  curve_current?: number | null;
  curve_accum_pct?: number | null;
  months: AssetYieldMonth[];
}

export interface AssetYieldData {
  assets: AssetYieldSeries[];
  months: string[];
  reconciliation: Array<{ date: string; sum_assets_yield: number; unlinked_flow: number }>;
  banks: Array<{ bank_id: number; bank: string }>;
  // TWR da carteira (mesmo motor do dashboard), por 'all' e por bank_id. O
  // "Total" da tela encadeia yield_ratio (bruto) e yield_ratio_net (líquido, IR
  // por ativo sobre o ganho) p/ bater IDÊNTICO ao dashboard.
  portfolio?: Record<string, { months: Array<{ date: string; yield_ratio: number; yield_ratio_net?: number }> }>;
}

export interface UnmatchedLink {
  transaction_id: number;
  date: string;
  description: string;
  amount: number;
  category_id: number;
  category_name: string | null;
  suggestion: { asset_id: number; asset_name: string; confidence: string; method: string } | null;
  ambiguous_candidates: number[];
}

export interface AssetLinkOption {
  asset_id: number;
  name: string;
  ticker: string | null;
}

export const investmentsApi = {
  // Asset classes
  listAssetClasses: async (): Promise<AssetClass[]> => {
    const response = await api.get('/investments/asset-classes');
    return response.data;
  },

  // Assets
  listAssets: async (params?: { asset_class_id?: number; active_only?: boolean }): Promise<Asset[]> => {
    const response = await api.get('/investments/assets', { params });
    return response.data;
  },

  createAsset: async (data: Partial<Asset>): Promise<Asset> => {
    const response = await api.post('/investments/assets', data);
    return response.data;
  },

  updateAsset: async (id: number, data: Partial<Asset>): Promise<Asset> => {
    const response = await api.put(`/investments/assets/${id}`, data);
    return response.data;
  },

  // Snapshots
  listSnapshots: async (accountId?: number): Promise<InvestmentSnapshot[]> => {
    const response = await api.get('/investments/snapshots', { params: { account_id: accountId } });
    return response.data;
  },

  getSnapshot: async (id: number): Promise<InvestmentSnapshotDetail> => {
    const response = await api.get(`/investments/snapshots/${id}`);
    return response.data;
  },

  deleteSnapshot: async (id: number): Promise<void> => {
    await api.delete(`/investments/snapshots/${id}`);
  },

  // Positions
  listCurrentPositions: async (accountId?: number, marking?: string, tax?: string): Promise<InvestmentPosition[]> => {
    const response = await api.get('/investments/positions/current', { params: { account_id: accountId, marking, tax } });
    return response.data;
  },

  // Goals
  listGoals: async (activeOnly = true): Promise<InvestmentGoal[]> => {
    const response = await api.get('/investments/goals', { params: { active_only: activeOnly } });
    return response.data;
  },

  createGoal: async (data: Partial<InvestmentGoal>): Promise<InvestmentGoal> => {
    const response = await api.post('/investments/goals', data);
    return response.data;
  },

  updateGoal: async (id: number, data: Partial<InvestmentGoal>): Promise<InvestmentGoal> => {
    const response = await api.put(`/investments/goals/${id}`, data);
    return response.data;
  },

  deleteGoal: async (id: number): Promise<void> => {
    await api.delete(`/investments/goals/${id}`);
  },

  goalsProgress: async (): Promise<InvestmentGoalProgress[]> => {
    const response = await api.get('/investments/goals/progress');
    return response.data;
  },

  // Analyses
  dashboard: async (accountId?: number, month?: string, bankId?: number, marking?: string, tax?: string): Promise<InvestmentDashboard> => {
    const params: Record<string, any> = {};
    if (accountId) params.account_id = accountId;
    if (month) params.month = month;
    if (bankId) params.bank_id = bankId;
    if (marking) params.marking = marking;
    if (tax) params.tax = tax;
    const response = await api.get('/investments/dashboard', { params });
    return response.data;
  },

  investmentBanks: async (): Promise<Array<{ bank_id: number; bank: string }>> => {
    const response = await api.get('/investments/banks');
    return response.data;
  },

  overview: async (accountId?: number): Promise<PortfolioOverview> => {
    const response = await api.get('/investments/overview', { params: { account_id: accountId } });
    return response.data;
  },

  history: async (accountId?: number, marking?: string, tax?: string): Promise<HistoryPoint[]> => {
    const response = await api.get('/investments/history', { params: { account_id: accountId, marking, tax } });
    return response.data;
  },

  allocation: async (groupBy: 'class' | 'bank' | 'asset' = 'class', accountId?: number): Promise<AllocationItem[]> => {
    const response = await api.get('/investments/allocation', { params: { group_by: groupBy, account_id: accountId } });
    return response.data;
  },

  exposure: async (accountId?: number): Promise<ExposureData> => {
    const response = await api.get('/investments/exposure', { params: { account_id: accountId } });
    return response.data;
  },

  liquidity: async (accountId?: number): Promise<LiquidityBucket[]> => {
    const response = await api.get('/investments/liquidity', { params: { account_id: accountId } });
    return response.data;
  },

  risk: async (accountId?: number): Promise<RiskSummary> => {
    const response = await api.get('/investments/risk', { params: { account_id: accountId } });
    return response.data;
  },

  contributions: async (accountId?: number): Promise<ContributionPoint[]> => {
    const response = await api.get('/investments/contributions', { params: { account_id: accountId } });
    return response.data;
  },

  contributionForMonth: async (month: string): Promise<{ month: string; contribution: number | null; total_invested: number | null; snapshot_date: string | null }> => {
    const response = await api.get('/investments/contributions/month', { params: { month } });
    return response.data;
  },

  // Rentabilidade por ativo (todas as carteiras por padrão)
  assetYield: async (carteiraAccountId?: number, marking?: string, tax?: string): Promise<AssetYieldData> => {
    const response = await api.get('/investments/asset-yield', {
      params: { ...(carteiraAccountId ? { carteira_account_id: carteiraAccountId } : {}), marking, tax },
    });
    return response.data;
  },

  unmatchedAssetLinks: async (accountId = 9): Promise<{ count: number; items: UnmatchedLink[] }> => {
    const response = await api.get('/investments/asset-links/unmatched', { params: { account_id: accountId } });
    return response.data;
  },

  assetLinkOptions: async (carteiraAccountId = 11): Promise<AssetLinkOption[]> => {
    const response = await api.get('/investments/asset-links/assets', { params: { carteira_account_id: carteiraAccountId } });
    return response.data;
  },

  setTransactionAsset: async (transactionId: number, assetId: number | null): Promise<{ transaction_id: number; asset_id: number | null }> => {
    const response = await api.put(`/investments/transactions/${transactionId}/asset`, { asset_id: assetId });
    return response.data;
  },

  // Upload
  upload: async (file: File, accountId: number, provider: 'xp' | 'itau' | 'c6' | 'auto' = 'auto'): Promise<{ success: boolean; filename: string; snapshot_id: number; positions_count: number; total_value: number; snapshot_date: string }> => {
    const formData = new FormData();
    formData.append('file', file);
    formData.append('account_id', accountId.toString());
    formData.append('provider', provider);
    const response = await api.post('/investments/upload', formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
    });
    return response.data;
  },

  // Análises avançadas
  profitability: async (accountId?: number): Promise<ProfitabilityPoint[]> => {
    const response = await api.get('/investments/profitability', { params: accountId ? { account_id: accountId } : {} });
    return response.data;
  },

  netValue: async (accountId?: number): Promise<NetValueBreakdown> => {
    const response = await api.get('/investments/net-value', { params: accountId ? { account_id: accountId } : {} });
    return response.data;
  },

  monthlyYield: async (accountId?: number): Promise<MonthlyYieldPoint[]> => {
    const response = await api.get('/investments/monthly-yield', { params: accountId ? { account_id: accountId } : {} });
    return response.data;
  },

  updateMarketData: async (): Promise<{ message: string; total_fetched: number }> => {
    const response = await api.post('/investments/market-data/update');
    return response.data;
  },

  positionEvolution: async (params?: {
    bank_id?: number;
    account_id?: number;
    asset_class_id?: number;
    asset_id?: number;
    date_from?: string;
    date_to?: string;
    marking?: string;
    tax?: string;
  }): Promise<PositionEvolutionData> => {
    const response = await api.get('/investments/position-evolution', { params });
    return response.data;
  },
};

// Expense Reports (Reembolso)
export interface ExpenseReportSummary {
  id: number;
  reference_month: string;
  status: 'draft' | 'submitted' | 'reimbursed';
  total_brl: number;
  item_count: number;
  notes: string | null;
  created_at: string;
  updated_at: string;
}

export interface UnreportedTransaction {
  id: number;
  date: string;
  description: string;
  amount_brl: number;
  original_amount: number;
  original_currency: string;
  installment_info: string | null;
  account_name: string | null;
}

export interface ExpenseReportTransactionItem {
  transaction_id: number;
  date: string;
  description: string;
  amount_brl: number;
  original_amount: number;
  original_currency: string;
  installment_info: string | null;
  account_name: string | null;
}

export interface ExpenseReportDetail extends ExpenseReportSummary {
  items: ExpenseReportTransactionItem[];
}

export interface ExpectedItem {
  pattern: string;
  sample_description: string;
  frequency: number;
  total_reports: number;
  avg_amount: number;
  found: boolean;
  matched_transaction_ids: number[];
}

export interface ExpectedItemsResponse {
  expected: ExpectedItem[];
  found_count: number;
  missing_count: number;
}

export const expenseReportsApi = {
  list: async (): Promise<ExpenseReportSummary[]> => {
    const response = await api.get('/expense-reports');
    return response.data;
  },

  getExpectedItems: async (): Promise<ExpectedItemsResponse> => {
    const response = await api.get('/expense-reports/expected-items');
    return response.data;
  },

  getUnreported: async (): Promise<UnreportedTransaction[]> => {
    const response = await api.get('/expense-reports/unreported-transactions');
    return response.data;
  },

  get: async (id: number): Promise<ExpenseReportDetail> => {
    const response = await api.get(`/expense-reports/${id}`);
    return response.data;
  },

  create: async (data: { reference_month: string; transaction_ids: number[]; notes?: string }): Promise<ExpenseReportDetail> => {
    const response = await api.post('/expense-reports', data);
    return response.data;
  },

  update: async (id: number, data: {
    add_transaction_ids?: number[];
    remove_transaction_ids?: number[];
    status?: string;
    notes?: string;
  }): Promise<ExpenseReportDetail> => {
    const response = await api.put(`/expense-reports/${id}`, data);
    return response.data;
  },

  delete: async (id: number): Promise<void> => {
    await api.delete(`/expense-reports/${id}`);
  },

  getExportUrl: (id: number): string => {
    return `${API_URL}/api/v1/expense-reports/${id}/export`;
  },
};

// ==================== Import Agent ====================

export interface AgentClassification {
  filename: string;
  file_type: 'transaction' | 'investment';
  detected_account_id: number | null;
  detected_account_name: string | null;
  detected_bank: string | null;
  confidence: 'high' | 'medium' | 'low';
  needs_card_payment_date: boolean;
  warnings: string[];
  error: string | null;
}

export const importAgentApi = {
  classify: async (file: File): Promise<AgentClassification> => {
    const formData = new FormData();
    formData.append('file', file);
    formData.append('filename', file.name);
    const response = await api.post('/imports/agent/classify', formData, {
      headers: { 'Content-Type': 'multipart/form-data' },
    });
    return response.data;
  },
};

// ----------------------------------------------------------------------------
// Open Finance (Pluggy) — sincronização
// ----------------------------------------------------------------------------
export type ConnectionKind = 'checking' | 'credit_card' | 'investment';

export interface ExternalConnection {
  id: number;
  account_id: number;
  provider: string;
  pluggy_item_id: string;
  pluggy_account_id: string | null;
  kind: ConnectionKind;
  is_active: boolean;
  last_synced_at: string | null;
  last_status: string | null;
  notes: string | null;
}

export interface SyncRun {
  id: number;
  started_at: string;
  finished_at: string | null;
  trigger: string;
  status: string;
  email_sent: boolean;
  summary: any | null;
}

export interface HeldBatch {
  id: number;
  account_id: number;
  filename: string;
  imported_records: number;
  duplicate_records: number;
  status: string;
  needs_review: boolean;
  approved_at: string | null;
  imported_at: string;
}

export const syncApi = {
  connectToken: async (itemId?: string): Promise<string> => {
    const response = await api.post('/sync/connect-token', { item_id: itemId ?? null });
    return response.data.accessToken;
  },
  listConnections: async (): Promise<ExternalConnection[]> => {
    const response = await api.get('/sync/connections');
    return response.data;
  },
  createConnection: async (data: {
    account_id: number;
    pluggy_item_id: string;
    pluggy_account_id?: string | null;
    kind: ConnectionKind;
    notes?: string;
  }): Promise<ExternalConnection> => {
    const response = await api.post('/sync/connections', data);
    return response.data;
  },
  updateConnection: async (
    id: number,
    data: Partial<{ is_active: boolean; account_id: number; pluggy_account_id: string; notes: string }>
  ): Promise<ExternalConnection> => {
    const response = await api.patch(`/sync/connections/${id}`, data);
    return response.data;
  },
  run: async (connectionIds?: number[]): Promise<any> => {
    const response = await api.post('/sync/run', { connection_ids: connectionIds ?? null });
    return response.data;
  },
  listRuns: async (limit = 20): Promise<SyncRun[]> => {
    const response = await api.get('/sync/runs', { params: { limit } });
    return response.data;
  },
  // Lotes "segurados" aguardando revisão (vindos da sincronização)
  listHeldBatches: async (): Promise<HeldBatch[]> => {
    const response = await api.get('/imports/batches', { params: { needs_review: true } });
    return response.data;
  },
  approveBatch: async (batchId: number): Promise<any> => {
    const response = await api.post(`/imports/batches/${batchId}/approve`);
    return response.data;
  },
  revertBatch: async (batchId: number): Promise<any> => {
    const response = await api.post(`/imports/batches/${batchId}/revert`);
    return response.data;
  },
};

export default api;
