# Optional: the service normally runs natively (deploy/local.movieserver.tgscout.plist).
# Secrets and the session are mounted at runtime, never baked in:
#   docker run -v "$HOME/Library/Application Support/tgscout:/config" -e TGSCOUT_HOME=/config -v /Volumes/Media/plex:/Volumes/Media/plex ...
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY tgscout ./tgscout
CMD ["python", "-m", "tgscout", "run"]
