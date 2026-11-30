"""Generate an ingestion report from the CropCover database."""

import asyncio
from pathlib import Path

from sqlalchemy import func, select

from cropcover.config import get_settings
from cropcover.db.models import Document, IngestItem, LlmCall, Page, ParseFailure
from cropcover.db.session import make_engine, make_sessionmaker


async def main() -> None:
    engine = make_engine(get_settings())
    sessionmaker = make_sessionmaker(engine)

    try:
        async with sessionmaker() as session:
            documents = await session.scalar(select(func.count()).select_from(Document)) or 0

            pages = await session.scalar(select(func.count()).select_from(Page)) or 0

            parse_failures = (
                await session.scalar(select(func.count()).select_from(ParseFailure)) or 0
            )

            failed_items = (
                await session.scalar(
                    select(func.count())
                    .select_from(IngestItem)
                    .where(IngestItem.status == "failed")
                )
                or 0
            )

            tokens_in = (
                await session.scalar(select(func.coalesce(func.sum(LlmCall.tokens_in), 0))) or 0
            )

            tokens_out = (
                await session.scalar(select(func.coalesce(func.sum(LlmCall.tokens_out), 0))) or 0
            )

            cost = await session.scalar(select(func.coalesce(func.sum(LlmCall.cost_inr), 0))) or 0

        report = f"""# CropCover Ingestion Report

## Database totals

- Documents: {documents}
- Pages: {pages}
- Dead-letter items: {parse_failures + failed_items}
- Input tokens: {tokens_in}
- Output tokens: {tokens_out}
- Total tokens: {tokens_in + tokens_out}
- LLM cost: INR {cost}

## What I learnt

-
-
-
"""

        output = Path("docs/INGEST_REPORT.md")
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(report, encoding="utf-8")

        print(
            f"documents={documents} pages={pages} "
            f"dead_letter={parse_failures + failed_items} -> {output}"
        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
