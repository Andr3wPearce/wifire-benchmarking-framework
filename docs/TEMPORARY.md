# What is still temporary

Anything that exists as a stand-in is tagged in the code with `TEMP(<tag>)`, so it
can't be forgotten:

```bash
scripts/list_temporary.sh     # lists every tag; exits non-zero while any remain
```

Tag new temporary code the same way, on the line (or the comment above it).

| Tag | What | Goes away when |
|---|---|---|
| `TEMP(shared-volume)` | artifacts live on the WSTC shared volume (`/opt/dagster/shared/storage/<me>/bench`): not backed up, 10 GiB shared by all users, anyone with the dashboard password can overwrite it | reads and reuse come from S3 too. Finished artifacts are already written through to the S3 bucket under the same identity paths (`blocks/lib/s3_store.py`); the volume would then be scratch only |
| `TEMP(single-tenant)` | everyone uses the WSTC dashboard's one shared login (`deploy/wstc/dagster_client.py`, vendored unchanged), and `<me>` is only a name prefix on jobs, assets and storage paths: nothing stops one user overwriting another's | multi-tenancy with CILogon: each user sees and runs only their own |
| `TEMP(lfps-email)` | LANDFIRE's LFPS needs an email; it comes from `.bench.local` (never committed) and rides in as the run tag `bench/lfps_email`, so it shows on the shared dashboard | a service account, or the email as a server-side secret the step pod reads |
| `TEMP(fems-public)` | `fems_moisture` reads FEMS through the GraphQL endpoint its web map uses (`/api/climatology/graphql`), which answers without an account. FEMS documents only `/api/ext-climatology/graphql`, which needs a FEMS account with the API role and a key (FEMS Read-Only API User Guide, March 2026) | a FEMS API key kept like the LFPS email (never in run tags), or FEMS confirms the public endpoint is meant for this |

## Known limits (not tagged, by design for now)

| Limit | Why | Next |
|---|---|---|
| The fires are fixed when a workflow is compiled | static partitions | dynamic partitions once there is an API, so adding a fire doesn't mean re-uploading |
| Cases are written by hand | four fires so far (Hughes, Kenneth, Madre, Sandia), values copied from the lab's fire-groupings geopackage | host the case data (Wildfire Commons, STAC or S3) and generate cases from it instead of passing geopackages around |
| The model's `duration_min` is set by hand in the workflow | one value per recipe | default it from each case's `reference.observed_utc` (scoring already happens at that time; a run that ends too early is unavailable) |
| One Dagster run per fire | fine for a few fires; WSTC allows 4 runs at once for everyone | batch many fires into one run |
| Runs are launched from the notebook | there is no API yet | the API takes "workflow X on fires A, B, C" |
| FARSITE, WindNinja, WRF-Fire have manifests only | not implemented | a workflow naming them is rejected by the resolver with the reason |
| Prediction and ignition identities hash more of the case than they read | the prediction hashes the whole modeling case, incl. every `ignitions` entry (not `reference`: modeling never sees it); the ignition slot's `CASE_KEYS` include all `ignitions` | hash only the chosen ignition. Adding a point still moves the derived domain (bounding box of all points), unless the case sets `domain_wgs84` |
| Station wind is uniform over the domain | no WindNinja | gridded wind (the ELMFIRE adapter already reads it) |
