"""
Recruiter outreach pipeline (Java Developer, C2C).

  python pipeline.py url             -> prints the LinkedIn search link (open it yourself)
  python pipeline.py extract         -> reads posts.txt, extracts details, filters, writes targets.csv
  python pipeline.py send            -> dry run: shows the emails, sends nothing
  python pipeline.py send --live     -> sends approved emails
  python pipeline.py replies         -> checks your Gmail inbox, marks recruiters who replied
  python pipeline.py followup        -> preview threaded follow-ups (default: emails 7+ days old)
  python pipeline.py followup --days 5 --live  -> send them
  python pipeline.py report          -> writes analytics_report.html

posts.txt: paste each post from the LinkedIn results, with a line containing only --- between posts.
targets.csv: (recruiters.csv is also written, in the team's column format)
targets.csv: type yes in the "approved" column for the people you want to email.
template.txt: first line "Subject: ...", then the body. Fields: {name} {job} {company} {at_company} {hook} {sender}

Environment variables (all optional except for --live):
  GROQ_API_KEY   AI extraction through Groq (falls back to regex if missing or failing)
  GROQ_MODEL     default llama-3.3-70b-versatile
  SMTP_USER, SMTP_PASS   Gmail address and App Password
  SENDER_NAME    name used in the template
  MAX_PER_RUN    default 20
Optional resume: resume/resume.pdf is attached automatically.
"""
import csv
import html
import imaplib
import json
import os
import random
import re
import smtplib
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timedelta
from email import message_from_bytes
from email.message import EmailMessage
from email.utils import make_msgid, parseaddr
from pathlib import Path

ROLE = "Java Developer"
ROLE_WORDS = ["java"]
MUST_HAVE = ["c2c"]
SKILLS = ["Java", "Spring Boot", "Spring MVC", "Spring Cloud", "Microservices",
          "Hibernate", "SQL", "MySQL", "PostgreSQL", "Oracle", "MongoDB", "AWS",
          "Docker", "Kubernetes", "Kafka", "Jenkins", "REST", "React", "Angular"]
MAX_PER_RUN = int(os.getenv("MAX_PER_RUN", "20"))

STATES = ("AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN "
          "MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA "
          "WA WV WI WY DC").split()
STATES_NO_ID = [x for x in STATES if x != "ID"]   # "Email ID" is not Idaho
US_PATTERN = re.compile(
    r"\b(?:USA|U\.S\.|United States)\b"
    r"|,\s*(?:" + "|".join(STATES) + r")\b"
    r"|\b[A-Z][a-z]+\s+(?:" + "|".join(STATES_NO_ID) + r")\b"
    r"|\b(?:H-?1B|OPT|CPT|USC)\b|green card|US citizen")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


# Hashtags are ignored, so a lone #C2C or #W2 cannot decide anything.
EXCLUDE_JOB_PATTERNS = [
    r"\bW2\s+only\b", r"\bW2\s+position\b", r"\bW2\s+contract\b",
    r"\bfull[- ]time\s+(?:employee|position|employment)\b",
]
# Posts that market available consultants instead of advertising a job.
BENCH_SALES_PATTERNS = [
    r"\bbench\b", r"\bhotlist\b",
    r"\bconsultants?\s+available\b", r"\bavailable\s+consultants?\b",
    r"\bshare\s+(?:your\s+)?profile\s+along\s+with\b", r"\bblind\s+resumes?\b",
]
C2C_PATTERNS = [r"\bC2C\b", r"\bcorp(?:oration)?[- ]to[- ]corp(?:oration)?\b"]


def clean_post(post):
    return re.sub(r"(?<!\w)#\w+", " ", post)


def has_explicit_c2c(post):
    text = clean_post(post)
    if re.search(r"\b(?:no|not|without)\s+(?:third[- ]party|C2C)\b"
                 r"|\bC2C\s+not\s+accepted\b", text, re.I):
        return False
    return any(re.search(x, text, re.I) for x in C2C_PATTERNS)


def first_match(patterns, post):
    text = clean_post(post)
    return next((x for x in patterns if re.search(x, text, re.I)), None)



def show_url():
    query = f"{ROLE} C2C -bench -sales -hotlist -W2 -fulltime"
    print("https://www.linkedin.com/search/results/content/?keywords="
          + urllib.parse.quote(query) + "&sortBy=%22date_posted%22&datePosted=%22past-24h%22")


GENERIC = {"hr", "jobs", "job", "careers", "career", "sales", "info", "recruit",
           "recruiting", "recruitment", "talent", "admin", "team", "support",
           "contact", "hiring", "resume", "resumes", "mail", "usa", "india"}


def name_from_email(email):
    """gunjan.chauhan@x.com -> Gunjan. Only when it clearly looks like a person."""
    if not email:
        return None
    parts = re.split(r"[._]", email.split("@")[0])
    if (len(parts) == 2 and all(x.isalpha() and len(x) > 1 for x in parts)
            and not set(x.lower() for x in parts) & GENERIC):
        return parts[0].capitalize()
    return None


def clean_job(title):
    """'🚀 We are Hiring: Java Developer / C2C' -> 'Java Developer'"""
    if not title:
        return None
    t = title.replace("\u2013", " - ").replace("\u2014", " - ")
    t = re.sub(r"[^\x00-\x7F]+", " ", t)
    t = re.sub(r"(?i)^\W*(?:we\W?(?:re|are)\s+)?(?:urgent\s+)?hiring\W*", "", t)
    t = re.sub(r"(?i)\s*[/|]\s*c2c\b.*$", "", t)
    t = re.split(r"[.,]\s", t)[0]            # stop at the first sentence or comma
    t = re.sub(r"\s+", " ", t)
    return t.strip(" -:|") or None


FREE_MAIL = {"gmail", "yahoo", "outlook", "hotmail", "aol", "icloud", "proton", "protonmail", "live", "msn"}
SUFFIXES = ("consulting", "technologies", "technology", "tech", "solutions", "systems",
            "staffing", "infotech", "services", "software", "corporations",
            "corporation", "corp", "inc", "llc", "group", "global")


def company_from_email(email):
    """pacerstaffing.com -> Pacer Staffing (a guess; edit targets.csv if wrong)."""
    if not email or "@" not in email:
        return None
    base = email.split("@")[1].split(".")[0].lower()
    if base in FREE_MAIL:
        return None
    words = []
    for _ in range(3):
        for suf in SUFFIXES:
            if base.endswith(suf) and len(base) > len(suf) + 2:
                words.insert(0, suf.capitalize())
                base = base[: -len(suf)]
                break
        else:
            break
    return " ".join([base.capitalize()] + words)


JOB_WORDS = re.compile(r"developer|engineer|java|c2c|hiring|urgent|requirement|opening|"
                       r"position|contract|remote|location|job|description|about|role|"
                       r"skills|immediate|notice|looking|experience|required|salary", re.I)
TITLE_WORDS = re.compile(r"manager|recruiter|consultant|director|executive|specialist|"
                         r"partner|talent|sourcer|owner|founder|\bhr\b|head|president|"
                         r"associate|staffing|business development", re.I)


def split_header(post):
    """Split the poster's header (name, headline, time, 'Follow') from the post body."""
    lines = post.splitlines()
    for i, line in enumerate(lines[:10]):
        if line.strip().lower() == "follow":
            return lines[:i], "\n".join(lines[i + 1:])
    # Copy without a "Follow" line: first line = name, second = headline.
    first = [(i, l.strip()) for i, l in enumerate(lines[:8]) if l.strip()][:2]
    if len(first) == 2:
        (i1, name), (i2, headline) = first
        if (re.fullmatch(r"[A-Z][A-Za-z.'\-]+(?: [A-Z][A-Za-z.'\-]+){1,3}", name)
                and not JOB_WORDS.search(name)
                and len(headline.split()) <= 12
                and TITLE_WORDS.search(headline)
                and not re.search(r"developer|engineer|java|c2c|hiring", headline, re.I)):
            return [name, headline], "\n".join(lines[i2 + 1:])
    return [], post


def body_of(post):
    return split_header(post)[1]


def company_from_headline(post):
    """'Bench Sales Recruiter at Digital minds tech solutions' -> company."""
    for line in split_header(post)[0]:
        t = line.strip()
        if not t or t.startswith("[") or re.match(r"^\d+\s*(?:s|m|h|d|w|mo|yr)\b", t):
            continue
        m = re.search(r"\b(?:at|@)\s+(.+)$", t, re.I)
        if m:
            return re.split(r"\s*[|\u2022]\s*", m.group(1))[0].strip() or None
    return None


def name_from_header(post):
    """Plain copy of a post: first header line is the poster's name."""
    for line in split_header(post)[0]:
        t = line.strip()
        if not t or t.startswith("[") or re.match(r"^\d+\s*(?:s|m|h|d|w|mo|yr)\b", t):
            continue
        t = re.split(r"\s*[\u2022\u00b7]\s*", t)[0].strip()
        if (t.lower() not in {"verified", "premium", "follow", "connect"}
                and re.fullmatch(r"[A-Za-z][A-Za-z.'\- ]{1,40}", t)
                and len(t.split()) <= 4):
            return t
        return None
    return None


def regex_extract(post):
    def field(label):
        m = re.search(rf"(?im)^[^\w\n]*{label}\s*[:\-]\s*(.+)$", post)
        return m.group(1).strip() if m else None
    emails = EMAIL.findall(post)
    counts = {x: len(re.findall(rf"\b{re.escape(x)}\b", post, re.I)) for x in SKILLS}
    # Pasted LinkedIn posts start with "[Person Name](https://linkedin.com/in/...)"
    link = re.search(r"\[([^\]\n]+)\]\(https://www\.linkedin\.com/in/", post)
    title = re.search(r"(?im)^(?!\s*(?:location|skills)).*\b(?:developer|engineer|analyst|architect)\b.*$", post)
    return {
        "name": field("Name") or (link.group(1).strip() if link else None)
                 or name_from_header(post)
                 or name_from_email(emails[0].rstrip(".").lower() if emails else None),
        "company": (field("Company") or company_from_headline(post)
                    or company_from_email(emails[0] if emails else None)),
        "job": field("(?:Job|Role|Position|Title)") or (title.group(0).strip()[:80] if title else None),
        "email": emails[0].rstrip(".").lower() if emails else None,
        "skills": sorted((x for x in SKILLS if counts[x]), key=lambda x: -counts[x]),
        "us_based": bool(US_PATTERN.search(post)),
    }


def ai_extract(post):
    """Ask Groq to read the post. Returns a dict, or None (then regex is used)."""
    key = os.getenv("GROQ_API_KEY")
    if not key:
        return None
    body = json.dumps({
        "model": os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile"),
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content":
             "Extract from a LinkedIn job post. Reply with JSON only: "
             '{"name":..., "company":..., "job":..., "email":..., '
             '"skills":[...], "us_based": true/false}. Use null when missing.'},
            {"role": "user", "content": post[:4000]},
        ],
    }).encode()
    req = urllib.request.Request(
        "https://api.groq.com/openai/v1/chat/completions", body,
        {"Content-Type": "application/json", "Authorization": "Bearer " + key,
         "User-Agent": "recruiter-pipeline/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(json.loads(r.read())["choices"][0]["message"]["content"])
    except Exception as e:  # network error, bad JSON, rate limit ...
        print(f"[Extractor] AI failed ({e}); using regex instead")
        return None


def extract():
    text = Path("posts.txt").read_text(encoding="utf-8")
    posts = [p.strip() for p in re.split(r"(?m)^---\s*$", text) if p.strip()]
    print(f"[Extractor] Processing {len(posts)} posts...")
    targets, skipped, reasons = {}, 0, {}

    for i, post in enumerate(posts, 1):
        ai, rx = ai_extract(post), regex_extract(post)
        d = {k: (ai or {}).get(k) or rx[k] for k in rx}
        d["job"] = clean_job(d["job"])
        if not EMAIL.fullmatch(str(d["email"] or "")):
            d["email"] = rx["email"]

        body = body_of(post)
        d["description"] = " ".join(body.split())[:500]
        low = clean_post(body).lower()
        reason = None
        if not d["email"]:
            reason = "no email"
        elif not any(w in low for w in ROLE_WORDS):
            reason = "not a Java post"
        elif not has_explicit_c2c(body):
            reason = "C2C not explicitly confirmed"
        elif first_match(BENCH_SALES_PATTERNS, body):
            reason = "bench/hotlist consultant-marketing post"
        elif first_match(EXCLUDE_JOB_PATTERNS, body):
            reason = "explicit W2-only or full-time requirement"
        elif not d["us_based"]:
            reason = "US location not confirmed"

        print(f"\n[Extractor] Post {i}/{len(posts)}")
        for label in ("name", "company", "job", "email", "skills", "us_based"):
            print(f"[Extractor] {label:<8} : {d[label]}")
        print("[Filter] " + (f"EXCLUDED - {reason}" if reason else "KEPT"))

        if reason:
            skipped += 1
            reasons[reason] = reasons.get(reason, 0) + 1
        else:
            targets.setdefault(d["email"], d)

    def skills_text(d):
        v = d["skills"]
        return "; ".join(v) if isinstance(v, list) else str(v or "")

    with open("targets.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["email", "name", "company", "job", "skills", "approved"])
        for e, d in targets.items():
            w.writerow([e, d["name"] or "", d["company"] or "", d["job"] or "",
                        skills_text(d), ""])

    # Same columns as recruiters.csv in the team's specification
    with open("recruiters.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["recruiter_name", "recruiter_email", "role", "post_url",
                    "job_description", "email_sent_status", "timestamp"])
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for e, d in targets.items():
            w.writerow([d["name"] or "", e, d["job"] or ROLE, "",
                        d["description"], "pending", now])
    print(f"\n[Filter] Excluded {skipped} posts. Final unique targets: {len(targets)}")
    for why, n in sorted(reasons.items(), key=lambda x: -x[1]):
        print(f"[Filter]   {n} x {why}")
    print("Open targets.csv and type yes in the approved column.")


def fill(template, fields):
    """Replace {name}, {job} ... but leave any other braces untouched (no crashes)."""
    return re.sub(r"\{(\w+)\}", lambda m: str(fields.get(m.group(1), m.group(0))), template)


def make_hook(skills_text):
    """' I noticed the role calls for Java, Spring Boot, and AWS.'"""
    top = [x.strip() for x in (skills_text or "").split(";") if x.strip()][:3]
    if not top:
        return ""
    if len(top) == 1:
        lst = top[0]
    elif len(top) == 2:
        lst = " and ".join(top)
    else:
        lst = ", ".join(top[:-1]) + ", and " + top[-1]
    return f" I noticed the role calls for {lst}."


HISTORY_COLUMNS = ["recruiter_name", "recruiter_email", "role", "post_url", "candidate",
                   "email_sent_status", "timestamp", "subject", "message_id",
                   "followup_count", "last_followup_at", "replied"]


def log_history(row, subject, message_id):
    """Appends to email_sent_history.csv (same columns as the team's specification)."""
    path = Path("email_sent_history.csv")
    new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        if new:
            w.writerow(HISTORY_COLUMNS)
        w.writerow([row.get("name", ""), row["email"], row.get("job", ""), "",
                    os.getenv("SENDER_NAME", ""),
                    "sent", datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    subject, message_id, 0, "", 0])


def send(live):
    db = sqlite3.connect("sent.db")
    db.execute("CREATE TABLE IF NOT EXISTS sent(email TEXT PRIMARY KEY, sent_at TEXT)")
    first, body = Path("template.txt").read_text(encoding="utf-8").split("\n", 1)
    subject = first.replace("Subject:", "", 1).strip()
    resume = Path("resume/resume.pdf")

    with open("targets.csv", newline="", encoding="utf-8-sig") as f:
        rows = [r for r in csv.DictReader(f) if r["approved"].strip().lower() == "yes"]
    if not rows:
        print("No approved rows. Type yes in the approved column of targets.csv.")

    count = 0
    for r in rows:
        if db.execute("SELECT 1 FROM sent WHERE email=?", (r["email"],)).fetchone():
            print(f"Already contacted {r['email']}, skipping")
            continue
        if count >= MAX_PER_RUN:
            print(f"Run limit of {MAX_PER_RUN} reached")
            break

        fields = {"name": (r["name"] or "Hiring Team").split()[0] if r["name"] else "Hiring Team", "job": r["job"] or ROLE,
                  "company": r["company"] or "",
                  "at_company": (" at " + r["company"]) if r["company"] else "",
                  "hook": make_hook(r.get("skills", "")),
                  "sender": os.getenv("SENDER_NAME", "Your Name")}
        msg = EmailMessage()
        msg["To"] = r["email"]
        msg["Subject"] = fill(subject, fields)
        message_id = make_msgid()
        msg["Message-ID"] = message_id
        msg.set_content(fill(body.strip(), fields))
        if resume.exists():
            msg.add_attachment(resume.read_bytes(), maintype="application",
                               subtype="pdf", filename=resume.name)

        if not live:
            print(f"\nTo: {msg['To']}\nSubject: {msg['Subject']}\n"
                  f"{fill(body.strip(), fields)}\n"
                  f"[attachment: {resume.name if resume.exists() else 'none'}]\n" + "-" * 40)
            count += 1
            continue

        if count:
            wait = random.uniform(45, 90)
            print(f"Waiting {wait:.0f}s before the next send...")
            time.sleep(wait)
        msg["From"] = os.environ["SMTP_USER"]
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
            s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASS"])
            s.send_message(msg)
        db.execute("INSERT INTO sent VALUES(?, datetime('now'))", (r["email"],))
        db.commit()
        log_history(r, msg["Subject"], message_id)
        print(f"Sent to {r['email']}")
        count += 1


# ---------------------------------------------------------------- history helpers
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def imap_date(dt):
    return f"{dt.day:02d}-{MONTHS[dt.month - 1]}-{dt.year}"   # locale-independent


def parse_time(text):
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def load_history():
    path = Path("email_sent_history.csv")
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def save_history(rows):
    with open("email_sent_history.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, HISTORY_COLUMNS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in HISTORY_COLUMNS})


# ---------------------------------------------------------------- reply detection
def sync_replies(imap=None):
    """Mark recruiters who replied (replied=1). Reads only the From header of each
    inbox message, never the body."""
    rows = load_history()
    pending = [r for r in rows if r.get("email_sent_status") == "sent"
               and r.get("replied") != "1"]
    if not pending:
        print("No unreplied emails to check.")
        return 0
    times = [t for t in (parse_time(r.get("timestamp")) for r in pending) if t]
    since = min(times) if times else datetime.now() - timedelta(days=30)
    own = os.getenv("SMTP_USER", "").lower()

    opened = imap is None
    if opened:
        imap = imaplib.IMAP4_SSL("imap.gmail.com", 993)
        imap.login(os.environ["SMTP_USER"], os.environ["SMTP_PASS"])
    senders = set()
    try:
        imap.select("INBOX", readonly=True)
        _, data = imap.search(None, "SINCE", imap_date(since))
        ids = data[0].split()
        for i in range(0, len(ids), 100):                       # batches of 100
            _, msgs = imap.fetch(b",".join(ids[i:i + 100]),
                                 "(BODY.PEEK[HEADER.FIELDS (FROM)])")
            for item in msgs:
                if isinstance(item, tuple):
                    addr = parseaddr(message_from_bytes(item[1])["From"] or "")[1].lower()
                    if addr and addr != own:
                        senders.add(addr)
    finally:
        if opened:
            imap.logout()

    found = 0
    for r in pending:
        if r["recruiter_email"].lower() in senders:
            r["replied"] = "1"
            found += 1
            print(f"Reply detected from {r['recruiter_email']}")
    save_history(rows)
    print(f"Checked {len(ids)} inbox messages since {imap_date(since)}; {found} new replies.")
    return found


# ---------------------------------------------------------------- follow-ups
FOLLOWUP_BODY = """Hello {name},

I wanted to follow up on my earlier note about the {job} role. I am still interested, and my resume is attached again for your convenience.

If the position has been filled, or you would rather not hear from me, just let me know and I will not contact you again.

Thanks,
{sender}
"""


def followup(live, days):
    path = Path("followup_template.txt")
    template = path.read_text(encoding="utf-8") if path.exists() else FOLLOWUP_BODY
    resume = Path("resume/resume.pdf")
    if live:
        sync_replies()                       # never follow up someone who already replied
    rows = load_history()
    now, count = datetime.now(), 0

    for r in rows:
        t = parse_time(r.get("timestamp"))
        if (r.get("email_sent_status") != "sent"
                or r.get("followup_count") not in ("", "0", None)
                or r.get("replied") == "1" or not t or not r.get("message_id")
                or (now - t).days < days):
            continue
        if count >= MAX_PER_RUN:
            print(f"Run limit of {MAX_PER_RUN} reached")
            break

        name = (r.get("recruiter_name") or "").split()
        fields = {"name": name[0] if name else "Hiring Team",
                  "job": r.get("role") or ROLE,
                  "sender": os.getenv("SENDER_NAME", "Your Name")}
        original = r.get("subject") or "Follow-up"
        msg = EmailMessage()
        msg["To"] = r["recruiter_email"]
        msg["Subject"] = original if original.lower().startswith("re:") else "Re: " + original
        msg["In-Reply-To"] = r["message_id"]          # these two headers thread it
        msg["References"] = r["message_id"]           # under the original email
        msg["Message-ID"] = make_msgid()
        msg.set_content(fill(template.strip(), fields))
        if resume.exists():
            msg.add_attachment(resume.read_bytes(), maintype="application",
                               subtype="pdf", filename=resume.name)

        if not live:
            print(f"\nFOLLOW-UP to: {msg['To']}\nSubject: {msg['Subject']}\n"
                  f"In-Reply-To: {msg['In-Reply-To']}\n\n"
                  f"{fill(template.strip(), fields)}\n" + "-" * 40)
            count += 1
            continue

        if count:
            wait = random.uniform(45, 90)
            print(f"Waiting {wait:.0f}s before the next send...")
            time.sleep(wait)
        msg["From"] = os.environ["SMTP_USER"]
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as srv:
            srv.login(os.environ["SMTP_USER"], os.environ["SMTP_PASS"])
            srv.send_message(msg)
        r["followup_count"] = "1"
        r["last_followup_at"] = now.strftime("%Y-%m-%d %H:%M:%S")
        save_history(rows)
        print(f"Follow-up sent to {r['recruiter_email']}")
        count += 1

    if not count:
        print(f"No emails are due for a follow-up (needs status sent, no reply, "
              f"no earlier follow-up, and at least {days} days old).")


# ---------------------------------------------------------------- analytics report
def report():
    rows = [r for r in load_history() if r.get("email_sent_status") == "sent"]
    total = len(rows)
    replied = sum(r.get("replied") == "1" for r in rows)
    followed = sum(r.get("followup_count") not in ("", "0", None) for r in rows)
    rate = f"{100 * replied / total:.0f}%" if total else "0%"

    per_day = Counter((r.get("timestamp") or "")[:10] for r in rows if r.get("timestamp"))
    per_role = {}
    for r in rows:
        key = r.get("role") or "Unknown"
        sent_n, rep_n = per_role.get(key, (0, 0))
        per_role[key] = (sent_n + 1, rep_n + (r.get("replied") == "1"))

    biggest = max(per_day.values(), default=1)
    day_rows = "".join(
        f'<div class="row"><span>{html.escape(d)}</span>'
        f'<div class="bar"><i style="width:{100 * n / biggest:.0f}%"></i></div><b>{n}</b></div>'
        for d, n in sorted(per_day.items())[-14:]) or "<p>No emails sent yet.</p>"
    role_rows = "".join(
        f"<tr><td>{html.escape(role)}</td><td>{a}</td><td>{b}</td></tr>"
        for role, (a, b) in sorted(per_role.items(), key=lambda x: -x[1][0])[:8]
    ) or '<tr><td colspan="3">No data yet</td></tr>'

    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Outreach analytics</title><style>
body{{margin:0;padding:24px;background:#0f1419;color:#e6e9ee;font-family:Segoe UI,Arial,sans-serif}}
h1{{margin:0 0 4px}} .sub{{color:#8b95a5;margin-bottom:24px}}
.cards{{display:flex;flex-wrap:wrap;gap:12px;margin-bottom:24px}}
.card{{background:#1a212b;border-radius:10px;padding:16px 20px;min-width:140px}}
.card b{{display:block;font-size:28px;color:#6cb6ff}} .card span{{color:#8b95a5;font-size:13px}}
section{{background:#1a212b;border-radius:10px;padding:16px 20px;margin-bottom:16px;overflow-x:auto}}
.row{{display:flex;align-items:center;gap:10px;margin:6px 0}} .row span{{width:96px;color:#8b95a5;font-size:13px}}
.bar{{flex:1;background:#0f1419;border-radius:4px;height:12px}} .bar i{{display:block;height:12px;background:#6cb6ff;border-radius:4px}}
table{{border-collapse:collapse;width:100%}} td,th{{text-align:left;padding:8px;border-bottom:1px solid #2a3340}}
</style></head><body>
<h1>Outreach analytics</h1><div class="sub">Generated {datetime.now():%Y-%m-%d %H:%M}</div>
<div class="cards">
<div class="card"><b>{total}</b><span>Emails sent</span></div>
<div class="card"><b>{replied}</b><span>Replies</span></div>
<div class="card"><b>{rate}</b><span>Reply rate</span></div>
<div class="card"><b>{followed}</b><span>Follow-ups sent</span></div></div>
<section><h3>Emails per day (last 14 days)</h3>{day_rows}</section>
<section><h3>By role</h3><table><tr><th>Role</th><th>Sent</th><th>Replied</th></tr>{role_rows}</table></section>
</body></html>"""
    Path("analytics_report.html").write_text(page, encoding="utf-8")
    print(f"Sent: {total} | Replies: {replied} ({rate}) | Follow-ups: {followed}")
    print("Report saved to analytics_report.html (open it in your browser).")



if __name__ == "__main__":
    cmd = sys.argv[1:2]
    if cmd == ["url"]:
        show_url()
    elif cmd == ["extract"]:
        extract()
    elif cmd == ["send"]:
        send("--live" in sys.argv)
    elif cmd == ["replies"]:
        sync_replies()
    elif cmd == ["followup"]:
        n = int(sys.argv[sys.argv.index("--days") + 1]) if "--days" in sys.argv else 7
        followup("--live" in sys.argv, n)
    elif cmd == ["report"]:
        report()
    else:
        print(__doc__)