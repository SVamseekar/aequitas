# France builds on Kaggle CPU

Use a phone-verified, authenticated Kaggle CLI account and a CLI with `datasets status --format json`. Run these from the repo root.

## France warehouse rebuild

Set `KAGGLE_OWNER` to your Kaggle username. These commands prepare the stage and kernel locally.
Use a fresh staging directory for each build.

```sh
export KAGGLE_OWNER=YOUR_KAGGLE_USERNAME
stage=/private/tmp/aequitas-fr-warehouse-reuse
dataset="$KAGGLE_OWNER/fr-warehouse-data-af7cb2a"
kernel="$KAGGLE_OWNER/fr-warehouse-af7cb2a"
uv run python -m scripts.kaggle.build_bundle --warehouse --reuse --out "$stage" > "$stage-inputs.txt"
uv run python -m scripts.kaggle.rerun prepare-warehouse "$stage" "$dataset" "$kernel" "$stage-kernel"
```

The stage records one committed HEAD and symlinks the current input files. The input report
lists every source path and byte count, including files reused by SHA-256. The reuse scan
accepts hashes from Kaggle's listing or the uploaded dataset's own `MANIFEST.sha256`.
Pass `--dataset OWNER/SLUG` for additional candidates. Files without an exact hash match
stay in the upload stage. Omit `--reuse` to prepare without querying Kaggle.

At `af7cb2a` the payload before reuse is **2,676,318,852 bytes** across 13 datasets, plus Kaggle
metadata. The bus and all-mode cached service tables lack service provenance and have older
coordinates, so HEAD reads 561 active NAP ZIPs when rebuilding service. The existing route
tables satisfy both mode cache groups. The stage keeps processed medoid origins, 2SFCA,
national and regional reach, and the raw FR-1, AOM, ADEME and PM₂.₅ inputs. The optional
`processed/france/bus_appraisals.yaml` is included when present. The France parameter YAML
comes from the code archive. OSM and the destination inventories are needed for a reach
rebuild.

When ready to upload and run, use the same variables.

```sh
bash scripts/kaggle/push.sh warehouse "$stage" "$dataset" "$kernel"
kaggle kernels status "$kernel"
kaggle kernels output "$kernel" -p ./kaggle-results
```

The push command uploads the stage as private datasets, waits for all shards to be ready,
then submits one private CPU kernel. If the upload already finished, submit the prepared
kernel with `kaggle kernels push -p "$stage-kernel" --timeout 43200`. The kernel verifies the
manifest and mounted files, then invokes `run_france_pack(skip_download=True)`. Find
`aequitas_france.duckdb`, `iris_access_bands.parquet`, and `timings.json` under `out/`.
Timing records include the archived Git SHA, wall time, process CPU time and peak RSS.
The section worker stages report parent-observed wall time and parent-process CPU and RSS.
Stage totals can overlap because the pack and warehouse entries include their child stages.

## Thirteen-region rerun at `6c5c986`

Use a fresh staging path if building again. The dry run prints the same manifest that the stage will contain. For the existing stage and complete file inventory, run these local commands.

```sh
base=/private/tmp/aequitas-fr-reach-6c5c986
inventory=/private/tmp/aequitas-kaggle-files.txt
stage="$base-complete"
uv run python -m scripts.kaggle.rerun audit "$base/MANIFEST.sha256" --inventory "$inventory" > "$base-audit-complete.json"
uv run python scripts/kaggle/build_bundle.py --regions all --rerun --include-missing "$base-audit-complete.json" --out "$stage"
uv run python -m scripts.kaggle.rerun audit "$stage/MANIFEST.sha256" --inventory "$inventory" > "$stage-audit.json"
```

The first audit writes its report and exits 1 when it finds missing inputs. `--inventory` accepts a complete, all-pages listing with one dataset and filename per line. Without it, the audit pages through `kaggle datasets files` for the default datasets and any additional `--dataset OWNER/SLUG` refs. HTTP 403 and 404 on the first page mark a dataset absent. Other failed listings can leave coverage unknown. `--include-missing` adds symlinks for missing inputs and checks the original audit against the input hashes. The second audit checks the inputs still marked shared. Kaggle filename listings lack hashes, so use `--verify-on-kaggle` to have each kernel check those files against the pinned manifest.

Once authorized to upload and submit, run these commands after the second audit passes.

```sh
dataset=OWNER/fr-rerun-input-6c5c986
bash scripts/kaggle/push.sh upload "$stage" "$dataset" &&
uv run python -m scripts.kaggle.rerun submit "$stage" "$dataset" "$stage-audit.json" --verify-on-kaggle
```

The upload contains the committed code, current IRIS and destination parquets, schedule, region list, manifest, and newly staged inputs. Keep the symlink targets in place through upload. `push.sh` uploads each `part-NN` folder to a `-pNN` dataset. `submit` attaches those parts along with the base dataset and datasets selected by the audit. Each kernel hashes files across all attached mounts and reports missing or mismatched entries before installing the runtime.

The queue submits one private CPU kernel per region, including Île-de-France, and polls every five minutes. Use `submit --watch OWNER/KERNEL` for each existing session that still occupies a slot. Keep the driver running while work remains. Progress goes to `docs/plan/live/kaggle-rerun.log`. A Kaggle `complete` status can also indicate a controlled timeout; check `out/status/<region>.json` in the kernel output for the regional outcome.

## Single bundle and legacy batches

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
