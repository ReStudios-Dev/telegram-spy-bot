FROM python:3.13-slim

WORKDIR /app

# Зависимости отдельным слоем — кэшируется, пока requirements.txt не меняется
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py account.py ./

# База и сессии лежат тут — монтируется как volume (см. start.sh)
ENV DB_PATH=/data/spybot.db
VOLUME ["/data"]

CMD ["python", "-u", "bot.py"]
