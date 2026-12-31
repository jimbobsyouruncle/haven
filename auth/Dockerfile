# Auth service dependencies: auth/requirements.txt, pinned by hash.
FROM python:3.12.16-alpine@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc

# A fixed ID: scripts/kanidm.py gives this group, and nobody else, the client secret.
RUN addgroup -S -g 10002 auth && adduser -S -u 10002 -G auth -H -s /sbin/nologin auth

WORKDIR /app

# The rest is the Python standard library.
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --require-hashes --no-deps --only-binary :all: -r /app/requirements.txt

COPY app.py /app/app.py

USER auth

ENV PYTHONUNBUFFERED=1
ENV PORT=8080

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request,sys; u='http://'+'.'.join(['127','0','0','1'])+':8080/healthz'; sys.exit(0 if urllib.request.urlopen(u, timeout=2).status == 200 else 1)"

CMD ["python3", "/app/app.py"]
