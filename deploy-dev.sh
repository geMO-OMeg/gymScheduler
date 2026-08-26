#!/bin/bash

docker build -t gcr.io/scheduler-demo-dev/scheduler-demo-dev .
docker push gcr.io/scheduler-demo-dev/scheduler-demo-dev

gcloud run deploy scheduler-demo-dev \
--image gcr.io/scheduler-demo-dev/scheduler-demo-dev \
--region us-central1 \
--platform managed \
--allow-unauthenticated
