from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from tempfile import mkdtemp
from threading import Condition, Event, Thread
import json
import logging
import smtplib
import ssl

from briefing_agent import BriefingError, TransientBriefingError, generate_briefing
from briefing_store import BriefingStore, utc_now
from settings import LOCAL_ZONE, MailSettings, Settings


LOG = logging.getLogger(__name__)


def send_briefing(mail: MailSettings, destination: str, briefing: dict) -> str:
    message = EmailMessage()
    message["From"] = mail.sender
    message["To"] = destination
    message["Subject"] = f"AI 新闻简报 {briefing['date']} · {' '.join(briefing['headline'].split())[:100]}"
    lines = [briefing["headline"], "", briefing["overview"]]
    for item in briefing["items"]:
        lines.extend(("", item["title"], item["summary"], item["reason"],
                      f"来源：{item['source']} · {item['published_at']}", item["url"]))
    message.set_content("\n".join(lines))

    connection = None
    sending = False
    context = ssl.create_default_context()
    try:
        if mail.security == "ssl":
            connection = smtplib.SMTP_SSL(mail.host, mail.port, timeout=15, context=context)
        else:
            connection = smtplib.SMTP(mail.host, mail.port, timeout=15)
            connection.starttls(context=context)
        if mail.username:
            connection.login(mail.username, mail.password)
        sending = True
        connection.send_message(message)
        return "email_sent"
    except smtplib.SMTPServerDisconnected:
        return "email_uncertain" if sending else "email_failed"
    except smtplib.SMTPException:
        return "email_failed"
    except OSError:
        return "email_uncertain" if sending else "email_failed"
    finally:
        if connection is not None:
            connection.close()


class DeliveryWorker:
    def __init__(self, settings: Settings, store: BriefingStore):
        self.settings = settings
        self.store = store
        self.wake = Event()
        self.stopping = Event()
        self.events = Condition()
        self.thread = Thread(target=self.run, name="briefing-worker", daemon=True)

    def start(self) -> None:
        self.store.recover_after_restart()
        self.thread.start()

    def stop(self) -> None:
        self.stopping.set()
        self.wake.set()
        self.notify_clients()

    def notify_clients(self) -> None:
        with self.events:
            self.events.notify_all()

    def enqueue_due(self, now: datetime) -> int:
        local_now = now.astimezone(LOCAL_ZONE)
        if not self.settings.model_configured or local_now.time() < self.settings.delivery_time:
            return 0
        return self.store.enqueue_daily(local_now.date().isoformat())

    def run(self) -> None:
        while not self.stopping.is_set():
            self.wake.clear()
            try:
                self.enqueue_due(utc_now())
                mail_job = self.store.claim_email()
                if mail_job is not None:
                    self.process_email(mail_job)
                    continue
                if self.settings.model_configured:
                    job = self.store.claim_job()
                    if job is not None:
                        self.process_briefing(job)
                        continue
            except Exception:
                LOG.exception("简报后台任务执行异常")
            self.wake.wait(5)

    def process_briefing(self, job) -> None:
        try:
            scratch_dir = Path(mkdtemp(prefix=f"briefing-{job['id']}-", dir=self.settings.data_dir))
            LOG.info("简报任务 %s 的工作目录：%s", job["id"], scratch_dir)
            result = generate_briefing(json.loads(job["topics"]), json.loads(job["keywords"]),
                                       job["date"], scratch_dir, identity=job["identity"], job_id=job["id"],
                                       tool_demo=job["trigger"] == "tool_demo")
        except BriefingError as error:
            LOG.warning("简报任务 %s 未生成：%s", job["id"], error)
            retry_at = utc_now() + timedelta(minutes=2 * job["attempts"])
            if (isinstance(error, TransientBriefingError) and job["trigger"] == "daily" and job["attempts"] < 3
                    and retry_at.astimezone(LOCAL_ZONE).date().isoformat() == job["date"]):
                self.store.defer_job(job["id"], retry_at)
                return
            self.store.finish_job(job["id"], error=str(error) or "模型未能生成简报。")
        except Exception:
            LOG.exception("简报任务 %s 执行异常", job["id"])
            self.store.finish_job(job["id"], error="生成简报时发生内部错误，请稍后重试。")
        else:
            self.store.finish_job(job["id"], result)
        self.notify_clients()

    def process_email(self, job) -> None:
        profile = self.store.profile(job["email"])
        try:
            if not profile["email_delivery"] or (job["trigger"] == "daily" and not profile["enabled"]):
                status = "in_app"
            elif self.settings.mail is None:
                status = "email_failed"
            else:
                status = send_briefing(self.settings.mail, job["email"], self.store.public_briefing(job))
        except Exception:
            LOG.exception("简报任务 %s 的邮件处理异常", job["id"])
            status = "email_failed"
        self.store.finish_email(job["id"], status)
        self.notify_clients()
