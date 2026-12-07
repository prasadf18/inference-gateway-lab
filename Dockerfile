FROM python:3.12-slim

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY proto proto
COPY app app
# Generate the gRPC stubs next to the application code.
RUN python -m grpc_tools.protoc -I proto --python_out=app --grpc_python_out=app proto/inference.proto

# Default command runs the gateway; docker-compose overrides it for the worker.
CMD ["uvicorn", "gateway:app", "--app-dir", "app", "--host", "0.0.0.0", "--port", "8000"]
