"""Evidence-only daily anomalies: python -m services.scheduler.daily_anomaly_scan."""

from services.scheduler import weekly_digest


async def run_once(**kwargs):
    return await weekly_digest.run_once(job_name="daily-anomaly-scan", **kwargs)


def main():
    return weekly_digest.main("daily-anomaly-scan")

if __name__ == "__main__":
    raise SystemExit(main())
