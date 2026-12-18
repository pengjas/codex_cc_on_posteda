#!/bin/bash
# Build the Docker image the PPA tasks run ORFS in: the version PostEDA-Bench
# designates (INSTALL.md), ORFS commit e19b7a517 with the tools of the image
# openroad/orfs:v3.0-4590-gf1015bb3b.
#
#   ORFS_DIR=<OpenROAD-flow-scripts checkout> ./build_orfs_image.sh
#
# The benchmark eval mounts an ORFS checkout at e19b7a517 over the image's own
# flow/ folder (util/docker_shell). This image holds that flow/ folder instead,
# so a session needs no host path: flow/ at e19b7a517 (all tracked files except
# the platforms of other PDKs), and env.sh, OpenROAD and Yosys from the base image.
# The checkout only has to contain the commit; its working tree is not used.
set -euo pipefail

ORFS_COMMIT=e19b7a517
BASE_IMAGE=openroad/orfs:v3.0-4590-gf1015bb3b
IMAGE=posteda-bench/orfs:e19b7a517

: "${ORFS_DIR:?set ORFS_DIR to an OpenROAD-flow-scripts checkout that has commit $ORFS_COMMIT}"
git -C "$ORFS_DIR" cat-file -e "$ORFS_COMMIT^{commit}" \
    || { echo "$ORFS_DIR has no commit $ORFS_COMMIT (git fetch it first)" >&2; exit 1; }

ctx="$(mktemp -d "${TMPDIR:-/tmp}/orfs_image_XXXXXX")"
trap 'rm -rf "$ctx"' EXIT

# Every tracked file under flow/ except the other PDKs' platforms.
paths=()
while read -r p; do
    case "$p" in
        flow/platforms) ;;
        *) paths+=("$p") ;;
    esac
done < <(git -C "$ORFS_DIR" ls-tree --name-only "$ORFS_COMMIT" flow/)
paths+=(flow/platforms/asap7 flow/platforms/common)
git -C "$ORFS_DIR" archive "$ORFS_COMMIT" "${paths[@]}" | tar -x -C "$ctx"

cat > "$ctx/Dockerfile" <<EOF
FROM $BASE_IMAGE
RUN rm -rf /OpenROAD-flow-scripts/flow
COPY flow /OpenROAD-flow-scripts/flow
LABEL org.posteda-bench.orfs-commit="$(git -C "$ORFS_DIR" rev-parse "$ORFS_COMMIT")" \\
      org.posteda-bench.base-image="$BASE_IMAGE"
EOF

docker build -t "$IMAGE" "$ctx"
echo "Built $IMAGE"
