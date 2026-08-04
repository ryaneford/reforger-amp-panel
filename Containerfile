FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN --network=host pip install --no-cache-dir -r requirements.txt

COPY . .

ENV DATA_DIR=/app/data
EXPOSE 3000

CMD ["python3", "app.py"]
