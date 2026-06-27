FROM mcr.microsoft.com/playwright/python:v1.44.0-jammy

# Задаем переменные окружения, чтобы Python не писал .pyc файлы и не буферизовал вывод
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

COPY . .

RUN pip install --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

CMD ["python", "main.py"]
