FROM python:3.12-slim

# Avoid .pyc clutter, flush stdout
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Install deps first for better layer caching
COPY requirements.txt .
RUN pip install -r requirements.txt && pip install gunicorn

# Copy app source
COPY app.py ./
COPY templates ./templates
COPY static ./static
COPY feeds.yaml ./feeds.yaml.default

# Non-root user
RUN useradd --create-home --uid 1000 reader && chown -R reader:reader /app
USER reader

# On first run, seed feeds.yaml from the default if the volume is empty.
# Then hand off to gunicorn.
EXPOSE 5000
CMD ["sh", "-c", "[ -f feeds.yaml ] || cp feeds.yaml.default feeds.yaml; exec gunicorn -w 2 -b 0.0.0.0:5000 --access-logfile - app:app"]
