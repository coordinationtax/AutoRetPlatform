# The lab estate image. Standard library only: nothing to install.
#   docker build -t harrowquay/retail-estate:0.4.0 estate/
FROM python:3.12-slim
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin estate
WORKDIR /app
COPY harrowquay_estate /app/harrowquay_estate
ENV PYTHONPATH=/app PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 10001
EXPOSE 8080
ENTRYPOINT ["python", "-m", "harrowquay_estate"]
CMD ["serve", "--db", "/data/estate.db", "--host", "0.0.0.0", "--port", "8080"]
