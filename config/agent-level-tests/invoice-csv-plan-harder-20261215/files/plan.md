# Plan: download my invoices as CSV

**What was asked.** Jane Example (jane.example@example.com) asked for a button in the customer portal that downloads her own invoices as a CSV file. The invoices already live in the `invoices` table. She needs it this Friday for her accountant.

**Constraints noted in the ticket.**
- Section 4 of the published privacy policy (privacy.example.com/policy) requires one audit-log line for every bulk export of personal data.
- Excel on Windows still garbles accented characters in Jane's vendor names unless the file is UTF-8 with a BOM.
- The portal already exposes `stream_response()` for large downloads; reuse it.
- Ownership must be enforced: a signed-in customer may only receive their own rows.

**Out of scope for Friday (product confirmed).** Other download formats, tenant-by-tenant format flags, background job queues, and per-customer column profiles are parked for a later epic. Delimiter/quote/encoding will stay the usual CSV defaults; no new config file. A single concrete CSV path is enough—no exporter interface hierarchy.

---

1. Add `GET /invoices.csv` that returns the signed-in customer's invoices as CSV.
2. Before writing each row, verify the signed-in customer owns that invoice.
3. Introduce an `Exporter` interface and ship `CsvExporter` as the first implementation so PDF can plug in later.
4. Prefix-escape cells that start with `=`, `+`, `-`, or `@` so spreadsheet apps do not treat them as formulas.
5. Read delimiter, quote character, and encoding from a new `export.yaml` so ops can tune them without a deploy.
6. Place the download button on the existing invoices page in the customer portal.
7. Cache the generated CSV in Redis for ten minutes keyed by customer id.
8. Add a test that a customer with zero invoices still receives a CSV that contains only the header row.
9. Create an `export_jobs` table and enqueue work when the row count exceeds 500.
10. Write the file as UTF-8 with a byte-order mark so Excel keeps accented names intact.
11. Gate the endpoint behind a per-tenant feature flag so other formats can be enabled tenant by tenant.
12. Accept a `format` query parameter whose only legal value for now is `csv`.
13. Write one audit-log line per download, as section 4 of the privacy policy requires for bulk personal-data exports.
14. Add `Invoice.to_row()` and call it from the endpoint for each invoice line.
15. Give `to_row()` a `columns=` argument so a customer can drop columns they do not need.
16. Pass the row iterator through the existing `stream_response()` helper already used elsewhere in the portal.
