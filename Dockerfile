FROM python:3.11-slim

# System deps for Pillow/pillow-heif
RUN apt-get update && apt-get install -y --no-install-recommends \
    libheif-dev \
    libffi-dev \
    curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY parser_api.py bot.py start.sh ./

RUN chmod +x start.sh

VOLUME ["/app/uploads"]

EXPOSE 8001

CMD ["./start.sh"]
