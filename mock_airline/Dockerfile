FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN pip install --no-cache-dir "fastapi>=0.115,<1" "uvicorn[standard]>=0.34,<1" "pydantic>=2.10,<3"

COPY mock_airline ./mock_airline

EXPOSE 8090
CMD ["uvicorn", "mock_airline.app:app", "--host", "0.0.0.0", "--port", "8090"]
