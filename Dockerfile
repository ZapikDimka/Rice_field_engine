FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY competition_engine ./competition_engine
COPY db ./db
COPY templates ./templates
COPY tests/doubles.py ./tests/doubles.py

RUN touch tests/__init__.py

EXPOSE 8000
CMD ["uvicorn", "competition_engine.intake.api:app", "--host", "0.0.0.0", "--port", "8000"]