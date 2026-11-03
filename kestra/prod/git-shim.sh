#!/bin/sh
# The ingestion records `git rev-parse HEAD` in its ledger (nfo_pipeline.runner._code_revision). The production image has
# no repository, so this answers that one question with the commit the image was built from (build arg NFO_CODE_REVISION).
# Anything else exits non-zero, which the pipeline already treats as "UNVERSIONED".
if [ "${1:-}" = "rev-parse" ] && [ "${2:-}" = "HEAD" ] && [ -n "${NFO_CODE_REVISION:-}" ]; then
  echo "$NFO_CODE_REVISION"
  exit 0
fi
exit 1
