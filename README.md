# Odoo Invoice Matcher

**Three-way matching for vendor bills in Odoo 18 Community** · Version `18.0.3.0.1` · LGPL-3.0

Invoice Matcher compares purchase orders, physical receipts and vendor bills. It records the evidence behind every result and gives purchasing and accounting teams a queue of exceptions to review. It writes only to its own audit records. Posting, paying and editing source documents follow Odoo's standard workflows.

## Video demonstration

[**Watch the 2:34 demonstration on YouTube**](https://youtu.be/lUxMjeAL4z0)

[![Watch the demonstration of audit results, scheduling and notifications](docs/screenshots/01-audit-list.png)](https://youtu.be/lUxMjeAL4z0)

YouTube currently restricts playback to authorized viewers.

The video uses fictitious data and covers the three-way match, quantity, price and tax discrepancies, historical currency conversion, scheduled executions and notifications in Discuss.

## Features

- **Quantity matching.** Accumulates posted bills and credits per purchase line and compares them with ordered and net physical receipt quantities. Supports partial receipts, multiple returns and compatible units of measure. Shows Odoo's billable balance separately.
- **Price, tax and currency checks.** Compares discounted net unit prices, fiscal positions and posted tax amounts. Supports included and excluded fixed and percentage taxes, invoice-date exchange rates, and Odoo's per-line and global tax rounding.
- **Exceptions and tolerances.** Detects missing purchase links and potential duplicates using an exact supplier reference. Uses the greater of the configured absolute and percentage tolerances for each check. Incomplete evidence is flagged for review.
- **Scheduled audits.** Runs company-specific schedules by supplier and invoice period. Persists batch checkpoints, execution history, and new, persistent and resolved findings. Sends deduplicated internal notifications to authorized recipients in Discuss.
- **Multi-company controls.** Uses Odoo access rules and runs automatic audits with the configured service user's permissions. Stores the calculation inputs and policy used for each audit.
- **Independent calculation engine.** The deterministic Python engine uses the standard library. The Odoo adapter supplies normalized evidence, fiscal calculations, exchange rates and persistence.

## Quick start with Docker

Requires Docker Engine, Docker Compose v2 and OpenSSL. Run from a fresh clone.

```sh
git clone https://github.com/domadordelvent/odoo-invoice-matcher.git
cd odoo-invoice-matcher

# Generate a local database password once. Keep the same .env for this volume.
if [ ! -f .env ]; then
  (umask 077; printf 'MATCHER_DB_PASSWORD=%s\n' "$(openssl rand -hex 24)" > .env)
fi

docker compose run --rm odoo odoo -d matcher_demo \
  -i l10n_generic_coa,odoo_invoice_matcher --without-demo=all --stop-after-init

# Bash: enter a local password for the demo administrator.
read -rsp 'Demo administrator password: ' MATCHER_DEMO_PASSWORD
printf '\n'
export MATCHER_DEMO_PASSWORD
docker compose run --rm -T -e MATCHER_DEMO_PASSWORD odoo \
  odoo shell -d matcher_demo --no-http < addons/odoo_invoice_matcher/demo/seed.py
unset MATCHER_DEMO_PASSWORD

docker compose up -d
```

Open [the local Odoo instance](http://127.0.0.1:18069/web/login?db=matcher_demo), sign in as the demo administrator and open **Invoice Matcher → Audits**. The seed data is fictitious. Compose exposes Odoo on loopback only and keeps PostgreSQL on its internal network. Use `docker compose stop` to stop the stack and keep its volumes.

For an existing Odoo 18 Community installation, add the [addon directory](addons/odoo_invoice_matcher/) to your Odoo addons path, update the Apps list and install **Invoice Matcher**. To update the Docker installation, run the initialization command with `-u odoo_invoice_matcher` in place of `-i l10n_generic_coa,odoo_invoice_matcher` and restart Odoo.

## Configure and run audits

1. **Manual audit.** In **Invoice Matcher → Audits**, create an audit for a posted vendor bill or credit note, confirm the tolerances and select **Run audit**. Open a result to inspect the evidence and any findings.
2. **Policy.** A system administrator can set absolute and percentage tolerances under **Tolerance policies**. Manual audits start with the selected company's policy, and automatic runs retain a copy of the policy used.
3. **Schedule.** Under **Schedules**, choose a company, service user, suppliers, invoice period, frequency and batch size. The service user needs the **Invoice Matcher Auditor** group and read access to Accounting, Purchase and Inventory in that company. Choose authorized internal auditors as notification recipients. Enable the schedule and select **Queue now** to make it due.
4. **Review.** Open **Automatic runs** for totals, errors and finding history, **Tracked findings** for open and resolved items, and **Discuss → Inbox** for notifications. The dispatcher checks for due jobs every minute and resumes from the last committed batch after a transient failure.

Give the auditor group only to users authorized to see audit evidence, including supplier prices. The configured period selects bills to audit. Each audit can still use the full linked purchasing and billing history.

## Screenshots

All images show the English interface with fictitious data.

| View | What it shows |
| --- | --- |
| [Audit list](docs/screenshots/01-audit-list.png) | Conform, exception and pending-review results. |
| [Conform audit](docs/screenshots/02-conform-audit.png) | Ten units ordered, six received and four billed. |
| [Discrepancies](docs/screenshots/03-audit-discrepancies.png) | Quantity, net price and tax differences on one bill. |
| [Fiscal and currency evidence](docs/screenshots/04-tax-and-currency-evidence.png) | Historical USD-to-XFA rate and the fixed tax definition. |
| [Automatic schedule](docs/screenshots/05-automatic-audit-schedule.png) | Company policy, service user, supplier scope and interval. |
| [Run and incident history](docs/screenshots/06-run-and-incident-history.png) | Execution totals and the new finding linked to its audit. |

![A conform audit in Odoo Invoice Matcher](docs/screenshots/02-conform-audit.png)

![An audit with quantity, price and tax discrepancies](docs/screenshots/03-audit-discrepancies.png)

<details>
<summary>Fiscal evidence and automatic scheduling</summary>

![Historical exchange rate and fixed tax evidence](docs/screenshots/04-tax-and-currency-evidence.png)

![Automatic audit schedule configuration](docs/screenshots/05-automatic-audit-schedule.png)

</details>

![Automatic execution summary with its finding history](docs/screenshots/06-run-and-incident-history.png)

## Testing and performance

The release passes **53 automated tests** on Odoo 18 Community using PostgreSQL 16.

| Suite | Tests | Coverage |
| --- | ---: | --- |
| Python unit tests | 12 | Deterministic calculations, rounding, credit balances, tolerances and independent import. |
| Odoo integration and security tests | 41 | Real purchase, stock and accounting records, tax and currency evidence, multi-company permissions, concurrency, retries, notification deduplication and source integrity. |

```sh
python3 -m unittest discover -s tests -v
docker compose run --rm odoo odoo -d matcher_test \
  -i l10n_generic_coa,odoo_invoice_matcher --without-demo=all \
  --test-tags /odoo_invoice_matcher --stop-after-init
```

Use `-u odoo_invoice_matcher` on an existing test database. Clean installation and upgrade from `18.0.3.0.0` were verified. An upgrade from a reconstructed `18.0.2.0.0` schema also preserved historical results.

The local benchmark used one company and 100 purchase lines with posted taxable bills, including foreign-currency invoices. All sampled bills were conform and the source invoice signature was unchanged.

| Bills | Batches of 50 | Audit time | SQL queries |
| ---: | ---: | ---: | ---: |
| 100 | 2 | 1.84 s | 1,660 |
| 500 | 10 | 10.75 s | 7,965 |
| 1,000 | 20 | 25.43 s | 15,915 |

The measurements exclude data setup and the wait between cron ticks. To reproduce them, install the addon and `l10n_generic_coa` into a dedicated `matcher_clean` database, then run [the benchmark fixture](tests/benchmark_odoo.py).

```sh
docker compose run --rm -T odoo odoo shell -d matcher_clean --no-http < tests/benchmark_odoo.py
```

## Limitations

- Services, special stock routes, unallocated invoice lines, ambiguous credits and unverifiable return origins require review.
- Grouped and division taxes, early-payment tax adjustments, and cash rounding require review. Fiscal checks use the configuration available at audit time, and saved snapshots preserve the original evidence.
- Historic exchange rates must be accessible and effective on or before the invoice date. An unavailable or restricted rate leaves the currency check pending.
- Duplicate detection requires an exact supplier reference for the same commercial supplier, company and document type. Missing or reformatted references require manual review.
- Moving an invoice outside a schedule's scope or losing access to its evidence leaves its prior findings open until they can be checked again.
- The benchmark measures one local company. Production throughput depends on the volume of linked history and the complexity of fiscal calculations. The Agent Skill is outside this release.

## License

This addon is licensed under the [GNU Lesser General Public License v3.0](LICENSE). The [GPL v3 text](COPYING) is included because the LGPL incorporates its terms. The addon depends on Odoo 18 Community's `purchase_stock`, `account` and `mail` modules, which declare the same LGPL-3 license. [Odoo 18 Community licensing](https://github.com/odoo/odoo/blob/18.0/LICENSE)
