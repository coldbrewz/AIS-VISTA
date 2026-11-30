import smtplib
from email.message import EmailMessage
import datetime
from config import settings

import asyncio
import imaplib
import email
from email.utils import parseaddr
import time
import requests

def send_qr_email(screenshot_bytes: bytes, custom_subject: str = None, custom_body: str = None):
    if not settings.SMTP_SENDER or not settings.SMTP_PASSWORD:
        print("SMTP settings not configured. Cannot send email.")
        return
        
    msg = EmailMessage()
    msg['Subject'] = custom_subject if custom_subject else f"🚨 URGENT: WAHA Bot Logged Out - Scan QR Code"
    msg['From'] = settings.SMTP_SENDER
    msg['To'] = settings.ALERT_EMAIL

    default_body = f"""
    The WAHA bot has been logged out of WhatsApp (status: SCAN_QR_CODE).
    Reply to this email with the word 'QR' to request a fresh QR code at any time.
    
    Time detected: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
    """
    msg.set_content(custom_body if custom_body else default_body)
    
    # Attach the screenshot
    msg.add_attachment(screenshot_bytes, maintype='image', subtype='png', filename='waha_qr_code.png')
    
    try:
        with smtplib.SMTP(settings.SMTP_SERVER, settings.SMTP_PORT) as server:
            server.starttls()
            server.login(settings.SMTP_SENDER, settings.SMTP_PASSWORD)
            server.send_message(msg)
        print(f"QR Code Email successfully sent to {settings.ALERT_EMAIL}")
    except Exception as e:
        print(f"Failed to send QR email: {e}")

QR_COOLDOWN_SECONDS = 30

async def email_poller():
    if not settings.SMTP_SENDER or not settings.SMTP_PASSWORD:
        print("EMAIL POLLER: SMTP credentials missing. Poller disabled.")
        return
        
    headers = {"X-Api-Key": settings.WAHA_API_KEY}
    last_qr_sent = 0.0
    expected_sender = settings.ALERT_EMAIL.strip().lower()
    print("EMAIL POLLER: Started listening for 'QR' email replies...")
    
    while True:
        try:
            mail = await asyncio.to_thread(imaplib.IMAP4_SSL, "imap.gmail.com")
            await asyncio.to_thread(mail.login, settings.SMTP_SENDER, settings.SMTP_PASSWORD)
            await asyncio.to_thread(mail.select, "inbox")
            
            status, messages = await asyncio.to_thread(mail.search, None, 'UNSEEN')
            if status == "OK" and messages[0]:
                for num in messages[0].split():
                    status, data = await asyncio.to_thread(mail.fetch, num, '(RFC822)')
                    if status == "OK":
                        msg = email.message_from_bytes(data[0][1])
                        subject = str(msg.get("Subject", "")).lower()
                        _, parsed_sender = parseaddr(str(msg.get("From", "")))
                        parsed_sender = parsed_sender.strip().lower()
                        
                        # Require exact address match on From and apply QR fetch cooldown
                        if (
                            "qr" in subject
                            and expected_sender
                            and parsed_sender == expected_sender
                            and (time.monotonic() - last_qr_sent) >= QR_COOLDOWN_SECONDS
                        ):
                            print("EMAIL POLLER: Received QR request via email reply!")
                            # FIX #12: Use native QR endpoint (same as watchdog), not screenshot
                            # The screenshot endpoint returns a full browser page requiring a crop hack
                            qr_headers = headers.copy()
                            qr_headers["Accept"] = "image/png"
                            qr_resp = await asyncio.to_thread(
                                requests.get,
                                f"{settings.WAHA_URL}/api/default/auth/qr",
                                headers=qr_headers,
                                timeout=15
                            )
                            if qr_resp.status_code == 200 and 'image' in qr_resp.headers.get('Content-Type', ''):
                                last_qr_sent = time.monotonic()
                                await asyncio.to_thread(
                                    send_qr_email, 
                                    qr_resp.content, 
                                    "✅ Live WAHA QR Code Attached", 
                                    "Here is your fresh, live QR code. Please scan it immediately."
                                )
            await asyncio.to_thread(mail.logout)
        except Exception:
            pass
            
        await asyncio.sleep(15)
