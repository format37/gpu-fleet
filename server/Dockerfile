# fleet-server image — runs the job/batch server on any docker host (e.g. the VPS).
# Data layout expected (bind-mounted at /data):
#   target_db.bin  row_offsets.bin  bip39-english.txt  [funded_by_address.tsv optional]
# State (bind-mounted at /state): fleet.db, token, hits/, image/
FROM python:3.11-slim
WORKDIR /srv/fleet
COPY fleet_common.py fleet_server.py fleetctl.py run_server.sh ./
RUN mkdir -p /data /state
ENV FLEET_BIND=0.0.0.0
EXPOSE 8377
# command overridable via compose; defaults to the standard layout
CMD ["--data-dir", "/data", "--wordlist", "/data/bip39-english.txt", "--state-dir", "/state", "--port", "8377"]
ENTRYPOINT ["python3", "-u", "fleet_server.py"]