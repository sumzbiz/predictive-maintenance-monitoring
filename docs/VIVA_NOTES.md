# PMIMS – Viva Notes

Short answers you can give in the viva, each backed by something in the repository.

## 1. Why each tool

| Tool | Why this one | Alternatives considered |
|---|---|---|
| **Prometheus** | pull model, PromQL, recording + alert rules in one place; ML outputs re-enter it as normal metrics, so alerting/dashboards need nothing special | InfluxDB/Telegraf (no native alert rules), CloudWatch (cost, lock-in, 1-min resolution) |
| **Recording rules** (`pmims:*`) | one ML pipeline for local + AWS: the model sees the same series names everywhere | separate feature code per environment |
| **Grafana** (dashboards as code) | dashboards are generated JSON in git → reproducible, reviewed, tested (`tests/test_monitoring_config.py`) | hand-built dashboards (drift, not reviewable) |
| **Loki + Promtail** | same label model as Prometheus (`host`), cheap (indexes labels only), remediation audit next to the metrics | ELK (heavy for a 2 GB server) |
| **Alertmanager** | grouping, inhibition (reactive silences predictive), routing to Slack + webhook, silences | sending notifications from the ML service (no dedup/silence) |
| **IsolationForest per host** | unsupervised (normal data only), fast, multivariate; each host has its own "normal" | One-class SVM (scaling, slower), autoencoder (needs much more data) |
| **Holt linear trend** (statsmodels) | adaptive level + trend, tiny, exact on ramps (median error 0.45 min vs 74 for a straight line) | Prophet: built for seasonality over days–years, heavy Stan dependency; brief allowed the statsmodels fallback |
| **RandomForest** | robust with ~1 600 rows, no scaling, class probabilities (confidence), feature importances (explainability) | XGBoost (similar accuracy at this size, extra dependency, more tuning) |
| **MLflow** | run history, metrics, model registry with a `production` alias; the service reloads a newly promoted model by itself | pickles in a folder (no history, no gate) |
| **FastAPI** | small, typed, `/metrics` + `/predictions` + `/health` | Flask (no typing/validation) |
| **Terraform** | declarative, plan before apply (cost + review gate), remote state with locking | CloudFormation (AWS-only), click-ops (not reproducible) |
| **SSM Run Command** | no SSH, no open port, IAM-audited, every command recorded by AWS | SSH + Ansible (needs port 22, keys) |
| **Docker / Compose** | identical images locally and on EC2 | systemd units per service |
| **ECR** | instance roles pull without stored passwords; scan on push; immutable SHA tags | GHCR (token on every host) |

## 2. Likely examiner questions

**Q: How is this "predictive" and not just a lower threshold?**
A lower threshold fires on *level*; our models use *trend and shape* (5/15-min slopes, rolling
std, error/latency drift) and the forecast computes *when* the level will be crossed. On the
local data the classifier warned a median 13.3 min before failures that the classic rules only
detected 0.6 min after they happened, at 0.81 false alarms per hour. On AWS (12 real EC2
episodes) the AWS-trained model warned before 12/12 failures, median 12.2 min ahead, while the
classic rules fired after the failure (or, for the memory leak, never).

**Q: How did you get labels?**
From our own chaos experiments: `chaos/run.py` records the fault start, the exact failure moment
(first time Prometheus shows the hard condition: disk/memory ≥ 95 %, CPU ≥ 90 %, app down) and
the recovery. A row is "pre-failure" if a failure follows within 30 min **and** the fault had
already started (before the fault there is nothing to see).

**Q: Isn't the evaluation optimistic? Neighbouring rows are almost identical.**
Yes, a random split would leak. We use **grouped** cross-validation (a whole episode or a
20-min normal block is in one fold) and **stratified** across failure types. We found and fixed
a real bug here: plain GroupKFold put both disk_fill episodes into one test fold, so the model
was tested on a type it had never seen (F1 = 0 on synthetic data).

**Q: How do you avoid false alarms?**
(1) `for: 2m` = 4 rule evaluations; a promtool unit test shows a 1.5-minute spike does not fire;
(2) inhibition: no "will be full" after "is full"; (3) the promotion gate rejects models below
F1 0.5; (4) we measure false alarms per hour of normal operation, not only accuracy.

**Q: Why is the local model not used on AWS?**
Distribution shift: the same `pmims:memory_utilisation:ratio` idles at ~55 % on a 1 GB EC2 host
but ~15 % in a 256 MB container. The local model gave 0.75 risk on healthy EC2 hosts, so we
disabled it there and train an AWS model from AWS episodes (`deploy/aws-datagen.sh`). The
pipeline transfers; a model must be trained where it runs. The AWS model reached F1 0.96
(12/12 failures predicted) and raised 0 alerts in 15.5 h of healthy operation. (The forecast transfers, because it
only extrapolates the host's own trend: 9.7 min lead on AWS.)

**Q: After a failure is fixed, does your alert go away?**
Not immediately at first – we saw it live on AWS (still firing 5 min after recovery). Root
cause was in our labelling: rows from the failure until 5 min after recovery were dropped, so
the model never learnt what "just recovered" looks like, and our metrics never measured it. We
now label post-recovery rows as normal (same CV group as the episode – no leakage), added a
"drop from the 15-min peak" feature, and measure alert minutes on healthy hosts: 12.1 → 1.5
min/h on AWS, 5.4 → 1.6 locally, lead time unchanged (RESULTS §5.1). Trade-off stated openly:
one extra short false-alarm onset on AWS.

**Q: How would the system notice a model that does not fit the environment?**
Drift guard: the model stores the median and spread of its normal training data; the ML service
compares every host's live 35-min median with it (robust z-score with floors). Above 4 for 30
minutes → ModelDriftDetected, and Alertmanager suppresses FailurePredicted for that host (the
trend forecast stays). Replaying our real data: 0 % alert time for a model in its own
environment, 83 % for the local model on AWS data – exactly the mistake we made by hand
(RESULTS §5.2). Why medians and 30 minutes: a real incident also moves the data, but our fault
ramps last 12–20 minutes; a different normal lasts forever.

**Q: Did the automatic fix ever really run, or only on paper?**
Once, live, on the local stack (RESULTS §6): the AI warned 3.4 minutes after a disk started
filling, `clean_old_logs` really deleted the files 32 seconds later, and when the fault kept
writing, a second clean-up after the 10-minute cooldown kept the disk below "full" – the
failure never happened. Every other run is DRY-RUN by design. The test also exposed a gap: a
restarted service forgot its cooldown. It now reloads history and cooldown from its audit file.

**Q: What stops the remediation from doing damage?**
DRY_RUN by default; only 4 allowlisted actions with fixed commands; action chosen by a table
from `failure_type`, never from alert text; unknown hosts refused (a test sends
`host="evil; rm -rf /"`); 10-min cooldown per host+action; max 6 actions/hour; every decision
audited. On AWS the IAM role can only send the shell document to instances tagged
`Project=pmims` + `Role=target`.

**Q: How are secrets handled?**
Only in `.env` (gitignored) or SSM Parameter Store (SecureString). Alertmanager reads them via
`*_file`. gitleaks on every commit and push. The AWS deployer is an IAM user with a scoped
policy – we refused to use the account's root keys. A webhook pasted into the tracked
`.env.example` by mistake was moved out before any commit.

**Q: How does GitHub deploy to AWS without AWS keys?**
OIDC: each workflow run gets a short-lived token signed by GitHub; AWS trusts it only if its
subject is exactly this repository's `main` branch or `dev` environment, and then hands out
1-hour credentials for a role that can only push our ECR images, read our state bucket and run
SSM commands on our tagged hosts. Our first CD run was refused – the repository uses GitHub's
newer *immutable* subject, which contains the numeric owner and repo ids. We pinned those ids
instead of using a wildcard, so even a deleted and re-created repo with the same name cannot
deploy. CI also blocks images with fixable HIGH/CRITICAL CVEs (Trivy caught one in the Debian
base image) and the Trivy action is pinned to a commit SHA, because its tags were hijacked in
a 2026 supply-chain attack.

**Q: What does it cost?**
≈ $0.066/hour for the dev environment (≈ $48/month if never stopped); no NAT gateway (would be
$33/month alone). `make destroy` after each session.

**Q: Why Holt and not Prophet?**
Prophet models seasonality (daily/weekly/yearly) and needs days of history; our question is
"where does this minute-scale trend cross 95 %?". Holt answers it exactly once a trend exists
and adds no heavy dependency to a 2 GB server.

**Q: Why not alert directly on the anomaly score?**
Anomaly ≠ failure: unusual but harmless behaviour is common. It is an `info` alert
(notify-only); actions are driven by the supervised classifier and the forecast.

### Questions about the real website (CLIENS, docs/CLIENS.md)

**Q: How does a monitoring system on your PC reach a production server without opening ports?**
AWS Systems Manager port forwarding. The SSM agent on the instance keeps an outbound
connection to AWS; the tunnel container asks SSM (IAM-authenticated) to forward to
127.0.0.1:9180 on the instance, where a small gateway serves the three metric endpoints. The
security group is unchanged, nothing listens on a public port, and `/metrics` from the
internet just returns the web page because the public proxy forwards only `/api/*`.

**Q: Your model reported an 85 % failure risk for a healthy site. Is the model broken?**
No - it was used outside its training data. It learnt "normal" from PMIMS's servers, whose disks
were nearly empty; CLIENS's disk is normally 44 % full and looks like a filling disk to it.
That is exactly why a model must never be trusted on a host it has not seen: the ML service
publishes `pmims_ml_host_trained`, and until it is 1, Alertmanager inhibits the classifier and
anomaly alerts for that host. The trend forecast and the outside checks need no training data
and stay active. The fix is retraining with the site's own normal data.

**Q: How do you make sure an automatic fix can never damage the live site?**
Six layers: a fixed allowlist of commands that never touch the database, its volume or the code;
the action chosen from `failure_type` by a table, never from alert text; the instance found
only by CLIENS's own tag; a cooldown and an hourly limit restored from the audit log after a
restart; every decision audited; and `FORCE_DRY_RUN_HOSTS`, which keeps the live site in
dry-run even if someone sets PMIMS's global `DRY_RUN=false` for a demo.

**Q: Why did you not run chaos experiments on the real site?**
It is a real website, and its owner decided that failures are only caused on a local
production copy. The copy is built from the same Dockerfile and compose file; its API container is capped
like the t3.small (2 vCPU, 1.7 GB) before each test, so the failure shapes are comparable.
Disk fill is not run locally because the copy's disk is Docker Desktop's own, shared with
other projects.

**Q: Why are CLIENS's crash tests excluded from training?**
CLIENS has no fault switch, so its crash is sudden: normal data, then the process stops. Nothing
in the data announces it, so labelling those minutes "a crash is coming" would teach the model
that normal data predicts a crash - a false-alarm generator. Those episodes measure the
reactive path instead (detection time and the automatic restart).

**Q: Did watching the real site find anything real?**
Yes. A redeploy left the home page returning 404 for about 1-2 minutes while the API was fine:
the deploy script deleted and recreated the folder that the running web container
bind-mounts. It was fixed and the fix verified on the next redeploy. It also showed a gap in
our own checks - the readiness endpoint stayed 200 - so the outside probe now checks the home
page too.

**Q: What happens if the monitoring itself goes down?**
It happened: the PC slept, Docker Desktop restarted, and the containers that mount single files
did not come back, so for 4 h 45 min nothing watched the CLIENS site and no alert could fire.
Silence looked like health. The fix for production is to run the monitoring on an always-on
server and add a dead man's switch: a heartbeat alert that an outside service expects, which
pages someone when the heartbeat stops (docs/CLIENS.md section 8).

## 3. Limitations (be honest)

* Small datasets: 8 failure episodes locally (2 per type); numbers have wide uncertainty.
* Simulated faults ramp roughly linearly over 12–20 min; lead time is bounded by the ramp.
  A crash with no precursor cannot be predicted from metrics.
* Time-of-day features exist but are unused: a few hours of data would only teach the model when
  experiments ran.
* After-effects: 15-min windows "remember" a recovered experiment. Reduced, not gone: after the
  fix (RESULTS §5.1) 0.7 min (local) / 0.3 min (AWS) of alert per recovery on average,
  max 4.75 min.
* The local model does not transfer to AWS (see above); every environment needs its own data.
* Single region, single AZ, one monitoring server (no HA). Remediation ran live once
  (local disk_fill, RESULTS §6: failure prevented); the other actions only in DRY_RUN + tests.

## 4. Future work

* Collect weeks of normal data → time-of-day/seasonality, then compare Prophet properly.
* More failure types (network partitions, dependency latency, file-descriptor leaks).
* Drift guard v2: per-signal distributions (PSI / KS test) instead of a median shift, and
  automatic retraining when drift persists (now: alert + suppression, retraining is manual).
* Cost-aware remediation policies and an approval step in Slack for live actions.
* High availability: Prometheus pair or remote write; Alertmanager cluster.
