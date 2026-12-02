ARG BASE_IMAGE
FROM ${BASE_IMAGE}
ARG SOURCE_SHA
ARG DEPLOY_ID
ARG CI_RUN_ID
ARG CI_ATTEMPT
COPY strategies/hrs/temporary_gap_waiver.py /app/strategies/hrs/temporary_gap_waiver.py
COPY strategies/hrs/accepted_live_gap.py /tmp/reviewed/strategies/hrs/accepted_live_gap.py
COPY strategies/hrs/equity_history_gap.py /tmp/reviewed/strategies/hrs/equity_history_gap.py
COPY ai_tuner/hrs_evidence_export.py /tmp/reviewed/ai_tuner/hrs_evidence_export.py
COPY deployment/hrs-gap-waiver/plan.json /tmp/waiver-plan.json
COPY deployment/hrs-gap-waiver/patch_image.py /tmp/waiver-patch.py
RUN python /tmp/waiver-patch.py && rm /tmp/waiver-patch.py /tmp/waiver-plan.json && rm -rf /tmp/reviewed
RUN printf 'GIT_SHA=%s\nDEPLOY_ID=%s\nBUILD_RUN_ID=%s\nBUILD_RUN_ATTEMPT=%s\n' "$SOURCE_SHA" "$DEPLOY_ID" "$CI_RUN_ID" "$CI_ATTEMPT" > /app/VERSION
LABEL org.opencontainers.image.revision=${SOURCE_SHA}
ENV HRS_IMAGE_REVISION=${SOURCE_SHA}
