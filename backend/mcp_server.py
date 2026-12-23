"""Servidor MCP (Model Context Protocol) da Gestão de Contas.

Expõe um conjunto CURADO de tools de LEITURA para acessar o sistema via chat
(Claude / ChatGPT). NÃO expõe o banco cru nem os endpoints REST — cada tool é uma
função explícita, bem descrita, que reusa a lógica de negócio já validada.

Fase atual: SOMENTE LEITURA, acesso de UM usuário (você). A camada de escopo
(`_scope_*`) já está estruturada como ponto de extensão para, no futuro, limitar
o que cada pessoa vê por conta/categoria/valor (ver `mcp_grants` no plano).

Como rodar:
    python mcp_server.py            # stdio (teste local no Claude Desktop)
    python mcp_server.py http       # Streamable HTTP (remoto) — porta MCP_PORT (8001)

⚠️ DEPLOY = SERVIÇO SEPARADO. O fastmcp 4.x exige Starlette novo, incompatível com
o fastapi==0.109 do app principal — por isso NÃO montar no mesmo serviço. No Render:
2º serviço, mesmo repo, requirements-mcp.txt, start command `python mcp_server.py http`.
Este módulo importa só app.database/app.models/app.services (sem FastAPI), então
roda no seu próprio ambiente sem conflito.

Autenticação: hoje trava por token (`MCP_TOKEN`) p/ teste privado. Os conectores do
Claude.ai/ChatGPT esperam OAuth — próximo passo antes de abrir a terceiros.
"""
from __future__ import annotations

import logging
import os
from datetime import date
from decimal import Decimal
from typing import Any, Dict, List, Optional

logger = logging.getLogger("mcp")

from sqlalchemy import func, or_
from sqlalchemy.orm import joinedload

from app.database import SessionLocal
from app.models.transaction import Transaction
from app.models.category import Category, CategoryType
from app.models.account import BankAccount
from app.models.bank import Bank
from app.services import investment_analysis as analysis

try:
    from fastmcp import FastMCP
except ImportError as e:  # pragma: no cover
    raise SystemExit(
        "fastmcp não instalado. Rode: pip install fastmcp  (e adicione ao requirements.txt)"
    ) from e


# ============================================================
# Autenticação / Escopo  (hoje: único usuário = acesso total)
# ============================================================
# TODO (próxima fase): resolver o `principal` do token OAuth e ler as concessões
# de uma tabela `mcp_grants(principal, escopo_tipo, escopo_valor)`. Enquanto isso,
# estas funções retornam "acesso total" (None) — mas TODA query já passa por elas,
# então quando os grants entrarem, o controle por conta/categoria "pega" sozinho.

def _principal() -> str:
    """Identidade de quem chamou — do `sub`/email do token OAuth (WorkOS AuthKit).

    Sem OAuth ativo (stdio/dev) cai no MCP_PRINCIPAL (default 'pseixas')."""
    try:
        from fastmcp.server.dependencies import get_access_token
        tok = get_access_token()
        if tok and getattr(tok, "claims", None):
            return tok.claims.get("sub") or tok.claims.get("email") or os.getenv("MCP_PRINCIPAL", "pseixas")
    except Exception:
        pass
    return os.getenv("MCP_PRINCIPAL", "pseixas")


def _scope_account_ids(principal: str) -> Optional[List[int]]:
    """IDs de conta que o principal pode ver. None = todas (sem restrição)."""
    return None


def _scope_category_names(principal: str) -> Optional[List[str]]:
    """Nomes de categoria que o principal pode ver. None = todas."""
    return None


def _apply_scope(query, principal: str):
    """Aplica o escopo do principal a uma query de Transaction."""
    accts = _scope_account_ids(principal)
    if accts is not None:
        query = query.filter(Transaction.account_id.in_(accts or [-1]))
    cats = _scope_category_names(principal)
    if cats is not None:
        query = query.join(Category, Transaction.category_id == Category.id, isouter=True)
        query = query.filter(Category.name.in_(cats or ["__none__"]))
    return query


# ============================================================
# Helpers de período e serialização
# ============================================================

def _period(mes_inicio: Optional[str], mes_fim: Optional[str], db) -> tuple[date, date]:
    """Converte 'YYYY-MM' em (primeiro dia do mês início, último dia do mês fim).

    Se nada for informado, usa o último mês com lançamentos. Se só um for dado,
    usa-o como início e fim.
    """
    def _last_month() -> str:
        d = db.query(func.max(Transaction.date)).scalar()
        d = d or date.today()
        return d.strftime("%Y-%m")

    ini = mes_inicio or mes_fim or _last_month()
    fim = mes_fim or mes_inicio or ini
    y0, m0 = int(ini[:4]), int(ini[5:7])
    y1, m1 = int(fim[:4]), int(fim[5:7])
    import calendar
    return date(y0, m0, 1), date(y1, m1, calendar.monthrange(y1, m1)[1])


def _f(v) -> float:
    return float(v) if v is not None else 0.0


# Categorias de FLUXO DE INVESTIMENTO (aporte/resgate/rendimento/juros) — NÃO são
# gasto/receita de consumo; excluídas de 'despesa'/'receita' (veja em 'todos').
_INVEST_CATS = [c for c in (getattr(analysis, n, None) for n in
                ("CAT_APLICACAO", "CAT_RESGATE", "CAT_RENDIMENTO", "CAT_JUROS")) if c is not None]


def _filter_tipo(q, tipo: str):
    """Aplica o filtro de tipo. 'despesa' = saídas (amount<0); 'receita' = entradas;
    ambos EXCLUEM transferências e fluxos de investimento. 'todos' = tudo. Requer
    Category já (outer)joinada na query."""
    if tipo == "despesa":
        q = q.filter(Transaction.amount_brl < 0)
    elif tipo == "receita":
        q = q.filter(Transaction.amount_brl > 0)
    if tipo in ("despesa", "receita"):
        q = q.filter(or_(Category.type != CategoryType.TRANSFER, Transaction.category_id.is_(None)))
        if _INVEST_CATS:
            q = q.filter(or_(Transaction.category_id.notin_(_INVEST_CATS),
                             Transaction.category_id.is_(None)))
    return q


# ============================================================
# DESPESAS  (leitura)
# ============================================================

def _despesas_por_categoria(mes_inicio=None, mes_fim=None, banco=None, tipo="despesa") -> Dict[str, Any]:
    db = SessionLocal()
    try:
        d0, d1 = _period(mes_inicio, mes_fim, db)
        q = (
            db.query(Category.name, Category.type, func.sum(Transaction.amount_brl).label("total"),
                     func.count(Transaction.id).label("n"))
            .outerjoin(Category, Transaction.category_id == Category.id)
            .filter(Transaction.date >= d0, Transaction.date <= d1)
        )
        q = _filter_tipo(q, tipo)
        if banco:
            q = (q.join(BankAccount, Transaction.account_id == BankAccount.id)
                   .join(Bank, BankAccount.bank_id == Bank.id)
                   .filter(Bank.name.ilike(f"%{banco}%")))
        q = _apply_scope(q, _principal())
        rows = q.group_by(Category.name, Category.type).all()
        cats = [
            {"categoria": r[0] or "(sem categoria)", "tipo": (r[1].value if r[1] else None),
             "total": round(abs(_f(r[2])), 2), "lancamentos": r[3]}
            for r in rows
        ]
        cats.sort(key=lambda x: -x["total"])
        return {"periodo": f"{d0:%Y-%m} a {d1:%Y-%m}", "banco": banco, "tipo": tipo,
                "total": round(sum(c["total"] for c in cats), 2), "categorias": cats}
    finally:
        db.close()


def _despesas_por_banco(mes_inicio=None, mes_fim=None, tipo="despesa") -> Dict[str, Any]:
    db = SessionLocal()
    try:
        d0, d1 = _period(mes_inicio, mes_fim, db)
        q = (
            db.query(Bank.name, BankAccount.name, func.sum(Transaction.amount_brl).label("total"),
                     func.count(Transaction.id).label("n"))
            .join(BankAccount, Transaction.account_id == BankAccount.id)
            .join(Bank, BankAccount.bank_id == Bank.id)
            .outerjoin(Category, Transaction.category_id == Category.id)
            .filter(Transaction.date >= d0, Transaction.date <= d1)
        )
        q = _filter_tipo(q, tipo)
        q = _apply_scope(q, _principal())
        rows = q.group_by(Bank.name, BankAccount.name).all()
        contas = [
            {"banco": r[0], "conta": r[1], "total": round(abs(_f(r[2])), 2), "lancamentos": r[3]}
            for r in rows
        ]
        contas.sort(key=lambda x: -x["total"])
        return {"periodo": f"{d0:%Y-%m} a {d1:%Y-%m}", "tipo": tipo,
                "total": round(sum(c["total"] for c in contas), 2), "contas": contas}
    finally:
        db.close()


def _lancamentos(mes_inicio=None, mes_fim=None, categoria=None, banco=None, conta=None,
                 texto=None, tipo="todos", limite=100) -> Dict[str, Any]:
    db = SessionLocal()
    try:
        d0, d1 = _period(mes_inicio, mes_fim, db)
        q = (
            db.query(Transaction)
            .options(joinedload(Transaction.category), joinedload(Transaction.account).joinedload(BankAccount.bank))
            .filter(Transaction.date >= d0, Transaction.date <= d1)
        )
        q = q.outerjoin(Category, Transaction.category_id == Category.id)
        q = _filter_tipo(q, tipo)
        if texto:
            q = q.filter(Transaction.description.ilike(f"%{texto}%"))
        if categoria:
            q = q.filter(Category.name.ilike(f"%{categoria}%"))
        if banco or conta:
            q = q.join(BankAccount, Transaction.account_id == BankAccount.id)
            if conta:
                q = q.filter(BankAccount.name.ilike(f"%{conta}%"))
            if banco:
                q = q.join(Bank, BankAccount.bank_id == Bank.id).filter(Bank.name.ilike(f"%{banco}%"))
        q = _apply_scope(q, _principal())
        total = q.count()
        rows = q.order_by(Transaction.date.desc(), Transaction.id.desc()).limit(min(limite, 500)).all()
        items = []
        for t in rows:
            parcela = (f"{t.installment_number}/{t.installment_total}"
                       if t.installment_number and t.installment_total else None)
            items.append({
                "id": t.id,
                "data": t.date.isoformat(),
                "descricao": t.description,
                "valor_brl": _f(t.amount_brl),
                "moeda_original": t.original_currency.value if t.original_currency else "BRL",
                "valor_original": _f(t.original_amount),
                "categoria": t.category.name if t.category else None,
                "banco": t.account.bank.name if t.account and t.account.bank else None,
                "conta": t.account.name if t.account else None,
                "parcela": parcela,
                "data_fatura": t.card_payment_date.isoformat() if t.card_payment_date else None,
                "validado": t.is_validated,
            })
        return {"periodo": f"{d0:%Y-%m} a {d1:%Y-%m}", "filtros": {
                    "categoria": categoria, "banco": banco, "conta": conta, "texto": texto, "tipo": tipo},
                "total_encontrado": total, "retornados": len(items), "lancamentos": items}
    finally:
        db.close()


def _categorias() -> List[Dict[str, Any]]:
    db = SessionLocal()
    try:
        rows = db.query(Category).filter(Category.is_active == True).order_by(Category.type, Category.name).all()  # noqa: E712
        return [{"id": c.id, "nome": c.name, "tipo": c.type.value if c.type else None,
                 "subcategoria_de": c.parent_id} for c in rows]
    finally:
        db.close()


def _contas() -> List[Dict[str, Any]]:
    db = SessionLocal()
    try:
        rows = (db.query(BankAccount).options(joinedload(BankAccount.bank))
                .filter(BankAccount.is_active == True).order_by(BankAccount.name).all())  # noqa: E712
        # Contas de investimento: o saldo real vem do total_value do último snapshot
        # (o current_balance cru fica 0 — o app só faz esse override na camada da API).
        from app.models.investment import InvestmentSnapshot
        inv_bal: Dict[int, Any] = {}
        for a in rows:
            if a.account_type == 'investment':
                snap = (db.query(InvestmentSnapshot)
                        .filter(InvestmentSnapshot.account_id == a.id)
                        .order_by(InvestmentSnapshot.snapshot_date.desc()).first())
                if snap and snap.total_value:
                    inv_bal[a.id] = snap.total_value
        return [{"id": a.id, "nome": a.name, "banco": a.bank.name if a.bank else None,
                 "tipo": a.account_type.value if a.account_type else None,
                 "moeda": a.currency.value if a.currency else "BRL",
                 "saldo_atual": _f(inv_bal.get(a.id, a.current_balance))} for a in rows]
    finally:
        db.close()


# ============================================================
# INVESTIMENTOS  (leitura) — rentabilidade por ativo e carteira
# ============================================================

def _chain(months, key, ano=None) -> float:
    acc = 1.0
    for m in months:
        if ano and m["date"][:4] != str(ano):
            continue
        acc *= (1 + (m.get(key) or 0.0))
    return round((acc - 1) * 100, 2)


def _liquida(bruto_pct: float, ir: float, exempt: bool = False) -> float:
    """Rentabilidade líquida de IR. Imposto só incide sobre GANHO: se o ativo é
    isento ou o retorno é <= 0 (prejuízo/zero), o líquido é igual ao bruto —
    não se desconta imposto de quem não teve lucro."""
    if exempt or ir <= 0 or bruto_pct <= 0:
        return round(bruto_pct, 2)
    return round(bruto_pct * (1 - ir), 2)


def _rentabilidade_por_ativo(banco=None, conta=None, incluir_vencidas=False) -> Dict[str, Any]:
    db = SessionLocal()
    try:
        res = analysis.get_asset_yield_series(db, marking="mixed", tax="gross")
        ano = res["months"][-1][:4] if res["months"] else None
        acc_names = {a["id"]: a["nome"] for a in _contas()}
        out = []
        for a in res["assets"]:
            if a.get("is_closed") and not incluir_vencidas:
                continue
            if banco and (a.get("bank") or "").lower().find(banco.lower()) < 0:
                continue
            if conta:
                names = [acc_names.get(i, "") for i in a.get("account_ids", [])]
                if not any(conta.lower() in n.lower() for n in names):
                    continue
            ir = a.get("ir_rate") or 0.0
            exempt = bool(a.get("ir_exempt"))
            acum = a["yield_accum_pct"]
            ytd = _chain(a["months"], "yield_ratio", ano)
            out.append({
                "ativo": a["asset_name"], "banco": a.get("bank"), "classe": a.get("asset_class"),
                "valor_atual": round(a["current_value"], 2),
                "rentab_acum_bruta_pct": acum,
                "rentab_acum_liquida_pct": _liquida(acum, ir, exempt),
                f"rentab_{ano}_bruta_pct": ytd,
                f"rentab_{ano}_liquida_pct": _liquida(ytd, ir, exempt),
                "ir_rate": ir, "taxa_contratada": a.get("contracted_rate"),
                "vencida": a.get("is_closed", False),
            })
        out.sort(key=lambda x: -x["valor_atual"])
        # Total da carteira (ou do filtro) = TWR do grupo
        carteira = _rentabilidade_carteira(ano=ano, banco=banco)
        return {"ano_referencia": ano, "banco": banco, "conta": conta,
                "total_ativos": len(out), "carteira_twr": carteira, "ativos": out}
    finally:
        db.close()


def _rentabilidade_carteira(ano=None, banco=None) -> Dict[str, Any]:
    db = SessionLocal()
    try:
        res = analysis.get_asset_yield_series(db, marking="mixed", tax="gross")
        if ano is None:
            ano = res["months"][-1][:4] if res["months"] else None
        # escolhe o grupo: banco específico (bank_id) ou 'all'
        grupo = "all"
        if banco:
            for b in res.get("banks", []):
                if banco.lower() in (b.get("bank") or "").lower():
                    grupo = str(b["bank_id"]); break
        months = res.get("portfolio", {}).get(grupo, {}).get("months", [])
        return {
            "ano": ano, "grupo": banco or "todas as carteiras",
            "rentab_ano_bruta_pct": _chain(months, "yield_ratio", ano),
            "rentab_ano_liquida_pct": _chain(months, "yield_ratio_net", ano),
            "rentab_total_bruta_pct": _chain(months, "yield_ratio"),
            "rentab_total_liquida_pct": _chain(months, "yield_ratio_net"),
        }
    finally:
        db.close()


# ============================================================
# Servidor MCP + tools (wrappers finos sobre os helpers acima)
# ============================================================
def _build_auth():
    """OAuth via WorkOS AuthKit quando MCP_AUTHKIT_DOMAIN + MCP_BASE_URL existem.

    O MCP é o Resource Server: valida o token (JWKS do AuthKit) e publica os
    metadados OAuth apontando o AuthKit como Authorization Server (o cliente —
    Claude.ai/ChatGPT — faz o DCR direto no WorkOS). Sem as env vars (stdio/dev),
    roda sem OAuth. Env:
        MCP_AUTHKIT_DOMAIN = https://realistic-ripple-88-staging.authkit.app
        MCP_BASE_URL       = URL pública do serviço MCP (Render), ex .../mcp
        MCP_OAUTH_AUDIENCE = (opcional) valor esperado do claim `aud` do token.

    AUDIENCE: por padrão o AuthKitProvider amarra o `aud` esperado à URL do
    recurso (.../mcp) via Resource Indicators (RFC 8707). Mas o WorkOS AuthKit
    (sem Resource Indicator configurado no dashboard) emite o token com
    `aud` = Client ID da aplicação (ex client_01MAHDGK...). Isso derrubava TODO
    token com "audience mismatch" → 401. Para corrigir sem depender do dashboard,
    passamos um JWTVerifier próprio e setamos o audience esperado via
    MCP_OAUTH_AUDIENCE (= o Client ID do WorkOS). Se a env não for setada, o
    audience fica None e a checagem é pulada (valida só assinatura/issuer).
    """
    domain = os.getenv("MCP_AUTHKIT_DOMAIN")
    base_url = os.getenv("MCP_BASE_URL")
    if domain and base_url:
        from fastmcp.server.auth.providers.workos import AuthKitProvider
        from fastmcp.server.auth.providers.jwt import JWTVerifier
        dom = str(domain).rstrip("/")
        verifier = JWTVerifier(
            jwks_uri=f"{dom}/oauth2/jwks",
            issuer=dom,
            algorithm="RS256",
            audience=os.getenv("MCP_OAUTH_AUDIENCE") or None,
        )
        return AuthKitProvider(
            authkit_domain=domain,
            base_url=base_url,
            token_verifier=verifier,
        )
    return None


def _allowed_principals() -> set:
    """Identidades liberadas (env MCP_ALLOWED_PRINCIPALS, separadas por vírgula).
    Vazio = acesso aberto a qualquer token válido do AuthKit."""
    raw = os.getenv("MCP_ALLOWED_PRINCIPALS", "")
    return {p.strip().lower() for p in raw.split(",") if p.strip()}


def _token_identifiers():
    """(ids, claims): identificadores do token OAuth (email/sub/username + qualquer
    claim que pareça e-mail), em minúsculas, e o dict de claims (p/ log de auditoria)."""
    claims: Dict[str, Any] = {}
    try:
        from fastmcp.server.dependencies import get_access_token
        tok = get_access_token()
        if tok and getattr(tok, "claims", None):
            claims = dict(tok.claims)
    except Exception:
        claims = {}
    ids = set()
    for k in ("email", "sub", "preferred_username", "username"):
        v = claims.get(k)
        if v:
            ids.add(str(v).lower())
    for v in claims.values():
        if isinstance(v, str) and "@" in v:
            ids.add(v.lower())
    return ids, claims


_auth = _build_auth()


def _build_middlewares():
    """Allowlist central: toda chamada de tool loga a identidade (auditoria) e, se
    MCP_ALLOWED_PRINCIPALS estiver setado, bloqueia quem não estiver na lista.
    Devolve um ToolError genérico (mask_error_details esconde erros internos)."""
    try:
        from fastmcp.server.middleware import Middleware
    except Exception:
        return []

    class _AllowlistMiddleware(Middleware):
        async def on_call_tool(self, context, call_next):
            allowed = _allowed_principals()
            ids, claims = _token_identifiers()
            tool = getattr(getattr(context, "message", None), "name", "?")
            logger.warning("MCP tool=%s principal_ids=%s claim_keys=%s",
                           tool, sorted(ids), sorted(claims.keys()))
            if allowed and not (ids & allowed):
                from fastmcp.exceptions import ToolError
                raise ToolError("Acesso não autorizado a este serviço.")
            return await call_next(context)

    return [_AllowlistMiddleware()]


mcp = FastMCP("Gestão de Contas", auth=_auth, mask_error_details=True)
for _mw in _build_middlewares():
    mcp.add_middleware(_mw)


@mcp.tool()
def despesas_por_categoria(mes_inicio: str = None, mes_fim: str = None,
                           banco: str = None, tipo: str = "despesa") -> dict:
    """Relatório de despesas (ou receitas) agrupadas por CATEGORIA no período.

    Args:
        mes_inicio/mes_fim: 'YYYY-MM' (ex: '2026-01'). Vazio = último mês com dados.
        banco: filtra por banco (nome parcial, ex: 'Itaú').
        tipo: 'despesa' (saídas, padrão), 'receita' (entradas) ou 'todos'.
    Retorna o total por categoria e a soma geral.
    """
    return _despesas_por_categoria(mes_inicio, mes_fim, banco, tipo)


@mcp.tool()
def despesas_por_banco(mes_inicio: str = None, mes_fim: str = None, tipo: str = "despesa") -> dict:
    """Relatório de despesas (ou receitas) agrupadas por BANCO/CONTA no período.

    Args: mes_inicio/mes_fim ('YYYY-MM'); tipo: 'despesa'|'receita'|'todos'.
    """
    return _despesas_por_banco(mes_inicio, mes_fim, tipo)


@mcp.tool()
def lancamentos(mes_inicio: str = None, mes_fim: str = None, categoria: str = None,
                banco: str = None, conta: str = None, texto: str = None,
                tipo: str = "todos", limite: int = 100) -> dict:
    """Lista os LANÇAMENTOS individuais (detalhe) com filtros.

    Use para 'descer ao detalhe' de uma categoria/banco/conta. Filtros são
    opcionais e combinam entre si:
        categoria/banco/conta: nome parcial; texto: busca na descrição;
        tipo: 'despesa'|'receita'|'todos'; limite: máx. de linhas (até 500).
    Retorna data, descrição, valor, categoria, banco, conta, parcela.
    """
    return _lancamentos(mes_inicio, mes_fim, categoria, banco, conta, texto, tipo, limite)


@mcp.tool()
def categorias() -> list:
    """Lista as categorias disponíveis (nome, tipo despesa/receita/transfer)."""
    return _categorias()


@mcp.tool()
def contas() -> list:
    """Lista as contas/bancos disponíveis (nome, banco, tipo, moeda, saldo)."""
    return _contas()


@mcp.tool()
def rentabilidade_por_ativo(banco: str = None, conta: str = None,
                            incluir_vencidas: bool = False) -> dict:
    """Rentabilidade por ATIVO de investimento (a tela 'Rentabilidade por Ativo').

    Cada ativo com valor atual, rentabilidade acumulada e do ano, BRUTA e LÍQUIDA.
    Inclui o TWR da carteira (ou do banco filtrado) no campo 'carteira_twr'.
        banco: filtra por banco (ex: 'XP', 'Itaú', 'C6'); conta: por conta;
        incluir_vencidas: inclui posições já vencidas/encerradas (padrão: não).
    """
    return _rentabilidade_por_ativo(banco, conta, incluir_vencidas)


@mcp.tool()
def rentabilidade_carteira(ano: str = None, banco: str = None) -> dict:
    """Rentabilidade (TWR) da CARTEIRA no ano e total, bruta e líquida.

    Args: ano ('2026'); banco (opcional, ex: 'C6'). Mesmo motor do dashboard.
    """
    return _rentabilidade_carteira(ano, banco)


def http_app():
    """App ASGI (Streamable HTTP) com trava por token (interina, até o OAuth).

    Protege com `Authorization: Bearer $MCP_TOKEN` se MCP_TOKEN estiver setado.
    ⚠️ Os conectores do Claude.ai/ChatGPT esperam OAuth — esta trava serve p/ teste
    privado (MCP Inspector / cliente com header). Troque por OAuth antes de abrir
    o acesso a terceiros. Para montar no FastAPI atual, use o lifespan deste app:
        mcp_app = http_app();  app = FastAPI(lifespan=mcp_app.lifespan)
        app.mount("/mcp", mcp_app)
    """
    app = mcp.http_app()
    # Rota de saúde simples (Render / verificação manual) — fora da proteção.
    from starlette.responses import JSONResponse as _JSON
    app.add_route("/healthz", lambda r: _JSON({"status": "ok", "oauth": _auth is not None}), methods=["GET"])
    token = os.getenv("MCP_TOKEN")
    if token and _auth is None:  # só usa o token-gate quando NÃO há OAuth (AuthKit)
        from starlette.middleware.base import BaseHTTPMiddleware
        from starlette.responses import JSONResponse

        class _BearerGuard(BaseHTTPMiddleware):
            async def dispatch(self, request, call_next):
                if request.headers.get("authorization", "") != f"Bearer {token}":
                    return JSONResponse({"error": "unauthorized"}, status_code=401)
                return await call_next(request)

        app.add_middleware(_BearerGuard)
    return app


if __name__ == "__main__":
    import sys
    mode = sys.argv[1] if len(sys.argv) > 1 else "stdio"
    if mode == "http":
        import uvicorn
        # Render injeta a porta em PORT; local usa MCP_PORT (8001).
        port = int(os.getenv("PORT") or os.getenv("MCP_PORT") or "8001")
        uvicorn.run(http_app(), host="0.0.0.0", port=port)
    else:
        mcp.run()  # stdio — teste local (Claude Desktop)
