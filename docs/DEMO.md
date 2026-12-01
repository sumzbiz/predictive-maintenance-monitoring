# PMIMS – 5-minute live demo

The demo runs **locally** (no cloud cost, no dependency on venue Wi-Fi except Slack).
Prepare 15 minutes before; the fault ramps over ~6 minutes during the talk.

## Easiest version: Mission Control (for any audience)

One screen, no login, no terminal during the talk: <http://localhost:8090>.

Before the talk: on a projector switch to **Day mode** (and **Large text** for a big room) in
the top-right corner - the choice is remembered in that browser. **Show me around** gives a
6-step guided tour; every "?" explains one element in a sentence.

| Time | Do | Say |
|---|---|---|
| 0:00 | Point at the two status boards (SRV-1, SRV-2) | "Two servers run a web app. The big number is the AI's chance of failure in the next 30 minutes - both are NOMINAL." |
| 0:30 | **Test console** → SRV-1 → **Fill the disk** | "I make a log file grow out of control, the way real disks fill up. Nothing is broken yet." |
| 2:00 | The risk bar fills; the orange clock **Disk full in 09:12** counts down | "The AI recognises the pattern and the forecast says when the disk will be full." |
| 3:00 | SRV-1 turns **CAUTION**; the mission log says **AI predicts a full disk ... (90 % sure)** | "That is the early warning: minutes before the failure. The team gets the same message in Slack." |
| 3:30 | The log shows the **Auto-fix** line; the pipeline lights step 5; the incident shows T+ times | "The system picks a safe, pre-approved fix. In safe test mode it only writes down what it would do." |
| 4:30 | Open the **Results** tab | "On real cloud servers it warned before 12 of 12 failures, 12 minutes early on average; old-style alarms went off only after the failure." |

Tip: start the test 2-3 minutes before you begin talking if time is short - the warning needs
the fault to build up for a few minutes, exactly like a real incident. **Stop test** removes
the fault at any time. Test runs are kept out of the training data.

## Engineer version (Grafana + terminal)

## Before the audience arrives (T − 15 min)

```bash
make local-up && make local-status        # all checks pass (alert panels may show "--")
curl -s localhost:8010/health             # models_loaded: true (production model from MLflow)
```

* Open Grafana <http://localhost:3000> → **PMIMS - Predictions & Remediation**, time range
  "Last 30 minutes", host = target-1. Second tab: **Infrastructure Overview**.
* Open Slack (the alerts channel) and <http://localhost:8020/actions> (remediation log).
* Pre-flight: no alert firing, risk < 30 % on both hosts.

## The script (5 minutes)

| Time | Do | Say |
|---|---|---|
| 0:00 | Show the overview dashboard | "Two hosts, a web app with real traffic. Classic monitoring: CPU, memory, disk, errors, latency – all green." |
| 0:30 | `make chaos SCENARIO=disk_fill TARGET=target-1 RAMP=6` | "I start a runaway log writer on target-1. It fills the disk gradually, like a real incident. Nothing is broken yet." |
| 1:00 | Predictions dashboard: *Time to exhaustion* falls, *Failure risk* rises | "The ML service reads the last 35 minutes every 30 s. The forecast already says the disk will be full in ~N minutes; the classifier recognises the disk-fill pattern." |
| 2:00 | Risk crosses 50 % → **FailurePredicted / ResourceExhaustionPredicted** fire; show the Slack message | "Two minutes above the threshold – four rule evaluations, so a single spike would not do this. The message has host, reason, confidence, predicted time and a suggested action." |
| 2:30 | Remediation log panel / `/actions` | "The remediation service chose `clean_old_logs` from a fixed allowlist. It is in DRY_RUN, so it only logged the exact command. Cooldown prevents repeats." |
| 3:30 | Disk reaches 95 % → **DiskFull** (reactive) fires; overview dashboard | "Only now does the classic alert fire – *after* the failure. Our prediction came minutes earlier: that is the lead time we measured, 13 min median over 8 local episodes." |
| 4:15 | The chaos run stops itself; disk drops; alerts resolve (Slack "resolved") | "The fault is removed, the host recovers, everything is labelled and annotated in Grafana for retraining." |
| 4:40 | Show `docs/RESULTS.md` table | "8 of 8 failures predicted vs 0 of 8 for thresholds locally; on real EC2 hosts 12 of 12, median 12 min ahead, and no false alert in 15.5 healthy hours. Honest limitations in the viva notes." |

## If something goes wrong

* **No ML predictions** → `curl localhost:8010/health`; if `models_loaded` is false: `make train`.
* **Grafana shows no data after a laptop restart** → the WSL mount issue:
  `docker compose --env-file .env -f docker-compose.local.yml up -d --force-recreate prometheus loki promtail alertmanager remediation-service`.
* **Slack silent** → venue network / DNS; show the Alertmanager UI <http://localhost:9093> and the
  remediation log instead – the decision path is identical.
* **Fallback**: the exported incident panels `docs/img/e2e_local_disk_fill.png`,
  `docs/img/e2e_aws_disk_fill.png`, `docs/img/e2e_aws_memory_leak.png` (real runs), the recorded
  end-to-end reports in `data/e2e/` / `data/aws/e2e/` and the notebook
  `notebooks/02_model_evaluation.ipynb` (lead-time chart).

## Optional: show it live (not dry-run)

Set `DRY_RUN=false` in `.env`, `make local-up`, repeat the disk_fill demo: the remediation
deletes the archived log files when the prediction fires and the **failure never happens** –
the chaos run reports "failure condition NOT reached" (done on 2026-12-01, RESULTS §6; the
Mission Control then shows "Auto-fix: LIVE" and "the auto-fix PREVENTED the failure"). Set it
back to `true` afterwards.

## After a cloud demo

`make destroy` – billing runs while the AWS environment is up.
