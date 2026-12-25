#!/usr/bin/env bash
# Supply-chain evidence for locally built AURORA images: SBOM, vulnerability scan, digest match,
# cosign sign + verify and fail-closed negative cases. Nothing is published outside this machine
# (the only outbound traffic is the Trivy vulnerability DB download).
#
# Usage:  supply_chain_check.sh <output-dir-outside-the-repo> [image ...]
#         STAGES="sbom scan sign" (default) selects stages.
#
# Exit codes: 0 all good; 1 a signing/verification/digest check failed (or tool error);
#             2 integrity checks passed but the policy gate failed (fixable CRITICAL CVEs).
# The throw-away key pair and its random password live in <output-dir>/cosign. TEST KEYS ONLY.
set -euo pipefail
export MSYS_NO_PATHCONV=1

SYFT=ghcr.io/anchore/syft:v1.18.1@sha256:b8c170b8e51bfc4779ec3ef4399942c57290f5ce76a9c3af564c9d00d4946a6b
TRIVY=ghcr.io/aquasecurity/trivy:0.58.1@sha256:ab70a02200597efa04748f210f793936eb647cbcdb0ea69cc30b226d6f5a22c7
COSIGN=gcr.io/projectsigstore/cosign:v2.4.1@sha256:b03690aa52bfe94054187142fba24dc54137650682810633901767d8a3e15b31
REGISTRY_IMAGE=mirror.gcr.io/library/registry:2
REG_NAME=aurora-p7-registry
REG_PORT="${REG_PORT:-5055}"
HOSTREG="127.0.0.1:${REG_PORT}"   # as seen by the host docker daemon
INREG="localhost:5000"            # as seen by cosign, which shares the registry's network
STAGES="${STAGES:-sbom scan sign}"

[ $# -ge 1 ] || { echo "usage: $0 <output-dir> [image ...]" >&2; exit 1; }
mkdir -p "$1"; OUT=$(cd "$1" && { pwd -W 2>/dev/null || pwd; }); shift
if [ $# -gt 0 ]; then IMAGES=("$@"); else
  IMAGES=(aurora-p7-backend:latest aurora-p7-frontend:latest aurora/engineering-worker:p7-dev); fi
mkdir -p "$OUT/tar" "$OUT/sbom" "$OUT/scan" "$OUT/cosign/trusted" "$OUT/cosign/other" "$OUT/logs"

FAILED=0
GATE_FAILED=0
RESULTS="$OUT/results.tsv"
: > "$RESULTS"
record() { printf '%s\t%s\t%s\t%s\n' "$1" "$2" "$3" "$4" | tee -a "$RESULTS"; }
name_of() { local n="${1%%:*}"; echo "${n//\//_}"; }
repo_of() { case "${1%%:*}" in aurora-p7-*) echo "aurora/${1%%:*}" | sed 's#aurora/aurora-p7-#aurora/#';; *) echo "${1%%:*}";; esac; }
# `timeout` only kills the docker CLI, not the container: every tool container is therefore named
# and force-removed on timeout, failure, interrupt and exit, so no orphan keeps holding memory.
TOOL_NAME="$REG_NAME-tool-$$"
kill_tool() { timeout 30 docker rm -f "$TOOL_NAME" >/dev/null 2>&1 || true; }
trap kill_tool EXIT
trap 'exit 130' INT TERM
tool() {
  local rc=0
  timeout "${T:-1800}" docker run --rm --name "$TOOL_NAME" --memory "${MEM:-1024m}" \
    --memory-swap "${MEM:-1024m}" "$@" || rc=$?
  [ "$rc" -eq 0 ] || kill_tool
  return "$rc"
}

save_tar() {
  local f="$OUT/tar/$(name_of "$1").tar"
  [ -s "$f" ] && [ "$(cat "$f.id" 2>/dev/null)" = "$(docker image inspect -f '{{.Id}}' "$1")" ] && return 0
  timeout 300 docker save "$1" -o "$f"
  docker image inspect -f '{{.Id}}' "$1" > "$f.id"
}

# outputs are written to *.part and renamed on success, so a failed run never truncates evidence
do_sbom() {
  local img="$1" n; n=$(name_of "$img"); save_tar "$img"
  local done_id="$OUT/sbom/$n.id"
  if [ -s "$OUT/sbom/$n.spdx.json" ] && [ "$(cat "$done_id" 2>/dev/null)" = "$(cat "$OUT/tar/$n.tar.id")" ]; then
    echo "sbom for this image id already present"; return 0; fi
  tool -e GOMEMLIMIT=800MiB -v "$OUT:/out" "$SYFT" scan "docker-archive:/out/tar/$n.tar" -q \
    -o "spdx-json=/out/sbom/$n.spdx.json.part" -o "syft-json=/out/sbom/$n.syft.json.part"
  [ -s "$OUT/sbom/$n.spdx.json.part" ]
  mv -f "$OUT/sbom/$n.spdx.json.part" "$OUT/sbom/$n.spdx.json"
  mv -f "$OUT/sbom/$n.syft.json.part" "$OUT/sbom/$n.syft.json"
  cp "$OUT/tar/$n.tar.id" "$done_id"
}

do_scan() {
  local img="$1" n; n=$(name_of "$img"); save_tar "$img"
  tool -e GOMEMLIMIT=800MiB -v "$REG_NAME-trivycache:/cache" -v "$OUT:/out" "$TRIVY" image --input "/out/tar/$n.tar" --cache-dir /cache \
    --scanners vuln --timeout 9m --no-progress --format json --output "/out/scan/$n.trivy.json"
  [ -s "$OUT/scan/$n.trivy.json" ]
  # policy gate: any CRITICAL with a fixed version available fails the run
  local fixable
  fixable=$(python -I -c 'import json,sys
d=json.load(open(sys.argv[1],encoding="utf-8"))
print(sum(1 for r in d.get("Results") or [] for v in r.get("Vulnerabilities") or []
          if v["Severity"]=="CRITICAL" and v.get("FixedVersion")))' "$OUT/scan/$n.trivy.json")
  if [ "$fixable" -gt 0 ]; then GATE_FAILED=1; record gate "$img" FAIL "fixable_critical=$fixable"
  else record gate "$img" PASS "fixable_critical=0"; fi
}

# cosign shares the registry's network namespace; the password is passed by env-file only
cosign() {
  local keydir="$1"; shift
  tool --user 0 --network "container:$REG_NAME" --env-file "$OUT/cosign/pw.env" \
    -v "$OUT:/out" -w "/out/cosign/$keydir" "$COSIGN" "$@"
}
REGFLAGS=(--allow-insecure-registry --allow-http-registry)
verify() { cosign trusted verify "${REGFLAGS[@]}" --insecure-ignore-tlog=true --key "/out/cosign/$1/cosign.pub" "$2"; }

expect_pass() { # label ref key
  if verify "$3" "$2" > "$OUT/logs/$1.log" 2>&1; then record verify "$1" PASS "exit=0"
  else record verify "$1" FAIL "exit=$?"; FAILED=1; fi
}
expect_reject() { # label ref key expected-error-regex : must be rejected FOR THAT REASON
  local rc=0
  verify "$3" "$2" > "$OUT/logs/$1.log" 2>&1 || rc=$?
  if [ "$rc" -ne 0 ] && [ "$rc" -lt 124 ] && grep -qiE "$4" "$OUT/logs/$1.log"; then
    record reject "$1" PASS "exit=$rc $(grep -iE -m1 "$4" "$OUT/logs/$1.log" | tr -d '\r\t' | cut -c1-160)"
  else record reject "$1" FAIL "exit=$rc (accepted, or rejected for an unexpected reason)"; FAILED=1; fi
}

start_registry() {
  docker rm -f -v "$REG_NAME" >/dev/null 2>&1 || true
  timeout 120 docker run -d --name "$REG_NAME" --memory 256m -p "127.0.0.1:${REG_PORT}:5000" "$REGISTRY_IMAGE" >/dev/null
  for _ in $(seq 1 30); do curl -fsS -m 3 "http://$HOSTREG/v2/" >/dev/null 2>&1 && return 0; sleep 1; done
  echo "registry did not start" >&2; return 1
}

make_keys() {
  [ -s "$OUT/cosign/pw.env" ] || (umask 077; printf 'COSIGN_PASSWORD=%s\n' \
    "$(head -c 32 /dev/urandom | base64 | tr -d '/+=\n')" > "$OUT/cosign/pw.env")
  local k; for k in trusted other; do
    [ -s "$OUT/cosign/$k/cosign.key" ] || cosign "$k" generate-key-pair >/dev/null 2>&1
    [ -s "$OUT/cosign/$k/cosign.pub" ]
  done
}

ACCEPT='application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json'
push() { # local-image target-ref -> prints the digest reported by the registry
  docker tag "$1" "$2"
  timeout 600 docker push "$2" 2>&1 | tee "$OUT/logs/push.log" | grep -oE 'digest: sha256:[0-9a-f]{64}' | tail -1 | cut -d' ' -f2
}

do_sign() {
  local img="$1" n repo digest local_id served ref c running
  n=$(name_of "$img"); repo=$(repo_of "$img")
  local_id=$(docker image inspect -f '{{.Id}}' "$img")
  digest=$(push "$img" "$HOSTREG/$repo:p7")
  [ -n "$digest" ] || { record digest "$img" FAIL "push produced no digest"; FAILED=1; return; }
  # independent check: hash the manifest bytes the registry actually serves
  served="sha256:$(curl -fsS -m 30 -H "Accept: $ACCEPT" "http://$HOSTREG/v2/$repo/manifests/$digest" | sha256sum | cut -d' ' -f1)"
  if [ "$served" = "$digest" ] && [ "$local_id" = "$digest" ]; then record digest "$img" PASS "$digest"
  else record digest "$img" FAIL "local=$local_id pushed=$digest served=$served"; FAILED=1; fi
  # running containers built from this tag must run exactly the signed digest
  for c in $(docker ps --filter "ancestor=$img" --format '{{.Names}}'); do
    running=$(docker inspect -f '{{.Image}}' "$c")
    if [ "$running" = "$digest" ]; then record running "$c" PASS "$running"
    else record running "$c" FAIL "$running"; FAILED=1; fi
  done

  ref="$INREG/$repo@$digest"
  cosign trusted sign "${REGFLAGS[@]}" --tlog-upload=false --yes --key /out/cosign/trusted/cosign.key "$ref" > "$OUT/logs/$n.sign.log" 2>&1
  expect_pass "$n.signed" "$ref" trusted
  expect_reject "$n.wrong-key" "$ref" other 'invalid signature|no matching signatures|failed to verify'

  # SBOM bound to the image digest as a signed attestation
  if [ -s "$OUT/sbom/$n.spdx.json" ]; then
    cosign trusted attest "${REGFLAGS[@]}" --tlog-upload=false --yes --type spdxjson \
      --predicate "/out/sbom/$n.spdx.json" --key /out/cosign/trusted/cosign.key "$ref" > "$OUT/logs/$n.attest.log" 2>&1
    local k rc
    for k in trusted other; do
      rc=0; cosign trusted verify-attestation "${REGFLAGS[@]}" --insecure-ignore-tlog=true --type spdxjson \
        --key "/out/cosign/$k/cosign.pub" "$ref" >/dev/null 2>"$OUT/logs/$n.att-$k.log" || rc=$?
      if [ "$k" = trusted ]; then
        if [ $rc -eq 0 ]; then record verify "$n.sbom-attestation" PASS "exit=0"; else record verify "$n.sbom-attestation" FAIL "exit=$rc"; FAILED=1; fi
      elif [ $rc -ne 0 ] && grep -qiE 'no matching|invalid signature|failed to verify' "$OUT/logs/$n.att-$k.log"; then
        record reject "$n.sbom-attestation-wrong-key" PASS "exit=$rc"
      else record reject "$n.sbom-attestation-wrong-key" FAIL "exit=$rc"; FAILED=1; fi
    done
  fi

  # tampered image pushed over the SAME tag (tag substitution): different digest, no signature
  local bad="$HOSTREG/$repo:p7" bad_digest
  printf 'FROM %s\nLABEL aurora.tampered="true"\n' "$img" | timeout 300 docker build -q -t "$bad" - >/dev/null
  bad_digest=$(timeout 600 docker push "$bad" 2>&1 | grep -oE 'digest: sha256:[0-9a-f]{64}' | tail -1 | cut -d' ' -f2)
  if [ -z "$bad_digest" ] || [ "$bad_digest" = "$digest" ]; then record reject "$n.tamper-setup" FAIL "no distinct digest"; FAILED=1; return; fi
  expect_reject "$n.tampered-by-digest" "$INREG/$repo@$bad_digest" trusted 'no signatures found|no matching signatures'
  expect_reject "$n.tampered-by-retagged-tag" "$INREG/$repo:p7" trusted 'no signatures found|no matching signatures'
  # replay: copy the genuine signature manifest onto the tampered digest
  curl -fsS -m 30 -H "Accept: $ACCEPT" "http://$HOSTREG/v2/$repo/manifests/sha256-${digest#sha256:}.sig" -o "$OUT/logs/$n.sig-manifest.json"
  curl -fsS -m 30 -X PUT -H 'Content-Type: application/vnd.oci.image.manifest.v1+json' \
    --data-binary "@$OUT/logs/$n.sig-manifest.json" "http://$HOSTREG/v2/$repo/manifests/sha256-${bad_digest#sha256:}.sig"
  expect_reject "$n.replayed-signature" "$INREG/$repo@$bad_digest" trusted 'invalid or missing digest|digest mismatch|does not match|no matching signatures'
  # an unsigned image in a repository that holds no signatures at all
  docker tag "$bad" "$HOSTREG/unsigned/$n:p7"
  timeout 600 docker push "$HOSTREG/unsigned/$n:p7" >/dev/null 2>&1
  expect_reject "$n.unsigned" "$INREG/unsigned/$n@$bad_digest" trusted 'no signatures found|no matching signatures'
  # the genuine digest must still verify after all the tampering
  expect_pass "$n.signed-after-tamper" "$ref" trusted
  # remove only the tags/images this run created
  docker rmi "$HOSTREG/unsigned/$n:p7" "$HOSTREG/$repo:p7" >/dev/null 2>&1 || true
}

case " $STAGES " in *" sign "*) start_registry; make_keys;; esac
for img in "${IMAGES[@]}"; do
  docker image inspect "$img" >/dev/null   # missing image = hard failure
  for s in $STAGES; do echo "== $s $img"; "do_$s" "$img"; done
done
case " $STAGES " in *" sign "*) docker stop "$REG_NAME" >/dev/null;; esac

[ "$FAILED" -eq 0 ] || { echo "RESULT: integrity/verification FAILED"; exit 1; }
[ "$GATE_FAILED" -eq 0 ] || { echo "RESULT: verification ok, vulnerability gate FAILED"; exit 2; }
echo "RESULT: OK"
