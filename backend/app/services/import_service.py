"""
Serviço de importação de extratos bancários.

Suporta:
- CSV
- Excel (.xlsx)
- PDF (extração de tabelas)

Inclui:
- Detecção automática de colunas
- Suporte multi-moeda (BRL, USD, EUR)
- Detecção de parcelas
- Regras de cartão de crédito (ajuste de data para mês da fatura)
- Detecção de duplicatas
- Validação de saldo
"""

from typing import Dict, List, Optional, Any, Tuple
from datetime import datetime, date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import logging
import tempfile
import os
import hashlib
import re
import calendar

from fastapi import UploadFile
from sqlalchemy.orm import Session

from app.models import ImportBatch, Transaction, BankAccount, ImportStatus, FileType, CurrencyCode, Category
from app.schemas.import_file import (
    ColumnMapping,
    ImportPreview,
    ImportResult,
    ValidationError,
    DuplicateTransaction
)
from app.services.categorization_service import CategorizationService
from app.services.exchange_service import ExchangeService
from app.services.balance_log_service import log_balance_change

logger = logging.getLogger(__name__)


class ColumnDetector:
    """Detecta automaticamente o mapeamento de colunas."""

    DATE_PATTERNS = [
        r'\d{2}/\d{2}/\d{4}',
        r'\d{4}-\d{2}-\d{2}',
        r'\d{2}-\d{2}-\d{4}',
    ]

    DATE_COLUMN_NAMES = [
        'data', 'date', 'dt', 'data_lancamento', 'data_transacao',
        'dt_lancamento', 'dt_transacao', 'movimento', 'data movimento'
    ]

    DESCRIPTION_COLUMN_NAMES = [
        # 'titulo' antes de 'descricao' porque alguns bancos (C6) usam
        # 'Descrição' como tipo genérico e 'Título' com o detalhe completo.
        'titulo', 'título', 'title',
        'descricao', 'description', 'desc', 'historico', 'lancamento',
        'memo', 'referencia', 'observacao', 'detalhes', 'descrição'
    ]

    AMOUNT_COLUMN_NAMES = [
        'valor', 'value', 'amount', 'quantia', 'montante',
        'debito', 'credito', 'valor_transacao'
    ]

    # Colunas específicas de moeda
    VALOR_BRL_NAMES = ['valor r$', 'valor_r$', 'valor_brl', 'brl', 'reais', 'valor reais', 'r$', 'valor (r$)', 'valor(r$)']
    VALOR_USD_NAMES = ['valor us$', 'valor_us$', 'valor_usd', 'usd', 'dolar', 'dollar', 'valor dolar', 'us$', 'valor (us$)', 'valor(us$)', 'valor (usd)']
    VALOR_EUR_NAMES = ['valor eur', 'valor_eur', 'eur', 'euro', 'valor euro', 'eur$', 'valor (eur)', 'valor(eur)', '€']

    # Colunas separadas de entrada/saída (C6, Nubank, etc.)
    CREDIT_COLUMN_NAMES = [
        'entrada', 'entrada(r$)', 'entrada (r$)', 'entradas',
        'credito', 'crédito', 'creditos', 'créditos',
        'credit', 'credits', 'haver',
        'recebido', 'valor recebido',
    ]

    DEBIT_COLUMN_NAMES = [
        'saida', 'saída', 'saida(r$)', 'saída(r$)', 'saida (r$)', 'saída (r$)', 'saidas', 'saídas',
        'debito', 'débito', 'debitos', 'débitos',
        'debit', 'debits', 'deve',
        'enviado', 'valor enviado',
    ]

    BALANCE_COLUMN_NAMES = [
        'saldo', 'balance', 'saldo_final', 'saldo_apos',
        'saldo_disponivel', 'saldo_conta'
    ]

    BANK_COLUMN_NAMES = [
        'banco', 'bank', 'instituicao', 'instituição'
    ]

    ACCOUNT_COLUMN_NAMES = [
        'conta', 'account', 'numero_conta', 'conta_numero'
    ]

    CATEGORY_COLUMN_NAMES = [
        'categoria', 'category', 'tipo', 'tipo_despesa', 'classificacao',
        'classificação', 'grupo', 'natureza'
    ]

    CARD_PAYMENT_DATE_NAMES = [
        'data pagto cartao', 'data_pagto_cartao', 'data pagamento',
        'data_pagamento', 'vencimento', 'data vencimento'
    ]

    INSTALLMENT_COLUMN_NAMES = [
        'parcela', 'parcelas', 'installment', 'parc', 'nº parcela',
        'numero parcela', 'numero_parcela'
    ]

    def detect(self, data: List[Dict[str, Any]]) -> ColumnMapping:
        """Detecta mapeamento de colunas automaticamente."""
        if not data:
            raise ValueError("Dados vazios")

        columns = list(data[0].keys())
        sample_rows = data[:10]

        # Detectar cada tipo de coluna
        date_col = self._detect_column(columns, sample_rows, self.DATE_COLUMN_NAMES, 'date')
        desc_col = self._detect_column(columns, sample_rows, self.DESCRIPTION_COLUMN_NAMES, 'text')

        # Se há múltiplas colunas candidatas a descrição, preferir a com texto mais longo
        # (ex: C6 tem 'Título' com detalhe e 'Descrição' com tipo genérico)
        desc_candidates = []
        for col in columns:
            col_lower = col.lower().strip().replace(' ', '_').replace('ã', 'a').replace('ç', 'c').replace('ó', 'o').replace('í', 'i')
            for hint in self.DESCRIPTION_COLUMN_NAMES:
                hint_norm = hint.replace(' ', '_').replace('ã', 'a').replace('ç', 'c').replace('ó', 'o').replace('í', 'i')
                if col_lower == hint_norm or hint_norm in col_lower:
                    desc_candidates.append(col)
                    break
        if len(desc_candidates) > 1:
            # Calcular tamanho médio do texto em cada candidata
            best_col = desc_candidates[0]
            best_avg = 0
            for col in desc_candidates:
                values = [str(r.get(col, '') or '') for r in sample_rows]
                avg = sum(len(v) for v in values) / max(len(values), 1)
                if avg > best_avg:
                    best_avg = avg
                    best_col = col
            desc_col = best_col

        # Detectar colunas de valor (multi-moeda)
        amount_col = self._detect_column(columns, sample_rows, self.AMOUNT_COLUMN_NAMES, 'number')
        valor_brl_col = self._detect_column(columns, sample_rows, self.VALOR_BRL_NAMES, 'number')
        valor_usd_col = self._detect_column(columns, sample_rows, self.VALOR_USD_NAMES, 'number')
        valor_eur_col = self._detect_column(columns, sample_rows, self.VALOR_EUR_NAMES, 'number')

        # Detectar colunas separadas de Entrada/Saída — usar match EXATO apenas
        # (evita "valor" bater como substring de "valor recebido")
        credit_col = self._detect_column_strict(columns, self.CREDIT_COLUMN_NAMES)
        debit_col = self._detect_column_strict(columns, self.DEBIT_COLUMN_NAMES)

        # Credit + Debit só são úteis se forem AMBOS detectados (caso contrário não consegue consolidar)
        if not (credit_col and debit_col):
            credit_col = None
            debit_col = None

        # Se detectou credit+debit, limpar amount_col / valor_brl_col que possam estar duplicando
        if credit_col and debit_col:
            if valor_brl_col in (credit_col, debit_col):
                valor_brl_col = None
            if amount_col in (credit_col, debit_col):
                amount_col = None

        balance_col = self._detect_column(columns, sample_rows, self.BALANCE_COLUMN_NAMES, 'number')
        bank_col = self._detect_column(columns, sample_rows, self.BANK_COLUMN_NAMES, 'text')
        account_col = self._detect_column(columns, sample_rows, self.ACCOUNT_COLUMN_NAMES, 'text')
        category_col = self._detect_column(columns, sample_rows, self.CATEGORY_COLUMN_NAMES, 'text')
        # Card payment date: usa match estrito (evita 'data' bater como substring de 'data pagto cartao')
        card_payment_col = self._detect_column_strict(columns, self.CARD_PAYMENT_DATE_NAMES)
        # Se card_payment_col foi detectado mas é a MESMA coluna de date_col, descartar
        # (coluna de data da compra não é data de pagamento da fatura)
        if card_payment_col and card_payment_col == date_col:
            card_payment_col = None
        installment_col = self._detect_column(columns, sample_rows, self.INSTALLMENT_COLUMN_NAMES, 'text')

        # Se temos credit+debit, não precisamos de amount fallback posicional
        amount_fallback = None
        if not (credit_col and debit_col):
            amount_fallback = amount_col or (columns[2] if len(columns) > 2 else None)
        else:
            amount_fallback = amount_col  # mantém só se detectado por nome

        return ColumnMapping(
            date_column=date_col or columns[0],
            description_column=desc_col or (columns[1] if len(columns) > 1 else columns[0]),
            amount_column=amount_fallback,
            valor_brl_column=valor_brl_col,
            valor_usd_column=valor_usd_col,
            valor_eur_column=valor_eur_col,
            credit_column=credit_col,
            debit_column=debit_col,
            balance_column=balance_col,
            bank_column=bank_col,
            account_column=account_col,
            category_column=category_col,
            card_payment_date_column=card_payment_col,
            installment_column=installment_col
        )

    def _detect_column_strict(
        self,
        columns: List[str],
        name_hints: List[str]
    ) -> Optional[str]:
        """Detecta coluna com match EXATO de nome apenas (sem substring).

        Usado para Credit/Debit — onde substring matching é perigoso (ex: 'valor'
        em 'valor recebido' geraria falso positivo).
        """
        for col in columns:
            col_norm = col.lower().strip()
            # Normalizar removendo acentos comuns
            col_norm = (col_norm
                .replace('ã', 'a').replace('á', 'a').replace('â', 'a').replace('à', 'a')
                .replace('é', 'e').replace('ê', 'e')
                .replace('í', 'i').replace('î', 'i')
                .replace('ó', 'o').replace('ô', 'o').replace('õ', 'o')
                .replace('ú', 'u').replace('û', 'u')
                .replace('ç', 'c'))
            for hint in name_hints:
                hint_norm = (hint.lower()
                    .replace('ã', 'a').replace('á', 'a').replace('â', 'a').replace('à', 'a')
                    .replace('é', 'e').replace('ê', 'e')
                    .replace('í', 'i').replace('î', 'i')
                    .replace('ó', 'o').replace('ô', 'o').replace('õ', 'o')
                    .replace('ú', 'u').replace('û', 'u')
                    .replace('ç', 'c'))
                if col_norm == hint_norm:
                    return col
        return None

    def _detect_column(
        self,
        columns: List[str],
        sample_rows: List[Dict],
        name_hints: List[str],
        col_type: str
    ) -> Optional[str]:
        """Detecta coluna por nome ou conteúdo."""
        # Por nome (normalizado) - match exato primeiro
        for col in columns:
            col_lower = col.lower().strip()
            if col_lower in name_hints:
                return col
            # Verificar também sem acentos e com underscores
            col_normalized = col_lower.replace(' ', '_').replace('ã', 'a').replace('ç', 'c')
            for hint in name_hints:
                hint_normalized = hint.replace(' ', '_').replace('ã', 'a').replace('ç', 'c')
                if col_normalized == hint_normalized:
                    return col

        # Match parcial (coluna contém o hint ou hint contém a coluna)
        for col in columns:
            col_lower = col.lower().strip()
            for hint in name_hints:
                # Verificar se o nome da coluna contém o hint ou vice-versa
                if hint in col_lower or col_lower in hint:
                    return col

        return None


def detect_installment(description: str) -> Tuple[Optional[int], Optional[int]]:
    """
    Detecta parcela n/m na descrição.

    Args:
        description: Descrição da transação ou conteúdo da coluna parcela

    Returns:
        (parcela_atual, total_parcelas) ou (None, None)
    """
    # Padrão: "7 de 10", "7/10", "03/10", "1 de 12"
    match = re.search(r'(\d{1,2})\s*(?:de|/)\s*(\d{1,2})', description)
    if match:
        n = int(match.group(1))
        m = int(match.group(2))
        # Validar que faz sentido (n <= m e m > 1)
        if 1 <= n <= m and m > 1:
            return n, m
    return None, None


def find_previous_installment(
    db: Session,
    account_id: int,
    description_base: str,
    installment_number: int,
    installment_total: int,
    amount: Optional[Decimal] = None,
) -> Optional[Transaction]:
    """
    Busca a parcela anterior (n-1) no banco para determinar a data correta.

    Tenta primeiro por campos estruturados (installment_number/total),
    depois por texto na descrição (ex: "6 de 10", "6/10").

    Args:
        db: Sessão do banco
        account_id: ID da conta
        description_base: Descrição sem o sufixo de parcela (ex: "PG *POSITIVO TECN")
        installment_number: Número da parcela atual (ex: 7)
        installment_total: Total de parcelas (ex: 10)
        amount: Valor da parcela (opcional). Parcelas da MESMA compra têm valor
            idêntico, então filtrar por valor desambigua quando há várias compras
            do mesmo estabelecimento com o mesmo nº de parcelas (ex: 3x "Raia
            1/3" com valores distintos). Sem esse filtro, a parcela anterior era
            escolhida só pela descrição+nº (a mais recente por data), gerando uma
            data sintética errada e instável entre exports — o que furava o dedup.

    Returns:
        Transaction da parcela anterior ou None
    """
    if installment_number <= 1:
        return None

    prev_number = installment_number - 1

    # Tentativa 1: campos estruturados (com valor, se fornecido, para desambiguar)
    q1 = db.query(Transaction).filter(
        Transaction.account_id == account_id,
        Transaction.installment_number == prev_number,
        Transaction.installment_total == installment_total,
        Transaction.description.ilike(f"%{description_base}%"),
    )
    if amount is not None:
        prev = q1.filter(Transaction.original_amount == amount).order_by(Transaction.date.desc()).first()
        if prev:
            return prev
        # Fallback: sem o filtro de valor (compat. com dados antigos sem amount exato)
    prev = q1.order_by(Transaction.date.desc()).first()
    if prev:
        return prev

    # Tentativa 2: buscar por texto na descrição (ex: "DRASTOSA 6 de 10" ou "DRASTOSA 6/10")
    patterns = [
        f"%{description_base}%{prev_number} de {installment_total}%",
        f"%{description_base}%{prev_number}/{installment_total}%",
        f"%{description_base}%{prev_number:02d}/{installment_total:02d}%",
    ]
    for pattern in patterns:
        q2 = db.query(Transaction).filter(
            Transaction.account_id == account_id,
            Transaction.description.ilike(pattern),
        )
        if amount is not None:
            prev = q2.filter(Transaction.original_amount == amount).order_by(Transaction.date.desc()).first()
            if prev:
                return prev
        prev = q2.order_by(Transaction.date.desc()).first()
        if prev:
            return prev

    return None


def get_installment_base_description(description: str) -> str:
    """
    Remove o sufixo de parcela da descrição.
    Ex: "PG *POSITIVO TECN 6 de 10" -> "PG *POSITIVO TECN"
        "AG DE TURISMO 5/10" -> "AG DE TURISMO"
        "LOCALIZA RAC ACJKK1 - Parcela 2/3" -> "LOCALIZA RAC ACJKK1"
    """
    # Remove padrões como "7 de 10", "7/10", "07/10"
    cleaned = re.sub(r'\s*\d{1,2}\s*(?:de|/)\s*\d{1,2}\s*$', '', description).strip()
    # Remove "- Parcela" ou "Parcela" no final (C6 Master PDF format)
    cleaned = re.sub(r'\s*-?\s*[Pp]arcela\s*$', '', cleaned).strip()
    # Remove traço final se houver (ex: "DRASTOSA -")
    cleaned = re.sub(r'\s*-\s*$', '', cleaned).strip()
    return cleaned


def adjust_date_for_credit_card(original_date: date, payment_date: date) -> date:
    """
    Ajusta data para o mês da fatura do cartão.

    Mantém o dia original se possível, senão usa último dia do mês.

    Args:
        original_date: Data original da transação
        payment_date: Data de pagamento da fatura

    Returns:
        Data ajustada para o mês da fatura
    """
    target_month = payment_date.month
    target_year = payment_date.year

    # Tentar manter o dia
    try:
        return date(target_year, target_month, original_date.day)
    except ValueError:
        # Dia não existe no mês destino (ex: 31 em fevereiro)
        last_day = calendar.monthrange(target_year, target_month)[1]
        return date(target_year, target_month, last_day)


class ImportService:
    """Serviço de importação de extratos bancários."""

    SUPPORTED_TYPES = {
        'text/csv': FileType.CSV,
        'application/vnd.ms-excel': FileType.XLSX,
        'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet': FileType.XLSX,
        'application/pdf': FileType.PDF,
    }

    def __init__(self, db: Session):
        self.db = db
        self.categorization = CategorizationService(db)
        self.exchange_service = ExchangeService(db)
        self.column_detector = ColumnDetector()
        # Cache de categorias por nome para importação histórica
        self._category_cache: Dict[str, int] = {}

    async def upload_and_preview(
        self,
        file: UploadFile,
        account_id: int
    ) -> ImportPreview:
        """Faz upload do arquivo e retorna preview dos dados."""
        # 1. Validar tipo de arquivo
        file_type = self._get_file_type(file)
        if not file_type:
            raise ValueError(f"Tipo de arquivo não suportado: {file.content_type}")

        # 2. Salvar arquivo temporariamente
        temp_path = await self._save_temp_file(file)

        try:
            # 3. Extrair dados usando parser apropriado
            raw_data = self._parse_file(temp_path, file_type)

            if not raw_data:
                raise ValueError("Arquivo vazio ou sem dados válidos")

            # 4. Detectar colunas automaticamente
            column_mapping = self.column_detector.detect(raw_data)

            # 5. Criar batch de importação
            batch = ImportBatch(
                account_id=account_id,
                filename=file.filename,
                file_type=file_type,
                total_records=len(raw_data),
                status=ImportStatus.PENDING,
                temp_file_path=temp_path
            )
            self.db.add(batch)
            self.db.commit()
            self.db.refresh(batch)

            # 6. Preparar preview (primeiras 20 linhas)
            preview_rows = raw_data[:20]

            return ImportPreview(
                batch_id=batch.id,
                total_rows=len(raw_data),
                columns=list(raw_data[0].keys()) if raw_data else [],
                detected_mapping=column_mapping,
                preview_rows=preview_rows,
                temp_file_path=temp_path
            )

        except Exception as e:
            if os.path.exists(temp_path):
                os.remove(temp_path)
            raise

    async def process_import(
        self,
        batch_id: int,
        column_mapping: ColumnMapping,
        account_id: int,
        validate_balance: bool = True,
        expected_final_balance: Optional[Decimal] = None,
        skip_duplicates: bool = True,
        card_payment_date_override: Optional[date] = None
    ) -> ImportResult:
        """Processa a importação com o mapeamento definido."""
        batch = self.db.query(ImportBatch).filter(ImportBatch.id == batch_id).first()
        if not batch:
            raise ValueError("Batch não encontrado")

        batch.status = ImportStatus.PROCESSING
        self.db.commit()

        account = self.db.query(BankAccount).filter(BankAccount.id == account_id).first()
        if not account:
            raise ValueError("Conta não encontrada")

        try:
            # 1. Parse do arquivo
            raw_data = self._parse_file(batch.temp_file_path, batch.file_type)

            # 2. Processar cada linha
            transactions = []
            errors = []
            duplicates = []

            # Limpar cache de categorias antes de iniciar
            self._category_cache = {}
            seen_hashes = set()  # Dedup intra-arquivo

            for idx, row in enumerate(raw_data):
                try:
                    result = await self._process_row(
                        row,
                        column_mapping,
                        account_id,
                        batch.id,
                        idx + 1,
                        account,
                        seen_hashes=seen_hashes,
                        card_payment_date_override=card_payment_date_override,
                    )

                    if result['status'] == 'success':
                        transactions.append(result['transaction'])
                    elif result['status'] == 'duplicate':
                        duplicates.append(result['duplicate'])
                    elif result['status'] == 'error':
                        errors.append(result['error'])

                except Exception as e:
                    errors.append(ValidationError(
                        row=idx + 1,
                        field=None,
                        message=str(e)
                    ))

            # 3. Validar saldo se solicitado
            balance_valid = True
            balance_difference = None

            if validate_balance and expected_final_balance is not None:
                # Usar amount_brl para validação de saldo
                total_imported = sum(t.amount_brl for t in transactions)
                calculated_balance = account.current_balance + total_imported
                balance_valid = abs(calculated_balance - expected_final_balance) < Decimal('0.01')
                balance_difference = expected_final_balance - calculated_balance

            # 4. Inserir transações
            if skip_duplicates or not duplicates:
                for t in transactions:
                    self.db.add(t)

                # Atualizar saldo da conta (usar original_amount, que é na moeda da conta)
                total_amount = sum(t.original_amount for t in transactions)
                log_balance_change(self.db, account, account.current_balance + total_amount,
                                   'import', f'Import batch {batch.id}: {len(transactions)} txns')

                batch.imported_records = len(transactions)
                batch.duplicate_records = len(duplicates)
                batch.error_records = len(errors)

                # Preencher período do lote (min/max das datas)
                if transactions:
                    dates = [t.date for t in transactions]
                    batch.date_start = min(dates)
                    batch.date_end = max(dates)

                if duplicates:
                    batch.status = ImportStatus.COMPLETED_WITH_DUPLICATES
                else:
                    batch.status = ImportStatus.COMPLETED
            else:
                batch.status = ImportStatus.FAILED
                batch.error_message = f"Encontradas {len(duplicates)} transações duplicadas"

            self.db.commit()

            # 5. Limpar arquivo temporário
            if batch.temp_file_path and os.path.exists(batch.temp_file_path):
                os.remove(batch.temp_file_path)
                batch.temp_file_path = None
                self.db.commit()

            return ImportResult(
                batch_id=batch.id,
                success=batch.status in [ImportStatus.COMPLETED, ImportStatus.COMPLETED_WITH_DUPLICATES],
                imported_count=len(transactions),
                duplicate_count=len(duplicates),
                error_count=len(errors),
                errors=errors[:10],
                duplicates=duplicates[:10],
                balance_validated=validate_balance,
                balance_matches=balance_valid,
                balance_difference=balance_difference
            )

        except Exception as e:
            self.db.rollback()
            # Recarregar batch após rollback
            batch = self.db.query(ImportBatch).filter(ImportBatch.id == batch_id).first()
            if batch:
                batch.status = ImportStatus.FAILED
                batch.error_message = str(e)[:500]  # Limitar tamanho da mensagem
                self.db.commit()
            raise

    async def ingest_rows(
        self,
        rows: List[Dict[str, Any]],
        column_mapping: ColumnMapping,
        account_id: int,
        *,
        filename: str,
        file_type: FileType = FileType.CSV,
        needs_review: bool = False,
        update_balance: bool = True,
        card_payment_date_override: Optional[date] = None,
    ) -> ImportResult:
        """Ingere uma lista de linhas já parseadas (ex.: vindas do Pluggy), reusando
        toda a pipeline de `_process_row` (multi-moeda, parcelas, dedup hash+fuzzy+id
        Pluggy, categorização). Cria um ImportBatch e grava as transações novas.

        Diferente de `process_import`, não lê arquivo nem apaga temp_file.

        - needs_review=True marca o lote como "segurado" (Open Finance): as transações
          entram no banco, mas se update_balance=False o saldo NÃO é confirmado até a
          aprovação do usuário.
        - Retorna ImportResult com contagens (novas/duplicatas/erros).
        """
        account = self.db.query(BankAccount).filter(BankAccount.id == account_id).first()
        if not account:
            raise ValueError("Conta não encontrada")

        batch = ImportBatch(
            account_id=account_id,
            filename=filename,
            file_type=file_type,
            total_records=len(rows),
            status=ImportStatus.PROCESSING,
            needs_review=needs_review,
        )
        self.db.add(batch)
        self.db.flush()  # precisa do batch.id

        transactions = []
        errors = []
        duplicates = []
        self._category_cache = {}
        seen_hashes = set()

        for idx, row in enumerate(rows):
            try:
                result = await self._process_row(
                    row,
                    column_mapping,
                    account_id,
                    batch.id,
                    idx + 1,
                    account,
                    seen_hashes=seen_hashes,
                    card_payment_date_override=card_payment_date_override,
                )
                if result['status'] == 'success':
                    transactions.append(result['transaction'])
                elif result['status'] == 'duplicate':
                    duplicates.append(result['duplicate'])
                elif result['status'] == 'error':
                    errors.append(result['error'])
            except Exception as e:
                errors.append(ValidationError(row=idx + 1, field=None, message=str(e)))

        for t in transactions:
            self.db.add(t)

        # Saldo: só confirma se update_balance (lotes segurados aguardam aprovação)
        if transactions and update_balance:
            total_amount = sum(t.original_amount for t in transactions)
            log_balance_change(
                self.db, account, account.current_balance + total_amount,
                'import', f'Sync batch {batch.id}: {len(transactions)} txns'
            )

        batch.imported_records = len(transactions)
        batch.duplicate_records = len(duplicates)
        batch.error_records = len(errors)
        if transactions:
            dates = [t.date for t in transactions]
            batch.date_start = min(dates)
            batch.date_end = max(dates)
        else:
            # Sem lançamentos novos (ex.: sync semanal sem novidade) → não há o que
            # revisar; evita poluir a fila de revisão com lotes vazios.
            batch.needs_review = False
        batch.status = (
            ImportStatus.COMPLETED_WITH_DUPLICATES if duplicates else ImportStatus.COMPLETED
        )
        self.db.commit()

        return ImportResult(
            batch_id=batch.id,
            success=True,
            imported_count=len(transactions),
            duplicate_count=len(duplicates),
            error_count=len(errors),
            errors=errors[:10],
            duplicates=duplicates[:10],
            balance_validated=False,
            balance_matches=True,
            balance_difference=None,
        )

    async def _process_row(
        self,
        row: Dict[str, Any],
        mapping: ColumnMapping,
        account_id: int,
        batch_id: int,
        row_num: int,
        account: BankAccount,
        seen_hashes: set = None,
        card_payment_date_override: Optional[date] = None,
    ) -> Dict:
        """
        Processa uma linha do arquivo.

        Suporta multi-moeda (BRL, USD, EUR) e detecção de parcelas.
        Para cartões de crédito, ajusta a data para o mês da fatura.
        """
        # Extrair valores usando mapeamento
        date_str = row.get(mapping.date_column)
        description = row.get(mapping.description_column)
        balance_str = row.get(mapping.balance_column) if mapping.balance_column else None
        category_name = row.get(mapping.category_column) if mapping.category_column else None

        # Extrair valores multi-moeda
        amount_str = row.get(mapping.amount_column) if mapping.amount_column else None
        valor_brl_str = row.get(mapping.valor_brl_column) if mapping.valor_brl_column else None
        valor_usd_str = row.get(mapping.valor_usd_column) if mapping.valor_usd_column else None
        valor_eur_str = row.get(mapping.valor_eur_column) if mapping.valor_eur_column else None

        # Consolidar Entrada/Saída em amount_str se detectadas
        # (formato C6, Nubank: duas colunas separadas com valores absolutos)
        if (mapping.credit_column or mapping.debit_column) and not amount_str:
            credit_raw = row.get(mapping.credit_column) if mapping.credit_column else None
            debit_raw = row.get(mapping.debit_column) if mapping.debit_column else None
            credit_val = self._parse_amount(credit_raw) if credit_raw and str(credit_raw).strip() else Decimal("0")
            debit_val = self._parse_amount(debit_raw) if debit_raw and str(debit_raw).strip() else Decimal("0")
            credit_val = credit_val if credit_val is not None else Decimal("0")
            debit_val = debit_val if debit_val is not None else Decimal("0")
            # amount = entrada - saída (valores absolutos no arquivo)
            consolidated = credit_val - abs(debit_val)
            if consolidated != 0:
                amount_str = str(consolidated)

        # Data de pagamento do cartão (override global tem prioridade)
        card_payment_str = row.get(mapping.card_payment_date_column) if mapping.card_payment_date_column else None
        # Se há override do formulário, usar ele

        # Validar campos obrigatórios
        if not date_str:
            return {
                'status': 'error',
                'error': ValidationError(row=row_num, field='date', message='Data não informada')
            }

        if not description:
            return {
                'status': 'error',
                'error': ValidationError(row=row_num, field='description', message='Descrição não informada')
            }

        # Pelo menos um valor deve estar preenchido
        # (credit/debit já foram consolidados em amount_str acima)
        credit_raw_check = row.get(mapping.credit_column) if mapping.credit_column else None
        debit_raw_check = row.get(mapping.debit_column) if mapping.debit_column else None
        has_any_amount = any([
            amount_str and str(amount_str).strip(),
            valor_brl_str and str(valor_brl_str).strip(),
            valor_usd_str and str(valor_usd_str).strip(),
            valor_eur_str and str(valor_eur_str).strip(),
            credit_raw_check and str(credit_raw_check).strip(),
            debit_raw_check and str(debit_raw_check).strip(),
        ])

        if not has_any_amount:
            return {
                'status': 'error',
                'error': ValidationError(row=row_num, field='amount', message='Nenhum valor informado')
            }

        # Converter data
        trans_date = self._parse_date(date_str)
        if not trans_date:
            return {
                'status': 'error',
                'error': ValidationError(row=row_num, field='date', message=f'Data inválida: {date_str}')
            }

        # Converter data de pagamento do cartão (se disponível)
        card_payment_date = None
        if card_payment_str:
            card_payment_date = self._parse_date(card_payment_str)
        # Override global do formulário tem prioridade
        if card_payment_date_override:
            card_payment_date = card_payment_date_override

        # Detectar parcelas (coluna dedicada tem prioridade, senão tenta na descrição)
        description_clean = str(description).strip()
        installment_str = row.get(mapping.installment_column) if mapping.installment_column else None

        installment_number, installment_total = None, None
        if installment_str and str(installment_str).strip():
            installment_number, installment_total = detect_installment(str(installment_str))

        if installment_number is None:
            installment_number, installment_total = detect_installment(description_clean)

        # Se parcela veio da coluna dedicada, adicionar ao final da descrição
        if installment_number is not None and installment_str and str(installment_str).strip():
            # Só adicionar se a descrição ainda não contém info de parcela
            existing_n, _ = detect_installment(description_clean)
            if existing_n is None:
                description_clean = f"{description_clean} {installment_number} de {installment_total}"

        # Converter valores multi-moeda
        valor_brl = self._parse_amount(valor_brl_str) if valor_brl_str and str(valor_brl_str).strip() else None
        valor_usd = self._parse_amount(valor_usd_str) if valor_usd_str and str(valor_usd_str).strip() else None
        valor_eur = self._parse_amount(valor_eur_str) if valor_eur_str and str(valor_eur_str).strip() else None

        # Parse amount genérico
        amount_generic = self._parse_amount(amount_str) if amount_str and str(amount_str).strip() else None

        # AUTO-INVERSÃO PARA CARTÃO DE CRÉDITO:
        # Em arquivos de fatura de cartão, os sinais são "do ponto de vista do cartão":
        #   - Compras: positivas (aumentam a fatura)
        #   - Pagamentos/estornos: negativos (reduzem a fatura)
        # No nosso sistema, queremos do ponto de vista do "saldo (dívida) do cartão":
        #   - Compras devem ser NEGATIVAS (aumentam dívida)
        #   - Pagamentos devem ser POSITIVOS (reduzem dívida)
        # Solução: inverter TODOS os sinais quando a conta é cartão.
        # Não aplicar quando já estamos usando credit/debit consolidado (formato
        # com colunas separadas — esse já vem com sinais corretos).
        is_credit_card = (
            getattr(account, 'account_type', None) and
            str(account.account_type).lower().endswith('credit_card')
        )
        used_credit_debit = bool(mapping.credit_column or mapping.debit_column)
        if is_credit_card and not used_credit_debit:
            if valor_brl is not None:
                valor_brl = -valor_brl
            if valor_usd is not None:
                valor_usd = -valor_usd
            if valor_eur is not None:
                valor_eur = -valor_eur
            if amount_generic is not None:
                amount_generic = -amount_generic

        # Se só temos amount genérico e não temos valores específicos, usar como valor da moeda da conta
        if amount_generic is not None and not any([valor_brl, valor_usd, valor_eur]):
            if account.currency == CurrencyCode.BRL:
                valor_brl = amount_generic
            elif account.currency == CurrencyCode.USD:
                valor_usd = amount_generic
            elif account.currency == CurrencyCode.EUR:
                valor_eur = amount_generic
            else:
                # Default: assume BRL
                valor_brl = amount_generic

        # Determinar moeda original e valor original
        original_currency = account.currency
        original_amount = None

        # Prioridade: moeda da conta > BRL > USD > EUR
        if account.currency == CurrencyCode.BRL and valor_brl is not None:
            original_currency = CurrencyCode.BRL
            original_amount = valor_brl
        elif account.currency == CurrencyCode.USD and valor_usd is not None:
            original_currency = CurrencyCode.USD
            original_amount = valor_usd
        elif account.currency == CurrencyCode.EUR and valor_eur is not None:
            original_currency = CurrencyCode.EUR
            original_amount = valor_eur
        elif valor_brl is not None:
            original_currency = CurrencyCode.BRL
            original_amount = valor_brl
        elif valor_usd is not None:
            original_currency = CurrencyCode.USD
            original_amount = valor_usd
        elif valor_eur is not None:
            original_currency = CurrencyCode.EUR
            original_amount = valor_eur

        if original_amount is None:
            return {
                'status': 'error',
                'error': ValidationError(row=row_num, field='amount', message='Valor inválido - nenhum valor encontrado')
            }

        # Calcular valores convertidos (usar valores do CSV se disponíveis, senão converter)
        amount_brl = valor_brl
        amount_usd = valor_usd
        amount_eur = valor_eur

        # Garantir que pelo menos amount_brl existe (para compatibilidade)
        if amount_brl is None and original_currency == CurrencyCode.BRL:
            amount_brl = original_amount

        # Converter valores faltantes usando serviço de câmbio
        try:
            if amount_brl is None:
                if original_currency == CurrencyCode.BRL:
                    amount_brl = original_amount
                else:
                    amount_brl = await self.exchange_service.convert(
                        original_amount, original_currency, CurrencyCode.BRL, trans_date
                    )

            if amount_usd is None:
                if original_currency == CurrencyCode.USD:
                    amount_usd = original_amount
                else:
                    try:
                        amount_usd = await self.exchange_service.convert(
                            original_amount, original_currency, CurrencyCode.USD, trans_date
                        )
                    except ValueError:
                        amount_usd = Decimal("0.00")

            if amount_eur is None:
                if original_currency == CurrencyCode.EUR:
                    amount_eur = original_amount
                else:
                    try:
                        amount_eur = await self.exchange_service.convert(
                            original_amount, original_currency, CurrencyCode.EUR, trans_date
                        )
                    except ValueError:
                        amount_eur = Decimal("0.00")
        except ValueError as e:
            # Se não conseguir converter para BRL, é erro crítico
            if amount_brl is None:
                amount_brl = original_amount if original_currency == CurrencyCode.BRL else Decimal("0.00")
            if amount_usd is None:
                amount_usd = Decimal("0.00")
            if amount_eur is None:
                amount_eur = Decimal("0.00")

        # Converter saldo (se disponível)
        balance_after = None
        if balance_str:
            balance_after = self._parse_amount(balance_str)

        # Ajustar data para cartão de crédito com parcelas
        # Regra: parcela N deve cair no MÊS DA COMPRA + (N-1) meses.
        # - Parcela 1 ou compra à vista: usa trans_date (data original da compra).
        # - Parcela N>1: tenta data da parcela anterior no DB + 1 mês (mantém consistência
        #   se uma parcela anterior já foi ajustada manualmente). Senão, calcula a partir
        #   de trans_date + (N-1) meses.
        # NÃO usar mais o mês de card_payment_date — isso jogava compras de um mês
        # no mês do vencimento da fatura (ex: compra 13/04 numa fatura que vence 20/05
        # ia para 13/05).
        effective_date = trans_date
        if (
            account.is_credit_card
            and installment_number is not None
            and installment_number > 1
        ):
            desc_base = get_installment_base_description(description_clean)
            prev_installment = find_previous_installment(
                self.db, account_id, desc_base, installment_number, installment_total,
                amount=original_amount,
            )

            if prev_installment:
                base_date = prev_installment.date
                offset_months = 1
            else:
                base_date = trans_date
                offset_months = installment_number - 1

            target_month = base_date.month + offset_months
            target_year = base_date.year
            while target_month > 12:
                target_month -= 12
                target_year += 1
            try:
                effective_date = date(target_year, target_month, base_date.day)
            except ValueError:
                last_day = calendar.monthrange(target_year, target_month)[1]
                effective_date = date(target_year, target_month, last_day)

        # Gerar hash para verificar duplicata (normalização é feita dentro de generate_hash)
        trans_hash = Transaction.generate_hash(
            account_id,
            effective_date,
            description_clean,
            original_amount,
            original_currency,
            card_payment_date=card_payment_date
        )

        # === Detecção de duplicados multi-camada ===

        # Layer 0: id estável do provedor (Pluggy). Chave determinística — quando a
        # fonte é Open Finance, a mesma transação sempre traz o mesmo id, então não
        # dependemos de hash/fuzzy para o período que já veio por API. Complementa (não
        # substitui) as camadas abaixo, que seguem cobrindo o histórico de arquivo.
        pluggy_id = row.get("__pluggy_id")
        is_duplicate = False
        existing = None
        if pluggy_id:
            existing_pid = self.db.query(Transaction).filter(
                Transaction.pluggy_transaction_id == pluggy_id
            ).first()
            if existing_pid:
                return {
                    'status': 'duplicate',
                    'duplicate': DuplicateTransaction(
                        row=row_num,
                        date=effective_date.isoformat(),
                        description=description_clean,
                        amount=amount_brl,
                        existing_id=existing_pid.id,
                    )
                }

        # Layer 1: Hash exato (indexado, O(1))

        # Para duplicatas intra-arquivo (mesmo hash dentro do mesmo CSV):
        # Não tratar como duplicata — podem ser transações legítimas distintas
        # (ex: "PG *POSITIVO TECNO06/10" 2x R$413,62 no mesmo extrato)
        # Em vez disso, adicionar sufixo para tornar o hash único
        if seen_hashes is not None and trans_hash in seen_hashes:
            suffix = 1
            suffixed_hash = Transaction.generate_hash(
                account_id, effective_date, description_clean,
                original_amount, original_currency, suffix,
                card_payment_date=card_payment_date
            )
            while suffixed_hash in seen_hashes:
                suffix += 1
                suffixed_hash = Transaction.generate_hash(
                    account_id, effective_date, description_clean,
                    original_amount, original_currency, suffix,
                    card_payment_date=card_payment_date
                )
            # Verificar se o hash com sufixo já existe no banco
            existing_suffixed = self.db.query(Transaction).filter(
                Transaction.transaction_hash == suffixed_hash
            ).first()
            if existing_suffixed:
                is_duplicate = True
                existing = existing_suffixed
            else:
                trans_hash = suffixed_hash

        if not is_duplicate:
            existing = self.db.query(Transaction).filter(
                Transaction.transaction_hash == trans_hash
            ).first()
            if existing:
                is_duplicate = True

        # Layer 2: Fuzzy matching (se Layer 1 não encontrou)
        if not is_duplicate:
            from app.utils.normalization import find_near_duplicate
            fuzzy_match = find_near_duplicate(
                self.db, account_id, effective_date,
                original_amount, original_currency, description_clean,
                card_payment_date=card_payment_date,
                installment_number=installment_number,
                installment_total=installment_total,
            )
            if fuzzy_match:
                existing = fuzzy_match
                is_duplicate = True

        if is_duplicate:
            return {
                'status': 'duplicate',
                'duplicate': DuplicateTransaction(
                    row=row_num,
                    date=effective_date.isoformat(),
                    description=description_clean,
                    amount=amount_brl,
                    existing_id=existing.id if existing else 0
                )
            }

        # Registrar hash no set intra-arquivo
        if seen_hashes is not None:
            seen_hashes.add(trans_hash)

        # Tentar categorizar automaticamente ou usar categoria do CSV
        category_id = None
        is_validated = False

        if category_name and str(category_name).strip():
            # Buscar categoria por nome (case insensitive)
            category_id = self._get_category_id_by_name(str(category_name).strip())
            if category_id:
                is_validated = True

        if not category_id:
            # Tentar categorização automática
            category_id, confidence, method = self.categorization.categorize(
                description_clean,
                float(amount_brl)
            )
            is_validated = (method == 'rule')

        # Aprender com a categorização (CSV ou automática) para melhorar futuras importações
        if category_id:
            self.categorization.learn_from_categorization(description_clean, category_id)

        # Criar transação
        transaction = Transaction(
            account_id=account_id,
            category_id=category_id,
            date=effective_date,
            description=description_clean,
            original_description=description_clean,
            original_currency=original_currency,
            original_amount=original_amount,
            amount_brl=amount_brl,
            amount_usd=amount_usd,
            amount_eur=amount_eur,
            amount=original_amount,  # Valor na moeda da conta
            balance_after=balance_after,
            card_payment_date=card_payment_date,
            installment_number=installment_number,
            installment_total=installment_total,
            transaction_hash=trans_hash,
            pluggy_transaction_id=pluggy_id,
            is_validated=is_validated,
            import_batch_id=batch_id
        )

        return {'status': 'success', 'transaction': transaction}

    def _get_category_id_by_name(self, name: str) -> Optional[int]:
        """
        Busca ID da categoria pelo nome (case insensitive).
        Usa cache para evitar queries repetidas.
        """
        name_lower = name.lower().strip()

        if name_lower in self._category_cache:
            return self._category_cache[name_lower]

        category = self.db.query(Category).filter(
            Category.name.ilike(name_lower)
        ).first()

        if category:
            self._category_cache[name_lower] = category.id
            return category.id

        return None

    def _parse_date(self, value: Any) -> Optional[date]:
        """Converte string para data."""
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value

        formats = [
            '%d/%m/%Y',
            '%Y-%m-%d',
            '%d-%m-%Y',
            '%d.%m.%Y',
            '%d/%m/%y',
            '%Y/%m/%d',
        ]

        str_value = str(value).strip()
        for fmt in formats:
            try:
                return datetime.strptime(str_value, fmt).date()
            except ValueError:
                continue

        return None

    def _parse_amount(self, value: Any) -> Optional[Decimal]:
        """Converte string para valor decimal."""
        if isinstance(value, (int, float)):
            return Decimal(str(value))

        if value is None:
            return None

        str_value = str(value).strip()

        # Remover símbolos de moeda
        str_value = str_value.replace('R$', '').replace('$', '').strip()

        # Detectar formato brasileiro (1.234,56) vs americano (1,234.56)
        if ',' in str_value and '.' in str_value:
            if str_value.rfind(',') > str_value.rfind('.'):
                # Formato brasileiro
                str_value = str_value.replace('.', '').replace(',', '.')
            else:
                # Formato americano
                str_value = str_value.replace(',', '')
        elif ',' in str_value:
            # Assumir brasileiro se só tem vírgula
            str_value = str_value.replace(',', '.')

        # Remover espaços
        str_value = str_value.replace(' ', '')

        try:
            return Decimal(str_value)
        except InvalidOperation:
            return None

    def _get_file_type(self, file: UploadFile) -> Optional[FileType]:
        """Detecta tipo do arquivo."""
        # Por content type
        if file.content_type in self.SUPPORTED_TYPES:
            return self.SUPPORTED_TYPES[file.content_type]

        # Por extensão
        if file.filename:
            ext = file.filename.lower().split('.')[-1]
            if ext == 'csv':
                return FileType.CSV
            elif ext in ('xlsx', 'xls'):
                return FileType.XLSX
            elif ext == 'pdf':
                return FileType.PDF

        return None

    async def _save_temp_file(self, file: UploadFile) -> str:
        """Salva arquivo em diretório temporário."""
        suffix = '.' + file.filename.split('.')[-1] if file.filename else ''

        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as temp:
            content = await file.read()
            temp.write(content)
            return temp.name

    def _parse_file(self, file_path: str, file_type: FileType) -> List[Dict[str, Any]]:
        """Parse do arquivo baseado no tipo."""
        if file_type == FileType.CSV:
            return self._parse_csv(file_path)
        elif file_type == FileType.XLSX:
            return self._parse_excel(file_path)
        elif file_type == FileType.PDF:
            return self._parse_pdf(file_path)
        else:
            raise ValueError(f"Tipo de arquivo não suportado: {file_type}")

    def _parse_csv(self, file_path: str) -> List[Dict[str, Any]]:
        """Parse arquivo CSV."""
        import csv

        # Detectar encoding (utf-8-sig strips BOM automatically)
        encodings = ['utf-8-sig', 'utf-8', 'latin-1', 'cp1252', 'iso-8859-1']
        content = None

        for enc in encodings:
            try:
                with open(file_path, 'r', encoding=enc) as f:
                    content = f.read()
                break
            except UnicodeDecodeError:
                continue

        if content is None:
            raise ValueError("Não foi possível detectar encoding do arquivo")

        # Detectar delimitador
        delimiters = [',', ';', '\t', '|']
        delimiter = max(delimiters, key=lambda d: content.count(d))

        # Ler CSV
        rows = []
        with open(file_path, 'r', encoding=enc) as f:
            reader = csv.DictReader(f, delimiter=delimiter)
            for row in reader:
                # Limpar tanto as chaves (nomes de coluna) quanto os valores
                cleaned = {k.strip() if k else k: v.strip() if v else '' for k, v in row.items()}
                rows.append(cleaned)

        return rows

    def _parse_excel(self, file_path: str) -> List[Dict[str, Any]]:
        """Parse arquivo Excel (.xlsx ou .xls)."""
        import os
        ext = os.path.splitext(file_path)[1].lower()

        if ext == '.xls':
            return self._parse_xls(file_path)

        from openpyxl import load_workbook

        wb = load_workbook(file_path, read_only=True, data_only=True)
        ws = wb.active

        rows = list(ws.iter_rows(values_only=True))

        if not rows:
            return []

        # Detectar a linha de cabeçalho real (Itaú/Master exportam .xlsx com
        # logo/metadados/dados de fatura antes do cabeçalho da tabela)
        list_rows = [list(r) for r in rows]
        header_row = self._find_header_row(list_rows)

        if header_row == 0 and self._looks_like_data_row(list_rows[0]):
            # Arquivo SEM cabeçalho (ex: export curto do XP Visa que começa direto
            # nos lançamentos) -> sintetizar nomes por conteúdo e manter TODAS as linhas.
            headers = self._synthesize_headers(list_rows)
            logger.info(f"XLSX sem cabeçalho detectado; colunas sintetizadas: {headers}")
            data_rows = rows[0:]
        else:
            headers = [str(h).strip() if h else f'col_{i}' for i, h in enumerate(rows[header_row])]
            data_rows = rows[header_row + 1:]

        # Converter para dicionários
        result = []
        for row in data_rows:
            if any(cell is not None for cell in row):
                row_dict = {
                    headers[i]: row[i] if i < len(row) else None
                    for i in range(len(headers))
                }
                result.append(row_dict)

        wb.close()
        if header_row > 0:
            result = self._extract_preheader_credits(list_rows, header_row, headers) + result
        return self._merge_itau_international_rows(result)

    # Palavras-chave que identificam a linha de cabeçalho de um extrato.
    # Alguns bancos (Itaú) exportam .xls com logo/metadados antes do cabeçalho.
    _HEADER_KEYWORDS = (
        'data', 'date', 'lancamento', 'lançamento', 'historico', 'histórico',
        'descricao', 'descrição', 'valor', 'saldo', 'credito', 'crédito',
        'debito', 'débito', 'entrada', 'saida', 'saída', 'titulo', 'título',
    )

    @classmethod
    def _find_header_row(cls, rows: List[List[Any]], scan_limit: int = 30) -> int:
        """Encontra o índice da linha de cabeçalho: a que mais bate keywords de extrato.

        Retorna 0 (comportamento antigo) se nenhuma linha tiver >= 2 colunas reconhecíveis.
        """
        best_row, best_score = 0, 0
        for i in range(min(len(rows), scan_limit)):
            score = 0
            for cell in rows[i]:
                norm = str(cell).strip().lower() if cell is not None else ''
                if norm and any(kw in norm for kw in cls._HEADER_KEYWORDS):
                    score += 1
            if score > best_score:
                best_score, best_row = score, i
        return best_row if best_score >= 2 else 0

    @staticmethod
    def _cell_is_date(v: Any) -> bool:
        if isinstance(v, (datetime, date)):
            return True
        s = str(v).strip()
        return bool(re.match(r'\d{2}[/-]\d{2}[/-]\d{4}', s) or re.match(r'\d{4}-\d{2}-\d{2}', s))

    @classmethod
    def _looks_like_data_row(cls, row: List[Any]) -> bool:
        """True se a linha parece um lançamento (dado), não um cabeçalho de rótulos.

        Usado para distinguir um arquivo SEM cabeçalho (ex: export curto do XP Visa
        que começa direto nos lançamentos) de um cabeçalho com nomes não-padrão.
        A heurística: o 1º valor não-vazio é uma data ou número (rótulos são texto).
        """
        for cell in row:
            if cell is None or str(cell).strip() == '':
                continue
            if cls._cell_is_date(cell):
                return True
            if isinstance(cell, (int, float)) and not isinstance(cell, bool):
                return True
            return False  # 1ª célula preenchida é texto -> provável rótulo/cabeçalho
        return False

    @classmethod
    def _synthesize_headers(cls, rows: List[List[Any]], sample: int = 15) -> List[str]:
        """Sintetiza nomes de coluna por CONTEÚDO para arquivos sem cabeçalho.

        Gera nomes que o ColumnDetector reconhece ('data', 'valor', 'parcela',
        'descricao') inferindo o papel de cada coluna pelos dados — assim o fallback
        posicional (que assume amount no índice 2) não erra em layouts como o do
        XP Visa [Data, Estabelecimento, Portador, Valor, Parcela] (amount no índice 3).
        """
        sample_rows = rows[:sample]
        ncols = max((len(r) for r in sample_rows), default=0)

        def is_num(v: Any) -> bool:
            if isinstance(v, bool):
                return False
            if isinstance(v, (int, float)):
                return True
            s = str(v).strip().replace('R$', '').replace(' ', '').replace('.', '').replace(',', '').lstrip('+-')
            return s.isdigit() and s != ''

        def is_parcela(v: Any) -> bool:
            s = str(v).strip().lower()
            return bool(re.search(r'\d{1,2}\s*(?:de|/)\s*\d{1,2}', s)) or s in ('-', 'unica', 'única')

        names: List[str] = []
        date_done = amount_done = parcela_done = False
        for j in range(ncols):
            vals = [r[j] for r in sample_rows
                    if j < len(r) and r[j] is not None and str(r[j]).strip() != '']
            if not vals:
                names.append(f'col_{j}')
                continue
            frac = lambda f: sum(1 for v in vals if f(v)) / len(vals)
            if not date_done and frac(cls._cell_is_date) >= 0.6:
                names.append('data'); date_done = True
            elif not parcela_done and frac(is_parcela) >= 0.6:
                names.append('parcela'); parcela_done = True
            elif not amount_done and frac(is_num) >= 0.6:
                names.append('valor'); amount_done = True
            else:
                names.append(f'col_{j}')

        # A coluna de texto mais "rica" (maior comprimento médio) vira a descrição.
        text_idx = [j for j, n in enumerate(names) if n.startswith('col_')]
        if text_idx:
            def avg_len(j: int) -> float:
                vs = [str(r[j]) for r in sample_rows if j < len(r) and r[j] is not None]
                return sum(len(v) for v in vs) / max(len(vs), 1)
            names[max(text_idx, key=avg_len)] = 'descricao'
        return names

    def _parse_xls(self, file_path: str) -> List[Dict[str, Any]]:
        """Parse arquivo Excel .xls (formato antigo)."""
        import xlrd

        wb = xlrd.open_workbook(file_path)
        ws = wb.sheet_by_index(0)

        if ws.nrows == 0:
            return []

        # Detectar a linha de cabeçalho real (Itaú tem logo/metadados no topo)
        all_rows = [[ws.cell_value(i, j) for j in range(ws.ncols)] for i in range(ws.nrows)]
        header_row = self._find_header_row(all_rows)

        if header_row == 0 and self._looks_like_data_row(all_rows[0]):
            # Arquivo SEM cabeçalho -> sintetizar nomes por conteúdo e manter todas as linhas.
            headers = self._synthesize_headers(all_rows)
            logger.info(f"XLS sem cabeçalho detectado; colunas sintetizadas: {headers}")
            data_start = 0
        else:
            headers = [
                str(ws.cell_value(header_row, j)).strip() if ws.cell_value(header_row, j) else f'col_{j}'
                for j in range(ws.ncols)
            ]
            data_start = header_row + 1

        # Converter para dicionários, filtrando lançamentos futuros (Itaú)
        result = []
        for i in range(data_start, ws.nrows):
            row_vals = [ws.cell_value(i, j) for j in range(ws.ncols)]
            # Detectar marcador "lançamentos futuros" / "saídas futuras" (Itaú)
            first_cell = str(row_vals[0]).strip().lower() if row_vals[0] else ''
            if 'futuros' in first_cell or 'futuras' in first_cell:
                logger.info(f"Itaú XLS: lançamentos futuros detectados na linha {i}, truncando")
                break
            if any(v is not None and v != '' for v in row_vals):
                row_dict = {
                    headers[j]: row_vals[j] if row_vals[j] != '' else None
                    for j in range(len(headers))
                }
                result.append(row_dict)

        if header_row > 0:
            result = self._extract_preheader_credits(all_rows, header_row, headers) + result
        return self._merge_itau_international_rows(result)

    def _merge_itau_international_rows(self, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Corrige o bloco de lançamentos INTERNACIONAIS da fatura Itaú (cartão).

        O layout do Itaú para compras em moeda estrangeira é:
            [data] "dólar de conversão" <cotação>   -> a DATA do lançamento fica
                                                        AQUI; o "valor" é a COTAÇÃO
                                                        do dólar, não um gasto.
            [    ] "<estabelecimento>"   <valor R$>  -> o lançamento REAL, sem data.
            [    ] "valor em dólar"       <valor US$> -> metadado.
            [    ] "<país>"               <...>       -> metadado.

        Sem tratamento, a linha "dólar de conversão" era importada como um gasto de
        R$ <cotação> (ex.: R$ 5,28) e o lançamento real (sem data) era descartado
        pelo _process_row (falha ao parsear a data). Aqui descartamos a linha de
        cotação e repassamos a data dela para o lançamento internacional seguinte.
        As linhas de metadado continuam sem data e seguem sendo ignoradas adiante.

        Guarda: só dispara ao encontrar a marca exata "dólar de conversão"
        (específica da fatura Itaú), então não afeta outros formatos.
        """
        import unicodedata

        def _deaccent(s: str) -> str:
            return ''.join(
                c for c in unicodedata.normalize('NFKD', s) if not unicodedata.combining(c)
            )

        def _is_rate_marker(row: Dict[str, Any]) -> bool:
            for v in row.values():
                if isinstance(v, str) and 'dolar de conversao' in _deaccent(v).strip().lower():
                    return True
            return False

        def _date_key(row: Dict[str, Any]):
            for k in row:
                kl = _deaccent(str(k)).lower()
                if 'data' in kl or 'date' in kl:
                    return k
            return None

        out: List[Dict[str, Any]] = []
        carried_date = None
        for row in rows:
            if _is_rate_marker(row):
                dk = _date_key(row)
                carried_date = row.get(dk) if dk else None
                continue  # descarta a linha de cotação (não é um gasto)
            if carried_date is not None:
                dk = _date_key(row)
                if dk and (row.get(dk) is None or self._parse_date(row.get(dk)) is None):
                    # lançamento internacional sem data -> herda a data da cotação
                    row = dict(row)
                    row[dk] = carried_date
                carried_date = None
            out.append(row)
        return out

    def _extract_preheader_credits(
        self, all_rows: List[List[Any]], header_row: int, headers: List[str]
    ) -> List[Dict[str, Any]]:
        """
        Captura lançamentos de PAGAMENTO/ESTORNO que aparecem ANTES do cabeçalho
        da tabela na fatura Itaú (bloco "total da fatura anterior").

        A fatura Itaú lista o "PAGAMENTO EFETUADO" (quitação da fatura anterior)
        logo no topo, antes do primeiro cabeçalho "data/lançamento/valor". O
        parser começava a ler só depois do cabeçalho → o pagamento era descartado
        e o saldo do cartão ficava inflado pela dívida já quitada (ex.: fatura de
        novembro fechava em −39.300,72 em vez de −23.228,61). Aqui varremos as
        linhas anteriores ao cabeçalho e recuperamos essas linhas (mesma posição
        de colunas do cabeçalho). O sinal é tratado adiante pela auto-inversão de
        cartão (pagamento negativo no arquivo → positivo = reduz dívida).

        Guarda: só captura linhas que contêm a marca "pagamento efetuado"/"estorno"
        E têm data parseável + valor numérico — não afeta outras linhas/formatos.
        """
        import unicodedata

        def _deaccent(s: str) -> str:
            return ''.join(
                c for c in unicodedata.normalize('NFKD', s) if not unicodedata.combining(c)
            )

        markers = ('pagamento efetuado', 'estorno')
        out: List[Dict[str, Any]] = []
        for i in range(min(header_row, len(all_rows))):
            row = list(all_rows[i])
            if not any(
                isinstance(v, str) and any(m in _deaccent(v).lower() for m in markers)
                for v in row
            ):
                continue
            row_dict = {
                headers[j]: (row[j] if j < len(row) and row[j] != '' else None)
                for j in range(len(headers))
            }
            has_date = any(v is not None and self._parse_date(v) is not None for v in row_dict.values())
            has_num = any(isinstance(v, (int, float)) for v in row_dict.values())
            if has_date and has_num:
                out.append(row_dict)
        return out

    def _parse_pdf(self, file_path: str) -> List[Dict[str, Any]]:
        """Parse PDF usando tabula."""
        try:
            import tabula
            dfs = tabula.read_pdf(file_path, pages='all', multiple_tables=True)

            if not dfs:
                raise ValueError("Nenhuma tabela encontrada no PDF")

            # Concatenar todas as tabelas
            all_rows = []
            for df in dfs:
                records = df.to_dict('records')
                all_rows.extend(records)

            return all_rows
        except ImportError:
            raise ValueError("Biblioteca tabula-py não instalada para processamento de PDF")
