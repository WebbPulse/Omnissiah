#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -ne 3 ]; then
  echo "usage: wait-for-check.sh <check-name> <app-slug> <timeout-seconds>" >&2
  exit 2
fi

check_name="$1"
app_slug="$2"
timeout_seconds="$3"
interval_seconds="${WAIT_INTERVAL_SECONDS:-30}"
: "${GITHUB_REPOSITORY:?}" "${COMMIT_SHA:?}" "${GH_TOKEN:?}"

encoded_name="$(jq -rn --arg name "${check_name}" '$name | @uri')"
deadline=$((SECONDS + timeout_seconds))
while :; do
  state="$(gh api "repos/${GITHUB_REPOSITORY}/commits/${COMMIT_SHA}/check-runs?check_name=${encoded_name}&filter=latest&per_page=100" \
    --jq "[.check_runs[] | select(.app.slug == \"${app_slug}\")] | sort_by(.started_at) | last | if . == null then \"missing\" else \"\(.status) \(.conclusion // \"none\") \(.html_url)\" end")"
  read -r status conclusion url <<<"${state} none none"
  if [ "${status}" = "completed" ]; then
    case "${conclusion}" in
      success)
        echo "${check_name} finished as ${conclusion} on ${COMMIT_SHA}: ${url}"
        exit 0
        ;;
      *)
        echo "::error::${check_name} finished as ${conclusion} on ${COMMIT_SHA}: ${url}"
        exit 1
        ;;
    esac
  fi
  if [ "${SECONDS}" -ge "${deadline}" ]; then
    echo "::error::${check_name} from ${app_slug} is ${status} on ${COMMIT_SHA} after ${timeout_seconds}s"
    exit 1
  fi
  echo "Waiting for ${check_name} from ${app_slug} on ${COMMIT_SHA}: ${status}"
  sleep "${interval_seconds}"
done
