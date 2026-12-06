FROM python:3.12-slim
RUN useradd -m -u 1000 user
USER user
ENV PATH="/home/user/.local/bin:$PATH" HTTPS_ONLY=1 DATA_DIR=/home/user/data
WORKDIR /home/user/app
COPY --chown=user requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=user . .
EXPOSE 7860
# one worker: caches and login lockout live in memory; threads handle concurrency
CMD ["sh", "-c", "gunicorn -b 0.0.0.0:${PORT:-7860} -w 1 --threads 32 --timeout 120 app:app"]
