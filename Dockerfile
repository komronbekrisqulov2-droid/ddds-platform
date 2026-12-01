# DDDS Cloud - Production Dockerfile (Ultra-fast, Lightweight)
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

# Install required system tools & LibreOffice for PPTX/DOCX -> Vector PDF conversion
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    libreoffice-impress \
    libreoffice-writer \
    fonts-liberation \
    fonts-dejavu-core \
    fonts-crosextra-carlito \
    fonts-crosextra-caladea \
    && rm -rf /var/lib/apt/lists/*

# Install python packages
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy project code
COPY . .

# Create runtime directories
RUN mkdir -p uploads cache data

EXPOSE 8000

CMD ["python", "run.py", "--host", "0.0.0.0", "--port", "8000"]

