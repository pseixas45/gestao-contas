"""Análises consolidadas de investimentos.

Funções para calcular:
- Rentabilidade (no mês, acumulada, projetada)
- Aportes mensais (calculados via diferença de total_invested)
- Alocação por classe / banco
- Exposição a cenários (inflação, cambial, renda variável)
- Liquidez (distribuição por prazo)
- Risco (média ponderada)
- Progresso de metas
"""
from datetime import date, timedelta
from decimal import Decimal
from typing import List, Dict, Any, Optional, Tuple
from collections import defaultdict

from sqlalchemy.orm import Session, selectinload
from sqlalchemy import desc, func

from app.models import (
    BankAccount, Bank, AssetClass, AssetClassCode, Asset,
    InvestmentSnapshot, InvestmentPosition, InvestmentGoal, GoalType,
)
from app.models.investment import RateType

# Visão de marcação e de imposto (seletores das telas de investimento)
MARKING_MARKET = "market"   # valor a mercado (snapshot)
MARKING_MIXED = "mixed"     # curva p/ RF com taxa contratada, mercado p/ o resto
TAX_GROSS = "gross"
TAX_NET = "net"             # líquido de IR/IOF estimado


def _safe_div(num: Decimal, den: Decimal) -> Decimal:
    if not den or den == 0:
        return Decimal("0")
    return num / den


def _compute_yield_and_contribution(
    curr_snapshot: "InvestmentSnapshot",
    prev_snapshot: Optional["InvestmentSnapshot"],
    positions_by_snapshot: Dict[int, List["InvestmentPosition"]],
) -> Tuple[Decimal, Decimal]:
    """Calcula rendimento e aporte entre dois snapshots da mesma conta.

    Estratégia:
    - Compara posições por asset_id para detectar novas/removidas
    - Posições que se mantêm: Δ valor = rendimento
    - Posições novas com value_invested: rendimento = valor - invested, aporte = invested
    - Posições novas sem value_invested: trata como aporte
    - Posições removidas com value_invested: resgate do invested
    - Posições removidas sem value_invested: resgate do valor

    Se não há snapshot anterior (conta nova): todo valor = aporte, rendimento = 0.

    Retorna (rendimento, aporte).
    """
    curr_val = curr_snapshot.total_value or Decimal("0")

    if not prev_snapshot:
        # Conta nova: todo valor é aporte
        return Decimal("0"), curr_val

    prev_val = prev_snapshot.total_value or Decimal("0")

    # Posições dos dois snapshots (pré-carregadas no cache — sem query por chamada)
    curr_positions = positions_by_snapshot.get(curr_snapshot.id, [])
    prev_positions = positions_by_snapshot.get(prev_snapshot.id, [])

    # Se algum snapshot não tem posições, usar delta de total como rendimento
    if not curr_positions or not prev_positions:
        return curr_val - prev_val, Decimal("0")

    # Agrupar por asset_id (pode haver duplicatas — ex: 2 CDBs do mesmo emissor)
    from collections import defaultdict
    prev_by_asset: Dict[int, List] = defaultdict(list)
    for p in prev_positions:
        prev_by_asset[p.asset_id].append(p)

    rendimento = Decimal("0")
    aporte = Decimal("0")
    # Track consumed prev positions
    consumed_prev: Dict[int, int] = defaultdict(int)  # asset_id -> count consumed

    # Sort curr positions by value (match larger first for duplicate assets)
    for pos in sorted(curr_positions, key=lambda p: -(p.value or Decimal("0"))):
        pos_val = pos.value or Decimal("0")
        prev_list = prev_by_asset.get(pos.asset_id, [])
        idx = consumed_prev[pos.asset_id]

        if idx < len(prev_list):
            # Match with prev position (by order)
            prev_pos = sorted(prev_list, key=lambda p: -(p.value or Decimal("0")))[idx]
            consumed_prev[pos.asset_id] += 1
            rendimento += pos_val - (prev_pos.value or Decimal("0"))
        else:
            # Posição nova (ou duplicata extra)
            if pos.value_invested is not None:
                rendimento += pos_val - pos.value_invested
                aporte += pos.value_invested
            else:
                aporte += pos_val

    # Posições prev não consumidas (resgatadas)
    for asset_id, prev_list in prev_by_asset.items():
        remaining = len(prev_list) - consumed_prev[asset_id]
        if remaining > 0:
            sorted_prev = sorted(prev_list, key=lambda p: -(p.value or Decimal("0")))
            for prev_pos in sorted_prev[consumed_prev[asset_id]:]:
                if prev_pos.value_invested is not None:
                    aporte -= prev_pos.value_invested
                else:
                    aporte -= prev_pos.value or Decimal("0")

    # Detectar possíveis renomeações: se novas posições sem value_invested
    # e posições removidas sem value_invested somam valores similares,
    # provavelmente são o mesmo fundo com nome diferente.
    # Nesse caso, reclassificar essas entradas/saídas como rendimento.
    new_no_inv = Decimal("0")  # valor de posições novas sem value_invested
    gone_no_inv = Decimal("0")  # valor de posições removidas sem value_invested
    all_prev_aids = set(prev_by_asset.keys())
    for pos in curr_positions:
        if pos.asset_id not in all_prev_aids and pos.value_invested is None:
            new_no_inv += pos.value or Decimal("0")
    for asset_id, prev_list in prev_by_asset.items():
        remaining = len(prev_list) - consumed_prev.get(asset_id, 0)
        if remaining > 0:
            sorted_prev = sorted(prev_list, key=lambda p: -(p.value or Decimal("0")))
            for prev_pos in sorted_prev[consumed_prev.get(asset_id, 0):]:
                if prev_pos.value_invested is None:
                    gone_no_inv += prev_pos.value or Decimal("0")

    if new_no_inv > 0 and gone_no_inv > 0:
        # Provavelmente renomeações — cancelar essas entradas/saídas
        # e redistribuir como rendimento (delta entre valores novos e antigos)
        rendimento += new_no_inv - gone_no_inv
        aporte -= new_no_inv  # remover do aporte
        aporte += gone_no_inv  # remover resgate

    # Sanity check final: se ainda diverge muito, fallback para delta total
    sum_curr = sum((p.value or Decimal("0")) for p in curr_positions)
    sum_prev = sum((p.value or Decimal("0")) for p in prev_positions)
    delta_positions = sum_curr - sum_prev
    computed_total = rendimento + aporte
    divergencia = abs(computed_total - delta_positions)
    if sum_prev > 0 and divergencia > sum_prev * Decimal("0.01"):
        return curr_val - prev_val, Decimal("0")

    return rendimento, aporte


# ============================================================
# Valoração de uma posição por "basis" (marcação × imposto) — motor único,
# usado por todas as telas (dashboard, histórico, posições, evolução).
# ============================================================

def value_position_at(pos: "InvestmentPosition", ref_date: date,
                      marking: str, tax: str, curve_svc=None,
                      cost_basis: Optional[Decimal] = None) -> Decimal:
    """Valor de UMA posição na data segundo a marcação e o imposto.

    - marking='mixed': usa valor na curva (taxa contratada) p/ ativos de RF com
      taxa+data+valor_investido; senão fica a mercado (acreção já embutida).
    - tax='net': desconta IR/IOF estimado sobre o ganho (reusa tax_calculator,
      com isenções corretas de LCA/LCI/CRA/CRI/debênture incentivada/FII).
    `curve_svc` (CurveValueService) é opcional; criado on-demand se mixed for pedido.
    `cost_basis` é um PROXY de custo (ex: 1º valor observado do ativo) usado p/
    estimar o IR quando `value_invested` falta — senão o líquido ficaria = bruto.
    """
    a = pos.asset
    base = pos.value or Decimal("0")
    invested = pos.value_invested if (pos.value_invested and pos.value_invested > 0) else None

    if marking == MARKING_MIXED and a and a.rate_index and a.application_date and invested:
        if curve_svc is None:
            from app.services.curve_value_service import CurveValueService
            # Sem sessão aqui; o chamador deve passar curve_svc. Fallback seguro:
            curve_svc = None
        if curve_svc is not None:
            try:
                c = curve_svc.calculate_curve_value(
                    value_invested=invested,
                    application_date=a.application_date,
                    reference_date=ref_date,
                    rate_index=a.rate_index,
                    rate_spread=a.rate_spread or Decimal("0"),
                    rate_type=a.rate_type or RateType.PERCENTAGE,
                )
            except Exception:
                c = None
            if c and c > 0:
                base = c

    if tax == TAX_NET and base > 0:
        from app.utils.tax_calculator import estimate_net_value
        # Custo: value_invested real; senão o proxy (1º valor observado); senão
        # não há como estimar o ganho → fica bruto (não taxa).
        inv = invested or (cost_basis if (cost_basis and cost_basis > 0) else None)
        if inv and inv > 0:
            if a and a.application_date:
                days = max((ref_date - a.application_date).days, 0)
            else:
                days = 1000  # desconhecido → assume longo prazo (faixa 15%)
            cls = a.asset_class.code if (a and a.asset_class and a.asset_class.code) else None
            base = estimate_net_value(base, inv, days, a.name if a else "", cls,
                                      a.rate_index if a else None)

    return base


# ============================================================
# Cache de dados (uma carga consolidada por chamada)
# ============================================================

class _SnapshotCache:
    """Carrega snapshots e posições uma única vez e expõe consultas em memória."""

    def __init__(self, db: Session, account_id: Optional[int] = None,
                 account_ids: Optional[List[int]] = None):
        self.db = db
        self.account_id = account_id

        # Contas
        accs_q = db.query(BankAccount).filter(BankAccount.is_active == True)  # noqa: E712
        if account_id:
            accs_q = accs_q.filter(BankAccount.id == account_id)
        elif account_ids is not None:
            accs_q = accs_q.filter(BankAccount.id.in_(account_ids or [-1]))
        else:
            accs_q = accs_q.filter(BankAccount.account_type == "INVESTMENT")
        self.accounts: List[BankAccount] = accs_q.all()
        self.account_ids = {a.id for a in self.accounts}
        self.accounts_by_id = {a.id: a for a in self.accounts}

        # Bancos
        self.banks_by_id = {b.id: b for b in db.query(Bank).all()}

        # Snapshots (todas, ordenadas; apenas colunas escalares, sem lazy-load de positions)
        if not self.account_ids:
            self.snapshots: List[InvestmentSnapshot] = []
        else:
            from sqlalchemy.orm import noload
            self.snapshots = (
                db.query(InvestmentSnapshot)
                .options(noload(InvestmentSnapshot.positions))
                .filter(InvestmentSnapshot.account_id.in_(self.account_ids))
                .order_by(InvestmentSnapshot.snapshot_date)
                .all()
            )

        # Snapshots agrupados por conta (já ordenados por data asc)
        self._snaps_by_account: Dict[int, List[InvestmentSnapshot]] = defaultdict(list)
        for s in self.snapshots:
            self._snaps_by_account[s.account_id].append(s)

        # Preencher total_invested para contas que não têm:
        # Regra: primeiro snapshot da conta define o capital base (total_invested = total_value).
        # Snapshots seguintes herdam o anterior se não têm valor próprio.
        for acc_id, snaps in self._snaps_by_account.items():
            if not snaps:
                continue
            first = snaps[0]
            if not first.total_invested:
                # Capital base = patrimônio do primeiro snapshot
                first.total_invested = first.total_value
            prev_invested = first.total_invested
            for s in snaps[1:]:
                if not s.total_invested:
                    s.total_invested = prev_invested
                prev_invested = s.total_invested

        # Última snapshot por conta
        self._latest_by_account: Dict[int, InvestmentSnapshot] = {
            acc_id: snaps[-1] for acc_id, snaps in self._snaps_by_account.items() if snaps
        }
        self.latest_snapshot_ids = {s.id for s in self._latest_by_account.values()}

        # Posições de TODAS as snapshots carregadas de uma vez (eager load
        # asset + asset_class), agrupadas por snapshot_id. Evita 2 queries por
        # par de snapshots no cálculo de rendimento/aporte (get_history/overview).
        all_snapshot_ids = [s.id for s in self.snapshots]
        self.positions_by_snapshot: Dict[int, List[InvestmentPosition]] = defaultdict(list)
        if all_snapshot_ids:
            all_positions = (
                db.query(InvestmentPosition)
                .options(
                    selectinload(InvestmentPosition.asset).selectinload(Asset.asset_class),
                )
                .filter(InvestmentPosition.snapshot_id.in_(all_snapshot_ids))
                .all()
            )
            for p in all_positions:
                self.positions_by_snapshot[p.snapshot_id].append(p)

        # Posições das últimas snapshots (reaproveitando o que já foi carregado)
        self.latest_positions: List[InvestmentPosition] = [
            p for sid in self.latest_snapshot_ids
            for p in self.positions_by_snapshot.get(sid, [])
        ]

        # Datas distintas em que houve snapshot (qualquer conta)
        self.distinct_dates: List[date] = sorted({s.snapshot_date for s in self.snapshots})

        # Proxy de custo p/ IR quando falta value_invested: 1º valor observado de
        # cada ativo + total por (snapshot, ativo) p/ ratear entre posições do
        # mesmo ativo. Snapshots já ordenados por data asc.
        self.first_value_by_asset: Dict[int, Decimal] = {}
        self._asset_total_by_snap: Dict[Tuple[int, int], Decimal] = {}
        for s in self.snapshots:
            per_asset: Dict[int, Decimal] = defaultdict(lambda: Decimal("0"))
            for p in self.positions_by_snapshot.get(s.id, []):
                if p.asset_id is not None:
                    per_asset[p.asset_id] += p.value or Decimal("0")
            for aid, tot in per_asset.items():
                self._asset_total_by_snap[(s.id, aid)] = tot
                if tot > 0 and aid not in self.first_value_by_asset:
                    self.first_value_by_asset[aid] = tot

    def _cost_proxy(self, pos: InvestmentPosition) -> Optional[Decimal]:
        """Custo-proxy p/ uma posição sem value_invested = fração do 1º valor
        observado do ativo (rateado pela participação da posição no ativo)."""
        fv = self.first_value_by_asset.get(pos.asset_id)
        if not fv or fv <= 0:
            return None
        at = self._asset_total_by_snap.get((pos.snapshot_id, pos.asset_id))
        pv = pos.value or Decimal("0")
        if at and at > 0 and pv:
            return fv * (pv / at)
        return fv

    def latest_per_account(self) -> List[Tuple[BankAccount, Optional[InvestmentSnapshot]]]:
        return [(acc, self._latest_by_account.get(acc.id)) for acc in self.accounts]

    def sum_total_at_or_before(self, target_date: date) -> Decimal:
        total = Decimal("0")
        for acc_id, snaps in self._snaps_by_account.items():
            # snaps já está ordenado asc; pega o último <= target
            chosen = None
            for s in snaps:
                if s.snapshot_date <= target_date:
                    chosen = s
                else:
                    break
            if chosen and chosen.total_value:
                total += chosen.total_value
        return total

    def sum_invested_at_or_before(self, target_date: date) -> Decimal:
        total = Decimal("0")
        for acc_id, snaps in self._snaps_by_account.items():
            chosen = None
            for s in snaps:
                if s.snapshot_date <= target_date:
                    chosen = s
                else:
                    break
            if chosen and chosen.total_invested:
                total += chosen.total_invested
        return total

    # ---- Valoração por "basis" (marcação × imposto) --------------------------
    def _curve_service(self):
        """CurveValueService lazy (só instancia quando a visão mista é pedida)."""
        if getattr(self, "_curve_svc", None) is None:
            from app.services.curve_value_service import CurveValueService
            self._curve_svc = CurveValueService(self.db)
        return self._curve_svc

    def value_position(self, pos: InvestmentPosition, ref_date: date,
                       marking: str, tax: str) -> Decimal:
        """Valor de UMA posição na data, segundo a marcação e o imposto (memoizado)."""
        memo = getattr(self, "_val_memo", None)
        if memo is None:
            memo = self._val_memo = {}
        key = (pos.id, ref_date, marking, tax)
        if key in memo:
            return memo[key]
        cost = None
        if tax == TAX_NET and not (pos.value_invested and pos.value_invested > 0):
            cost = self._cost_proxy(pos)  # proxy só quando falta value_invested
        val = value_position_at(pos, ref_date, marking, tax, self._curve_service(), cost_basis=cost)
        memo[key] = val
        return val

    def sum_total_basis(self, target_date: date, marking: str, tax: str) -> Decimal:
        """Patrimônio na data somando cada posição na marcação/imposto pedidos."""
        if marking == MARKING_MARKET and tax == TAX_GROSS:
            return self.sum_total_at_or_before(target_date)  # caminho rápido (sem curva)
        total = Decimal("0")
        for acc_id, snaps in self._snaps_by_account.items():
            chosen = None
            for s in snaps:
                if s.snapshot_date <= target_date:
                    chosen = s
                else:
                    break
            if not chosen:
                continue
            for pos in self.positions_by_snapshot.get(chosen.id, []):
                total += self.value_position(pos, chosen.snapshot_date, marking, tax)
        return total


# ============================================================
# Fluxos mensais (aporte / rendimento a partir das categorias)
# ============================================================
# Categorias de fluxo (selecionadas pelo CAMPO CATEGORIA, em qualquer conta):
CAT_APLICACAO = 1
CAT_JUROS = 14        # despesas de juros (ex.: juros de cartão)
CAT_RENDIMENTO = 21
CAT_RESGATE = 22


def _monthly_flows(db: Session, bank_id: Optional[int] = None) -> Dict[str, Dict[str, Decimal]]:
    """Soma, por mês (YYYY-MM), os fluxos a partir do CAMPO CATEGORIA.

    Se `bank_id` for informado, considera só as transações em contas DESSE banco
    (ex: aplicações/resgates/rendimentos da cc + carteira do banco) — essencial
    p/ o filtro por banco do dashboard não misturar fluxos de outros bancos.

    Retorna {ym: {aplic_abs, resg_net, aporte, rend, juros}}.
    - aporte = |Aplicação(1)| − Resgate_líquido(22)  (dinheiro novo líquido)
    - resg_net = Σ Resgate(22) COM SINAL — taxas (IRRF/IOF, negativas) reduzem
      o valor resgatado.
    - rend   = Σ Rendimento(21)  (proventos de investimento; inclui cupons)
    - juros  = Σ Juros(14)  (despesas de juros; normalmente negativo)
    """
    from app.models import Transaction
    flows: Dict[str, Dict[str, Decimal]] = defaultdict(
        lambda: {"aplic_abs": Decimal("0"), "resg_net": Decimal("0"),
                 "rend": Decimal("0"), "juros": Decimal("0")}
    )
    q = (
        db.query(Transaction.date, Transaction.category_id, Transaction.amount_brl)
        .filter(Transaction.category_id.in_(
            [CAT_APLICACAO, CAT_JUROS, CAT_RENDIMENTO, CAT_RESGATE]))
    )
    if bank_id is not None:
        q = q.join(BankAccount, Transaction.account_id == BankAccount.id).filter(
            BankAccount.bank_id == bank_id)
    rows = q.all()
    for d, cat, amt in rows:
        amt = amt or Decimal("0")
        f = flows[d.strftime("%Y-%m")]
        if cat == CAT_APLICACAO:
            f["aplic_abs"] += abs(amt)
        elif cat == CAT_RESGATE:
            f["resg_net"] += amt          # com sinal: taxas negativas reduzem
        elif cat == CAT_RENDIMENTO:
            f["rend"] += amt
        elif cat == CAT_JUROS:
            f["juros"] += amt
    for f in flows.values():
        # Aporte = dinheiro NOVO. Subtrai o Rendimento (cupom/juros recebido) porque
        # ele, quando reaplicado, entra como "Aplicação" (COMPRA) — mas é rendimento,
        # não aporte. Reciclagem (resgatou e recomprou) já se anula em aplic−resg.
        f["aporte"] = f["aplic_abs"] - f["resg_net"] - f["rend"]
    return flows


def _asset_month_yield_agg(
    db: Session, cache: "_SnapshotCache", marking: str, tax: str,
) -> Dict[str, Decimal]:
    """Soma, por mês (YYYY-MM), o rendimento dos ativos das contas do `cache`.

    Fonte ÚNICA de rentabilidade: o dashboard/overview/history derivam o
    rendimento daqui, de modo que o total bate EXATO com a soma da tela de
    rentabilidade por ativo (mesmo motor em todas as telas). O resíduo
    (Δpatrimônio − aporte − rendimento) vira 'caixa/não atribuído'.

    IMPORTANTE: o motor por-ativo NÃO é invariante ao filtro de contas (o conjunto
    de meses muda o base_month e a cobertura). Por isso rodamos SEM filtro (idêntico
    à tela por-ativo) e só FILTRAMOS a soma pelas contas do ativo — senão o número
    por banco do dashboard divergiria da tela por-ativo. O resultado completo é
    memoizado no cache (por marking/tax) p/ as várias chamadas do mesmo request.
    """
    want = set(cache.account_ids) if cache.account_ids else None
    memo = getattr(cache, "_ay_memo", None)
    if memo is None:
        memo = {}
        cache._ay_memo = memo
    # O motor por-ativo ignora `tax` no yield (rende bruto); o líquido é aplicado
    # AQUI, por ativo (IR sobre o ganho). Logo memoiza por marking só (1 cálculo).
    res = memo.get(marking)
    if res is None:
        res = get_asset_yield_series(db, marking=marking, tax=TAX_GROSS, light=True)
        memo[marking] = res
    net = tax == TAX_NET
    agg: Dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    # Valor por ativo/mês p/ detectar VENCIMENTOS (ativo presente em m−1 e ausente
    # em m): o valor dele deve sair da BASE do mês da troca — senão o rendimento do
    # mês fica diluído (ex: LCA C6 que vence e vira CDB → nosso TWR caía vs o
    # relatório oficial). `matured[m]` = Σ valor(m−1) dos que venceram entrando em m.
    _val_by_asset: Dict[int, Dict[str, float]] = {}
    for a in res["assets"]:
        if want is not None and not (set(a.get("account_ids", [])) & want):
            continue
        ir = (a.get("ir_rate") or 0.0) if net else 0.0
        _vb: Dict[str, float] = {}
        for m in a["months"]:
            _vb[m["date"]] = m["value"]
            y = m["yield_value"]
            if ir and y > 0:
                y = y * (1 - ir)  # líquido: IR só sobre ganho (isentos: ir=0)
            agg[m["date"]] += Decimal(str(y))
        _val_by_asset[a["asset_id"]] = _vb
    matured: Dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    _all_m = sorted({ym for vb in _val_by_asset.values() for ym in vb})
    for _i in range(1, len(_all_m)):
        _prev, _cur = _all_m[_i - 1], _all_m[_i]
        for _vb in _val_by_asset.values():
            if _prev in _vb and _cur not in _vb:  # venceu entrando em _cur
                matured[_cur] += Decimal(str(_vb[_prev]))
    return agg, matured


def get_investment_series(
    db: Session, cache: Optional[_SnapshotCache] = None,
    marking: str = MARKING_MARKET, tax: str = TAX_GROSS,
) -> List[Dict[str, Any]]:
    """Série mensal consolidada do dashboard de investimentos.

    Por mês (data = fim do mês de cada snapshot):
      - total_value: patrimônio (contas Carteira + XP Global)
      - variacao:    total_value(m) − total_value(m−1)
      - aporte:      |Aplicação| − Resgate_líquido − Rendimento do mês
                     (dinheiro NOVO: cupom/juros reaplicado é rendimento, não aporte;
                      reciclagem resgate→recompra se anula em aplic−resg)
      - yield_value: variacao − aporte − |Juros(14)|  (rendimento; fecha var=aporte+rend)
      - yield_pct:   yield_value / total_value(m−1)  (rentab. do mês)
      - total_invested: capital acumulado ("Aportado") = base + Σ aportes (item 6)
    """
    cache = cache or _SnapshotCache(db)
    # Se o cache está restrito a UM único banco (filtro por banco/conta no
    # dashboard), filtra os fluxos a esse banco — senão o aporte/rendimento
    # misturaria fluxos de todos os bancos. Com vários bancos (visão geral), None.
    _flow_bank_ids = {a.bank_id for a in cache.accounts if a.bank_id}
    flows = _monthly_flows(db, bank_id=next(iter(_flow_bank_ids)) if len(_flow_bank_ids) == 1 else None)
    # Fonte ÚNICA de rentabilidade: o rendimento mensal vem do motor por-ativo
    # (soma dos ativos), p/ bater EXATO com a tela de rentabilidade por ativo.
    # Patrimônio/variação/aporte seguem como antes; o que o motor por-ativo não
    # explica (caixa, fluxos de corretora não vinculados) vira 'caixa_nao_atribuido'.
    asset_yield, asset_matured = _asset_month_yield_agg(db, cache, marking, tax)

    series: List[Dict[str, Any]] = []
    prev_v: Optional[Decimal] = None
    prev_v_gross: Optional[Decimal] = None
    aportado_cum = Decimal("0")
    cur_ym = date.today().strftime("%Y-%m")  # mês corrente não fechou
    for d in cache.distinct_dates:
        ym = d.strftime("%Y-%m")
        if ym >= cur_ym:
            # Investimentos fecham no fim do mês; o mês corrente (ex: snapshots
            # semanais do Open Finance) é parcial -> não entra na série mensal.
            continue
        v = cache.sum_total_basis(d, marking, tax)
        # Base da RENTABILIDADE é sempre o patrimônio BRUTO: o líquido reduz o
        # rendimento (numerador), não a base — senão o % líquido ficaria MAIOR que
        # o bruto (base menor). Assim líquido ≤ bruto sempre.
        v_gross = v if tax == TAX_GROSS else cache.sum_total_basis(d, marking, TAX_GROSS)
        f = flows.get(ym)
        aporte = f["aporte"] if f else Decimal("0")
        rend_cat = f["rend"] if f else Decimal("0")
        juros = f["juros"] if f else Decimal("0")

        if prev_v is None:
            variacao = Decimal("0")
            yield_value = Decimal("0")
            caixa = Decimal("0")
            yield_ratio = 0.0
            aportado_cum = v  # base = patrimônio inicial
        else:
            variacao = v - prev_v
            # Rendimento = soma do motor por-ativo (autoridade única; já líquido de
            # IR se tax=net). Bate com a tela de rentabilidade por ativo.
            yield_value = asset_yield.get(ym, Decimal("0"))
            # Não atribuído = o que a variação de patrimônio NÃO explica via
            # aporte + rendimento-por-ativo: caixa da corretora, juros/IOF e
            # fluxos não vinculados a ativo. Fecha: variação = aporte + rend + caixa.
            caixa = variacao - aporte - yield_value
            # Base da rentabilidade = patrimônio bruto MENOS os ativos que venceram
            # entrando neste mês (o valor deles não deve diluir o rendimento do mês).
            base_ret = prev_v_gross - asset_matured.get(ym, Decimal("0"))
            yield_ratio = float(yield_value / base_ret) if base_ret else 0.0
            aportado_cum = aportado_cum + aporte

        # Quebra do rendimento: em caixa (cupom/juros creditado = cat Rendimento,
        # líquido da despesa Juros/IOF) vs marcação a mercado (o resto = valorização
        # das posições que ainda não virou caixa). Soma = yield_value.
        yield_cash = (rend_cat - abs(juros)) if prev_v is not None else Decimal("0")
        yield_market = yield_value - yield_cash

        series.append({
            "date": d.isoformat(),
            "total_value": float(v),
            "total_invested": float(aportado_cum),  # linha "Aportado"
            "variacao": float(variacao),
            "aporte": float(aporte),
            "yield_value": float(yield_value),
            "yield_cash": float(yield_cash),      # rendimento em caixa (cupom/juros líq.)
            "yield_market": float(yield_market),  # marcação a mercado (valorização)
            "caixa_nao_atribuido": float(caixa),  # resíduo não explicado por ativo
            "yield_pct": round(yield_ratio * 100, 2),
            "yield_ratio": yield_ratio,  # sem arredondar (p/ acumulado)
        })
        prev_v = v
        prev_v_gross = v_gross
    return series


def _ytd_return_pct(series: List[Dict[str, Any]], target_ym: str) -> float:
    """Rentabilidade acumulada no ano até target_ym (encadeada / time-weighted)."""
    year = target_ym[:4]
    acc = 1.0
    for s in series:
        sym = s["date"][:7]
        if sym[:4] == year and sym <= target_ym:
            acc *= (1 + s.get("yield_ratio", 0.0))
    return round((acc - 1) * 100, 2)


# ============================================================
# Patrimônio + variação
# ============================================================

def get_portfolio_overview(
    db: Session, account_id: Optional[int] = None,
    cache: Optional[_SnapshotCache] = None,
    reference_date: Optional[date] = None,
    marking: str = MARKING_MARKET, tax: str = TAX_GROSS,
) -> Dict[str, Any]:
    """Retorna patrimônio, variação no mês, rentabilidade e aporte.

    Se reference_date for informado, calcula para aquela data (em vez do último snapshot).
    """
    cache = cache or _SnapshotCache(db, account_id)
    # Patrimônio/variação/aporte vêm SEMPRE do bruto (só a marcação os muda); o
    # imposto (líquido) afeta só rendimento/rentabilidade. O patrimônio líquido
    # tem card próprio ("Valor Líquido pós-IR").
    series = get_investment_series(db, cache, marking=marking, tax=TAX_GROSS)
    yseries = series if tax == TAX_GROSS else get_investment_series(db, cache, marking=marking, tax=TAX_NET)

    if not series:
        return {
            "total_value": 0.0, "total_invested": 0.0,
            "monthly_change": None, "monthly_contribution": None,
            "monthly_yield_value": None, "monthly_yield_pct": None,
            "ytd_yield_pct": None, "yield_value": 0.0, "yield_pct": 0.0,
            "reference_date": (reference_date or date.today()).isoformat(),
            "accounts": [],
        }

    # Ponto de referência: mês selecionado (<=) ou último disponível
    if reference_date:
        target_ym = reference_date.strftime("%Y-%m")
        point = None
        for s in series:
            if s["date"][:7] <= target_ym:
                point = s
        point = point or series[0]
    else:
        point = series[-1]
    target_ym = point["date"][:7]
    target_date = date.fromisoformat(point["date"])
    # Ponto de rendimento (líquido se tax=net): mesma data na série de imposto
    ypoint = next((s for s in yseries if s["date"] == point["date"]), point)

    # Composição das contas nesse mês (patrimônio por conta)
    accounts_summary = []
    for acc_id, snaps in cache._snaps_by_account.items():
        chosen = None
        for s in snaps:
            if s.snapshot_date <= target_date:
                chosen = s
            else:
                break
        if chosen:
            acc = cache.accounts_by_id.get(acc_id)
            if marking == MARKING_MARKET:
                acc_val = float(chosen.total_value or 0)  # patrimônio por conta = bruto
            else:
                acc_val = float(sum(
                    (cache.value_position(p, chosen.snapshot_date, marking, TAX_GROSS)
                     for p in cache.positions_by_snapshot.get(chosen.id, [])),
                    Decimal("0"),
                ))
            accounts_summary.append({
                "account_id": acc_id,
                "account_name": acc.name if acc else str(acc_id),
                "snapshot_date": chosen.snapshot_date.isoformat(),
                "total_value": acc_val,
            })

    ytd = _ytd_return_pct(yseries, target_ym)  # rentabilidade % (líquida se tax=net)
    # Acumulado no ano (R$) até o mês de referência. Patrimônio/variação/aporte do
    # BRUTO; rendimento (value/caixa/marcação) da série de imposto (yseries).
    year = target_ym[:4]
    ytd_pts = [s for s in series if s["date"][:4] == year and s["date"][:7] <= target_ym]
    yytd_pts = [s for s in yseries if s["date"][:4] == year and s["date"][:7] <= target_ym]
    ytd_change = sum((s["variacao"] for s in ytd_pts), 0.0)
    ytd_contribution = sum((s["aporte"] for s in ytd_pts), 0.0)
    ytd_yield_value = sum((s["yield_value"] for s in yytd_pts), 0.0)
    ytd_caixa = sum((s.get("caixa_nao_atribuido", 0.0) for s in yytd_pts), 0.0)
    ytd_yield_cash = sum((s.get("yield_cash", 0.0) for s in yytd_pts), 0.0)
    ytd_yield_market = sum((s.get("yield_market", 0.0) for s in yytd_pts), 0.0)
    return {
        "total_value": point["total_value"],                 # patrimônio BRUTO (marcação)
        "total_invested": point["total_invested"],           # capital aportado acumulado
        "monthly_change": point["variacao"],                 # (1) Variação no mês (bruta)
        "monthly_contribution": point["aporte"],             # (2) Aporte do mês
        "monthly_yield_value": ypoint["yield_value"],        # (3) Rendimento do mês (líq. se tax=net)
        "monthly_yield_cash": ypoint.get("yield_cash"),      # (3a) em caixa (cupom/juros)
        "monthly_yield_market": ypoint.get("yield_market"),  # (3b) marcação a mercado
        "monthly_caixa_nao_atribuido": ypoint.get("caixa_nao_atribuido"),  # resíduo não-ativo do mês
        "monthly_yield_pct": ypoint["yield_pct"],            # (3) Rentabilidade do mês (%)
        "ytd_change": ytd_change,                            # (1) Variação acumulada no ano (R$)
        "ytd_contribution": ytd_contribution,               # (2) Aporte acumulado no ano (R$)
        "ytd_yield_value": ytd_yield_value,                 # (3) Rendimento acumulado no ano (R$)
        "ytd_yield_cash": ytd_yield_cash,                   # (3a) rendimento em caixa YTD
        "ytd_yield_market": ytd_yield_market,               # (3b) marcação a mercado YTD
        "ytd_caixa_nao_atribuido": ytd_caixa,               # resíduo não-ativo acumulado no ano
        "ytd_yield_pct": ytd,                                # (5) Rentabilidade acumulada no ano (%)
        "tax": tax,
        # compat: rentabilidade "total" agora reflete o acumulado do ano
        "yield_value": ypoint["yield_value"],
        "yield_pct": ytd,
        "reference_date": target_date.isoformat(),
        "accounts": accounts_summary,
    }


# ============================================================
# Histórico (série temporal)
# ============================================================

def get_history(db: Session, account_id: Optional[int] = None, cache: Optional[_SnapshotCache] = None,
                marking: str = MARKING_MARKET, tax: str = TAX_GROSS) -> List[Dict[str, Any]]:
    """Série mensal consolidada (patrimônio, aportado, aporte e rendimento)."""
    cache = cache or _SnapshotCache(db, account_id)
    return get_investment_series(db, cache, marking=marking, tax=tax)


# ============================================================
# Alocação
# ============================================================

def get_allocation(
    db: Session, account_id: Optional[int] = None, group_by: str = "class",
    cache: Optional[_SnapshotCache] = None,
) -> List[Dict[str, Any]]:
    """Alocação atual agrupada por classe ('class'), banco ('bank') ou ativo ('asset')."""
    cache = cache or _SnapshotCache(db, account_id)
    positions = cache.latest_positions
    if not positions:
        return []

    # Mapa snapshot_id -> account_id (para agrupar por banco)
    snap_to_acc: Dict[int, int] = {}
    for snap in cache.snapshots:
        if snap.id in cache.latest_snapshot_ids:
            snap_to_acc[snap.id] = snap.account_id

    total_value = sum((p.value or Decimal("0")) for p in positions) or Decimal("1")

    grouped: Dict[Any, Dict[str, Any]] = defaultdict(lambda: {"value": Decimal("0"), "name": "", "color": None})

    for p in positions:
        if group_by == "class":
            ac = p.asset.asset_class if p.asset and p.asset.asset_class else None
            key = ac.code.value if ac else "outros"
            grouped[key]["name"] = ac.name if ac else "Outros"
            grouped[key]["color"] = ac.color if ac else "#6B7280"
        elif group_by == "bank":
            acc_id = snap_to_acc.get(p.snapshot_id)
            acc = cache.accounts_by_id.get(acc_id) if acc_id else None
            bank = cache.banks_by_id.get(acc.bank_id) if acc and acc.bank_id else None
            key = f"bank_{bank.id}" if bank else "unknown"
            grouped[key]["name"] = bank.name if bank else "Desconhecido"
            grouped[key]["color"] = bank.color if bank else "#6B7280"
        else:  # asset
            key = p.asset_id
            grouped[key]["name"] = p.asset.name if p.asset else "?"
            grouped[key]["color"] = p.asset.asset_class.color if p.asset and p.asset.asset_class else "#6B7280"
        grouped[key]["value"] += p.value or Decimal("0")

    out = []
    for k, v in grouped.items():
        out.append({
            "key": k,
            "name": v["name"],
            "color": v["color"],
            "value": float(v["value"]),
            "allocation_pct": float(_safe_div(v["value"], total_value) * 100),
        })
    out.sort(key=lambda x: -x["value"])
    return out


# ============================================================
# Exposição a cenários
# ============================================================

INFLATION_CLASSES = {AssetClassCode.INFLACAO}
CURRENCY_CLASSES = {AssetClassCode.CAMBIAL}
EQUITY_CLASSES = {AssetClassCode.RENDA_VARIAVEL, AssetClassCode.FII, AssetClassCode.CRIPTO}
FIXED_CLASSES = {
    AssetClassCode.RENDA_FIXA, AssetClassCode.POS_FIXADO, AssetClassCode.PRE_FIXADO,
    AssetClassCode.INFLACAO,
}


def get_exposure(db: Session, account_id: Optional[int] = None, cache: Optional[_SnapshotCache] = None) -> Dict[str, float]:
    """Exposição (% do portfólio) a cenários."""
    cache = cache or _SnapshotCache(db, account_id)
    positions = cache.latest_positions
    if not positions:
        return {}

    total = sum((p.value or Decimal("0")) for p in positions) or Decimal("1")

    inflation = Decimal("0")
    currency = Decimal("0")
    equity = Decimal("0")
    fixed = Decimal("0")
    crypto = Decimal("0")
    private_equity = Decimal("0")

    for p in positions:
        if not p.asset or not p.asset.asset_class:
            continue
        code = p.asset.asset_class.code
        v = p.value or Decimal("0")
        if code in INFLATION_CLASSES:
            inflation += v
        if code in CURRENCY_CLASSES:
            currency += v
        if code in EQUITY_CLASSES:
            equity += v
        if code in FIXED_CLASSES:
            fixed += v
        if code == AssetClassCode.CRIPTO:
            crypto += v
        if code == AssetClassCode.ALTERNATIVOS:
            private_equity += v

    return {
        "inflation_pct": float(_safe_div(inflation, total) * 100),
        "currency_pct": float(_safe_div(currency, total) * 100),
        "equity_pct": float(_safe_div(equity, total) * 100),
        "fixed_income_pct": float(_safe_div(fixed, total) * 100),
        "crypto_pct": float(_safe_div(crypto, total) * 100),
        "private_equity_pct": float(_safe_div(private_equity, total) * 100),
    }


# ============================================================
# Liquidez
# ============================================================

LIQUIDITY_BUCKETS = [
    ("imediato", 0, 0),
    ("d1", 1, 1),
    ("ate_30d", 2, 30),
    ("31_a_60d", 31, 60),
    ("61_a_360d", 61, 360),
    ("361_a_720d", 361, 720),
    ("acima_720d", 721, 99999),
]


def get_liquidity(db: Session, account_id: Optional[int] = None, cache: Optional[_SnapshotCache] = None) -> List[Dict[str, Any]]:
    """Distribuição da carteira por bucket de liquidez."""
    cache = cache or _SnapshotCache(db, account_id)
    positions = cache.latest_positions
    if not positions:
        return []

    total = sum((p.value or Decimal("0")) for p in positions) or Decimal("1")

    buckets = {key: Decimal("0") for key, _, _ in LIQUIDITY_BUCKETS}
    for p in positions:
        liq = None
        if p.asset:
            liq = p.asset.liquidity_days
            if liq is None and p.asset.asset_class:
                liq = p.asset.asset_class.typical_liquidity_days
        if liq is None:
            liq = 1
        for key, lo, hi in LIQUIDITY_BUCKETS:
            if lo <= liq <= hi:
                buckets[key] += p.value or Decimal("0")
                break

    return [
        {
            "bucket": key,
            "value": float(v),
            "pct": float(_safe_div(v, total) * 100),
        }
        for key, v in buckets.items()
    ]


# ============================================================
# Risco
# ============================================================

def get_risk_summary(db: Session, account_id: Optional[int] = None, cache: Optional[_SnapshotCache] = None) -> Dict[str, Any]:
    """Risco médio ponderado (1-5) + distribuição por nível."""
    cache = cache or _SnapshotCache(db, account_id)
    positions = cache.latest_positions
    if not positions:
        return {"weighted_avg": 0, "distribution": {}}

    total = sum((p.value or Decimal("0")) for p in positions) or Decimal("1")

    weighted_sum = Decimal("0")
    dist = defaultdict(lambda: Decimal("0"))
    for p in positions:
        risk = None
        if p.asset:
            risk = p.asset.risk_level
            if risk is None and p.asset.asset_class:
                risk = p.asset.asset_class.risk_level
        if risk is None:
            risk = 1
        weighted_sum += Decimal(risk) * (p.value or Decimal("0"))
        dist[risk] += p.value or Decimal("0")

    return {
        "weighted_avg": float(_safe_div(weighted_sum, total)),
        "distribution": {f"level_{k}": float(_safe_div(v, total) * 100) for k, v in dist.items()},
    }


# ============================================================
# Aportes mensais (volume)
# ============================================================

def get_monthly_contributions(
    db: Session, account_id: Optional[int] = None, cache: Optional[_SnapshotCache] = None,
    history: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Aportes mensais (diferença de total_invested entre snapshots).

    Aceita `history` já calculado para evitar recomputar a série (custoso).
    """
    series = history if history is not None else get_history(db, account_id, cache=cache)
    # (8) Aportes mensais = item 2 (|Aplicação| − |Resgate|) por mês
    return [
        {
            "date": s["date"],
            "total_invested": s["total_invested"],
            "contribution": s.get("aporte"),
        }
        for s in series
    ]


# ============================================================
# Progresso de metas
# ============================================================

# ============================================================
# Rentabilidade por ATIVO (mês a mês + acumulado)
# ============================================================
# Fluxos por ativo vêm das transações que foram vinculadas (asset_id) na conta
# corrente da corretora. Categorias:
#   Aplicação(1)  -> dinheiro que entrou no ativo (negativo no extrato)
#   Resgate(22)   -> dinheiro que saiu do ativo  (positivo; taxas negativas reduzem)
#   Rendimento(21)-> cupom/amortização/provento pago em caixa (positivo)


def _asset_flows_by_month(db: Session) -> Dict[int, Dict[str, Dict[str, Decimal]]]:
    """{asset_id: {ym: {aplic_abs, resg_net, cupom}}} a partir de transactions.asset_id."""
    from app.models import Transaction
    out: Dict[int, Dict[str, Dict[str, Decimal]]] = defaultdict(
        lambda: defaultdict(lambda: {
            "aplic_abs": Decimal("0"), "resg_net": Decimal("0"), "cupom": Decimal("0")})
    )
    rows = (
        db.query(Transaction.asset_id, Transaction.date,
                 Transaction.category_id, Transaction.amount_brl)
        .filter(Transaction.asset_id.isnot(None),
                Transaction.category_id.in_([CAT_APLICACAO, CAT_RENDIMENTO, CAT_RESGATE]))
        .all()
    )
    for aid, d, cat, amt in rows:
        amt = amt or Decimal("0")
        f = out[aid][d.strftime("%Y-%m")]
        if cat == CAT_APLICACAO:
            f["aplic_abs"] += abs(amt)
        elif cat == CAT_RESGATE:
            f["resg_net"] += amt
        elif cat == CAT_RENDIMENTO:
            f["cupom"] += amt
    return out


def _fmt_rate_num(d: Optional[Decimal]) -> str:
    """Formata número da taxa em pt-BR sem zeros à direita (7.0500 -> '7,05')."""
    if d is None:
        return ""
    s = f"{float(d):.2f}".rstrip("0").rstrip(".")
    return s.replace(".", ",")


def format_contracted_rate(asset) -> Optional[str]:
    """Taxa contratada legível: 'IPCA + 7,05%', '100% CDI', '11% a.a.'."""
    if not asset or asset.rate_index is None or asset.rate_spread is None:
        return None
    idx = asset.rate_index.value if hasattr(asset.rate_index, "value") else str(asset.rate_index)
    rtype = asset.rate_type.value if hasattr(asset.rate_type, "value") else str(asset.rate_type)
    spread = _fmt_rate_num(asset.rate_spread)
    if rtype == "percentage":
        return f"{spread}% {idx}"
    # spread (aditivo)
    if idx == "PRE":
        return f"{spread}% a.a."
    return f"{idx} + {spread}%"


def _effective_ir_exempt(asset) -> bool:
    """Isenção de IR: override manual (asset.ir_exempt) ou heurística por tipo/nome.

    Heurística default (usuário pode sobrescrever por ativo):
    isentos = LCA/LCI/CRA/CRI (via is_ir_exempt) + FII (classe 'fii', nome com
    'FII' ou ticker XXXX11 — dividendos isentos p/ PF). Debêntures incentivadas
    ficam a cargo do toggle manual.
    """
    from app.utils.tax_calculator import is_ir_exempt
    import re
    if asset is None:
        return False
    if asset.ir_exempt is not None:
        return bool(asset.ir_exempt)
    name = asset.name or ""
    up = name.upper()
    code = asset.asset_class.code if asset.asset_class else None
    if is_ir_exempt(name, code):
        return True
    if code is not None and getattr(code, "value", None) == "fii":
        return True
    if "FII" in up or re.search(r"\b[A-Z]{4}11\b", up):
        return True
    return False


def _effective_ir_rate(asset) -> float:
    """Alíquota de IR efetiva (sobre o ganho) p/ estimar rentabilidade líquida.

    0 se isento; tabela de previdência p/ VGBL/PGBL; senão RF regressiva por
    dias corridos desde a aplicação (assume >720d/15% se sem data)."""
    from app.utils.tax_calculator import get_ir_rate_renda_fixa, get_ir_rate_previdencia
    if _effective_ir_exempt(asset):
        return 0.0
    name = (asset.name or "").upper() if asset else ""
    code = asset.asset_class.code.value if (asset and asset.asset_class) else None
    app_date = asset.application_date if asset else None
    days = (date.today() - app_date).days if app_date else 999999
    if code == "previdencia" or "VGBL" in name or "PGBL" in name:
        years = days // 365
        return float(get_ir_rate_previdencia(years))
    return float(get_ir_rate_renda_fixa(days))


def get_asset_yield_series(
    db: Session, carteira_account_id: Optional[int] = None,
    marking: str = MARKING_MIXED, tax: str = TAX_GROSS,
    account_ids: Optional[List[int]] = None, light: bool = False,
) -> Dict[str, Any]:
    """Rentabilidade por ativo, mês a mês e acumulada.

    Cobre TODAS as carteiras de investimento por padrão (XP/Itaú/C6...); se
    `carteira_account_id` for informado, restringe a essa conta.

    A resposta já traz, por mês, o valor a mercado E na curva (`curve_value`/
    `curve_yield_ratio`) + `ir_rate`/`ir_exempt` por ativo, de modo que a mesma
    seleção de basis das demais telas (marking Mercado/Mista, tax Bruto/Líquido)
    é aplicada no frontend. `marking`/`tax` são ecoados p/ consistência.

    Para cada ativo:
      valor(m)        = marcação a mercado no fim do mês m (soma de posições do ativo)
      aporte(m)       = fluxo vinculado (|Aplicação| − Resgate_líquido) quando o
                        ativo tem lançamentos com asset_id (XP); senão, Δvalue_invested
                        da posição (Itaú, quando disponível); senão 0 (só marcação).
      cupom(m)        = Σ Rendimento pago em caixa do ativo no mês (só XP vinculado)
      rendimento(m)   = (valor(m) − valor(m−1)) − aporte(m) + cupom(m)
      rentab(m) %     = rendimento(m) / base, base = valor(m−1) ou custo se novo
      acumulada %     = Π(1 + rentab(m)) − 1  (encadeada)

    Nota: Itaú/C6 não têm aporte/cupom vinculados por ativo; a rentabilidade
    deles sai da marcação a mercado (ok p/ fundos que reinvestem).
    """
    # Contas de carteira (investment) + mapa de banco
    acc_q = db.query(BankAccount).filter(
        BankAccount.account_type == "INVESTMENT", BankAccount.is_active == True)  # noqa: E712
    if carteira_account_id:
        acc_q = acc_q.filter(BankAccount.id == carteira_account_id)
    elif account_ids is not None:
        acc_q = acc_q.filter(BankAccount.id.in_(account_ids or [-1]))
    accounts = acc_q.all()
    if not accounts:
        return {"assets": [], "months": [], "reconciliation": [], "banks": []}
    acc_ids = [a.id for a in accounts]
    banks_by_id = {b.id: b for b in db.query(Bank).all()}
    acc_bank = {
        a.id: (a.bank_id, banks_by_id[a.bank_id].name if a.bank_id in banks_by_id else a.name)
        for a in accounts
    }

    # Snapshots das carteiras (ordenados) + posições
    snaps = (
        db.query(InvestmentSnapshot)
        .filter(InvestmentSnapshot.account_id.in_(acc_ids))
        .order_by(InvestmentSnapshot.snapshot_date)
        .all()
    )
    if not snaps:
        return {"assets": [], "months": [], "reconciliation": [], "banks": []}

    snap_acc = {s.id: s.account_id for s in snaps}
    snap_ids = [s.id for s in snaps]
    positions = (
        db.query(InvestmentPosition)
        .options(selectinload(InvestmentPosition.asset).selectinload(Asset.asset_class))
        .filter(InvestmentPosition.snapshot_id.in_(snap_ids))
        .all()
    )

    # valor por (asset_id, ym): soma de posições do ativo no snapshot do mês
    ym_of_snap = {s.id: s.snapshot_date.strftime("%Y-%m") for s in snaps}
    # Mês corrente não fechou (ex: snapshots semanais de Open Finance) -> excluir.
    cur_ym = date.today().strftime("%Y-%m")
    months = sorted({ym for ym in ym_of_snap.values() if ym < cur_ym})
    # Com sync semanal há VÁRIOS snapshots por mês. Para o valor mensal por ativo,
    # usar só o ÚLTIMO snapshot de cada conta no mês — senão as posições de todas as
    # fotos do mês seriam somadas e o patrimônio ficaria multiplicado.
    _repr_snap_ids = set()
    _last_snap_per_acc_ym: Dict[Tuple[int, str], int] = {}
    for s in snaps:  # já ordenados por snapshot_date asc -> o último sobrescreve
        _last_snap_per_acc_ym[(s.account_id, s.snapshot_date.strftime("%Y-%m"))] = s.id
    _repr_snap_ids = set(_last_snap_per_acc_ym.values())
    # Meses em que CADA conta tem snapshot (p/ não tratar "conta sem foto no mês"
    # como resgate — ex: Itaú/C6 vão só até nov, mas dez existe via XP/OF).
    acc_has_ym: set = set(_last_snap_per_acc_ym.keys())  # {(account_id, ym)}
    # Último mês com snapshot de cada conta: se o ativo some ANTES disso, venceu
    # (não é posição atual) — marcamos is_closed p/ a tela não mostrar valor velho.
    acc_last_ym: Dict[int, str] = {}
    for (_acc, _ym) in acc_has_ym:
        if _ym >= cur_ym:
            continue  # só meses FECHADOS (a série exclui o mês corrente)
        if _acc not in acc_last_ym or _ym > acc_last_ym[_acc]:
            acc_last_ym[_acc] = _ym
    asset_accounts: Dict[int, set] = defaultdict(set)    # {asset_id: {account_id}}

    asset_meta: Dict[int, Dict[str, Any]] = {}
    value_by_asset_ym: Dict[int, Dict[str, Decimal]] = defaultdict(lambda: defaultdict(lambda: Decimal("0")))
    vinv_by_asset_ym: Dict[int, Dict[str, Decimal]] = defaultdict(dict)  # value_invested por (asset, ym)
    # Rentabilidade % REPORTADA pelo extrato (ex: C6) — fonte de verdade do
    # rendimento quando não há fluxo vinculado; o resíduo da variação de saldo
    # vira aporte/resgate (separa amortização, resgate parcial e aporte extra).
    rep_pct_by_asset_ym: Dict[int, Dict[str, Decimal]] = defaultdict(dict)
    # Rendimento R$ do mês REPORTADO pelo extrato (ex: Itaú "Rendimento no mês"),
    # quando não há % reportado nem fluxo vinculado. Mesma lógica do rep_pct, mas
    # o extrato já dá o valor em R$ — o resíduo da variação de saldo vira aporte.
    rep_rend_by_asset_ym: Dict[int, Dict[str, Decimal]] = defaultdict(dict)
    for p in positions:
        if p.snapshot_id not in _repr_snap_ids:
            continue  # ignora snapshots intermediários do mês (mantém só o último)
        aid = p.asset_id
        ym = ym_of_snap[p.snapshot_id]
        if p.yield_gross_pct is not None:
            rep_pct_by_asset_ym[aid][ym] = p.yield_gross_pct
        if p.yield_month_value is not None:
            rep_rend_by_asset_ym[aid][ym] = (
                rep_rend_by_asset_ym[aid].get(ym, Decimal("0")) + p.yield_month_value
            )
        asset_accounts[aid].add(snap_acc[p.snapshot_id])
        value_by_asset_ym[aid][ym] += p.value or Decimal("0")
        if p.value_invested is not None:
            vinv_by_asset_ym[aid][ym] = vinv_by_asset_ym[aid].get(ym, Decimal("0")) + p.value_invested
        if aid not in asset_meta and p.asset:
            ac = p.asset.asset_class
            bank_id, bank_name = acc_bank.get(snap_acc[p.snapshot_id], (None, None))
            asset_meta[aid] = {
                "asset_id": aid,
                "asset_name": p.asset.name,
                "ticker": p.asset.ticker,
                "asset_class": ac.name if ac else None,
                "color": ac.color if ac else "#6B7280",
                "bank_id": bank_id,
                "bank": bank_name,
                "contracted_rate": format_contracted_rate(p.asset),
                "ir_exempt": _effective_ir_exempt(p.asset),
                "ir_rate": _effective_ir_rate(p.asset),
            }

    flows = _asset_flows_by_month(db)
    # ativos sem posição mas com fluxo (ex.: resgatados) — incluir também
    for aid in flows:
        if aid not in asset_meta:
            a = db.get(Asset, aid)
            if a:
                asset_meta[aid] = {
                    "asset_id": aid, "asset_name": a.name, "ticker": a.ticker,
                    "asset_class": a.asset_class.name if a.asset_class else None,
                    "color": a.asset_class.color if a.asset_class else "#6B7280",
                    "bank_id": None, "bank": None,
                    "contracted_rate": format_contracted_rate(a),
                    "ir_exempt": _effective_ir_exempt(a),
                    "ir_rate": _effective_ir_rate(a),
                }

    # Reconciliação mensal (soma dos ativos)
    recon_by_ym: Dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    base_month = months[0] if months else None

    assets_out: List[Dict[str, Any]] = []
    for aid, meta in asset_meta.items():
        vseries = value_by_asset_ym.get(aid, {})
        fseries = flows.get(aid, {})
        vinvseries = vinv_by_asset_ym.get(aid, {})
        has_flows = aid in flows          # XP: fluxos vinculados são a fonte
        acc_set = asset_accounts.get(aid, set())
        last_ym = max(vseries.keys()) if vseries else None  # último mês com posição
        month_rows: List[Dict[str, Any]] = []
        prev_val: Optional[Decimal] = None
        prev_vinv: Optional[Decimal] = None
        accum = Decimal("1")
        total_yield = Decimal("0")
        for ym in months:
            # Não estender além do último mês com posição do ativo: evita "resgate
            # fantasma" quando a carteira só vai até nov mas dez existe (XP/OF) ou
            # quando o C6 de dez vem do Open Finance sob nomes genéricos.
            if last_ym and ym > last_ym:
                break
            # Se NENHUMA conta do ativo tem snapshot nesse mês (gap no meio), pular.
            if acc_set and not any((acc, ym) in acc_has_ym for acc in acc_set):
                continue
            val = vseries.get(ym)
            # Fluxo vinculado é por MÊS, não por ativo: um ativo com fluxo em alguns
            # meses (ex: PRIVILEGE a partir de 2026) pode não ter lançamento noutros
            # (2025). Nesses meses sem fluxo, cai nas fontes reportadas pelo extrato.
            f = fseries.get(ym) if has_flows else None
            rep = rep_pct_by_asset_ym.get(aid, {}).get(ym)
            rep_rend = rep_rend_by_asset_ym.get(aid, {}).get(ym)
            cur_vinv = vinvseries.get(ym)
            if rep is not None and prev_val is not None and prev_val > 0 and val is not None:
                # Rendimento = saldo anterior × % reportado (C6); o resíduo da
                # variação de saldo é aporte/resgate (amortização, resgate
                # parcial, aporte extra) — NÃO rendimento. Corrige os saltos
                # (ex: C6 Exclusivo +17k = aporte) e as quedas (amortização
                # da CRI MRV, resgate do +Comodidade) que viravam rendimento.
                cupom = Decimal("0")
                yield_rep = prev_val * rep / Decimal("100")
                aporte = val - prev_val - yield_rep
            elif rep_rend is not None and prev_val is not None and prev_val > 0 and val is not None:
                # Rendimento R$ reportado pelo extrato do Itaú ("Rendimento no
                # mês") — fonte de verdade, mais confiável que o fluxo vinculado
                # reconstruído (que não bate em meses de come-cotas/ajuste). O
                # resíduo da variação de saldo vira aporte/resgate. Sem isso,
                # aportes/resgates em fundos usados como caixa (ex: PRIVILEGE RF
                # DI) viravam rendimento e inflavam a rentabilidade (ex: +164%
                # num mês de aporte → 107% acumulado).
                cupom = Decimal("0")
                aporte = val - prev_val - rep_rend
            elif f is not None:
                # Fluxo vinculado do MÊS (não por ativo): aplicações/resgates/cupom
                # casados a lançamentos. Decidido mês a mês — um ativo com fluxo em
                # alguns meses NÃO assume aporte 0 nos meses sem lançamento; esses
                # caem para value_invested/zero abaixo (ex: chamada de capital não
                # vinculada do SPX, que virava rendimento).
                aplic = f["aplic_abs"]
                resg = f["resg_net"]
                cupom = f["cupom"]
                aporte = aplic - resg
            else:
                # Sem fonte reportada nem fluxo neste mês: usa Δvalue_invested se
                # houver (ex: CDB-DI Itaú com resgate parcial); senão aporte 0.
                cupom = Decimal("0")
                if cur_vinv is not None and prev_vinv is not None:
                    aporte = cur_vinv - prev_vinv
                else:
                    aporte = Decimal("0")
            # valor corrente: se não há posição no mês mas houve antes, usa 0
            # (ativo resgatado); se nunca houve, pula até aparecer.
            if val is None and prev_val is None and not f and aporte == 0:
                continue
            cur_val = val if val is not None else Decimal("0")
            # Posição sumiu (valor 0) sem resgate vinculado explicando a saída:
            # assume capital devolvido (resgate/vencimento), não perda de −100%.
            if cur_val == 0 and prev_val and prev_val > 0 and aporte == 0:
                aporte = -prev_val
            # Reentrada de capital: posição estava ZERADA (gap de cobertura do extrato
            # / rotação de identidade do fundo, ex: Flexprev Sinfonia 2↔4↔6) e volta a
            # ter valor. Capital que reentra NUNCA é rendimento (invariante 0→positivo);
            # sem isso o valor inteiro virava rendimento fantasma (ex: Sinfonia +R$943k).
            # Trata como baseline (igual à 1ª aparição) e registra o valor como aporte
            # p/ o patrimônio reconciliar (o disappear tinha lançado −prev como resgate).
            reentry = prev_val is not None and prev_val == 0 and cur_val > 0
            if reentry and aporte == 0:
                aporte = cur_val
            if prev_val is None:
                if ym == base_month:
                    # 1º snapshot da série: baseline, sem base de custo anterior
                    base = Decimal("0")
                    rendimento = Decimal("0")
                else:
                    # Ativo novo (1ª aparição mid-série): o mês de entrada é
                    # baseline — não medimos valorização (não sabemos o preço
                    # exato de entrada dentro do mês), só o cupom. Evita tanto
                    # contar a compra como ~100% de rendimento quanto artefatos
                    # de lote (aporte num lote, valor no outro).
                    base = aporte if aporte > 0 else cur_val
                    rendimento = cupom
            elif reentry:
                base = aporte if aporte > 0 else cur_val
                rendimento = cupom
            else:
                base = prev_val if prev_val > 0 else (aporte if aporte > 0 else Decimal("0"))
                rendimento = (cur_val - prev_val) - aporte + cupom
            ratio = float(rendimento / base) if base and base != 0 else 0.0
            accum *= Decimal(str(1 + ratio))
            total_yield += rendimento
            recon_by_ym[ym] += rendimento
            month_rows.append({
                "date": ym,
                "value": float(cur_val),
                "aporte": float(aporte),
                "cupom": float(cupom),
                "yield_value": float(rendimento),
                "yield_pct": round(ratio * 100, 2),
                "yield_ratio": ratio,  # sem arredondar (p/ acumular 12m/ano no front)
            })
            prev_val = cur_val
            # prev_vinv acompanha TODO mês (não só quando o ramo value_invested é
            # usado): senão um Δvalue_invested ocorrido num mês de fluxo/reportado
            # ressurgia como aporte fantasma no mês seguinte (ex: COMGAS).
            if cur_vinv is not None:
                prev_vinv = cur_vinv

        if not month_rows:
            continue
        last_val = month_rows[-1]["value"]
        accum_pct = round(float(accum - 1) * 100, 2)
        # Outlier: base inicial minúscula (ex: R$58 de seed) distorce o % — ou
        # rentabilidade acumulada absurda. A % desses ativos não é confiável.
        first_val = month_rows[0]["value"]
        is_outlier = (0 < first_val < 1000) or abs(accum_pct) > 300
        assets_out.append({
            **meta,
            "current_value": last_val,
            "yield_total_value": float(total_yield),
            "yield_accum_pct": accum_pct,
            "is_outlier": is_outlier,
            # contas em que o ativo aparece (p/ o dashboard agregar o rendimento por
            # banco/conta a partir desta MESMA computação — mesmo motor em todas as
            # telas, sem recomputar com filtro, o que mudaria base_month/cobertura).
            "account_ids": sorted(asset_accounts.get(aid, set())),
            # Posição vencida/encerrada: sumiu dos snapshots antes do último mês da
            # conta (ex: LCA C6 que venceu). A tela esconde por padrão p/ o total
            # não inflar com valor velho.
            "is_closed": bool(month_rows and acc_set and month_rows[-1]["date"] < max(
                (acc_last_ym.get(_ac, "") for _ac in acc_set), default="")),
            "months": month_rows,
        })

    assets_out.sort(key=lambda a: -a["current_value"])
    if light:
        # Modo leve p/ o agregador do dashboard (_asset_month_yield_agg): só os
        # yields por mês. Pula a curva (market data, caro) e a reconciliação.
        return {"assets": assets_out, "months": months, "reconciliation": [],
                "banks": [], "marking": marking, "tax": tax}

    # ---- Valor na curva (taxa contratada) mês a mês, p/ a visão "Curva" ----
    # Para títulos de RF com taxa, projeta o carrego na taxa contratada a partir
    # do 1º valor observado (âncora). Permite ver a rentabilidade teórica na curva
    # em vez da marcação a mercado (que oscila). Null quando não há taxa.
    import calendar as _cal
    from app.services.curve_value_service import CurveValueService
    curve_svc = CurveValueService(db)
    # Exige a TAXA (rate_spread) configurada: sem ela a curva não projeta e fica
    # chapada no valor inicial (0% na mista) — ex: 3 CDBs C6 Prefixado com
    # rate_index=PRE mas spread=None. Nesse caso o ativo NÃO entra na curva e a
    # tela cai para MERCADO (curve_current=None → assetUsesCurve=false no front).
    rate_assets = {
        a.id: a for a in db.query(Asset).filter(
            Asset.id.in_([x["asset_id"] for x in assets_out] or [-1]),
            Asset.rate_index.isnot(None), Asset.application_date.isnot(None),
            Asset.rate_spread.isnot(None), Asset.rate_spread != 0).all()
    }
    for a in assets_out:
        asset = rate_assets.get(a["asset_id"])
        if not asset or not a["months"]:
            continue
        anchor = Decimal(str(a["months"][0]["value"]))
        prev_curve: Optional[float] = None
        for m in a["months"]:
            y, mo = int(m["date"][:4]), int(m["date"][5:7])
            ref_d = date(y, mo, _cal.monthrange(y, mo)[1])
            try:
                c = curve_svc.calculate_curve_value(
                    anchor, asset.application_date, ref_d, asset.rate_index,
                    asset.rate_spread or Decimal("0"), asset.rate_type or RateType.PERCENTAGE)
            except Exception:
                c = None
            cv = float(c) if c else None
            m["curve_value"] = cv
            m["curve_yield_ratio"] = (cv / prev_curve - 1) if (cv and prev_curve) else 0.0
            if cv:
                prev_curve = cv
        cvals = [m["curve_value"] for m in a["months"] if m.get("curve_value")]
        a["curve_current"] = cvals[-1] if cvals else None
        a["curve_accum_pct"] = round((cvals[-1] / cvals[0] - 1) * 100, 2) if len(cvals) >= 2 else None

    assets_out.sort(key=lambda a: -a["current_value"])

    # Reconciliação: rendimento total por ativo por mês + magnitude de fluxos
    # NÃO atribuídos (asset_id NULL) na conta corrente da corretora. Um mês com
    # `unlinked_flow` alto sinaliza que a rentabilidade por ativo pode estar
    # distorcida até esses lançamentos serem vinculados na tela de ajuste.
    from app.models import Transaction
    unlinked_ym: Dict[str, Decimal] = defaultdict(lambda: Decimal("0"))
    urows = (
        db.query(Transaction.date, Transaction.amount_brl)
        .filter(Transaction.account_id == 9, Transaction.asset_id.is_(None),
                Transaction.category_id.in_([CAT_APLICACAO, CAT_RENDIMENTO, CAT_RESGATE]))
        .all()
    )
    for d, amt in urows:
        unlinked_ym[d.strftime("%Y-%m")] += abs(amt or Decimal("0"))

    reconciliation = [
        {
            "date": ym,
            "sum_assets_yield": float(recon_by_ym.get(ym, Decimal("0"))),
            "unlinked_flow": float(unlinked_ym.get(ym, Decimal("0"))),
        }
        for ym in months
    ]

    # Bancos presentes (para o filtro no front)
    banks_present: List[Dict[str, Any]] = []
    seen_banks = set()
    for a in assets_out:
        bid = a.get("bank_id")
        if bid is not None and bid not in seen_banks:
            seen_banks.add(bid)
            banks_present.append({"bank_id": bid, "bank": a.get("bank")})
    banks_present.sort(key=lambda b: b["bank"] or "")

    # ---- Rentabilidade da carteira (TWR) — MESMO cálculo do dashboard, p/ a tela
    # por-ativo exibir no "Total" o número IDÊNTICO ao do dashboard. Reconstrói
    # ratio(m) = Σ rendimento-por-ativo(m) / sum_total_basis(m-1) (exatamente o que
    # get_investment_series faz), por 'all' e por banco. O frontend encadeia p/
    # YTD/12m/total. Reconstruído (não via get_investment_series) p/ não refazer o
    # agregado pesado — usa os yields já calculados + a base do snapshot cache.
    portfolio: Dict[str, Dict[str, Any]] = {}
    _groups: Dict[str, List[int]] = {"all": acc_ids}
    _bb: Dict[int, List[int]] = defaultdict(list)
    for _a in accounts:
        if _a.bank_id:
            _bb[_a.bank_id].append(_a.id)
    for _bid, _ids in _bb.items():
        _groups[str(_bid)] = _ids
    # Base é sempre o patrimônio BRUTO; expõe ratio BRUTO e LÍQUIDO (IR por ativo
    # sobre o ganho) p/ o frontend mostrar as duas colunas sem reaplicar IR. Líquido
    # ≤ bruto por construção (reduz o numerador, mantém a base).
    for _gk, _gids in _groups.items():
        _gset = set(_gids)
        _yld_by_ym: Dict[str, float] = defaultdict(float)
        _yld_net_by_ym: Dict[str, float] = defaultdict(float)
        _val_by_asset_g: Dict[int, Dict[str, float]] = {}
        for _a in assets_out:
            if not (set(_a.get("account_ids", [])) & _gset):
                continue
            _ir = _a.get("ir_rate") or 0.0
            _vbg: Dict[str, float] = {}
            for _m in _a["months"]:
                _y = _m["yield_value"]
                _yld_by_ym[_m["date"]] += _y
                _yld_net_by_ym[_m["date"]] += (_y * (1 - _ir) if (_ir and _y > 0) else _y)
                _vbg[_m["date"]] = _m["value"]
            _val_by_asset_g[_a["asset_id"]] = _vbg
        # Vencimentos: Σ valor(m−1) dos ativos presentes em m−1 e ausentes em m —
        # saem da base do mês da troca (senão diluem o rendimento). Igual ao dashboard.
        _matured_g: Dict[str, float] = defaultdict(float)
        _ams = sorted({ym for vb in _val_by_asset_g.values() for ym in vb})
        for _j in range(1, len(_ams)):
            _p, _c = _ams[_j - 1], _ams[_j]
            for _vbg in _val_by_asset_g.values():
                if _p in _vbg and _c not in _vbg:
                    _matured_g[_c] += _vbg[_p]
        _gcache = _SnapshotCache(db, account_ids=_gids)
        _pseries: List[Dict[str, Any]] = []
        _prev_v: Optional[Decimal] = None
        for _d in _gcache.distinct_dates:
            _ym = _d.strftime("%Y-%m")
            if _ym >= cur_ym:
                continue
            _v = _gcache.sum_total_basis(_d, marking, TAX_GROSS)  # base sempre bruta
            _base = 0.0 if (_prev_v is None or _prev_v == 0) else (float(_prev_v) - _matured_g.get(_ym, 0.0))
            _ratio = 0.0 if not _base else _yld_by_ym.get(_ym, 0.0) / _base
            _ratio_net = 0.0 if not _base else _yld_net_by_ym.get(_ym, 0.0) / _base
            _pseries.append({"date": _ym, "yield_ratio": _ratio, "yield_ratio_net": _ratio_net})
            _prev_v = _v
        portfolio[_gk] = {"months": _pseries}

    return {
        "assets": assets_out, "months": months,
        "reconciliation": reconciliation, "banks": banks_present,
        "portfolio": portfolio,
        "marking": marking, "tax": tax,
    }


def evaluate_goal_progress(
    db: Session, goal: InvestmentGoal,
    cache: Optional[_SnapshotCache] = None,
    overview: Optional[Dict[str, Any]] = None,
    contributions: Optional[List[Dict[str, Any]]] = None,
    allocation: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Calcula progresso atual de uma meta.

    Aceita cache/overview/contributions/allocation já calculados para avaliar
    várias metas sem recomputar (evita N caches para N metas).
    """
    cache = cache or _SnapshotCache(db)
    if overview is None:
        overview = get_portfolio_overview(db, cache=cache)
    if goal.type == GoalType.PORTFOLIO_TOTAL:
        current = Decimal(str(overview["total_value"]))
        target = goal.target_value or Decimal("0")
        progress = float(_safe_div(current, target) * 100) if target > 0 else 0
        return {"current": float(current), "progress_pct": progress}

    if goal.type == GoalType.MONTHLY_CONTRIBUTION:
        # Pegar último mês com aporte
        contribs = contributions if contributions is not None else get_monthly_contributions(db, cache=cache)
        if contribs:
            last = contribs[-1]
            current = Decimal(str(last["contribution"] or 0))
            target = goal.target_value or Decimal("0")
            progress = float(_safe_div(current, target) * 100) if target > 0 else 0
            return {"current": float(current), "progress_pct": progress}
        return {"current": 0.0, "progress_pct": 0.0}

    if goal.type == GoalType.MIN_YIELD:
        target = goal.target_value or Decimal("0")
        current = Decimal(str(overview.get("yield_pct") or 0))
        progress = float(_safe_div(current, target) * 100) if target > 0 else 0
        return {"current": float(current), "progress_pct": progress}

    if goal.type == GoalType.ALLOCATION_BY_CLASS:
        if not goal.target_class_id:
            return {"current": 0.0, "progress_pct": 0.0}
        alloc = allocation if allocation is not None else get_allocation(db, group_by="class", cache=cache)
        cls = db.query(AssetClass).filter(AssetClass.id == goal.target_class_id).first()
        if not cls:
            return {"current": 0.0, "progress_pct": 0.0}
        for a in alloc:
            if a["key"] == cls.code.value:
                current = Decimal(str(a["allocation_pct"]))
                target = goal.target_value or Decimal("0")
                progress = float(_safe_div(current, target) * 100) if target > 0 else 0
                return {"current": float(current), "progress_pct": progress}
        return {"current": 0.0, "progress_pct": 0.0}

    return {"current": 0.0, "progress_pct": 0.0}


# ============================================================
# Renda Fixa — visão de preço de compra / valor na curva
# ============================================================
# Títulos de RF (CDB, NTN-B, debênture, CRI/CRA, LCA...) carregados até o
# vencimento rendem a taxa contratada. Para esses, faz mais sentido ver o quanto
# estão rendendo (sobre o preço de compra / na curva) do que só o preço de
# mercado, que oscila com a marcação.

_RF_CLASSES = ("inflacao", "pre_fixado", "pos_fixado", "renda_fixa")
_BOND_RE = None  # compilado sob demanda


def _is_rf_bond(name: str) -> bool:
    """Heurística: é um TÍTULO de renda fixa (não um fundo RF)."""
    import re as _re
    if not name:
        return False
    up = name.upper()
    # fundos: contêm FI/FIC/FIF/FEEDER/FIM/FIRF/FIDC...
    if _re.search(r"\b(FIC|FIF|FIDC|FEEDER|FIRF|FIM|FUNDO)\b", up) or up.endswith(" FII"):
        # exceção: nomes de título que contenham "FI" por acaso — raro
        if not _re.search(r"\b(CDB|NTN|LTN|LFT|DEB|CRI|CRA|LCA|LCI|TESOURO)\b", up):
            return False
    return bool(_re.search(r"\b(CDB|NTN|LTN|LFT|DEB|DEBENTURE|CRI|CRA|LCA|LCI|TESOURO|COMODIDADE)\b", up))


def get_fixed_income_view(db: Session, reference_date: Optional[date] = None) -> List[Dict[str, Any]]:
    """Por título de RF: preço de compra (aplicado), valor de mercado, valor na
    curva (taxa contratada) e rendimento desde a compra.

    - aplicado = value_invested da última posição (capital), senão 1º valor observado
    - mercado  = valor da última posição (marcação)
    - curva    = CurveValueService(aplicado, data_aplicação, ref, taxa) quando há taxa
    - rendimento = mercado − aplicado + cupons; % sobre o aplicado
    - premio_mercado = mercado/curva − 1 (quanto o mercado foge da curva)
    """
    from app.services.curve_value_service import CurveValueService
    from app.models.investment import RateType

    acc_ids = [a.id for a in db.query(BankAccount).filter(
        BankAccount.account_type == "INVESTMENT", BankAccount.is_active == True)]  # noqa: E712
    if not acc_ids:
        return []

    rows = (
        db.query(
            Asset.id, Asset.name, InvestmentSnapshot.snapshot_date,
            InvestmentPosition.value, InvestmentPosition.value_invested,
        )
        .join(InvestmentPosition, InvestmentPosition.asset_id == Asset.id)
        .join(InvestmentSnapshot, InvestmentSnapshot.id == InvestmentPosition.snapshot_id)
        .join(AssetClass, AssetClass.id == Asset.asset_class_id)
        .filter(InvestmentSnapshot.account_id.in_(acc_ids),
                InvestmentPosition.value > 0)
        .order_by(Asset.id, InvestmentSnapshot.snapshot_date)
        .all()
    )
    # agrupar por asset
    by_asset: Dict[int, List] = defaultdict(list)
    for r in rows:
        by_asset[r[0]].append(r)

    # só classes de RF
    rf_asset_ids = {
        a.id for a in db.query(Asset).join(AssetClass).filter(
            AssetClass.code.in_([AssetClassCode(c) for c in _RF_CLASSES]))
    }

    flows = _asset_flows_by_month(db)
    svc = CurveValueService(db)
    ref = reference_date or date.today()

    out: List[Dict[str, Any]] = []
    for aid, recs in by_asset.items():
        if aid not in rf_asset_ids:
            continue
        asset = db.get(Asset, aid)
        if not asset or not _is_rf_bond(asset.name):
            continue
        first, last = recs[0], recs[-1]
        invested = float(last[4]) if last[4] else float(first[3])
        market = float(last[3])
        cupom = float(sum((m["cupom"] for m in flows.get(aid, {}).values()), Decimal("0")))
        rend = market - invested + cupom
        rend_pct = (rend / invested * 100) if invested else 0.0

        curve = None
        if asset.rate_index and asset.application_date and last[4]:
            c = svc.calculate_curve_value(
                value_invested=Decimal(str(last[4])),
                application_date=asset.application_date,
                reference_date=ref,
                rate_index=asset.rate_index,
                rate_spread=asset.rate_spread or Decimal("0"),
                rate_type=asset.rate_type or RateType.PERCENTAGE,
            )
            curve = float(c) if c else None

        out.append({
            "asset_id": aid,
            "asset_name": asset.name,
            "contracted_rate": format_contracted_rate(asset),
            "application_date": asset.application_date.isoformat() if asset.application_date else None,
            "maturity_date": asset.maturity_date.isoformat() if asset.maturity_date else None,
            "invested": round(invested, 2),
            "market_value": round(market, 2),
            "curve_value": round(curve, 2) if curve is not None else None,
            "coupons": round(cupom, 2),
            "yield_value": round(rend, 2),
            "yield_pct": round(rend_pct, 2),
            "market_vs_curve_pct": round((market / curve - 1) * 100, 2) if curve else None,
        })

    out.sort(key=lambda x: -x["market_value"])
    return out
