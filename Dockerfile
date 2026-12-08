FROM python:3.12-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY planner/ planner/
COPY service/ service/
COPY simulator/history/ simulator/history/
ENV SIM_URL=http://factory:8090 HOST=0.0.0.0 PORT=8095
EXPOSE 8095
CMD ["python", "service/app.py"]
