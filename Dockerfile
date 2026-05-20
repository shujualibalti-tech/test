FROM python:3.12-slim

# Install system dependencies (ffmpeg is required by yt-dlp to merge video and audio streams)
RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Copy requirements and install
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy the rest of the app code
COPY . .

# Ensure the downloads folder exists
RUN mkdir -p downloads

# Port environment variable is dynamic on cloud platforms (defaults to 9000 if not set)
EXPOSE 9000

# Start python backend
CMD ["python", "server.py"]
