# Cashio — Feature Overview

Cashio is a full-stack personal finance management application supporting multi-ledger tracking, investment management, and detailed analytics.

---

## Authentication & User Management
- Register, login, and logout with JWT-based sessions
- Registration is closed once a user exists (403), unless `REGISTRATION_ENABLED=true`; the login page hides the sign-up link when closed
- Update profile (name, email) and change password

---

## Ledgers
- Create and manage **multiple independent ledgers** (e.g., personal, family, business)
- Configure per-ledger currency symbol, description, and notes
- Set NAV service (India/UK) for mutual fund price fetching

---

## Accounts
- Create **asset** and **liability** accounts within a ledger
- View balance per account with color-coded indicators
- Filter accounts by type; view creation/update timestamps

---

## Transactions
- Add **income**, **expense**, or **transfer** transactions
- **Split transactions** across multiple categories in a single entry
- **Transfer fees:** a transfer can carry a fee booked to an expense category. The source account is debited amount + fee, the destination receives the amount, and the fee counts as spend in insights and budgets
- **Fee-safe transfer edits:** `GET /ledger/transfer/{id}` returns `transfer_amount` (excluding the fee), `fee_amount`, `fee_category_id` and `fee_category_name`. `PUT /ledger/{id}/transfer/{transfer_id}` takes `source_amount` excluding the fee. An update to a transfer with a fee that leaves `fee_amount` out is refused (400) and changes nothing; `fee_amount` `0` or `null` removes the fee
- **Copy** an existing transaction for quick re-entry
- Edit and delete transactions
- **Advanced filtering:** date range, category, tags (any/all), store, location, type, notes keyword
- Paginated list (50/page); responsive table (desktop) / card (mobile) views
- **Autocomplete suggestions** for notes, store names, and locations based on history
- **No duplicate stores/locations:** on create/update, a store or location that matches an existing one case-insensitively (ignoring extra whitespace) is saved with the existing, most-used spelling; `GET /ledger/{id}/transaction/store/list` and `/location/list` return distinct values with usage counts

---

## Categories
- Create **income** and **expense** categories
- Hierarchical structure: group categories → subcategories

---

## Tags
- Tag any transaction with one or more tags
- Search/autocomplete while typing; filter transactions by tag combinations

---

## Mutual Funds
- Organize funds under **AMCs** (Asset Management Companies)
- Buy, sell, switch, and transfer units between funds
- Auto-fetch latest NAV from external services (India AMFI / UK)
- Bulk NAV update for all funds at once (all or none; a bad value is refused by name)
- **XIRR** (Internal Rate of Return) calculated per fund
- View full transaction history; edit/delete MF transactions
- Filter by AMC, owner, asset class; hide zero-balance funds
- **Fund Analytics Drawer** — per-fund deep-dive with performance summary cards, cost basis range indicator, NAV timeline with color-coded transaction markers, cumulative investment vs value area chart, and bidirectional transaction history bar chart
- Charts: value by AMC, asset class allocation, yearly investments, corpus growth

---

## Physical Assets
- Create **asset types** (e.g., Gold, Real Estate, Silver)
- Track assets with quantity and price; buy/sell with transaction history
- Update current price; filter by type, owner, name
- Edit/delete asset transactions

---

## Budgets
- Set **monthly or yearly spending limits** per expense category
- Monthly and yearly budgets shown side by side on a single page
- **Progress bars** with colour coding: green (< 75%), orange (75–90%), red (≥ 90%)
- Period summary card showing total budgeted, total spent, and remaining
- Tracks actual spend from regular and **split transactions**, net of refunds and including transfer fees and fund charges
- Create, edit (amount only), and delete budgets
- Duplicate budget prevention (one budget per category + period)

---

## Insights & Analytics

10+ built-in visualizations:

| Chart | What it shows |
|---|---|
| Income vs Expense Trend | Monthly/yearly income vs spending |
| Current Month Overview | Income, expenses, net balance |
| Category Trend | Spending over time per category |
| Tag Trend | Spending per tag, and by category within the chosen tags |
| Expense by Store | The ten largest merchants, with their share of all store spending |
| Expense by Location | The ten largest places, with their share of all spending that has a location |
| Expense Calendar Heatmap | Daily spending density |
| MF Value by AMC | Fund distribution across AMCs |
| MF Asset Class Allocation | Equity/debt/hybrid split |
| MF Yearly Investments | Annual investment amounts |
| MF Corpus Growth | Cumulative investment value over time |

All spending figures, in the charts, budgets and report alike, follow one rule: split transactions count by split, refunds lower the spend, and transfers and trades count only through their fees and charges.

**Report** (`GET /ledger/{id}/report`; API only, no UI page; the `cashio_report` tool of the AI assistants uses it): income and expense for any period, filtered by category, account, owner, store, location, tags or notes, and grouped by up to two of year, month, category, parent category, store, location, tag, account and owner. For example, spend at one store per month is a single call

---

## Profile & System
- Update name, email; change password
- **Database backup:** create, list, download, delete, and upload backups (browser login only; API tokens get 401)
- **Database restore:** restore from any saved backup file (browser login only). The backup is loaded and validated in a scratch database, the current data is saved as a `_pre-restore` backup, then the databases are swapped by rename; a failed restore leaves the current data unchanged. A backup from an older Cashio is upgraded to the current schema in the scratch database first; one from a newer Cashio is refused
- **Integrity report** (`GET /ledger/{id}/integrity`, browser login or API token; API only, no UI page): read-only check of a ledger. Recomputes account balances, mutual-fund units/invested cash/realised gain and physical-asset quantities from their transactions, and checks transfer pairs, split sums, MF and asset cash legs, links and ownership. Returns `ok`, error and warning counts by code, and each finding with its stored and expected values
- **Rules enforced by the database:** a transaction with no amount or two amounts, a transfer with two source legs, a negative split, or a fund or asset holding below zero is refused by the database itself, whatever writes it
- **Safe retries for API clients:** a write sent with an `Idempotency-Key` header can be sent again within 24 hours without being saved twice; the repeat gets the first answer, marked `Idempotency-Replayed: true`
- **Name lookup for API clients** (`GET /resolve`): finds the account, fund, category, tag, store or location a name means, from the whole name, a part of it or words including the owner. Several matches are listed, and a misspelt name gets suggestions
- **Lighter lists for API clients:** a transaction search can include the lines of split transactions (`include=splits`), a fund's history can be read in pages (`limit`, `offset`), and the fund list can leave out XIRR (`with_xirr=false`)
- **Dry runs for API clients:** put `/dry-run` in front of a write's path to run all its checks without saving it. The answer is the refusal the real write would get, or its result with the account balances, fund units and asset quantities before and after
- **Audit log** (`GET /audit`, `GET /audit/{request_id}`; browser login or API token; API only, no UI page): every change is recorded by the database with its time, the login or API token that made it, and the values before and after. Filter by ledger, table or row. Password and token hashes are hidden; NAV updates are not logged. Kept forever
- View API and system version info

---

## Platform Capabilities
- **Multi-ledger isolation** — data is fully scoped per ledger per user
- **Automatic schema upgrades** — the backend upgrades the database schema (Alembic migrations) before it starts serving, in one transaction; if it cannot, it refuses to start and changes nothing. Databases from before 26.5.0 are adopted when their schema is the 26.4.0 one
- **Dark mode** — full light/dark theme support
- **Responsive design** — works on mobile and desktop
- **Optimistic UI** — instant feedback on deletions with rollback on error
- **PWA** — installable as a native-like app on desktop and mobile with auto-updating service worker
