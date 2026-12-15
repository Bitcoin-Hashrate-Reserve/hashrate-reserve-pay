# Hashrate Reserve payment service: one small image, Python's standard library only.
# Build from the service folder:
#
#   docker build -t hashrate-reserve-pay .
#
# Root, as on StartOS the data volume and the Set Password action write as root,
# and the node's cookie file is readable by its owner only.

FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HRPAY_HOST=0.0.0.0 \
    HRPAY_PUBLIC_PORT=8080 \
    HRPAY_ADMIN_PORT=8081 \
    HRPAY_DATA_DIR=/data
WORKDIR /app
COPY hrpay ./hrpay
RUN mkdir -p /data
EXPOSE 8080 8081
VOLUME ["/data"]
CMD ["python3", "-m", "hrpay"]
