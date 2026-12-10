# Historical migration techniques

| Change | Before loading target models | Validation |
|---|---|---|
| Model merge | Record the old-to-new IDs. Include invoices, attachments, external IDs and polymorphic references in the inventory. | Resolve every source business key and trace dependent lines to the intended destination. |
| Field rename | Inventory database columns, ir.model.fields, binary attachment res_field, saved filters and export paths, including nested paths. | Run a saved search and export under a representative user. Compare values and groupings. |
| Changed cardinality | Group the old links by prospective inverse owner. Count collisions before choosing a mapping. | Compare distinct links and resolve ambiguous owners explicitly. |
| Timesheet changes | Record historical cost, employee, task hierarchy and company before target recomputation. | Compare hours and cost by employee, project and period. |
| Website documents | Detect legacy relation tables and optional MRP columns. Follow the old attachment to its product and filestore object. | Read the new product document and check checksum and visibility. |
| Website template copies | Compare site-specific QWeb content with its upstream counterpart before either changes. | Reapply stock updates to matching copies and explicitly test customized templates. |
| File-backed history retired by cleanup | Select the attachments to keep while the source filestore is mounted. Archive their bytes privately with size, SHA-1 and SHA-256, before target cleanup can remove the last reference. | Re-hash the archive and surviving attachments after migration. Check separately that the application still shows the history. |
| Translations and company properties | Inventory every language and company key, including defaults and missing values. | Compare ORM reads in multiple languages/companies and test fallback values. |

Evidence and applicability:
- 12 to 13, account, invoice-to-move mapping: https://github.com/OCA/OpenUpgrade/tree/13.0/addons/account/migrations/13.0.1.1
- 15 to 16, hr_timesheet, cost and derived task/employee dimensions: https://github.com/OCA/OpenUpgrade/tree/16.0/openupgrade_scripts/scripts/hr_timesheet/16.0.1.0
- 17 to 18, website_sale, attachment and translated badge conversions: https://github.com/OCA/OpenUpgrade/tree/18.0/openupgrade_scripts/scripts/website_sale/18.0.1.1
- Openupgradelib reference revision for field references, cardinality, JSONB translations and company values: https://github.com/OCA/openupgradelib/tree/08ee8d751d6df125973c41e927bca52ff76d884d/openupgradelib

Historical recipes supply checks and hypotheses. Apply literal mappings only to their documented source/target pair after inspecting the current copy.
