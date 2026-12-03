# Plano — Automação de Carga Semanal via Open Finance (Pluggy)

> Status: **plano aprovado para implementação** (decisões do usuário já tomadas).
> Objetivo: substituir a carga manual de extratos por uma sincronização semanal
> automática, mantendo o controle de revisão/validação de saldo que já existe hoje.

---

## 1. Decisões já tomadas (congeladas)

| Tema | Decisão |
|---|---|
| **Provedor** | **Meu Pluggy** (`api.pluggy.ai`) — plano gratuito p/ pessoa física, até **5 conexões** do mesmo titular, auto-update a cada 24h. |
| **Escopo** | **TUDO**: contas correntes + cartões de crédito + investimentos. |
| **Validação** | **Segurar o lote para revisão** (não gravar saldo errado) + **avisar em divergência**. Nada entra "cego". |
| **Agendamento** | **GitHub Actions cron** (o Render free hiberna; não dá para depender de scheduler interno sempre-ligado). |
| **Notificação** | **E-mail**. |

---

## 2. Visão geral do fluxo semanal

```
GitHub Actions (cron semanal)
        │  (dispara com segredo compartilhado)
        ▼
POST /api/v1/sync/run   ──►  SyncService
        │
        ├─ 1. Autentica no Pluggy (clientId+secret → API Key 2h)
        ├─ 2. Para cada ExternalConnection (item) ativa:
        │       ├─ PATCH /items/{id}  (força atualização)  → aguarda status UPDATED
        │       ├─ GET /accounts, /transactions (contas+cartões)
        │       └─ GET /investments                         (carteiras)
        ├─ 3. Normaliza → reusa ImportService (dedup + process_import)
        │       • contas/cartões → Transaction (status PENDING p/ revisão)
        │       • investimentos  → InvestmentSnapshot + InvestmentPosition
        ├─ 4. Reconciliação de saldo (cross-check vs saldo informado pelo Pluggy)
        └─ 5. Monta resumo (novas / duplicatas / divergências) → e-mail
```

Princípio central: **a camada Pluggy é só um novo "parser/fonte".** A ingestão,
dedup, categorização e validação de saldo **reusam o pipeline já testado**
(`ImportService`), em vez de reimplementar.

---

## 3. Pluggy — conceitos e endpoints usados

- **Connector**: a instituição (Itaú, XP, C6…). Cada banco é um connector.
- **Item**: uma *conexão autenticada* do usuário com um connector (1 item pode
  trazer N contas/cartões/investimentos daquela instituição). Até **5 items** no free.
- **Consentimento**: o item é criado **uma vez** via Pluggy Connect (widget/URL) —
  é o único passo interativo. Depois o backend só faz refresh via API.
- **Ciclo de vida do item**: `UPDATING → UPDATED` (ok) | `LOGIN_ERROR` /
  `WAITING_USER_INPUT` (precisa reconsentir — MFA/senha trocada).

**Chamadas (REST, JSON):**

| Passo | Método | Endpoint |
|---|---|---|
| Auth | `POST` | `/auth` → `{ apiKey }` (válida 2h) |
| Forçar sync | `PATCH` | `/items/{itemId}` |
| Status do item | `GET` | `/items/{itemId}` |
| Contas/cartões | `GET` | `/accounts?itemId=…` |
| Transações | `GET` | `/transactions?accountId=…&from=…&to=…&pageSize=…` (paginado) |
| Investimentos | `GET` | `/investments?itemId=…` |

Observações importantes:
- Transações do Pluggy têm **id estável** → usar como chave extra anti-duplicata.
- Pluggy devolve **saldo da conta** (`account.balance`) → usamos para o cross-check.
- Cartão de crédito no Pluggy: há `creditData` com data de vencimento/fechamento →
  alimenta o `card_payment_date` (que hoje inferimos do nome do arquivo).
- Investimentos: `/investments` traz posições (valor, quantidade, tipo) → viram
  `InvestmentPosition`; o total vira `InvestmentSnapshot.total_value`.

---

## 4. Modelo de dados novo

Nenhuma tabela nova para transações/snapshots (reusa as existentes). Só precisamos
mapear "item/conta do Pluggy" ↔ "conta interna" e registrar as sincronizações.

### 4.1 `ExternalConnection` (nova tabela `external_connections`)
Liga uma conta/cartão/carteira interna a uma conta do Pluggy.

| Campo | Tipo | Observação |
|---|---|---|
| `id` | PK | |
| `account_id` | FK `bank_accounts.id` | conta interna (corrente, cartão **ou** investimento) |
| `provider` | str | `"pluggy"` (extensível) |
| `pluggy_item_id` | str (index) | item do Pluggy |
| `pluggy_account_id` | str (index, nullable) | conta específica dentro do item (null p/ investimentos agregados) |
| `kind` | enum | `checking` / `credit_card` / `investment` (define a rota de ingestão) |
| `is_active` | bool | desliga sem apagar |
| `last_synced_at` | datetime | |
| `last_status` | str | `ok` / `login_error` / `divergence` / `error` |
| `last_cursor_date` | date (nullable) | janela incremental de transações |
| `notes` | str | |

> **Credenciais do Pluggy (clientId/secret) NÃO vão no banco** — vão em env var
> (ver §8). A tabela guarda só os *ids* públicos do item.

### 4.2 `SyncRun` (nova tabela `sync_runs`) — log de cada execução
`id`, `started_at`, `finished_at`, `trigger` (`cron`/`manual`), `status`,
`summary_json` (contagens por conta), `email_sent` (bool). Dá histórico/auditoria
e evita rodar duas vezes no mesmo dia.

---

## 5. Camada de ingestão (reuso do pipeline existente)

### 5.1 Contas correntes e cartões → `Transaction`
Adaptador `PluggyTransactionAdapter`: converte cada transação do Pluggy no mesmo
**dict de linha** que os parsers de arquivo produzem, e então reusa:
- `ColumnDetector`/mapping explícito (já temos os campos, mapping é fixo);
- **dedup existente** (`transaction_hash` + Layer 2 fuzzy `description_similarity`);
- **chave extra**: `pluggy_transaction_id` (campo novo opcional em `Transaction`,
  nullable+index) para dedup determinística quando disponível — complementa, não
  substitui, o hash/fuzzy (importante para retrocompatibilidade com o histórico
  carregado por arquivo);
- `card_payment_date` vem do `creditData` (não precisa inferir do nome);
- cria o `ImportBatch` com `filename = "pluggy:<item>/<conta> <periodo>"`.

**Revisão**: o lote é gravado mas **marcado para revisão** (não confirma saldo
automaticamente). Opções de implementação (decidir na Fase 2):
- (a) `ImportBatch.status = PENDING` + flag `needs_review` → transações criadas
  porém sinalizadas; **ou**
- (b) gravar como **dry-run persistido** (analyze) e só efetivar no "Aprovar".
> Recomendação: **(a)** — grava com `needs_review`, porque o dashboard/saldo já
> sabem lidar com batches; a tela de revisão só precisa de um filtro + botão
> "Aprovar/Reverter". Menos código novo.

### 5.2 Investimentos → `InvestmentSnapshot` + `InvestmentPosition`
Adaptador `PluggyInvestmentAdapter`: agrega as posições do item numa snapshot
**por conta de investimento, por data de sync**:
- `total_value` = soma das posições (consistente com a regra atual: saldo de conta
  investment vem do último snapshot, não de soma de transações);
- cada posição → `InvestmentPosition` com `asset_id` resolvido via `asset_matcher`
  (já existe) por nome/ticker; cria `Asset` novo se não casar;
- respeita o `UniqueConstraint(account_id, snapshot_date)` — se já houver snapshot
  do dia, **atualiza** em vez de duplicar.
> Reconciliação fina de aportes/resgates permanece como está hoje (é o gap já
> conhecido em `project_aportes_resgates_source.md`); a automação **não piora** isso —
> só garante o snapshot de patrimônio atualizado.

---

## 6. Validação de saldo e divergência

Para cada conta sincronizada:
1. Projeta o saldo interno após aplicar as novas transações.
2. Compara com o `account.balance` que o Pluggy informou.
3. Se `|diff| ≥ 0,01` (descontando offsets pré-existentes conhecidos, como o 0,01
   da conta 5): marca `last_status = divergence`, **não confirma** o saldo e inclui
   a conta na seção "⚠️ Divergências" do e-mail.
4. Reusa a lógica de cross-check de saldo já criada
   (`reconcile_daily_balance` + `daily_reconciliation+db_crosscheck`, commit `838b65e`).

Investimentos: compara `total_value` do snapshot novo vs `available_balance`/saldo
Pluggy quando existir; divergência só avisa (não bloqueia, pois marcação a mercado
varia por fonte).

---

## 7. Agendamento — GitHub Actions cron

`.github/workflows/sync-openfinance.yml`:
- `on: schedule: cron` semanal (ex.: segunda 09:00 BRT = `0 12 * * 1` UTC) +
  `workflow_dispatch` (rodar manual).
- Job: um `curl` autenticado para `POST https://gestao-contas-api.onrender.com/api/v1/sync/run`
  com header `X-Sync-Token: ${{ secrets.SYNC_TOKEN }}`.
- O endpoint faz o trabalho pesado no backend (Render acorda com o request).
- Timeout generoso + `--retry` (o Render free pode levar ~30-60s para acordar).
- **Segredos no GitHub**: `SYNC_TOKEN` (compartilhado com o backend). As credenciais
  Pluggy ficam **só no Render** (não no Actions), minimizando superfície.

> Alternativa considerada e descartada: scheduler interno (APScheduler) — não
> sobrevive à hibernação do Render free. GitHub Actions é a escolha.

---

## 8. Segurança e credenciais

Novas env vars (em `app/config.py` + painel Render):
- `PLUGGY_CLIENT_ID`, `PLUGGY_CLIENT_SECRET` — credenciais da API (Render apenas).
- `SYNC_TOKEN` — segredo compartilhado p/ autenticar o cron (Render + GitHub Secrets).
- `SYNC_EMAIL_TO`, e config SMTP (`SMTP_HOST/PORT/USER/PASS/FROM`) — ver §9.

Regras:
- Endpoint `/sync/run` exige **ou** JWT de admin **ou** `X-Sync-Token` válido.
- clientId/secret **nunca** no banco nem no frontend nem no repositório.
- O único passo que expõe credencial de banco é o **consentimento** (Pluggy Connect),
  feito pelo usuário no widget do Pluggy — o backend nunca vê senha de banco.

---

## 9. Notificação por e-mail

`EmailService` simples (SMTP via `smtplib`, sem dependência nova pesada):
- Enviado ao fim de cada `SyncRun`.
- Conteúdo: resumo por conta (novas / duplicatas / saldo ok?), seção destacada de
  **divergências** e de **items que precisam reconsentir** (`LOGIN_ERROR`).
- Assunto varia conforme resultado: `✅ Sync OK` / `⚠️ Sync com N divergências` /
  `⛔ Sync falhou`.
- Provedor sugerido: SMTP do Gmail (App Password) ou um transacional free (Resend/
  Brevo têm tier grátis). Decidir na Fase 4.

---

## 10. Endpoints novos (backend)

| Método | Rota | Função |
|---|---|---|
| `POST` | `/sync/run` | Dispara a sincronização (cron ou manual). Corpo opcional: `{ connection_ids?: [] }`. |
| `GET` | `/sync/runs` | Histórico de execuções (`SyncRun`). |
| `GET` | `/sync/connections` | Lista `ExternalConnection` + status. |
| `POST` | `/sync/connections` | Cadastra mapeamento item/conta Pluggy ↔ conta interna. |
| `PATCH` | `/sync/connections/{id}` | Ativa/desativa, reassocia conta. |
| `POST` | `/sync/connect-token` | Gera `connectToken` do Pluggy p/ o widget de consentimento. |
| `POST` | `/imports/batches/{id}/approve` | Aprova um lote em revisão (confirma saldo). |

Frontend (fase posterior, enxuto): tela "Sincronização" com lista de conexões +
status + botão "Sincronizar agora" + fila de lotes aguardando revisão (reusa a UI
de import existente).

---

## 11. Fases de implementação (incremental, cada fase testável)

> Regra do projeto: testar cada fase antes de seguir. Supabase é produção — usar
> **sandbox do Pluggy** nas fases 1-3 e só apontar p/ produção na fase 5.

1. **Fase 1 — Fundação & modelo** (sem tocar em dados reais)
   - Tabelas `external_connections`, `sync_runs`; migração blindada (try/except,
     padrão do commit `d2e8418`). Campo `pluggy_transaction_id` em `Transaction`.
   - Env vars + `PluggyClient` (auth + wrappers REST) com **sandbox**.
   - Teste: autenticar e listar connectors/sandbox.

2. **Fase 2 — Ingestão de contas/cartões** (reuso do `ImportService`)
   - `PluggyTransactionAdapter` + rota de dedup/criação com `needs_review`.
   - Teste: puxar transações sandbox de 1 conta → conferir dedup e revisão.

3. **Fase 3 — Investimentos**
   - `PluggyInvestmentAdapter` → snapshot/posições + `asset_matcher`.
   - Teste: snapshot sandbox não duplica no mesmo dia; total bate.

4. **Fase 4 — Orquestração, validação & e-mail**
   - `SyncService.run()` (loop de conexões + cross-check de saldo + `SyncRun`).
   - `EmailService` + template de resumo/divergência.
   - Teste: rodar `/sync/run` manual → e-mail chega com resumo correto.

5. **Fase 5 — Agendamento & produção**
   - `.github/workflows/sync-openfinance.yml` + secrets.
   - Consentir os bancos reais via Pluggy Connect (até 5 items); cadastrar
     `ExternalConnection`.
   - Teste: `workflow_dispatch` manual em produção → revisar 1º lote real → aprovar.
   - Só então deixar o cron semanal ligado.

---

## 12. Riscos, gaps e mitigações

- **Hibernação do Render free**: cron precisa de retry/timeout; 1ª request acorda o
  serviço. Mitigado no workflow.
- **Limite de 5 conexões**: priorizar Itaú + XP + C6 (+2 folga). Se faltar, agregar.
- **`LOGIN_ERROR`/MFA**: itens quebram quando o banco pede reautenticação → e-mail
  avisa e o usuário reconsente pelo widget. A automação **nunca** armazena senha.
- **Dedup com histórico de arquivos**: transações já carregadas por arquivo não têm
  `pluggy_transaction_id`; por isso mantemos **hash + fuzzy** como rede de segurança
  no período de sobreposição (não confiar só no id do Pluggy).
- **Aportes/resgates de investimento**: gap pré-existente (fonte autoritativa) —
  fora do escopo desta automação; ela só mantém o snapshot de patrimônio.
- **Cobertura Open Finance do Pluggy**: validar na Fase 1 que Itaú/XP/C6 (contas,
  cartões e investimentos) estão disponíveis no plano gratuito antes de prometer
  "tudo". Se investimentos de algum banco não vierem, mantém-se a carga por arquivo
  só para ele.
- **Custo**: R$ 0 — Meu Pluggy free (PF) + GitHub Actions (free tier) + SMTP free.

---

## 13. Próximo passo imediato

Confirmar o **provedor de e-mail** (Gmail App Password vs Resend/Brevo) e abrir a
conta **Meu Pluggy** (api.pluggy.ai) para obter `clientId/clientSecret` de sandbox.
Com isso, iniciar a **Fase 1**.
