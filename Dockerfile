FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
# unrar 在 non-free
RUN sed -i 's/^Components: main$/Components: main non-free/' /etc/apt/sources.list.d/debian.sources \
    && apt-get update && apt-get install -y --no-install-recommends ffmpeg 7zip unrar && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir -r requirements.txt
COPY swipesort ./swipesort
ENV SWIPE_ROOT=/media \
    SWIPE_DATA=/data \
    SWIPE_PORT=8080 \
    PYTHONUNBUFFERED=1
EXPOSE 8080
CMD ["python", "-m", "swipesort"]
