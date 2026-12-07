# Technology Data Ingestion Template

Copy-ready, data-free staging template for the **technology-bound** MOTEL track (`unmapped_entity_technology`).

Every `value:` and `share:` in `output/unmapped_entity_technology_TEMPLATE.yaml` is deliberately `null`. Copy the file, fill in values from your source, replace the `REPLACE WITH YOUR SOURCE` block, record `source_licence` and `redistribution_permitted`, and validate before harmonising or exporting.

## Workflow

1. **Copy & populate** `output/unmapped_entity_technology_TEMPLATE.yaml` into your staging file (e.g. `motel-db/unmapped_entity/unmapped_entities_<source>.yaml`, or in `$MOTEL_DATA/motel-db/unmapped_entity/` if any source forbids redistribution).
2. **Validate structure and licensing:**

   ```bash
   python tools/validate_unmapped.py <your-file>.yaml
   python tools/validate_unmapped.py <your-file>.yaml --strict   # gate on licensing
   ```

3. **Export directly to a flat CSV (no LLM or Step 2 required):**

   ```bash
   python tools/export_tabular.py <your-file>.yaml -o <your-file>.csv
   ```

   Only values backed exclusively by `redistribution_permitted: permitted` sources are exported by default.

4. **Harmonise into `motel-db/linked_entity/` (optional Step 2):**

   ```bash
   python 2_harmonise/harmonise.py <your-file>.yaml --no-llm     # deterministic exact match
   python 2_harmonise/harmonise.py <your-file>.yaml              # LLM-assisted matching
   ```

## See Also

- `../../ingestion_guide.md` — full staging contract and rules
- `../carrier_data/README.md` — symmetric template for carrier-bound data (prices, emission intensities, availability)
- `../refuel/` — full worked Python pipeline over an Excel workbook
