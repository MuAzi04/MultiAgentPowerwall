# Backend (Python): event stream on :8765 from the dummy simulator, the real proxy, or a replay.
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY powerwallproxy ./powerwallproxy
COPY examples ./examples
COPY powerwall.example.yaml .
EXPOSE 8765
ENTRYPOINT ["python", "-m", "powerwallproxy"]
CMD ["serve", "--host", "0.0.0.0"]
