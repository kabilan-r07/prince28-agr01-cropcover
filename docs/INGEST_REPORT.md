# CropCover Ingestion Report

## Database totals

- Documents: 53
- Pages: 1421
- Dead-letter items: 83
- Input tokens: 266148
- Output tokens: 92885
- Total tokens: 359033
- LLM cost: INR 4.774894

## What I learnt

- I learnt how background workers process ingestion jobs asynchronously.
- I learnt how Redis manages the job queue and PostgreSQL stores job status.
- I learnt how to track ingestion progress, failures, and token usage through a report.
