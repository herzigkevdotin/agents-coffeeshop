# Sicherung und Wiederherstellung: pg_dump, tar und age.
FROM postgres:17-alpine@sha256:84962f84a57fd2e6333de040999ad81cb6497e10bbf428579955fec06c5db325 AS base

FROM base AS age-amd64
ADD --checksum=sha256:cbe24006683f8eb669266162894b9a522a1af52f2665fbc63a4bb032ed26ac10 https://github.com/FiloSottile/age/releases/download/v1.3.2/age-v1.3.2-linux-amd64.tar.gz /age.tgz
FROM base AS age-arm64
ADD --checksum=sha256:6b8dc4333c53a5a57c9e5834e3a48f92605d7154014cd07269ff3327db5d37f4 https://github.com/FiloSottile/age/releases/download/v1.3.2/age-v1.3.2-linux-arm64.tar.gz /age.tgz
ARG TARGETARCH
FROM age-${TARGETARCH} AS age
RUN tar -xzf /age.tgz -C / age/age age/age-keygen

FROM base
COPY --from=age /age/age /age/age-keygen /usr/local/bin/
COPY deploy/docker/backup.sh deploy/docker/restore.sh /usr/local/bin/
RUN addgroup -g 10100 coffee && adduser -D -H -u 10004 -G coffee backup \
 && install -d -o 10004 -g 10100 -m 0700 /backups
USER 10004:10100
ENTRYPOINT []
CMD ["backup.sh"]
