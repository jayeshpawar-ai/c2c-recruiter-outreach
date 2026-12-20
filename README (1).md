# API C2C Recruiter Outreach Pipeline

A Python tool that turns LinkedIn job posts into a reviewed list of recruiter
contacts and sends them a templated email. It is built for **US-based Java
Developer C2C** requirements.

## What it does

1. **Search** – builds the LinkedIn search link: `Java Developer C2C -bench -sales -hotlist -W2 -fulltime`, filtered to Posts, Latest, Past 24 hours.
2. **Collect** – the posts found are pasted into `posts.txt` (see "Design decisions").
3. **Extract** – reads each post and pulls out name, company, job title, email, skills and whether it is US-based. It can use the Groq AI API and falls back to regular expressions if no key is set or the AI call fails.
4. **Filter** – keeps only genuine US C2C Java requirements and records why every other post was excluded.
5. **Review** – writes `targets.csv` with one row per unique recruiter email. A human approves rows by typing `yes`.
6. **Send** – emails approved recruiters using `template.txt`, attaches the resume, waits between emails and never emails the same person twice. Each email includes a short hook built from the top three skills mentioned in the post, for example: "I noticed the role calls for Java, Spring Boot, and AWS." Every live send is logged in `email_sent_history.csv`.

## Files

| File | Purpose |
|---|---|
| `pipeline.py` | The whole pipeline (`url`, `extract`, `send`) |
| `template.txt` | Email format. First line is the subject; fields: `{name} {job} {company} {at_company} {hook} {sender}` |
| `posts.txt` | Input: pasted LinkedIn posts, separated by a line containing only `---` |
| `targets.csv` | Output: unique recruiter contacts (with top skills), with an `approved` column |
| `recruiters.csv` | Output in the team's specification format: `recruiter_name, recruiter_email, role, post_url, job_description, email_sent_status, timestamp` (`post_url` is empty because posts are pasted manually) |
| `email_sent_history.csv` | Written on live sends, with the specification's columns, including `message_id` for future threaded follow-ups |
| `resume/resume.pdf` | Optional, attached automatically if present |
| `followup_template.txt` | Follow-up email body (optional; a default is built in) |
| `analytics_report.html` | Dark-themed report created by `report` |
| `sent.db` | Created on first live send; remembers who was already emailed |

7. **Detect replies** – `replies` connects to Gmail over IMAP (read-only), looks only at the *From* header of recent inbox messages, and marks recruiters who answered (`replied = 1`). Message bodies are never read.
8. **Follow up** – `followup` emails recruiters who were sent a message 7 or more days ago, have not replied and have not been followed up yet. The follow-up is threaded under the original email (`In-Reply-To` and `References` headers, subject `Re: ...`).
9. **Report** – `report` writes `analytics_report.html`: emails sent, replies, reply rate, follow-ups, emails per day and a per-role table.

## Setup

1. Install Python 3.10+ from python.org (tick "Add python.exe to PATH").
2. Put the files above in one folder and open PowerShell there.
3. No extra packages are needed (standard library only).

## Sample data

`posts.sample.txt` contains fictional posts. Copy it to `posts.txt` to try the tool without touching real data:

```
copy posts.sample.txt posts.txt
python pipeline.py extract
```

Real posts, recruiter lists, send history and resumes are kept out of the repository (see `.gitignore`).

## How to run

```
python pipeline.py url         # prints the LinkedIn search link
python pipeline.py extract     # reads posts.txt, filters, writes targets.csv
python pipeline.py send        # PREVIEW of the emails (sends nothing)
python pipeline.py send --live # actually sends approved emails
python pipeline.py replies     # marks recruiters who replied (needs SMTP_USER / SMTP_PASS)
python pipeline.py followup    # PREVIEW of due follow-ups; add --days 5 to change the wait
python pipeline.py followup --live   # sends them (checks replies first)
python pipeline.py report      # creates analytics_report.html
```

Typical flow:

1. Open the link from `url`, click "…more" on promising posts, copy each post (starting at the poster's name) and paste it into `posts.txt` with `---` between posts.
2. Run `extract` and read the summary, e.g. `Excluded 5 posts. Final unique targets: 10`, followed by the reason counts.
3. Open `targets.csv`, check name / company / job, and type `yes` in `approved` for the people to contact.
4. Run `send` to preview. Use `send --live` only when ready.

### Optional environment variables (PowerShell)

```
$env:GROQ_API_KEY="..."        # AI extraction through Groq (optional)
$env:GROQ_MODEL="..."          # default: llama-3.3-70b-versatile
$env:SENDER_NAME="Your Name"   # used in the email signature
$env:SMTP_USER="you@gmail.com" # needed for --live
$env:SMTP_PASS="..."           # Gmail App Password, needed for --live
$env:MAX_PER_RUN="20"          # default 20
```

Never put these values in a file or share them. They only live in the PowerShell session.

## Filter rules

A post is **kept** only if all of these are true (checked in this order):

1. It contains an email address.
2. It is about Java.
3. It explicitly mentions C2C or corp-to-corp in the post text. Hashtags alone do not count, and statements such as "no C2C" or "C2C not accepted" are treated as negative.
4. It is not a consultant-marketing post (bench, hotlist, "consultants available", "blind resumes").
5. It does not state an explicit W2-only or full-time-employee requirement.
6. It is US-based: a US state or city, "USA", or US visa terms such as H1B, OPT, CPT.

The poster's own headline (e.g. "Bench Sales Recruiter at ...") is ignored when classifying, so a real job post is not rejected because of the poster's job title.

Duplicates are merged: one row per email address.

## Design decisions

- **Manual LinkedIn search.** The LinkedIn User Agreement prohibits bots and scraping, and automated login risks restricting the account. The tool therefore starts from posts the user copies, and everything after that is automated. An approved data source or API could replace this step.
- **Human approval.** Nothing is sent unless a row is marked `yes`.
- **Preview by default.** `send` shows emails; `--live` is required to send.
- **Honest hook.** The hook only says what the post asks for ("I noticed the role calls for ..."); it does not claim experience. Edit `template.txt` if you want to claim skills you really have.
- **Safe sending.** Random 45–90 second delay, a per-run cap, a persistent "already contacted" database, and an opt-out line in the template.
- **AI with a fallback.** Groq handles messy posts, and regular expressions keep the tool working if the AI is unavailable or returns invalid JSON.
- **Company guess.** If a post does not name the company, it is read from the poster's headline, otherwise guessed from the recruiter's email domain. These guesses can be corrected in `targets.csv` before approving.

## Not implemented (and why)

- **Automated LinkedIn login and scraping.** Left manual on purpose (see Design decisions).
- **AI resume rewriting.** Rewriting a resume so that job-description technologies appear in past projects can make it claim experience the candidate does not have. A safe version would only reorder and emphasise skills the candidate already lists.

## Known limitations

- Follow-up threading uses the `Message-ID` stored at send time. A test send to my own Gmail account confirmed that the follow-up appears in the same conversation as the original email.
- Reply detection matches the sender's address, so a reply from a different address or alias is missed.

- Searching and copying posts is manual.
- The US check and C2C check are text-based and can miss unusual wording.
- Only the first post per recruiter email is used for the job title.
- Many real posts require US work authorization or local candidates; the tool does not check candidate eligibility.
- AI extraction through Groq needs an API key and internet access.

## Sample run

17 pasted posts produced 10 unique targets. 5 posts were excluded: 2 bench/hotlist marketing, 2 without explicit C2C, 1 without an email.
