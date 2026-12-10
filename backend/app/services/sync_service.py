"""
Orquestração da sincronização Open Finance (Pluggy).

Para cada ExternalConnection ativa: força a atualização do item no Pluggy, puxa
contas/cartões/investimentos, ingere reusando o pipeline (ImportService.ingest_rows
com needs_review / InvestmentImportService.save_snapshot) e faz cross-check do saldo
contra o balance informado pelo Pluggy. Nada confirma saldo sozinho — os lotes entram
"segurados" (needs_review) e o usuário aprova depois. Grava um SyncRun e dispara e-mail.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.models import BankAccount
from app.models.external_connection import (
    ExternalConnection, SyncRun, SyncTrigger, SyncRunStatus, ConnectionKind,
)
from app.services.pluggy_client import PluggyClient, PluggyError
from app.services.pluggy_adapter import (
    PluggyTransactionAdapter, PluggyInvestmentAdapter, extract_card_due_date,
    PLUGGY_COLUMN_MAPPING,
)
from app.services.import_service import ImportService
from app.services.investment_import_service import InvestmentImportService
from app.services.email_service import EmailService

logger = logging.getLogger("sync")

ITEM_UPDATE_TIMEOUT_S = 120
ITEM_POLL_INTERVAL_S = 4
_TERMINAL_STATUSES = {"UPDATED", "LOGIN_ERROR", "WAITING_USER_INPUT", "OUTDATED", "ERROR"}


class SyncService:
    def __init__(self, db: Session, client: Optional[PluggyClient] = None):
        self.db = db
        self.client = client or PluggyClient()

    async def run(
        self,
        trigger: SyncTrigger = SyncTrigger.MANUAL,
        connection_ids: Optional[List[int]] = None,
        send_email: bool = True,
    ) -> Dict[str, Any]:
        """Executa a sincronização e retorna o resumo (também persistido no SyncRun)."""
        run = SyncRun(trigger=trigger, status=SyncRunStatus.RUNNING, started_at=datetime.utcnow())
        self.db.add(run)
        self.db.commit()

        results: List[Dict[str, Any]] = []
        reconsent: List[Dict[str, Any]] = []
        errors: List[str] = []

        try:
            q = self.db.query(ExternalConnection).filter(ExternalConnection.is_active == True)  # noqa: E712
            if connection_ids:
                q = q.filter(ExternalConnection.id.in_(connection_ids))
            connections = q.all()

            if not connections:
                logger.info("Sync: nenhuma conexão ativa.")

            # Agrupa por item (1 refresh por item)
            by_item: Dict[str, List[ExternalConnection]] = {}
            for c in connections:
                by_item.setdefault(c.pluggy_item_id, []).append(c)

            await self.client.authenticate()

            for item_id, conns in by_item.items():
                try:
                    item = await self._refresh_and_wait(item_id)
                except PluggyError as e:
                    errors.append(f"item {item_id}: {e}")
                    for c in conns:
                        c.last_status = "error"
                    continue

                status = (item or {}).get("status")
                if status != "UPDATED":
                    # Precisa reconsentir (MFA/senha) ou erro de login
                    for c in conns:
                        c.last_status = "login_error"
                    reconsent.append({"item_id": item_id, "status": status})
                    logger.warning("Item %s não atualizou (status=%s) — precisa reconsentir", item_id, status)
                    continue

                # Contas do item (p/ cross-check e localizar a conta do cartão/corrente)
                try:
                    pluggy_accounts = await self.client.list_accounts(item_id)
                except PluggyError as e:
                    errors.append(f"accounts item {item_id}: {e}")
                    pluggy_accounts = []
                acc_by_id = {a.get("id"): a for a in pluggy_accounts}

                invest_cache: Optional[List[Dict[str, Any]]] = None

                for c in conns:
                    try:
                        if c.kind == ConnectionKind.INVESTMENT:
                            if invest_cache is None:
                                invest_cache = await self.client.list_investments(item_id)
                            results.append(await self._sync_investment(c, invest_cache))
                        else:
                            pacct = acc_by_id.get(c.pluggy_account_id)
                            results.append(await self._sync_transactions(c, pacct))
                        c.last_synced_at = datetime.utcnow()
                    except Exception as e:  # uma conexão com erro não derruba as outras
                        logger.exception("Erro na conexão %s", c.id)
                        c.last_status = "error"
                        errors.append(f"conexão {c.id}: {e}")
                        results.append({
                            "connection_id": c.id, "account_id": c.account_id,
                            "kind": c.kind.value, "error": str(e),
                        })

            self.db.commit()

            # Status geral
            has_divergence = any(r.get("divergence") for r in results)
            if errors or reconsent:
                overall = SyncRunStatus.PARTIAL if results else SyncRunStatus.FAILED
            elif has_divergence:
                overall = SyncRunStatus.DIVERGENCE
            else:
                overall = SyncRunStatus.OK

            summary = {
                "results": results,
                "reconsent": reconsent,
                "errors": errors,
                "status": overall.value,
            }
            run.status = overall
            run.finished_at = datetime.utcnow()
            run.summary_json = json.dumps(summary, default=str)
            self.db.commit()

            if send_email:
                run.email_sent = self._send_summary_email(overall, summary)
                self.db.commit()

            summary["sync_run_id"] = run.id
            return summary

        except Exception as e:
            logger.exception("Sync falhou")
            self.db.rollback()
            run = self.db.query(SyncRun).filter(SyncRun.id == run.id).first()
            if run:
                run.status = SyncRunStatus.FAILED
                run.finished_at = datetime.utcnow()
                run.error_message = str(e)[:500]
                self.db.commit()
            raise

    # ------------------------------------------------------------------ helpers
    async def _refresh_and_wait(self, item_id: str) -> Dict[str, Any]:
        """Força atualização do item e aguarda sair de UPDATING.

        Se o Pluggy barrar o refresh por frequência (409 — updates permitidos a cada
        ~1h), seguimos com os dados já disponíveis em vez de falhar. No cron semanal
        isso não ocorre; protege execuções manuais em sequência."""
        # O refresh é "best effort": alguns itens não aceitam atualização via API
        # (ex.: MeuPluggy — atualizado no meu.pluggy.ai; retorna 400) ou barram por
        # frequência (409). Em qualquer falha de refresh, seguimos com os dados já
        # disponíveis; o status real é validado pelo get_item abaixo.
        try:
            await self.client.refresh_item(item_id)
        except PluggyError as e:
            logger.info("Refresh do item %s não aplicado (%s); usando dados atuais.", item_id, str(e)[:120])
        waited = 0
        item = await self.client.get_item(item_id)
        while item.get("status") not in _TERMINAL_STATUSES and waited < ITEM_UPDATE_TIMEOUT_S:
            await asyncio.sleep(ITEM_POLL_INTERVAL_S)
            waited += ITEM_POLL_INTERVAL_S
            item = await self.client.get_item(item_id)
        return item

    async def _sync_transactions(self, conn: ExternalConnection, pacct: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        account = self.db.query(BankAccount).filter(BankAccount.id == conn.account_id).first()
        if not account:
            raise ValueError(f"conta interna {conn.account_id} não encontrada")
        if not pacct:
            raise ValueError(f"conta Pluggy {conn.pluggy_account_id} não veio no item")

        # O /v2/transactions não filtra por data; puxamos tudo e aplicamos o marco
        # (last_cursor_date): só ingere transações A PARTIR dele, excluindo o período
        # já coberto por carga de arquivo (que não tem pluggy_transaction_id e escapa
        # do dedup fuzzy). O marco é fixo; nas sincronizações seguintes o dedup por
        # pluggy_transaction_id cuida da sobreposição do período pós-marco.
        txns = await self.client.list_transactions(conn.pluggy_account_id)
        total_fetched = len(txns)
        # Ingerir só lançamentos CONFIRMADOS (status POSTED). Os PENDING são provisórios:
        # o banco revisa/consolida depois com NOVO id (ex.: 2 boletos provisórios viram 1
        # confirmado), e como o id muda o dedup não pega → vira lançamento fantasma e o
        # saldo fica errado. Só POSTED é estável.
        pending_excluded = sum(1 for t in txns if str(t.get("status") or "").upper() == "PENDING")
        if pending_excluded:
            txns = [t for t in txns if str(t.get("status") or "").upper() != "PENDING"]
        # Excluir transações FUTURAS (data > hoje): bancos como o Itaú compartilham
        # Pix agendado e débitos automáticos programados como transações com data
        # futura — ainda não aconteceram e não compõem o saldo atual. Mesmo princípio
        # dos "lançamentos futuros" dos arquivos Itaú.
        today_iso = date.today().isoformat()
        future = [t for t in txns if str(t.get("date") or "")[:10] > today_iso]
        if future:
            txns = [t for t in txns if str(t.get("date") or "")[:10] <= today_iso]
        cutoff = conn.last_cursor_date
        if cutoff:
            iso = cutoff.isoformat()
            txns = [t for t in txns if str(t.get("date") or "")[:10] >= iso]

        cpd = None
        if conn.kind == ConnectionKind.CREDIT_CARD:
            due = extract_card_due_date(pacct)
            if due:
                try:
                    cpd = date.fromisoformat(due)
                except ValueError:
                    cpd = None

        # Convenção de sinal: default inverte p/ cartão (Open Finance traz compra
        # positiva), não inverte p/ conta corrente. Override explícito via invert_amount.
        invert = conn.invert_amount if conn.invert_amount is not None else (conn.kind == ConnectionKind.CREDIT_CARD)
        rows = PluggyTransactionAdapter(invert_sign=invert).build_rows(txns)
        svc = ImportService(self.db)
        before_balance = account.current_balance
        res = await svc.ingest_rows(
            rows, PLUGGY_COLUMN_MAPPING, account.id,
            filename=f"pluggy:{conn.pluggy_item_id}/{conn.pluggy_account_id} {date.today().isoformat()}",
            needs_review=True, update_balance=False, card_payment_date_override=cpd,
        )

        # Cross-check de saldo: saldo projetado (atual + novas) vs balance do Pluggy
        new_sum = self._batch_sum(res.batch_id)
        projected = (before_balance or Decimal("0")) + new_sum
        pluggy_balance = self._as_decimal(pacct.get("balance"))
        diff = (pluggy_balance - projected) if pluggy_balance is not None else None
        divergence = bool(diff is not None and abs(diff) >= Decimal("0.01"))

        # Marco fixo: NÃO auto-avança (seria "só o último dia" na próxima vez e
        # perderia lançamentos; o dedup por pluggy_transaction_id já evita repetição).
        conn.last_status = "divergence" if divergence else "ok"

        return {
            "connection_id": conn.id,
            "account_id": account.id,
            "account_name": account.name,
            "kind": conn.kind.value,
            "batch_id": res.batch_id,
            "fetched": total_fetched,
            "pending_excluded": pending_excluded,
            "future_excluded": len(future),
            "cutoff": cutoff.isoformat() if cutoff else None,
            "new": res.imported_count,
            "duplicates": res.duplicate_count,
            "errors": res.error_count,
            "pluggy_balance": str(pluggy_balance) if pluggy_balance is not None else None,
            "projected_balance": str(projected),
            "diff": str(diff) if diff is not None else None,
            "divergence": divergence,
            "needs_review": True,
        }

    async def _sync_investment(self, conn: ExternalConnection, invs: List[Dict[str, Any]]) -> Dict[str, Any]:
        account = self.db.query(BankAccount).filter(BankAccount.id == conn.account_id).first()
        if not account:
            raise ValueError(f"conta interna {conn.account_id} não encontrada")
        data = PluggyInvestmentAdapter().build_snapshot(invs, date.today())
        isvc = InvestmentImportService(self.db)
        r = isvc.save_snapshot(data, account.id, filename=f"pluggy:{conn.pluggy_item_id}/invest {date.today().isoformat()}")
        conn.last_cursor_date = date.today()
        conn.last_status = "ok"
        return {
            "connection_id": conn.id,
            "account_id": account.id,
            "account_name": account.name,
            "kind": conn.kind.value,
            "snapshot_id": r.get("snapshot_id"),
            "total_value": r.get("total_value"),
            "positions": r.get("positions_count"),
            "replaced": r.get("replaced"),
            "divergence": False,
        }

    def _batch_sum(self, batch_id: int) -> Decimal:
        from app.models import Transaction
        total = Decimal("0")
        for (amt,) in self.db.query(Transaction.original_amount).filter(Transaction.import_batch_id == batch_id).all():
            total += (amt or Decimal("0"))
        return total

    @staticmethod
    def _as_decimal(v: Any) -> Optional[Decimal]:
        if v is None:
            return None
        try:
            return Decimal(str(v))
        except Exception:
            return None

    # -------------------------------------------------------------------- email
    def _send_summary_email(self, status: SyncRunStatus, summary: Dict[str, Any]) -> bool:
        email = EmailService()
        if not email.is_configured():
            return False
        subject_map = {
            SyncRunStatus.OK: "✅ Sync Open Finance OK",
            SyncRunStatus.DIVERGENCE: "⚠️ Sync com divergências de saldo",
            SyncRunStatus.PARTIAL: "⚠️ Sync parcial (alguma conexão falhou)",
            SyncRunStatus.FAILED: "⛔ Sync falhou",
        }
        subject = subject_map.get(status, "Sync Open Finance")
        html = self._build_email_html(status, summary)
        return email.send(subject, html)

    @staticmethod
    def _build_email_html(status: SyncRunStatus, summary: Dict[str, Any]) -> str:
        rows_html = []
        for r in summary.get("results", []):
            if "error" in r:
                rows_html.append(
                    f"<tr><td>{r.get('account_name') or r.get('account_id')}</td>"
                    f"<td colspan='4' style='color:#b91c1c'>Erro: {r['error']}</td></tr>"
                )
            elif r.get("kind") == "investment":
                rows_html.append(
                    f"<tr><td>{r.get('account_name')}</td><td>Investimento</td>"
                    f"<td colspan='2'>{r.get('positions')} posições — total R$ {r.get('total_value')}</td>"
                    f"<td>{'atualizado' if r.get('replaced') else 'novo'}</td></tr>"
                )
            else:
                flag = "⚠️ DIVERGÊNCIA" if r.get("divergence") else "ok"
                color = "#b45309" if r.get("divergence") else "#166534"
                rows_html.append(
                    f"<tr><td>{r.get('account_name')}</td><td>{r.get('kind')}</td>"
                    f"<td>{r.get('new')} novas / {r.get('duplicates')} dup</td>"
                    f"<td>Pluggy {r.get('pluggy_balance')} vs projetado {r.get('projected_balance')}</td>"
                    f"<td style='color:{color}'>{flag}</td></tr>"
                )
        reconsent = summary.get("reconsent", [])
        reconsent_html = ""
        if reconsent:
            items = "".join(f"<li>item {x['item_id']} (status {x['status']})</li>" for x in reconsent)
            reconsent_html = f"<h3 style='color:#b91c1c'>Reconsentir necessário</h3><ul>{items}</ul>"
        errors = summary.get("errors", [])
        errors_html = ""
        if errors:
            items = "".join(f"<li>{e}</li>" for e in errors)
            errors_html = f"<h3 style='color:#b91c1c'>Erros</h3><ul>{items}</ul>"
        return f"""
        <div style="font-family:system-ui,Arial,sans-serif;max-width:700px">
          <h2>Sincronização Open Finance — {status.value}</h2>
          <p>Os lotes entraram <b>para revisão</b> (saldo não confirmado automaticamente).
          Aprove na tela de importação.</p>
          <table border="0" cellpadding="8" style="border-collapse:collapse;width:100%">
            <thead><tr style="background:#f1f5f9;text-align:left">
              <th>Conta</th><th>Tipo</th><th>Lançamentos</th><th>Saldo</th><th>Status</th>
            </tr></thead>
            <tbody>{''.join(rows_html) or '<tr><td colspan=5>Sem conexões</td></tr>'}</tbody>
          </table>
          {reconsent_html}
          {errors_html}
        </div>
        """
