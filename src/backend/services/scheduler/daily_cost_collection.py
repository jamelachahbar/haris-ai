"""Read-only daily coordinated cost collection: python -m services.scheduler.daily_cost_collection."""

from services.scheduler import weekly_digest


async def run_once(**kwargs):
    return await weekly_digest.run_once(job_name="daily-cost-collection", **kwargs)


def main():
    return weekly_digest.main("daily-cost-collection")

if __name__ == "__main__":
    raise SystemExit(main())
