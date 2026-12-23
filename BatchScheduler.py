import logging
import time
from datetime import datetime
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

# ----------
# 1. 로깅 설정 (배치 작업 기록용)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)

class BatchScheduler:
    def __init__(self):
        # 백그라운드에서 동작하는 스케줄러 생성 (한국 시간 기준)
        self.scheduler = BackgroundScheduler(timezone="Asia/Seoul")

    def sample_interval_job(self):
        """주기적으로 실행할 배치 작업 예시"""
        logging.info("▶ [Interval 배치] 데이터 동기화 작업 시작...")
        try:
            # TODO: 여기에 실제 실행할 로직 작성 (DB 조회, API 호출 등)
            time.sleep(1) 
            logging.info("✔ [Interval 배치] 작업 완료")
        except Exception as e:
            logging.error(f"✖ [Interval 배치] 오류 발생: {e}")

    def sample_cron_job(self):
        """특정 시간에 실행할 배치 작업 예시"""
        logging.info("▶ [Cron 배치] 일일 정산 리포트 생성 시작...")
        try:
            # TODO: 여기에 실제 실행할 로직 작성
            logging.info("✔ [Cron 배치] 작업 완료")
        except Exception as e:
            logging.error(f"✖ [Cron 배치] 오류 발생: {e}")

    def register_jobs(self):
        """실행할 스케줄 작업들을 등록"""
        # 예시 1: 10초마다 실행 (max_instances=1로 중복 실행 방지)
        self.scheduler.add_job(
            self.sample_interval_job,
            trigger="interval",
            seconds=10,
            id="interval_job_1",
            max_instances=1
        )

        # 예시 2: 매일 새벽 2시 30분에 실행 (Cron 표현식)
        self.scheduler.add_job(
            self.sample_cron_job,
            trigger=CronTrigger(hour=2, minute=30),
            id="daily_report_job",
            max_instances=1
        )

    def start(self):
        """스케줄러 시작"""
        self.register_jobs()
        self.scheduler.start()
        logging.info("🚀 BatchScheduler가 시작되었습니다. (종료하려면 Ctrl+C)")

    def shutdown(self):
        """스케줄러 안전 종료"""
        logging.info("🛑 BatchScheduler를 종료합니다...")
        self.scheduler.shutdown()

# ----------
if __name__ == "__main__":
    batch = BatchScheduler()
    batch.start()

    try:
        # 메인 스레드가 종료되지 않도록 유지
        while True:
            time.sleep(1)
    except (KeyboardInterrupt, SystemExit):
        batch.shutdown()