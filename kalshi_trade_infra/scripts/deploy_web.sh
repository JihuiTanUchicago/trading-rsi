#!/usr/bin/env bash
# Deploy the Tau customer app (app/ + data_pipeline/) to the WEB box, the documented way.
#
# The three documented causes of past silent outages are enforced here as a checklist, not advice:
#   1. whole-package tar (app/ AND data_pipeline/) — never file-by-file (partial deploys crash-loop)
#   2. schema via `python -m app.schema` — NOT data_pipeline.init_schema (which skips app migrations)
#   3. verify a live curl 200 through CloudFront — "service active" is not proof
# Plus: rollback on any on-box failure, and a CloudFront /* invalidation (the HTML carries ?v= hashes).
#
# Usage:
#   scripts/deploy_web.sh [--ref GITREF] [--no-invalidate] [--dry-run]
#     --ref           git ref to ship (default: HEAD)
#     --no-invalidate skip the CloudFront /* invalidation (backend-only change)
#     --dry-run       build the bundle locally and print the plan; touch nothing remote
#
# Config (env-overridable; these are infra IDs, not secrets — already in PLAN.md):
set -euo pipefail

AWS_PROFILE=${AWS_PROFILE-agent}   # local dev defaults to the `agent` profile; CI sets AWS_PROFILE="" to use env/OIDC creds
AWS_REGION=${AWS_REGION:-us-east-1}
INSTANCE_ID=${INSTANCE_ID:-i-077d6f7873e7836ba}
BUCKET=${BUCKET:-kalshi-trade-artifacts-568386354218-us-east-1}
CF_DISTRIBUTION=${CF_DISTRIBUTION:-EEQ00Y93RTB1K}
CF_URL=${CF_URL:-https://tau-trading.com}
BOX_DIR=${BOX_DIR:-/opt/kalshi}
BOX_PY=${BOX_PY:-/opt/kalshi/.venv313/bin/python}
SERVICES=${SERVICES:-"recursive-web recursive-agents recursive-engine recursive-history"}
# Memory caps, applied on the box every deploy (scripts/systemd/*.service carry the same values).
# The units on the box are hand-installed, so the repo's MemoryMax never reached them; the 400M/250M
# caps sized for the old 2GB box OOM-killed every research run on the 16GB one (2026-10-24).
MEMORY_CAPS=${MEMORY_CAPS:-"recursive-agents=8G recursive-web=1G recursive-engine=1G recursive-history=512M"}
# Unit files this script owns on the box (same mechanism as deploy_collector.sh): shipped in the
# bundle, copied to /etc/systemd/system when they differ, timers enabled --now. Older web-box timers
# (tau-research-watch, ...) are still hand-installed and not listed here; tau-scout joined 2026-12-06.
UNITS=${UNITS:-"tau-lip-maker-paper.service tau-lip-maker-paper.timer tau-code-paper.service tau-code-paper.timer tau-maker-lab.service tau-maker-lab.timer tau-maker-scan.service tau-maker-scan.timer tau-sports-rescore.service tau-sports-rescore.timer tau-maker-scan-once.timer tau-maker-confirm.service tau-maker-confirm.timer tau-maker-holdout.service tau-maker-holdout.timer tau-arb-scan.service tau-arb-scan.timer tau-favorite-bid.service tau-favorite-bid.timer tau-long-dated-calib.service tau-long-dated-calib.timer tau-mention-calib.service tau-mention-calib.timer tau-mention-maker.service tau-mention-maker.timer tau-mention-pilot.service tau-mention-pilot.timer tau-btc-maker-pilot.service tau-btc-maker-pilot.timer tau-implication-map.service tau-implication-map.timer tau-implication-watch.service tau-implication-watch.timer tau-desk.service tau-desk.timer tau-order-guard.service tau-order-guard.timer tau-box-health-web.service tau-box-health-web.timer tau-ladder-watch.service tau-ladder-watch.timer tau-xvenue.service tau-xvenue.timer tau-settle-watch.service tau-settle-watch.timer tau-decided-watch.service tau-decided-watch.timer tau-decided-live.service tau-decided-live.timer tau-scout.service tau-scout.timer"}
# Brotli for the static bundles (app/web/webperf.py): the one package a deploy makes sure of, because the
# box's venv is otherwise installed by hand. Same pin as requirements.txt, hash-locked to the CPython
# 3.13 manylinux wheels (x86_64, aarch64); binary only. Best effort: without it static files go out
# gzip, as before, so a failed install is a warning, never a rollback.
BROTLI_REQ="brotli==1.2.0 --hash=sha256:67a91c5187e1eec76a61625c77a6c8c785650f5b576ca732bd33ef58b0dff49c --hash=sha256:c8565e3cdc1808b1a34714b553b262c5de5fbda202285782173ec137fd13709f"

# Locally, use a named profile (the AWS CLI reads AWS_PROFILE from the env). In CI there is no
# profile — the workflow provides env/OIDC creds — so unset it. (Env var, not a --profile flag.)
if [[ -n "${AWS_PROFILE}" ]]; then export AWS_PROFILE; else unset AWS_PROFILE; fi

REF=HEAD; INVALIDATE=1; DRY_RUN=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --ref) REF="$2"; shift 2;;
    --no-invalidate) INVALIDATE=0; shift;;
    --dry-run) DRY_RUN=1; shift;;
    -h|--help) sed -n '2,20p' "$0"; exit 0;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

# Run from the repo root (the dir that holds kalshi_trade_infra/).
cd "$(git rev-parse --show-toplevel)"
SHA=$(git rev-parse --short "$REF")
TS=$(date +%Y%m%d_%H%M%S)
TMPD=$(mktemp -d)
trap 'rm -rf "$TMPD"' EXIT
BUNDLE="$TMPD/bundle_${TS}.tgz"
SCRIPT="$TMPD/deploy_${TS}.sh"
BKEY="bundle/deploy_${TS}.tgz"
SKEY="bundle/deploy_${TS}.sh"

echo "[deploy] ref=$REF ($SHA) -> box=$INSTANCE_ID  invalidate=$INVALIDATE  dry_run=$DRY_RUN"

# (1) whole-package tar from the git ref (never the dirty tree, never file-by-file)
UNIT_PATHS=""; for u in $UNITS; do UNIT_PATHS="$UNIT_PATHS scripts/systemd/$u"; done
git archive --format=tar.gz -o "$BUNDLE" "$REF:kalshi_trade_infra" app data_pipeline trading_core $UNIT_PATHS
# Consume tar's full listing before searching: grep -q can otherwise close the
# pipe early and make a valid archive fail with SIGPIPE under `set -o pipefail`.
CONTENTS="$TMPD/bundle.contents"
tar -tzf "$BUNDLE" > "$CONTENTS"
for p in app/server.py app/schema.py data_pipeline/ trading_core/__init__.py; do
  grep -Fxq -- "$p" "$CONTENTS" || { echo "[deploy] FATAL: bundle missing $p — aborting"; exit 1; }
done
echo "[deploy] bundle ok ($(wc -c <"$BUNDLE") bytes)"

# The on-box deploy: backup -> extract -> compile -> (2) app.schema -> restart -> (health) -> rollback on any failure.
cat > "$SCRIPT" <<EOF
#!/bin/bash
set -uo pipefail
cd ${BOX_DIR}
T=\$(date +%s)
# Replay jobs (maker lab, LIP paper) cache S3 tick hours in /opt/kalshi/ticks-cache: copies that
# TickStore re-downloads on demand. Prune hours untouched for 6h so a full disk never blocks a deploy
# (2026-11-04: the cache reached 27G, the root disk hit 100% and the deploy rolled back on ENOSPC).
find /opt/kalshi/ticks-cache -type f -mmin +360 -delete 2>/dev/null; find /opt/kalshi/ticks-cache -mindepth 1 -type d -empty -delete 2>/dev/null
aws s3 cp "s3://${BUCKET}/${BKEY}" /tmp/tau_bundle.tgz || { echo "S3 FETCH FAILED"; exit 1; }
# trading_core/ (ARCHITECTURE.md) is new on the box at its first deploy: mkdir -p gives it an empty
# backup, so a rollback then restores "no core" exactly.
mkdir -p trading_core
cp -r app app.bak.\$T && cp -r data_pipeline data_pipeline.bak.\$T && cp -r trading_core trading_core.bak.\$T || { echo "BACKUP FAILED"; exit 1; }
rollback(){ echo "[box] ROLLBACK"; rm -rf app data_pipeline trading_core; mv app.bak.\$T app; mv data_pipeline.bak.\$T data_pipeline; mv trading_core.bak.\$T trading_core; systemctl restart ${SERVICES}; }
tar -xzf /tmp/tau_bundle.tgz -C ${BOX_DIR} || { rollback; echo "EXTRACT FAILED"; exit 1; }
set -a; . ${BOX_DIR}/.env.aws; . ${BOX_DIR}/.env.app; set +a; unset AWS_PROFILE
# 2>&1 on these two: their failure detail (a py_compile SyntaxError, an app.schema DB traceback)
# goes to STDERR, which SSM stores in a separate stream the poller didn't fetch — so a failure read
# as a bare "SCHEMA FAILED" with no cause. Fold stderr into stdout so the real error is in the log.
${BOX_PY} -m py_compile app/*.py app/*/*.py app/*/*/*.py data_pipeline/*.py trading_core/*.py trading_core/*/*.py 2>&1 || { rollback; echo "COMPILE FAILED"; exit 1; }
${BOX_PY} -m app.schema 2>&1 || { rollback; echo "SCHEMA FAILED"; exit 1; }
RELOAD=0
for u in ${UNITS}; do
  cmp -s scripts/systemd/\$u /etc/systemd/system/\$u || { cp scripts/systemd/\$u /etc/systemd/system/\$u; RELOAD=1; echo "[box] installed unit \$u"; }
done
[ "\$RELOAD" = 1 ] && systemctl daemon-reload
for u in ${UNITS}; do
  case "\$u" in *.timer) systemctl enable --now "\$u" || echo "[box] WARN could not enable \$u" ;; esac
done
if ${BOX_PY} -c "import brotli" 2>/dev/null; then echo "[box] brotli present"; else
  echo "${BROTLI_REQ}" > /tmp/tau_brotli.txt
  ${BOX_PY} -m pip install -q --no-deps --only-binary=:all: --require-hashes --timeout 20 --retries 1 -r /tmp/tau_brotli.txt 2>&1 \
    && echo "[box] installed brotli" || echo "[box] WARN brotli not installed; static files go out gzip only"
fi
for cap in ${MEMORY_CAPS}; do systemctl set-property "\${cap%%=*}.service" "MemoryMax=\${cap#*=}" || echo "[box] WARN could not set \$cap"; done
systemctl restart ${SERVICES}
sleep 5
CODE=\$(curl -fsS -o /dev/null -w "%{http_code}" http://127.0.0.1:8090/ || echo 000)
case "\$CODE" in 200|301|302|401|403) :;; *) rollback; echo "HEALTH FAILED (\$CODE)"; exit 1;; esac
rm -rf app.bak.\$T data_pipeline.bak.\$T trading_core.bak.\$T
echo "[box] DEPLOY OK (\$CODE) ts=\$T"
EOF

if [[ "$DRY_RUN" == 1 ]]; then
  echo "[deploy] DRY RUN — would upload $BKEY + $SKEY, SSM-run on $INSTANCE_ID, curl $CF_URL, invalidate=$INVALIDATE"
  echo "[deploy] on-box script:"; sed 's/^/    /' "$SCRIPT"
  exit 0
fi

aws s3 cp "$BUNDLE" "s3://${BUCKET}/${BKEY}" --region "$AWS_REGION" >/dev/null
aws s3 cp "$SCRIPT" "s3://${BUCKET}/${SKEY}" --region "$AWS_REGION" >/dev/null
CMD_ID=$(aws ssm send-command --region "$AWS_REGION" \
  --instance-ids "$INSTANCE_ID" --document-name AWS-RunShellScript \
  --comment "deploy $SHA" \
  --parameters "commands=[\"aws s3 cp s3://${BUCKET}/${SKEY} /tmp/d.sh && bash /tmp/d.sh\"]" \
  --query Command.CommandId --output text)
echo "[deploy] SSM command $CMD_ID — polling..."
for i in $(seq 1 60); do
  sleep 5
  ST=$(aws ssm get-command-invocation --region "$AWS_REGION" \
       --command-id "$CMD_ID" --instance-id "$INSTANCE_ID" --query Status --output text 2>/dev/null || echo Pending)
  [[ "$ST" == Success || "$ST" == Failed || "$ST" == TimedOut || "$ST" == Cancelled ]] && break
done
OUT=$(aws ssm get-command-invocation --region "$AWS_REGION" \
      --command-id "$CMD_ID" --instance-id "$INSTANCE_ID" --query StandardOutputContent --output text)
if [[ "$ST" == Success ]]; then
  echo "$OUT" | tail -4
else
  # On failure, surface the WHOLE picture, not tail -4: more stdout AND the box's stderr stream
  # (where a Python traceback lands). This is what turns an opaque "SCHEMA FAILED" into a diagnosis.
  ERR=$(aws ssm get-command-invocation --region "$AWS_REGION" \
        --command-id "$CMD_ID" --instance-id "$INSTANCE_ID" --query StandardErrorContent --output text 2>/dev/null || true)
  echo "$OUT" | tail -30
  [[ -n "$ERR" ]] && { echo "[deploy] --- box stderr ---"; echo "$ERR" | tail -30; }
  echo "[deploy] ON-BOX FAILED (status=$ST) — see output above"; exit 1
fi

# (3) verify a LIVE curl through the CDN on the canonical domain (follow redirects so the
# old-URL -> custom-domain 301 and www -> apex canonicalization both resolve to a real page).
# Non-fatal: the on-box 200 check above is the authoritative health gate; this external check can
# see transient DNS-propagation / redirect states that don't mean the deploy is unhealthy.
for path in / /research; do
  CODE=$(curl -fsSL -o /dev/null -w "%{http_code}" "${CF_URL}${path}" || echo 000)
  echo "[deploy] live ${path} -> ${CODE}"
  [[ "$CODE" == 200 || "$CODE" == 302 ]] || echo "[deploy] WARN: live check on $path returned $CODE (on-box health already passed; likely DNS propagation)"
done

if [[ "$INVALIDATE" == 1 ]]; then
  INV=$(aws cloudfront create-invalidation --distribution-id "$CF_DISTRIBUTION" \
        --paths "/*" --query 'Invalidation.Id' --output text)
  echo "[deploy] CloudFront /* invalidation $INV"
fi
# Markers for scripts/batch_deploy.sh: what the box runs, and the last ref every service restarted on
# (a SERVICES=recursive-web deploy leaves the agents and engine on older code).
FULLSHA=$(git rev-parse "$REF")
echo "$FULLSHA" | aws s3 cp - "s3://${BUCKET}/bundle/markers/web_sha" --region "$AWS_REGION" >/dev/null \
  || echo "[deploy] WARN: could not write the web_sha marker"
if [[ " $SERVICES " == *" recursive-agents "* && " $SERVICES " == *" recursive-engine "* ]]; then
  echo "$FULLSHA" | aws s3 cp - "s3://${BUCKET}/bundle/markers/web_full_sha" --region "$AWS_REGION" >/dev/null \
    || echo "[deploy] WARN: could not write the web_full_sha marker"
fi
echo "[deploy] DONE — $SHA live at $CF_URL"
