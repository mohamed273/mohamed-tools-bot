FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
      tesseract-ocr tesseract-ocr-ara tesseract-ocr-eng tesseract-ocr-osd \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# The bot is a package, not one file: bot.py imports twenty modules from this
# folder (net, ydl, keyboards, site_registry, pageproxy, pagelane and the rest),
# the page lane imports xhdecipher, and the site files in sites/ are read at
# runtime. An image with bot.py alone dies at the first import, so the whole tree
# goes in. .dockerignore keeps history, caches, secrets and runtime data out.
COPY . .

EXPOSE 10000
CMD ["python", "bot.py"]
