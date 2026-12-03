FROM python:3.12-alpine

# Deliberately tiny: stdlib only, no compilers, no shells in the request path.
WORKDIR /app
COPY server.py /app/server.py

# Runs as root only because the device nodes are root:root. The container is
# given four device nodes and nothing else - no doughnut, no host paths.
USER root

ENV DRIVES=/dev/sr0,/dev/sr1,/dev/sr2,/dev/sr3
ENV LISTEN=0.0.0.0
ENV PORT=9000

EXPOSE 9000
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s \
  CMD python3 -c "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:9000/health',timeout=2).status==200 else 1)"

CMD ["python3", "-u", "/app/server.py"]
