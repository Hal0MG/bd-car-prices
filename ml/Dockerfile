# The price model as an HTTP service. Build from the ml/ folder with a trained artifact:
#   docker build --build-arg ARTIFACT=artifacts/<version> -t shotti-price .
#   docker run --rm -p 8000:8000 shotti-price
#
# The same image runs on AWS Lambda. The Lambda Web Adapter below is a Lambda extension: on Lambda it
# starts beside uvicorn, waits for /health to answer, and turns each Function URL request into a plain
# HTTP request to port 8000. Outside Lambda it is never started, so `docker run` works as before.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# LightGBM needs the OpenMP runtime, which the slim image leaves out.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# AWS Lambda Web Adapter, pinned to a released version (https://github.com/aws/aws-lambda-web-adapter).
COPY --from=public.ecr.aws/awsguru/aws-lambda-adapter:1.1.0 /lambda-adapter /opt/extensions/lambda-adapter
# Read by the adapter only. Lambda starts the function's init phase with a 10 second limit; async init
# lets a slow cold start (pandas, scikit-learn and LightGBM imports, loading the models) carry on into
# the first request instead of failing init.
ENV AWS_LWA_PORT=8000 \
    AWS_LWA_READINESS_CHECK_PATH=/health \
    AWS_LWA_ASYNC_INIT=true

WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN pip install ".[api]"

ARG ARTIFACT
RUN test -n "$ARTIFACT" || (echo "Pass --build-arg ARTIFACT=artifacts/<version>" >&2 && exit 1)
COPY ${ARTIFACT} /app/artifact
ENV SHOTTI_ARTIFACT=/app/artifact

# Lambda ignores USER and runs the image as its own user, with every path read-only except /tmp. The
# service writes nothing at runtime: the models load from text files, bytecode writing is off, and
# the Lambda function sets HOME=/tmp in case a library looks for a home folder.
RUN useradd --create-home --uid 10001 app
USER app

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"
CMD ["uvicorn", "shotti_ml.api:app", "--host", "0.0.0.0", "--port", "8000"]
