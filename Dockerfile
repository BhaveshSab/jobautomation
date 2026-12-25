FROM python:3.11-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 TZ=Asia/Kolkata
COPY pyproject.toml README.md ./
COPY src ./src
COPY config ./config
RUN pip install --no-cache-dir .
RUN mkdir -p /app/data
ENV JOB_AUTO_DB=/app/data/jobautomation.db
ENTRYPOINT ["jobauto"]
CMD ["run"]
