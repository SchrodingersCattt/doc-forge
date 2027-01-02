# Scientific compiler acceptance ledger

This ledger maps the acceptance clauses of the scientific compiler roadmap
(slices V0 to V5) to executable evidence. Update it in the change that alters
a clause. `met` means that the named test asserts the clause on real output.
`open` means that the clause is not satisfied. A test that skips, for
example because LibreOffice or RDKit is absent, is not evidence.

Run the main cases with:

```bash
pytest tests/test_epic_acceptance.py tests/test_scientific_acceptance.py
```

Test names below refer to these files: **E** `tests/test_epic_acceptance.py`,
**S** `tests/test_scientific_acceptance.py`, **W** `tests/test_workspace_build.py`,
**O** `tests/test_obligations_gate.py`.

## Roadmap slices

| Clause | Status | Evidence |
| --- | --- | --- |
| V0 minimal contracts | met | [ADR 0002](adr/0002-scientific-compiler-contracts.md), `tests/test_contracts_*.py` |
| V1 typed configuration and shared build service | met | `tests/test_compile_config.py`, `tests/test_compile_service.py` |
| V1 static HTML with capability and loss reports | met | `tests/test_html_contract.py`, W `test_manuscript_outputs_share_one_snapshot_and_content` |
| V1 real PDF backend | met for LibreOffice | S `test_scientific_native_pdf_preserves_content_caption_and_aspect` |
| V1 migration of an actual consumer build | open, needs a consumer repository | |
| V2 locked data, selectors, bindings, trace and impact | met | S `test_scientific_benchmark_links_prose_cells_figures_and_supplement`, `tests/test_data_*.py` |
| V2 exportable figure with row mapping and mixed panels | met | `tests/test_figures.py::test_mixed_figure_figures_share_the_same_rows_and_version` |
| V3 separate analysis and rendering, style isolation | met | E `test_style_only_edit_keeps_data_identities_and_runs_no_analysis`, E `test_render_only_needs_the_plot_table_and_no_raw_files_or_analysis_code` |
| V3 strict release rejects inadequate evidence | met | E `test_strict_release_refuses_inadequate_evidence_and_draft_stays_readable` |
| V4 structural provider with plots and external assets | met | E `test_heterogeneous_figure_uses_one_snapshot_in_html_docx_and_pdf_without_its_viewer` |
| V4 shared domains and legend | met | E `test_shared_domain_and_legend_use_actual_records_with_one_color_per_series` |
| V4 insets | met | E `test_inset_sits_on_its_host_keeps_its_identity_and_cannot_hide_a_record` |
| V4 layout constraints | met | E `test_layout_constraints_that_cannot_hold_are_refused` |
| V4 external SVG | met | E `test_external_svg_stays_vector_in_svg_and_reports_raster_elsewhere`, E `test_hostile_svg_asset_is_refused` |
| V4 vector content in PDF figure exports | met with PyMuPDF installed, otherwise reported as unavailable | E `test_pdf_export_keeps_vector_marks_text_and_size_or_reports_the_loss` |
| V4 vector figure content inside manuscripts | open | HTML keeps native marks as vectors. DOCX and its PDF embed the PNG export at the saved dpi. |
| V4 structured captions and rendered layout | open in this ledger | Tracked in #85 |
| V5 claims, relations, scope, impact and review freshness | met | S `test_scientific_tensor_review_invalidates_equal_rounding_after_reanalysis`, `tests/test_arguments_*.py` |
| V5 anchors on figures and tables in TeX | met | E `test_float_labels_are_anchors_links_and_survive_a_latex_round_trip` |

## Core acceptance

| Clause | Status | Evidence |
| --- | --- | --- |
| 1 legacy and compiled output agree | met | S `test_scientific_citation_handoff_matches_legacy_main_and_supplement` |
| 1 configuration, Python and CLI resolve alike | met | `tests/test_compile_service.py::test_python_and_cli_requests_resolve_identically` |
| 1 supplement numbering follows the current main document | met | E `test_supplement_numbers_follow_the_current_main_document` |
| 1 measured removal of duplicated consumer code | open, needs a consumer repository | |
| 2 one version in prose, cells, figures and supplement, with reverse impact | met | S `test_scientific_benchmark_links_prose_cells_figures_and_supplement` |
| 2 ambiguous, invalid, corrupt and stale references refused | met | `tests/test_data_resolve.py`, S `test_scientific_coverage_replay_and_bad_inputs_preserve_release` |
| 2 equal rounding still invalidates, and replay keeps its lock | met | S `test_scientific_tensor_review_invalidates_equal_rounding_after_reanalysis`, S `test_scientific_coverage_replay_and_bad_inputs_preserve_release` |
| 3 one saved figure standalone and in HTML, DOCX and PDF | met | W `test_manuscript_outputs_share_one_snapshot_and_content`, E `test_heterogeneous_figure_uses_one_snapshot_in_html_docx_and_pdf_without_its_viewer` |
| 3 saved scene exports without a live viewer | met | E `test_saved_scene_exports_in_a_fresh_process_and_refuses_stale_or_altered_state` |
| 3 caption and pagination budgets | open in this ledger | Tracked in #85 |
| 4 analysis without plotting or document backends | met | S fixture `_run_replicate_analysis` blocks those imports |
| 4 rendering without raw files or analysis code | met through `docforge figure pack` | E `test_render_only_needs_the_plot_table_and_no_raw_files_or_analysis_code` |
| 4 style edits keep data identities and run no analysis | met | E `test_style_only_edit_keeps_data_identities_and_runs_no_analysis` |
| 4 isolation of the executor | documented limit | The core runs providers as trusted code and has no sandbox |
| 5 missing, omitted, duplicated, unrelated, outdated and failed evidence refused | met | E `test_strict_release_refuses_inadequate_evidence_and_draft_stays_readable` |
| 5 handwritten pass and extra plots do not satisfy a requirement | met | The same test, cases `pass_written_by_hand` and `more_plots` |
| 5 exceptions need an authorized approver | met | E `test_only_an_authorized_scoped_exception_releases_a_failed_requirement` |
| 6 all outputs report one snapshot | met | W `test_manuscript_outputs_share_one_snapshot_and_content` |
| 6 preview changes no accepted input | met | W `test_preview_and_required_audit_preserve_release` |
| 6 failed gates keep the last release, and private data stays out | met | E strict release cases, W `test_figure_inspection_only_publishes_authorized_lineage` |
| 7 changed evidence marks dependent claims for reassessment | met | S `test_scientific_tensor_review_invalidates_equal_rounding_after_reanalysis` |
| 7 anchors survive supported edits or report a conflict | met | `tests/test_arguments_basis.py`, `tests/test_arguments_checks.py` |
| 7 HTML and Word edits propose source changes | not covered here | Belongs to slices V6 and V7 |

## Archetypes

| Archetype | Evidence |
| --- | --- |
| Replicated benchmark with linked panels | S `test_scientific_benchmark_links_prose_cells_figures_and_supplement` |
| Structural study with plots, scenes and images | E `test_heterogeneous_figure_uses_one_snapshot_in_html_docx_and_pdf_without_its_viewer`, S `test_scientific_mixed_structure_renders_from_archived_materialized_state` |
| Condition-dependent tensor response | S `test_scientific_tensor_review_invalidates_equal_rounding_after_reanalysis` |

## Limitations

- Microsoft Word rendering is not verified by these tests. They read the
  DOCX package and render it with LibreOffice.
- A validator registered by a consumer produces its own receipt. The gate does not
  detect a self-consistent forged receipt of this kind
  (O `test_forged_consistent_consumer_receipt_is_outside_what_the_gate_detects`).
- The structural provider in E is a synthetic drawing function. A real
  structure renderer is checked by
  `tests/test_figures.py::test_rdkit_two_saved_scene_instances_export_offline`,
  which skips where RDKit is not installed.
- The tests use synthetic data and say nothing about scientific validity.

## Toolchain

Math tests accept only the Pandoc versions pinned in `docforge.math.pandoc`.
The test that renders formulas also needs the LibreOffice Math component.
With another Pandoc version or without that component, these tests fail. This is
a property of the environment.
