FROM python:3.12-slim

# Рабочая директория
WORKDIR /app

# Копируем файл с зависимостями
COPY requirements.txt .

# Устанавливаем зависимости
RUN pip install --no-cache-dir -r requirements.txt

# Копируем весь проект
COPY . .

# Отключаем буферизацию вывода
ENV PYTHONUNBUFFERED=1

# Запуск бота
CMD ["python", "app.py"]
