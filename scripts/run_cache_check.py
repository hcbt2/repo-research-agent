import asyncio
import json
import os

from repo_research.cache_check import check_cache
from repo_research.eval_run import serve_meter
from repo_research.meter_proxy import DEFAULT_UPSTREAM, create_meter_app
from repo_research.run_store import new_id


async def main():
    app = create_meter_app(os.environ.get("BASE_URL") or DEFAULT_UPSTREAM)
    async with serve_meter(app) as origin:
        result = await check_cache(origin, new_id(), "internal", os.environ.get("MODEL") or "deepseek-flash",
                                   api_key=os.environ.get("API_KEY"))
    print(json.dumps(result, ensure_ascii=True))
    return 0 if result["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
