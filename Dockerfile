FROM python:3.12-slim
WORKDIR /app
COPY brain/requirements.txt brain/requirements.txt
RUN pip install --no-cache-dir -r brain/requirements.txt
COPY brain brain
COPY design/aftercare_sheet.md design/aftercare_sheet.md
ENV BRAIN_DB=/tmp/brain.sqlite3
CMD ["sh", "-c", "uvicorn brain.main:app --host 0.0.0.0 --port ${PORT:-8080}"]
