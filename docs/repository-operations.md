# Repository operations

Use the application's scoped Excel catalog and generation endpoints when templates need reference data from an authorized company. The [bundled workbooks](../templates/) are also available for offline use.

Run this command to regenerate shareable workbooks with synthetic reference data. Choose a new output directory.

    python scripts/generate_all_hr_templates.py --output-dir ./output/workbook-preview

The legacy standalone production monitor used an in-process collector in a separate interpreter, so it could not report the running server's counters. Use the application's protected audit and metrics routes in the [audit router](../api/routers/audit.py). The [deployment checks](../scripts/verify_deployment.py) include an observability smoke test.

The [pilot protocol](pilot_protocol.md) and [pilot security decision](pilot_decision_and_security_review.md) are historical records. See the [runtime reference](RUNTIME_ARCHITECTURE.md) for current controls and [Excel validation and matching](validator_and_matching.md) for file validation.
