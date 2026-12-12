FROM python:3.12-alpine
RUN adduser -D -H -u 10001 app
WORKDIR /app
COPY dispatcher.py .
USER 10001
EXPOSE 9087
ENV PYTHONUNBUFFERED=1
CMD ["python", "-I", "dispatcher.py"]
