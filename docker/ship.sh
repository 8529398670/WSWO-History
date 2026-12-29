#!/usr/bin/env bash
# Build the image for the current commit on this machine and send it to the
# deployment computer, which then only has to swap the container.
#
# gitPushUpdate.sh runs this between the commit and the push. The deployment
# computer's autodeploy sees the push, runs docker/run.sh, and that uses the
# image sent from here (use_shipped_image in docker/lib.sh).
#
# It exits 1 only when the image does not build, which should stop the push.
# When this machine cannot build for the deployment computer, or cannot reach
# it, it says so and exits 0: the push goes ahead, and the deployment computer
# builds the image itself.
#
# Usage:
#   docker/ship.sh
set -euo pipefail
cd "$( dirname "${BASH_SOURCE[0]}" )/.."

if [ $# -gt 0 ]; then
  echo "usage: docker/ship.sh" >&2
  exit 1
fi

source docker/lib.sh

SHIP_HOST="7291HPEliteDesk"
SHIP_ARCH="amd64"

# not_shipped <reason>
not_shipped() {
  echo "" >&2
  echo "NOTE: no image was shipped: $1." >&2
  echo "      ${SHIP_HOST} will build this commit itself after the push." >&2
  exit 0
}

remote() {
  ssh -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=15 "$SHIP_HOST" "$@"
}

COMMIT="$( git rev-parse --verify HEAD )"
TAG="${SHIPPED_IMAGE}:${COMMIT}"

ARCH="$( docker version --format '{{.Server.Arch}}' 2>/dev/null )" || not_shipped "docker is not running here"
[ "$ARCH" = "$SHIP_ARCH" ] || not_shipped "docker here builds ${ARCH}, and ${SHIP_HOST} needs ${SHIP_ARCH}"
remote true || not_shipped "${SHIP_HOST} cannot be reached"
if remote "docker image inspect '${TAG}'" >/dev/null 2>&1; then
  echo "${SHIP_HOST} already has the image for commit ${COMMIT:0:7}."
  exit 0
fi

# Built from the commit rather than from this folder, so no ignored or
# uncommitted file can reach the image.
CONTEXT="$( mktemp -d )"
trap 'rm -rf "$CONTEXT"' EXIT
git archive "$COMMIT" | tar -x -C "$CONTEXT"
compile_image "$CONTEXT"
docker tag "$IMAGE_ID" "$TAG"

echo "Sending the image to ${SHIP_HOST}..."
SENT=true
docker save "$TAG" | gzip -1 | remote docker load || SENT=false
docker image rm "$TAG" >/dev/null 2>&1 || true
[ "$SENT" = "true" ] || not_shipped "sending it to ${SHIP_HOST} failed"
echo "Shipped commit ${COMMIT:0:7}, version ${VERSION}."
