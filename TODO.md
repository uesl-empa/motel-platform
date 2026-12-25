# Public Release TODO

This file tracks remaining work before the repository is announced publicly.

## Priority model

Decided 2026-08-24. The workflow has three stages and they are not equally important:

| Stage | Status | What it delivers |
| ----- | ------ | ---------------- |
| 1. `unmapped_entity` staging | **MUST** | Project data stored in a structured, citable form. This is the deliverable. |
| 2. `linked_entity` harmonisation | **Nice to have** | Controlled vocabularies, dedup, canonical units. This is what makes the data model-ready. |
| 3. Ontology mapping | **Not needed for this release** | TTL export for the knowledge graph. Kept working, off the critical path. |

Two consequences worth keeping in mind:

- A staging-only release is a **structured archive**, not a model-ready dataset.
  Canonical units, controlled attribute names, scope tokens, and source dedup are
  all produced by stage 2. Say so in the README rather than letting readers infer it.
- Staging data sits *closer* to the raw source than harmonised data does, so
  source-licence clearance gets harder under this priority, not easier.

## Blocking release

- [] **IMPORTANT — source-data licence clearance.** This is the one blocker that
      cannot be solved by writing code, and it carries legal exposure.

      `DATA_LICENSE` places everything in `motel-db/` under CC BY 4.0: anyone may
      reuse it, commercially, indefinitely. But MOTEL did not create most of that
      data. `motel-db/unmapped_entity/` publishes **2080 attribute values**
      extracted from **31 registered sources**, including the Danish Energy Agency
      technology catalogue, VSE, JRC, and a dozen journal articles behind
      `doi.org/10.1016/...`. As it stands the repository re-licenses other
      people's numbers under CC BY 4.0.

      Some of those are fine — JRC publications are typically CC BY, and the
      Danish catalogue is generally permissive. Journal articles under commercial
      publisher copyright typically are not: extracted data tables usually may not
      be republished.

      This gets *worse*, not better, under the staging-first priority. Staging
      records reproduce source values, column headers, and locators nearly
      verbatim, whereas a harmonised derivative is at least transformed.

      What has to happen:
      - go through all 31 rows of `motel-db/secondary/source.csv` and record, per
        source, whether its terms permit redistribution of extracted values
      - for any source that does not permit it: drop the values, or publish only
        the reference and let users fetch the numbers themselves
      - re-check after each new ingestion, including the Dübendorf project

      The fields to record it now exist (v0.3.0): `source_licence` and
      `redistribution_permitted` on both the staging `sources` block and
      `secondary/source.yaml`. Checked 2026-10-11 from Crossref, OpenAlex, the
      publishers' terms, and each report's copyright page (evidence in each row's
      `note`): 13 registry sources `permitted`, 10 `not_permitted`, 8 `unknown`;
      the 4 DAC sources are 2 `permitted`, 2 `not_permitted`.

      Still to do:
      - ask BFE (tables © Prognos / TEP / INFRAS) and OST; or recompute the OST
        gas compression values as reFuel's own
      - get the reFuel consortium's agreement for its own values (shares,
        conversion ratios, assumptions, interpolations)
      - identify "Speicherkapazität von Erdgas in der Schweiz (2017)"
      - Mutschler 2018 can move to `permitted` if the authors clear the preprint
      - 976 reFuel values still have **no source linked at all**. Traced
        2026-10-21 against the workbook: the ingestion is faithful, the workbook
        simply cites nothing for them. 861 sit in rows that cite sources for
        other attributes only (one-time CAPEX and OPEX, all `0` placeholders;
        TRL, maturity, uncertainty rating, fixed OPEX share, theoretical
        efficiency: reFuel's own assessments); 110 are in eight technologies
        whose rows cite nothing (CH4 pyrolysis, co-electrolysis, MeOH-to-jet,
        five storage tanks); 5 cite IDs missing from the workbook's Reference
        sheet (`EP2050+Exkurs`, `paper_biomass to syngas`,
        `report_wood to hydrogen`). Releasing the reFuel-own ones needs one
        explicit "reFuel TechDatabase, own assessment" source and the consortium
        agreement above.
      - when the reFuel open-data publication is out, use its link for the
        reFuel-derived sources (SRC_00032 points to PREMISE for now)

      Resolved 2026-10-21:
      - VSE Energiezukunft 2050 (2022, 2025; 89 citations) is treated as
        `permitted`: its model and data were produced by the team that
        maintains MOTEL.
      - Embedded Carbon (520 values) is linked to a new source, SRC_00032, the
        reFuel LCA computed with PREMISE v2.3.6 and ecoinvent v3.11, and is
        `permitted`: PSI confirmed that these aggregated results may be
        redistributed as long as no raw ecoinvent data is shared. Each value
        keeps its scenario and ecoinvent activity in its note.

      `tools/build_release.py` withholds every value not backed exclusively by
      `permitted` sources, and the data explorer is published from its output:
      226 of the 2050 reFuel linked values on 2026-10-20, 990 after the two
      decisions above; 1947 on 2026-12-07 after adding `SRC_00033`
      (`ReFuelTechDatabase2026`); **1695 released** (`5` `no_source`, `78`
      `not_permitted`, `178` `unknown`, `234` `placeholder`) on 2026-12-23, after
      dropping the zero one-time costs and relinking 80 values to their sources.
      12 of the 30 DAC staging values are released as well. All 178
      remaining `unknown` values in `linked_entity.yaml` sit on 7 internal
      reFuel/Empa methodological entries (`SRC_00007` ShareRef, `SRC_00002`
      ConversionParametrization, `SRC_00014` LinearInterpolation20202050,
      `SRC_00011` AssumptionPVcostProjection, `SRC_00012` EmpaPVOMAssumption,
      `SRC_00028` Empa2025, `SRC_00009` Assumption2025).

      Done 2026-10-20: the full data lives in the private `motel-data`
      repository, this repository carries only the release, and its history was
      rewritten without the restricted data (including 10 versions of the raw
      reFuel workbook). Still exposed: `motel-webapp`, which commits TTL copies
      built from the full database (left as it is for now).

      List the ones still needing a decision with:

          python tools/validate_unmapped.py motel-db/unmapped_entity --strict

      Once every source in `motel-db/unmapped_entity/` is cleared (note:
      `validate_unmapped.py --strict` no longer fails on `not_permitted`
      citations whose values were already withheld), add `--strict` to the CI
      workflow so an unrecorded licence fails the build.
- [] confirm attribute names follow the schema naming guidance (`ATTR_00019`
      `ChargingCapacityFactor`, `ATTR_00018` `Minimum Installation`, `ATTR_00023`/
      `ATTR_00024` `Minimum/Maximum Soc`, `ATTR_00011` `Operating Expenditure`,
      and `ATTR_00028` `Embedded Carbon` description mentioning DAC 100ktCO2).
- [] update `CITATION.cff` with final authors, affiliations, and release DOI.

## Nice to have — linked entity

- [] `hh.validate_linked_entities()` reports 201 source links to placeholder
      attributes (93 `[unregistered: ratios_in]`, 93 `[unregistered: ratios_out]`,
      15 `[unregistered: ALL]` on `LE_00111`–`LE_00116`; 0 sourceless linked
      entities remain). Re-harmonise or repair those historical links in
      `motel-data` (new runs now expand `ALL` and preserve `ratios_in`/`ratios_out`
      cleanly).
- [x] (2026-12-25) correct 13 wrong labels and split 7 merged technologies in
      `motel-data`; look processes up by name, inputs, and outputs; add
      `tools/check_labels.py`. The old and new IDs are in
      `motel-db/mapping/identifier_changes.csv`.
- [] decide whether the shared processes in `motel-db/mapping/label_exceptions.csv`
      (`PROC_00026`, `PROC_00028`) should be split into a CO2 and a CO/syngas route.
- [] ask reFuel.ch about the contradictions in the `note` column of
      `motel-db/secondary/technology.csv`, then remove the notes.
- [] keep the storage carrier when ingesting storage technologies. Without it,
      `tools/check_labels.py` can only check their labels for sharing.
- [] restructure the DAC staging records before harmonising them.
      `unmapped_entities_dac.yaml` holds 30 attributes, 28 of them unique and
      mostly single-use narrative labels (`early_full_scale_2030_net_removal_cost`,
      a free-text cost range as its value). Harmonised as-is they
      double the shared attribute vocabulary (28 -> 56). Model-ready staging would
      reuse existing attributes (for example a net removal cost in USD/tCO2), put
      the year in `time_index`, the range in `uncertainty.lower_value` /
      `upper_value`, and the route in `technology_variant` or `scope.scenario`.
- [] populate `motel-db/linked_entity_carrier/` — currently empty, and 0 of 28
      attributes are marked `applies_to: carrier`. Needs prices and emission
      factors under a licence that permits redistribution. Raw ecoinvent data
      is **not** redistributable (aggregated results computed with it may be,
      as for SRC_00032); check KBOB, BFE, and Swissgrid terms before ingesting.
- [] `data_category` (`linked_entity_carrier` only, e.g. `price` vs
      `emission_intensity` vs `availability`) is carrier-only by design, not an
      oversight like `scope.scenario` above — don't conflate the two when
      revisiting schema parity. A single `carrier_id` can carry several record
      types, so `data_category` disambiguates them; `linked_entity_technology`
      has no equivalent because `technology_type` / `technology_category` /
      `process_type` already classify the asset at ingest time, and per-record
      metrics are split by `attribute_id` instead. Revisit only if a technology
      use case emerges that actually needs the same kind of record-level split.
- [] in source, the LLM cannot identify which one is journal paper. Re-check with
      Claude: `source_type` is now constrained to the schema enum, where a journal
      paper is `article`.
- [] finish tracing the reFuel values that cite only the TechDatabase
      (`tools/trace_sources.py`; results in `motel-data/trace/`). 80 fixed OPEX
      percentages were relinked on 2026-12-23 and are marked auto-accepted: have a
      person check them, starting with `H2_RWGS_CO` 2030. 11 proposals are open
      (wind, electrolysis, fuel cell temperature).
- [] settle the wind turbine fixed OPEX percentage: 2.27 is stated, OPEX / CAPEX
      gives 1.56 to 1.68. Check VSE 2025.
- [] ask reFuel about three heaters and heat pumps whose operating temperature
      equals the minimum installation size (5, 5, 500).
- [] add a plausibility check to CI: OPEX % against OPEX / CAPEX, duplicate
      technology and year, costs rising over time.
- [] review generated mapping tables for duplicate records and rerun harmonisation
      where needed.
- [] decide whether carrier records need review coverage.
      `supplementary/review.csv` keys on `linked_entity_id`, so there is no path to
      review a `linked_entity_carrier` record. Cheaper to decide before records exist.
- [] check whether `motel-webapp` needs a matching change: `motel-db/` gained a
      top-level folder, and `attribute.csv` gained an `applies_to` column. Also
      confirm whether it reads `linked_entity` — if so, stage 2 has a consumer
      that assumes it exists.

## Not needed for this release — ontology

All verified against `uesl-empa/digicities-ontology` core on 2026-08-23. Kept
because the mapping step still runs and still produces valid TTL; none of it
blocks a staging-first release.

- [] publish a MOTEL ontology extension file. The ontology expects minted terms to
      be declared in a workspace `ontology/extensions/*.ttl` using the shared
      `dici_onto:` namespace, validated with `tools/validate_extension.py` (it
      checks that parents are declared, that labels and comments are present, and
      that no core term is redefined). MOTEL declares nothing today, yet the
      generated TTL uses 19 minted attribute classes (TRL, CAPEX, CAPEXPerCapacity,
      Lifetime, OPEX, InterestRate, the 3 carrier ones, ...) plus `EmbeddedCarbon`,
      `CapacityBasis`, `ConversionFactor`, `Introduced`, `IsMainInput`,
      `IsMainOutput`, `LCA_unit`, `ssp2_NDC`, `ssp2_PkBudg1000`, `Year`, and four
      `has...` predicates. Minting is the sanctioned workflow; leaving the terms
      undeclared is the gap.
- [] reuse `dici_onto:hasEnergyCarrierEnergyCostAttribute` for carrier price
      instead of minting `CarrierPrice`. It already exists in core, under
      `hasEnergyCarrierAttribute` -> `hasComponentAttribute`.
- [] mint `CarrierEmissionIntensity` properly. Core has **no** emission, carbon,
      intensity, or GWP term of any kind, so this one genuinely has to be created.
      Same for a carrier availability term; core has a `Resource` /
      `ResourceAttribute` branch (`RenewableResource`, `NonRenewableResource`) that
      may fit better than a carrier attribute.
- [] consider `CustomPhysicalRatioAttribute` as the category class for both price
      (EUR/kWh) and intensity (gCO2eq/kWh). It exists in core and is defined for
      exactly this shape: a unit that is a ratio of two QUDT units, carried as a
      string in `hasUnitLabel` with no `qudt:unit` IRI emitted.
- [] carrier-level modelling shape is confirmed OK: `EnergyCarrier` is a subclass
      of `Component`, and components carry attributes through `hasAttribute` /
      `hasComponentAttribute`, so attaching scoped attributes to a carrier instance
      is structurally valid. Still open: whether a price or intensity trajectory
      should stay one scoped instance per year, or use the core `FutureTimeSeries`
      class with `hasFutureTimeSeries`, which is defined for forecast and scenario
      projections.
- [] MOTEL emits `dici_onto:hasAttributeValue` for every attribute type, but
      `docs/attribute-types.md` in the ontology specifies `qudt:value` for
      `PhysicalAttribute`, `hasCategoricalValue` for `CategoricalAttribute`, and
      `hasTemporalValue` for `EventAttribute`. Only `SimpleValueAttribute`
      matches today. Affects the whole technology track, not just carrier.
- [] check the whole workflow again, after assessment_date was change to reference_year (link to ontology!?)
- [] map the 11 storage attributes (`ATTR_00017`–`ATTR_00027`, 202 warnings in `generator_core.py`) and 150 `EmbeddedCarbon` year-alignment gaps in `3_ontology_mapping/config/attribute_ontology_mapping.yaml`.

## DONE

- [x] (2026-12-23) validate the values, not only their structure, and correct what
      was clearly wrong: electrolysis fixed OPEX 0.04 -> 4 %, a duplicate methanol
      2040 record, 6 links and 25 access dates made up by the harmonisation LLM
      (see `CHANGELOG.md` in motel-data). The LLM is no longer asked for links or
      access dates.
- [x] (2026-12-23) withhold the zero one-time CAPEX and OPEX from the release as
      `placeholder`.
- [x] (2026-12-23) `harmonise.py` refuses a staging file that lies in another
      motel-db than the one it writes to; `tools/sync_linked.py` carries staging
      corrections over to the linked records.
- [x] (2026-12-07) guard against scope maps collapsing distinct raw quantities
      (`validate_scope_maps()` in `2_harmonise/harmonise_helpers.py`, called by
      both `validate_linked_entities()` and `validate_linked_entity_carrier()`).
- [x] (2026-12-07) make `tools/validate_unmapped.py --strict` withholding-aware
      (no false warning on `not_permitted` citations whose values and
      `source_notes` are already dropped) and warn at ingest when a live value
      or balancing share has no covering source (`no_source`).
- [x] (2026-12-07) add `tools/build_release.py --check-staging` and gate
      `1_ingest/examples` in CI so example staging files can never leak
      `not_permitted`, `unknown`, or unlinked values.
- [x] (2026-12-07) unify `2_harmonise/harmonise.py` across technology and
      carrier tracks, merge carrier `source_map.csv` / `carrier_map.csv` /
      scope maps in `carrier_data_helpers.py`, and expand `ALL` / preserve
      `ratios_in` & `ratios_out` during harmonisation and in `docs/build_data.py`.
- [x] (2026-12-07) ship `1_ingest/examples/technology_data/output/unmapped_entity_technology_TEMPLATE.yaml`,
      update `unmapped_carrier_data_TEMPLATE.yaml` with v0.3.0 licence fields,
      add standalone copyright-safe `tools/export_tabular.py` (CSV export from
      Stage 1 YAML or `motel-db`), and add `load_unmapped_data()` to
      `4_data_explore/exploration_utils.py`.

- [x] (2026-12-06) escape descriptions in `schema_human/helper_schema2human.ipynb`
      so a quote, backslash or line break no longer produces invalid YAML (#9).
- [x] (2026-12-06) `tools/check_schema_parity.py` in CI: the blocks shared by the
      technology and carrier schemas must stay identical, every top-level property
      must be classified as shared or track-specific, and the allow-list of
      intended differences cannot go stale (#10).
- [x] (2026-12-06) `tools/smoke_carrier_track.py` in CI: harmonises the carrier
      TEMPLATE with `use_llm=False` into a temporary copy of the database and runs
      `validate_linked_entity_carrier()` (#11).
- [x] (2026-12-06) `scope.scenario` is kept on technology linked entities, and
      `linked_entity_technology` declares it as the carrier schema does (#12).
- [x] (2026-12-06) rename `linked_carrier_data` to `linked_entity_carrier` (folder,
      file, `linked_entity_carrier_id`, helpers, provenance map) and the ID prefix
      `LCD_` to `LEC_` (#13, motel-data#30).
- [x] (2026-12-06) every staged record must carry
      `harmonisation_record.mapping_status`; `to_be_mapped` is documented as a
      legitimate final state. The reFuel ingestion helper wrote the status at the
      top level of each record; it now writes it inside `harmonisation_record` (#14).
- [x] (2026-12-06) repair the 441 raw scope values in the linked entities (and in
      `mapping/unmapped_to_linked.csv`) to their vocabulary tokens, and give 5, 500,
      100000 and 800000 kW their own capacity tokens: the capacity map had sent them
      all to `CAP_MIN_INSTALL_SIZE` (1000 kW), so five records showed the wrong
      minimum installation size (motel-data#31). `linked_entity_human` regenerated;
      the LE_00060 `SRC_00014` drift had already been fixed in motel-data 7effca6.

- [x] make Claude the default harmonisation LLM, run through Claude Code under
      the Claude subscription (`claude -p`, no API key), with the Claude API and
      the local Ollama model (`qwen3:14b`) as selectable alternatives
      (`2_harmonise/llm_client.py`, `MOTEL_LLM_PROVIDER`). Claude replies use
      structured outputs, so enum fields are constrained to the schema; with
      either backend a match can only name an existing ID. The default path no
      longer needs a local model or GPU.
- [x] make harmonisation runnable without an LLM on the technology track too:
      `use_llm=False` in the notebook, `--no-llm` in `harmonise.py`.
- [x] make harmonisation work against a populated database, so a new source can
      be added. The causes were: the attribute registry was deleted and rebuilt
      from one staging file on every run (renumbering `ATTR_` IDs under existing
      linked entities); the mapping tables and provenance map were overwritten
      with only the current run's rows; new IDs came from the registry length;
      and resolved scope tokens lost to raw staged values. Mapping tables are now
      merged, known names reuse their ID without an LLM call, and
      `2_harmonise/harmonise.py` runs the whole step with validation.
- [x] record the LLM model and harmonisation settings used for each production run
      (model, effort, and token usage are in the run log).

- [x] more guidelines needed to be added to classify technology and process, now the process.csv only has name but no other info.
- [x] add a carrier-bound track so prices and emission intensities are recorded
      against a carrier instead of being duplicated onto every technology that
      consumes it (schemas, Step 2 pipeline, Step 3 export, Step 4 exploration)
- [x] rename the schemas so the two tracks read as one family:
      `unmapped_entity_technology` / `unmapped_entity_carrier`, and
      `linked_entity_technology` / `linked_entity_carrier`
- [x] align the blocks shared by both tracks so they stay diffable; only the
      `attributes` domain phrase, `harmonisation_record`'s ID field, and
      `scope.scenario` still differ
- [x] declare `attribute_name` and `time_index` in `linked_entity_technology`,
      which the harmoniser has always written but the schema never described
- [x] check the carrier ontology terms against digicities-ontology core, and
      correct the assumption that minting terms was itself the problem
- [x] state in the README what a staging-only release provides, and stop the
      licensing section implying MOTEL can re-license third-party source data
- [x] convert the carrier example into a data-free TEMPLATE with null values;
      the validator now treats *TEMPLATE* files as structure, not data
- [x] merge the carrier track (PR #13) and tag v0.1.0 / v0.2.0, so a downstream
      repository can pin a schema release instead of a branch
- [x] add `source_licence` and `redistribution_permitted` to the staging sources
      block and the source registry (v0.3.0), excluded from LLM field filling so a
      licence is never guessed, and checked by the validator
- [x] tag v0.1.0 on the pre-carrier state, declare `schema_version` in every
      schema and staging record, and bump this release to 0.2.0
- [x] build `tools/validate_unmapped.py` and wire it into CI. First run found
      three schema-vs-reality mismatches: `metadata.other_notes` is written as a
      list, and `balancing` share/unit were required but legitimately absent in
      64 records

## Future Work

- **a third subject type.** A building, a system-wide CO2 price, a discount rate,
  or a weather year belongs to neither a technology nor a carrier. At two tracks
  the duplication between schemas is cheaper than abstraction; at three it
  inverts, and the shared blocks should be generated from fragments rather than
  hand-kept in sync. This becomes live as soon as a project needs to stage
  something that is not a technology or a carrier.
- add mathmatical equations in the secondary datasets or a property of attributes [this was mentioned in the MOTEL proposal but do not address in the project duration]
