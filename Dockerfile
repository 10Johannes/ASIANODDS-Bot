# Use Python 3.12 slim image
FROM python:3.12-slim

# Prevent Python from writing .pyc files & enable realtime logging
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Set working directory
WORKDIR /bot2bet

# Install dependencies from the fully pinned lockfile so image builds are
# reproducible and match the dependency set CI verifies (requirements.txt
# contains deployable ranges and is intentionally not used here).
COPY requirements.lock .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.lock

# Copy project files
COPY . .

# Default command
CMD ["python", "main.py"]
