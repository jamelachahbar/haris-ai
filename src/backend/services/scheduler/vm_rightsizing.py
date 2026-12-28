"""Weekly/manual Advisor-only evidence: python -m services.scheduler.vm_rightsizing."""

from services.scheduler import weekly_digest


async def run_once(**kwargs):
    return await weekly_digest.run_once(job_name="weekly-vm-rightsizing", **kwargs)


def main():
    return weekly_digest.main("weekly-vm-rightsizing")

if __name__ == "__main__":
    raise SystemExit(main())
