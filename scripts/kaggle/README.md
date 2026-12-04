# France reach on Kaggle CPU

Use a phone-verified, authenticated Kaggle CLI account and a CLI with `datasets status --format json`. Run these from the repo root.

```sh
uv run python scripts/kaggle/build_bundle.py --regions corse --out /private/tmp/kaggle-stage-corse --dry-run
uv run python scripts/kaggle/build_bundle.py --regions corse --out /private/tmp/kaggle-stage-corse
bash scripts/kaggle/push.sh create /private/tmp/kaggle-stage-corse OWNER/fr-reach-input OWNER/fr-reach-corse
watch -n 30 kaggle kernels status OWNER/fr-reach-corse  # or repeat the status command
kaggle kernels output OWNER/fr-reach-corse -p ./kaggle-results
```

Pass multiple slugs or `--regions all` to set `REGIONS.json`. Start with Corse and use small batches for the 12-hour limit. Use `version` for existing datasets with the same shard layout, or `kernel` to submit with datasets that are already ready. Keep the symlink targets in place through upload. Use private dataset IDs you own.

The bundle contains only committed Python source and packaging files plus the national PBF, processed origins, 2SFCA scores, schedule, five destination inventories and intersecting dated GTFS ZIPs. Large sets split at Kaggle’s 50-file limit. The `.bin` suffix keeps the archives opaque during ingestion. [Kaggle dataset limits](https://www.kaggle.com/docs/datasets#technical-specifications)

The kernel verifies hashes and rebuilds the versioned reach caches in per-region scratch space. Find Parquet under `out/reach`, logs and GTFS audits under `out/logs`, and exit codes under `out/status`. Any region failure fails the kernel. The console includes a log tail for failures. Kaggle may withhold downloadable outputs for failed runs.
