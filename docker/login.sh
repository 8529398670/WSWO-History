#!/usr/bin/env bash
# Print a login link from the running container -- by default for user 1, the
# owner. It works once, for auth.login_token_ttl_seconds, unless --uses or
# --expires say otherwise. The host needs nothing but Docker.
#
#   docker/login.sh                 the owner (user 1)
#   docker/login.sh 3               user 3
#   docker/login.sh --new "Grace"   a new account for Grace (a normal user)
#                                   and its link; add --admin or --viewer
#                                   for that role instead
#   docker/login.sh --list          every account: id, name, role, status
#   docker/login.sh 3 --uses 5      a link that works up to 5 times
#   docker/login.sh --uses unlimited --expires 7d
#                                   any number of times, for 7 days
#                                   (--expires takes 30m, 12h, 7d or never)
#
# The container is the one the last docker/run.sh started, and the link is for
# its database, not a local server's (that is scripts/login.sh). The URL in the
# link is server.public_url when set, otherwise the container's address.
set -euo pipefail
cd "$( dirname "${BASH_SOURCE[0]}" )/.."

USER_ID=1
USER_GIVEN=false
NEW_NAME=""
ROLE=user
LIST=false
LINK_FLAGS=()
while [ $# -gt 0 ]; do
  argument="$1"
  shift
  case "$argument" in
    --list) LIST=true ;;
    --admin) ROLE=admin ;;
    --viewer) ROLE=viewer ;;
    --new)
      if [ $# -eq 0 ] || [ -z "$1" ]; then
        echo "ERROR: --new needs the person's name, e.g. --new \"Grace\"." >&2
        exit 1
      fi
      NEW_NAME="$1"
      shift ;;
    --new=*) NEW_NAME="${argument#*=}" ;;
    --uses|--expires)
      if [ $# -eq 0 ]; then
        echo "ERROR: ${argument} needs a value." >&2
        exit 1
      fi
      LINK_FLAGS+=( "$argument" "$1" )
      shift ;;
    --uses=*|--expires=*)
      LINK_FLAGS+=( "${argument%%=*}" "${argument#*=}" ) ;;
    -h|--help) awk 'NR > 1 && /^#/ { sub( /^# ?/ , "" ) ; print ; next } NR > 1 { exit }' "$0"; exit 0 ;;
    *[!0-9]*|"")
      echo "ERROR: expected a numeric user id, --new, --admin, --viewer, --list, --uses or --expires; got '${argument}'." >&2
      exit 1 ;;
    *) USER_ID="$argument" ; USER_GIVEN=true ;;
  esac
done

if [ "$ROLE" != "user" ] && [ -z "$NEW_NAME" ]; then
  echo "ERROR: --admin and --viewer go with --new \"Name\": an existing account keeps its role." >&2
  exit 1
fi
if [ -n "$NEW_NAME" ] && [ "$USER_GIVEN" = "true" ]; then
  echo "ERROR: give a user id for an existing account, or --new \"Name\" for a new one, not both." >&2
  exit 1
fi
if [ "$LIST" = "true" ]; then
  MANAGE_ARGS=( list-users )
elif [ -n "$NEW_NAME" ]; then
  MANAGE_ARGS=( create-login --name "$NEW_NAME" --role "$ROLE" ${LINK_FLAGS[@]+"${LINK_FLAGS[@]}"} )
else
  MANAGE_ARGS=( reissue-login --user-id "$USER_ID" ${LINK_FLAGS[@]+"${LINK_FLAGS[@]}"} )
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "ERROR: docker is not on PATH." >&2
  exit 1
fi
source docker/lib.sh
load_last_deployment
if [ "$( docker inspect -f '{{.State.Status}}' "$docker_container" 2>/dev/null )" != "running" ]; then
  echo "ERROR: the ${docker_container} container is not running." >&2
  echo "       Start it with docker/run.sh, or see why it stopped: docker logs ${docker_container}" >&2
  exit 1
fi

echo "Docker container ${docker_container}, served at ${docker_url}"
echo ""
if ! docker exec "$docker_container" "${APP_IN_CONTAINER[@]}" manage "${MANAGE_ARGS[@]}"; then
  if [ "$LIST" != "true" ]; then
    echo "" >&2
    echo "Accounts in the container: docker/login.sh --list" >&2
  fi
  exit 1
fi
