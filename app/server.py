"""服务入口：``python -m app.server``（容器 CMD 与本地实测共用）。"""

from __future__ import annotations

import logging

from .config import config
from .jobs import JobStore
from .web import create_app

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

app = create_app()


def main() -> None:
    removed = JobStore(config.job_dir).cleanup(
        keep=config.job_keep, max_age_seconds=config.job_max_age_seconds)
    if removed:
        logging.getLogger("uf2-pack").info("启动清理过期任务目录 %d 个", removed)
    logging.getLogger("uf2-pack").info(
        "RP2040 UF2 制包页监听 http://%s:%d  镜像卷=%s  样例=%s  任务目录=%s",
        config.host, config.port, config.image_dir, config.samples_dir, config.job_dir)
    # 维修台内网工具：单进程多线程即可；制包路由内有串行锁。
    app.run(host=config.host, port=config.port, threaded=True, debug=False)


if __name__ == "__main__":
    main()
