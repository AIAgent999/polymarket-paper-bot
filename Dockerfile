FROM python:3.12-slim
WORKDIR /app
COPY . /app
RUN chmod -R 777 /app
CMD ["python","-u","app.py"]
