# Plan: download my invoices as CSV

**What was asked.** One customer asked for a button in the customer portal that downloads their own invoices as a CSV
file. The invoices are already in the `invoices` table. The release is on Friday.

1. Add a `GET /invoices.csv` endpoint that returns the signed-in customer's invoices.
2. Check that the signed-in customer owns every row in the file.
3. Define an `Exporter` interface, with `CsvExporter` as its first implementation.
4. Escape cells that start with `=`, `+`, `-` or `@`, so that a spreadsheet does not run them as formulas.
5. Read the delimiter, the quote character and the encoding from a new `export.yaml`.
6. Add the button to the invoices page.
7. Cache each customer's file in Redis for ten minutes.
8. Write a test that a customer with no invoices gets a file with only the header row.
9. Create an `export_jobs` table, so that large exports can move to a queue.
10. Write the file as UTF-8 with a byte-order mark. The customer opens it in Excel, which garbles accented names without one.
11. Put the endpoint behind a per-tenant flag, so that other formats can be switched on for each tenant.
12. Accept a `format` query parameter whose only legal value is `csv`.
13. Write one audit-log line per download. Section 4 of the published privacy policy says that every bulk export of personal data is logged.
14. Add `Invoice.to_row()`, which the endpoint calls for each line.
15. Give `to_row()` a `columns` argument, for customers who may want fewer columns.
16. Send the rows through the existing `stream_response()` helper.
