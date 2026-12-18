# ADR 0001: S3 stays the source of truth; core files are copied to a Databricks Volume as landing zone

- **Date:** 2026-12-18
- **Status:** Accepted

## Context

- A Lambda collects files from the ENTSO-E Transparency Platform File Library and writes them to S3, append-only and never overwritten. Each collection is a vintage of the data.
- ENTSO-E overwrites revised values in place. The S3 bucket is therefore the only copy of past vintages: if it is lost, the revision history cannot be rebuilt.
- The bucket holds far more than the analysis needs (generation per unit, unavailabilities, etc.). The analysis only needs the core datasets: Energy Prices, Total Load (actual and day-ahead forecast) and Actual Generation per Production Type.
- The project should show a Databricks lakehouse (Auto Loader, Delta, Unity Catalog, dbt).
- Databricks Free Edition does not support external locations or custom storage, so it cannot read an S3 bucket the project owns. It only offers managed storage, with usage quotas.

## Decision

1. **S3 remains the raw layer and source of truth.** Everything collected stays there, immutable.
2. **The core files are copied, unchanged, to a managed Unity Catalog Volume**, which acts as the Databricks landing zone. The Lambda pushes them through the Databricks Files API (token stored in SSM Parameter Store), keeping the same folder layout as in S3.
3. **Auto Loader turns those files into bronze Delta tables.** Silver and gold are built with dbt.
4. **Exploration runs on DuckDB over S3**, before anything is modelled in Databricks.

In a production workspace this copy would not exist: Databricks would read S3 directly through an external location. The copy is a workaround for a Free Edition limit.

## Alternatives considered

| Alternative | Why not |
|---|---|
| External location over S3 | The right pattern, but not available in Free Edition. |
| Write straight from the File Library to the Volume, no S3 | Vintages would live only inside a free workspace with quotas and no guarantees. Losing it would lose the history for good. Also ties the raw layer to one engine. |
| Copy the whole bucket to the Volume | Wastes the Free Edition quota on data the analysis does not use. |
| Drop Databricks, use DuckDB + dbt only | Cheaper and simpler, but does not show the lakehouse skills the project is meant to show. |

## Consequences

**Gains**
- The raw history is cheap, under the project's control and independent of any engine. Changing engine or reprocessing means reading S3 again.
- Databricks only stores what the analysis needs, which keeps it inside the free quota.

**Costs**
- Two copies of the core files, and one more moving part (the push to the Volume) that can fail.
- If a push fails, the Lambda re-sends the files from S3. Auto Loader tracks which files it has already processed, so re-sending does not create duplicates in bronze.
- If the Free Edition workspace is lost or reset, the Volume is rebuilt from S3.
