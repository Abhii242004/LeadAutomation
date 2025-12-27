import os
import json
import smtplib
import asyncio
from uuid import uuid4
from datetime import datetime
from threading import Timer
from collections import defaultdict

from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv
from openai import OpenAI

from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

# ============================
# ENV
# ============================
load_dotenv()

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
EMAIL_HOST = os.getenv("EMAIL_HOST")
EMAIL_PORT = int(os.getenv("EMAIL_PORT"))
EMAIL_USER = os.getenv("EMAIL_USER")
EMAIL_PASS = os.getenv("EMAIL_PASS")
OWNER_EMAIL = os.getenv("OWNER_EMAIL")
BASE_URL = os.getenv("BASE_URL", "http://localhost:8000")

client = OpenAI(api_key=OPENAI_API_KEY)

# ============================
# APP
# ============================
app = FastAPI(title="AI Lead Automation System")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ============================
# IN-MEMORY DB
# ============================
LEADS = []

# ============================
# EVENT BUS
# ============================
class EventBus:
    def __init__(self):
        self.listeners = defaultdict(list)

    def on(self, event):
        def wrapper(fn):
            self.listeners[event].append(fn)
            return fn
        return wrapper

    def emit(self, event, payload):
        for fn in self.listeners[event]:
            fn(payload)

events = EventBus()

# ============================
# AI LEAD ANALYSIS
# ============================
async def analyze_lead(message: str):
    res = client.chat.completions.create(
        model="gpt-4o-mini",
        response_format={"type": "json_object"},
        messages=[
            {"role": "system", "content": "You are an AI sales assistant. Respond ONLY with JSON."},
            {"role": "user", "content": f"""
Analyze this inquiry and return JSON:
intent: sales | support | info
urgency: high | medium | low
lead_score: 0-100
reasoning: string

Inquiry:
{message}
"""}
        ],
        temperature=0.2,
    )
    return json.loads(res.choices[0].message.content)

# ============================
# AI EMAIL DRAFT (HOT)
# ============================
async def generate_hot_email(lead):
    prompt = f"""
You are a senior sales executive at Acme Cloud Solutions.

Lead message:
"{lead['message']}"

Generate a personalized sales email.
- Understand interest
- Highlight relevant products & benefits
- Friendly, professional, persuasive
- Strong CTA
- Output ONLY email body
"""
    res = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[
            {"role": "system", "content": "You write high-converting sales emails."},
            {"role": "user", "content": prompt},
        ],
        temperature=0.7,
    )

    return res.choices[0].message.content.strip()

# ============================
# EMAIL SERVICE WITH VALIDATION
# ============================
def send_email(to_email: str, subject: str, body: str):
    if not to_email or "@" not in to_email:
        print(f"❌ Skipping invalid email: {to_email}")
        return

    try:
        msg = MIMEMultipart()
        msg["From"] = EMAIL_USER
        msg["To"] = to_email
        msg["Subject"] = subject
        msg.attach(MIMEText(body, "plain"))

        server = smtplib.SMTP(EMAIL_HOST, EMAIL_PORT)
        server.starttls()
        server.login(EMAIL_USER, EMAIL_PASS)
        server.send_message(msg)
        server.quit()

        print(f"✅ EMAIL SENT → {to_email}")

    except smtplib.SMTPRecipientsRefused as e:
        print(f"❌ SMTPRecipientsRefused for {to_email}: {e}")
    except Exception as e:
        print(f"❌ Failed to send email to {to_email}: {e}")

# ============================
# HELPERS
# ============================
def schedule(days, fn):
    Timer(days * 86400, fn).start()

# ============================
# WORKFLOWS
# ============================
@events.on("CATEGORIZED")
def route_lead(lead):
    if lead["category"] == "HOT":
        hot_flow(lead)
    elif lead["category"] == "WARM":
        warm_flow(lead)
    else:
        cold_flow(lead)

# -------- HOT (Human-in-the-loop) --------
def hot_flow(lead):
    lead["status"] = "PENDING_APPROVAL"

    async def process():
        draft = await generate_hot_email(lead)
        lead["draft_email"] = draft

        if not OWNER_EMAIL or "@" not in OWNER_EMAIL:
            print("❌ Invalid OWNER_EMAIL in .env")
            return

        approve_url = f"{BASE_URL}/approve/{lead['id']}"

        owner_body = f"""
HOT Lead Approval Required

Lead Email: {lead.get('email', 'N/A')}

Lead Message:
{lead.get('message', '')}

--- AI Draft ---
{draft}

Approve & Send:
{approve_url}
"""
        send_email(
            OWNER_EMAIL,
            "HOT Lead – Approval Needed",
            owner_body,
        )

    asyncio.create_task(process())

# -------- WARM --------
def warm_flow(lead):
    if lead.get("email"):
        lead["status"] = "NURTURING"
        send_email(lead["email"], "Welcome to Acme Cloud", "Thanks for your interest!")
        schedule(2, lambda: send_email(lead["email"], "Customer Stories", "See how others succeed."))
        schedule(5, lambda: send_email(lead["email"], "Book a Demo", "Would you like a demo?"))

# -------- COLD --------
def cold_flow(lead):
    if lead.get("email"):
        lead["status"] = "EDUCATION"
        send_email(lead["email"], "Helpful Resources", "Here are some blogs you may like.")
        schedule(7, lambda: send_email(lead["email"], "Newsletter", "Weekly insights from Acme Cloud."))

# ============================
# API
# ============================
@app.post("/api/leads")
async def create_lead(payload: dict):
    lead = {
        "id": str(uuid4()),
        "created_at": datetime.utcnow().isoformat(),
        "status": "NEW",
        **payload,
    }

    LEADS.append(lead)

    ai = await analyze_lead(payload["message"])
    lead["ai"] = ai

    score = ai["lead_score"]
    lead["category"] = "HOT" if score >= 80 else "WARM" if score >= 50 else "COLD"
    lead["status"] = "CATEGORIZED"

    events.emit("CATEGORIZED", lead)
    return lead

@app.get("/api/leads")
def list_leads():
    return LEADS

# ============================
# APPROVAL ENDPOINT
# ============================
@app.get("/approve/{lead_id}", response_class=HTMLResponse)
def approve_lead(lead_id: str):
    for lead in LEADS:
        if lead["id"] == lead_id and lead["status"] == "PENDING_APPROVAL":
            send_email(
                lead.get("email"),
                "Let’s Talk — Acme Cloud Solutions",
                lead.get("draft_email", "")
            )
            lead["status"] = "CONTACTED"
            lead["approved_at"] = datetime.utcnow().isoformat()
            return """
            <h2>✅ Approved & Sent</h2>
            <p>The email has been sent to the lead.</p>
            """
    return "<h2>❌ Invalid or Already Approved</h2>"

# ============================
# FRONTEND
# ============================
@app.get("/", response_class=HTMLResponse)
def homepage():
    return open("templates/index.html", encoding="utf-8").read()

@app.get("/admin", response_class=HTMLResponse)
def admin():
    return open("templates/admin.html", encoding="utf-8").read()