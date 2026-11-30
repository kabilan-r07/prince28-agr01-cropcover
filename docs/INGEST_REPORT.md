<!-- generated:start -->
# CropCover Ingestion Report

## Database totals

- Documents: 53
- Pages: 1421
- Dead-letter items: 85
- Input tokens: 267116
- Output tokens: 93007
- Total tokens: 360123
- LLM cost: INR 4.785268

## What I learnt

- I learnt how background workers process ingestion jobs asynchronously.
- I learnt how Redis manages the job queue and PostgreSQL stores job status.
- I learnt how to track ingestion progress, failures, and token usage through a report.
